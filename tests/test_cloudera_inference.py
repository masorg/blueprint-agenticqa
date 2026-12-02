"""Cloudera AI Inference support: endpoint normalization, workspace-token auth that follows rotation,
the factory refusing to fall through to api.openai.com, and the config routes' safety rule that the
workspace token is only released to an endpoint chosen by an authenticated admin."""

from __future__ import annotations

import asyncio
import json
import os

import httpx
import pytest

from agenticqa.api import routes_config
from agenticqa.config import Settings, get_settings
from agenticqa.llm import factory
from agenticqa.llm.cloudera import CdpTokenAuth, list_models, normalize_endpoint, read_token
from agenticqa.llm.factory import build_client, resolve_target

BASE = "https://ml-1.example.cloudera.site/namespaces/serving-default/endpoints/llama/v1"


def _settings(**kw) -> Settings:
    return Settings(_env_file=None, **kw)


# ---- endpoint normalization --------------------------------------------------


@pytest.mark.parametrize("given", [
    BASE,
    BASE + "/",
    BASE + "/chat/completions",
    BASE + "/chat/completions/",
    BASE + "/models",
    BASE[: -len("/v1")],                     # /v1 missing
    "  " + BASE + "/chat/completions  ",
])
def test_normalize_endpoint_accepts_what_users_paste(given):
    assert normalize_endpoint(given) == BASE


@pytest.mark.parametrize("bad", ["", "   ", "ml-1.example.com/v1", "ftp://host/v1", "https://"])
def test_normalize_endpoint_rejects_non_urls(bad):
    with pytest.raises(ValueError):
        normalize_endpoint(bad)


# ---- token file + auth ------------------------------------------------------


def test_read_token_json_and_plain(tmp_path):
    j = tmp_path / "jwt"; j.write_text(json.dumps({"access_token": "tok-json"}))
    p = tmp_path / "plain"; p.write_text("tok-plain\n")
    assert read_token(str(j)) == "tok-json"
    assert read_token(str(p)) == "tok-plain"
    assert read_token(str(tmp_path / "missing")) == "" and read_token("") == ""
    (tmp_path / "bad").write_text("{not json")
    assert read_token(str(tmp_path / "bad")) == ""


def _seen(auth: CdpTokenAuth) -> str:
    """The Authorization header the auth puts on a request."""
    got: list[str] = []

    def handler(req: httpx.Request) -> httpx.Response:
        got.append(req.headers.get("authorization", ""))
        return httpx.Response(200, json={})

    with httpx.Client(transport=httpx.MockTransport(handler), auth=auth) as c:
        c.get("https://x/v1/models", headers={"Authorization": "Bearer placeholder"})
    return got[0]


def test_auth_prefers_static_key_then_file_then_fallback(tmp_path):
    f = tmp_path / "jwt"; f.write_text(json.dumps({"access_token": "from-file"}))
    assert _seen(CdpTokenAuth("static", str(f), "fb")) == "Bearer static"
    assert _seen(CdpTokenAuth("", str(f), "fb")) == "Bearer from-file"
    assert _seen(CdpTokenAuth("", str(tmp_path / "none"), "fb")) == "Bearer fb"
    assert CdpTokenAuth("", str(f)).source == "workspace_token"
    assert CdpTokenAuth("k", str(f)).source == "api_key"
    assert CdpTokenAuth("", str(tmp_path / "none")).source == "none"


def test_auth_follows_a_rotated_token(tmp_path):
    f = tmp_path / "jwt"; f.write_text(json.dumps({"access_token": "t1"}))
    auth = CdpTokenAuth("", str(f))
    assert _seen(auth) == "Bearer t1"
    f.write_text(json.dumps({"access_token": "t2"}))
    st = f.stat(); os.utime(f, (st.st_atime, st.st_mtime + 5))   # make the change visible to mtime
    assert _seen(auth) == "Bearer t2"


# ---- factory ----------------------------------------------------------------


def test_cloudera_endpoint_is_normalized_in_the_target():
    t = resolve_target(_settings(llm_provider="cloudera", cloudera_ai_endpoint=BASE + "/chat/completions",
                                 cloudera_ai_api_key="k", cloudera_model="m"))
    assert t is not None and t.base_url == BASE and t.model == "m"


def test_cloudera_without_endpoint_never_falls_through_to_openai(tmp_path):
    f = tmp_path / "jwt"; f.write_text("tok")
    assert build_client(_settings(llm_provider="cloudera", cloudera_ai_token_path=str(f))) is None
    assert build_client(_settings(llm_provider="cloudera", cloudera_ai_endpoint="nonsense",
                                  cloudera_ai_api_key="k")) is None


def test_cloudera_without_any_credential_yields_no_client(tmp_path):
    assert build_client(_settings(llm_provider="cloudera", cloudera_ai_endpoint=BASE,
                                  cloudera_ai_token_path=str(tmp_path / "missing"))) is None


def test_cloudera_uses_workspace_token_end_to_end(tmp_path, monkeypatch):
    """The real OpenAI SDK, pointed at a mock Cloudera endpoint: right URL, Bearer token, rotation."""
    f = tmp_path / "jwt"; f.write_text(json.dumps({"access_token": "ws-token-1"}))
    calls: list[tuple[str, str]] = []

    def handler(req: httpx.Request) -> httpx.Response:
        calls.append((str(req.url), req.headers.get("authorization", "")))
        return httpx.Response(200, json={
            "id": "c1", "object": "chat.completion", "created": 0, "model": "llama",
            "choices": [{"index": 0, "finish_reason": "stop", "message": {"role": "assistant", "content": "hi"}}],
            "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2},
        })

    monkeypatch.setattr(factory, "build_http_client",
                        lambda auth, ca_bundle="", timeout=40.0: httpx.Client(auth=auth, transport=httpx.MockTransport(handler)))
    client = build_client(_settings(llm_provider="cloudera", cloudera_ai_endpoint=BASE + "/chat/completions",
                                    cloudera_model="llama", cloudera_ai_token_path=str(f)))
    assert client is not None
    assert asyncio.run(client.complete(system="s", user="u")) == "hi"
    f.write_text(json.dumps({"access_token": "ws-token-2"}))
    st = f.stat(); os.utime(f, (st.st_atime, st.st_mtime + 5))
    asyncio.run(client.complete(system="s", user="u"))
    assert calls[0] == (BASE + "/chat/completions", "Bearer ws-token-1")
    assert calls[1][1] == "Bearer ws-token-2"


def test_list_models_parses_and_maps_failures():
    def ok(req):
        assert req.url.path.endswith("/v1/models")
        return httpx.Response(200, json={"data": [{"id": "b"}, {"id": "a"}, {"id": "a"}]})

    real = httpx.AsyncClient
    try:
        httpx.AsyncClient = lambda **kw: real(transport=httpx.MockTransport(ok), **kw)
        assert asyncio.run(list_models(BASE, CdpTokenAuth("k"))) == (200, ["a", "b"])
        httpx.AsyncClient = lambda **kw: real(transport=httpx.MockTransport(lambda r: httpx.Response(401)), **kw)
        assert asyncio.run(list_models(BASE, CdpTokenAuth("k"))) == (401, [])
    finally:
        httpx.AsyncClient = real


# ---- config routes ------------------------------------------------------------

_FIELDS = ("app_api_key", "cloudera_ai_token_path", "llm_provider")


@pytest.fixture()
def settings(tmp_path):
    s = get_settings()
    saved = {f: getattr(s, f) for f in _FIELDS}
    f = tmp_path / "jwt"; f.write_text(json.dumps({"access_token": "ws-token"}))
    s.cloudera_ai_token_path = str(f)
    yield s
    for k, v in saved.items():
        setattr(s, k, v)


def _body(**over):
    return {"provider": "cloudera", "base_url": BASE + "/chat/completions", "model": "llama", **over}


def test_get_llm_reports_lock_and_workspace_token(client, settings):
    body = client.get("/api/v1/config/llm").json()
    assert body["workspace_token"] is True and body["locked"] is False
    cloud = next(v for v in body["vendors"] if v["id"] == "cloudera")
    assert cloud["label"] == "Cloudera AI Inference" and cloud["key_optional"] and cloud["discover"]


def test_cloudera_with_api_key_needs_no_workspace_token(client, settings):
    settings.cloudera_ai_token_path = "/nonexistent"
    r = client.post("/api/v1/config/llm", json=_body(api_key="my-key"))
    assert r.status_code == 200, r.text
    cur = r.json()["current"]
    assert cur["base_url"] == BASE and cur["auth"] == "api_key" and cur["label"] == "Cloudera AI Inference"


def test_workspace_token_is_not_released_without_an_admin_key(client, settings):
    """No API key given + no AGENTICQA_APP_API_KEY: an anonymous caller must not be able to aim the token at a URL."""
    settings.app_api_key = ""
    r = client.post("/api/v1/config/llm", json=_body())
    assert r.status_code == 400 and "workspace" in r.json()["detail"]
    assert client.post("/api/v1/config/llm/models", json={"base_url": BASE}).status_code == 400


def test_workspace_token_released_to_an_authenticated_admin(client, settings):
    settings.app_api_key = "admin"
    assert client.post("/api/v1/config/llm", json=_body()).status_code == 401
    r = client.post("/api/v1/config/llm", json=_body(), headers={"X-API-Key": "admin"})
    assert r.status_code == 200 and r.json()["current"]["auth"] == "workspace_token"


def test_cloudera_validation(client, settings):
    settings.app_api_key = ""
    assert client.post("/api/v1/config/llm", json=_body(base_url="not a url", api_key="k")).status_code == 400
    r = client.post("/api/v1/config/llm", json=_body(model="", api_key="k"))
    assert r.status_code == 400 and "model" in r.json()["detail"]
    settings.cloudera_ai_token_path = "/nonexistent"
    r = client.post("/api/v1/config/llm", json=_body())
    assert r.status_code == 400   # no key, no token, no admin key


def test_discover_models(client, settings, monkeypatch):
    settings.app_api_key = "admin"
    seen = {}

    async def fake(base, auth, *, ca_bundle=""):
        seen["base"], seen["auth"] = base, auth.source
        return 200, ["llama-3", "mistral-7b"]

    monkeypatch.setattr(routes_config, "list_models", fake)
    r = client.post("/api/v1/config/llm/models", json={"base_url": BASE + "/chat/completions"},
                    headers={"X-API-Key": "admin"})
    assert r.status_code == 200
    assert r.json() == {"ok": True, "endpoint": BASE, "auth": "workspace_token",
                        "models": ["llama-3", "mistral-7b"], "detail": ""}
    assert seen == {"base": BASE, "auth": "workspace_token"}

    async def unauthorized(base, auth, *, ca_bundle=""):
        return 401, []

    monkeypatch.setattr(routes_config, "list_models", unauthorized)
    bad = client.post("/api/v1/config/llm/models", json={"base_url": BASE}, headers={"X-API-Key": "admin"}).json()
    assert bad["ok"] is False and "rejected" in bad["detail"]


def test_other_vendors_unchanged(client, settings):
    settings.app_api_key = ""
    assert client.post("/api/v1/config/llm", json={"provider": "openai"}).status_code == 400   # key required
    assert client.post("/api/v1/config/llm", json={"provider": "stub"}).status_code == 200
