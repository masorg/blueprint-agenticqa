"""Connect GitHub from the dashboard: /api/v1/config/github.

The routes mutate the process-wide Settings, so every test snapshots and restores the GitHub
fields (and the live client) to keep the rest of the suite unaffected.
"""

from __future__ import annotations

import json

import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa

from agenticqa.api import routes_github_config as cfg_routes
from agenticqa.config import get_settings

from conftest import post_webhook

URL = "/api/v1/config/github"
_FIELDS = (
    "github_token", "github_app_id", "github_app_private_key", "github_app_private_key_path",
    "github_webhook_secret", "github_api_url", "github_mode", "github_allowed_orgs",
    "github_allowed_enterprises", "github_review_repos", "app_api_key",
)
_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
PEM = _key.private_bytes(
    serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()
).decode()


@pytest.fixture(autouse=True)
def _restore_settings():
    s = get_settings()
    saved = {f: getattr(s, f) for f in _FIELDS}
    yield
    for f, v in saved.items():
        setattr(s, f, v)


def _pat(**over) -> dict:
    return {"auth_method": "pat", "token": "ghp_new_token_value", **over}


def test_get_reports_flags_not_secrets(client):
    client.post(URL, json=_pat(webhook_secret="s3cret-webhook-value"))
    body = client.get(URL).json()
    assert body["auth_method"] == "pat"
    assert body["has_token"] and body["has_webhook_secret"]
    dumped = json.dumps(body)
    assert "ghp_new_token_value" not in dumped and "s3cret-webhook-value" not in dumped


def test_connect_with_token_applies_live(client, app):
    r = client.post(URL, json=_pat(
        webhook_secret="a-new-webhook-secret", allowed_orgs=["Acme", " acme ", "Labs"],
        allowed_enterprises=["Acme-Inc"], review_repos=["acme/api", "acme/web"], mode="advisory",
    ))
    assert r.status_code == 200, r.text
    cur = r.json()["current"]
    assert cur["allowed_orgs"] == ["acme", "labs"]        # normalized + de-duplicated
    assert cur["review_repos"] == ["acme/api", "acme/web"]
    assert cur["mode"] == "advisory"
    gh = app.state.github
    assert gh.client.enabled and gh.client._token == "ghp_new_token_value"
    assert gh._mode == "advisory"
    meta = client.get("/api/v1/meta").json()["github"]
    assert meta["mode"] == "pat" and meta["review_repos"] == ["acme/api", "acme/web"]


def test_new_webhook_secret_and_allowlist_take_effect(client):
    import hashlib
    import hmac

    client.post(URL, json=_pat(webhook_secret="rotated-secret-123", allowed_orgs=["acme"]))
    payload = {"zen": "x", "organization": {"login": "other"}, "repository": {"owner": {"login": "other"}}}
    body = json.dumps(payload).encode()
    sig = "sha256=" + hmac.new(b"rotated-secret-123", body, hashlib.sha256).hexdigest()
    headers = {"X-GitHub-Event": "pull_request", "X-Hub-Signature-256": sig, "Content-Type": "application/json"}
    ok = client.post("/api/v1/github/webhook", content=body, headers=headers)
    assert ok.status_code == 200 and ok.json() == {"ok": True, "ignored": "not_allowlisted"}
    # the old secret no longer verifies
    assert post_webhook(client, "ping", {"zen": "x"}).status_code == 401


def test_blank_secrets_keep_existing(client, app):
    client.post(URL, json=_pat(webhook_secret="keep-this-secret"))
    r = client.post(URL, json={"auth_method": "pat", "review_repos": ["acme/api"]})
    assert r.status_code == 200
    s = get_settings()
    assert s.github_token == "ghp_new_token_value" and s.github_webhook_secret == "keep-this-secret"


@pytest.mark.parametrize("patch,needle", [
    ({"review_repos": ["not-a-repo"]}, "owner/name"),
    ({"allowed_orgs": ["bad org!"]}, "organization"),
    ({"mode": "yolo"}, "Mode"),
    ({"api_url": "ftp://x"}, "API URL"),
    ({"webhook_secret": "short"}, "at least"),
])
def test_validation_rejects_and_changes_nothing(client, patch, needle):
    before = get_settings().github_token
    r = client.post(URL, json=_pat(**patch))
    assert r.status_code == 400 and needle in r.json()["detail"]
    assert get_settings().github_token == before


def test_token_required_when_none_set(client):
    s = get_settings()
    s.github_token = ""
    r = client.post(URL, json={"auth_method": "pat"})
    assert r.status_code == 400 and "token" in r.json()["detail"]


def test_connect_as_github_app(client, app):
    r = client.post(URL, json={"auth_method": "app", "app_id": "12345", "app_private_key": PEM})
    assert r.status_code == 200, r.text
    assert r.json()["current"]["auth_method"] == "app"
    gh = app.state.github
    assert gh.client._app_auth.enabled and gh.client._token == ""   # PAT dropped in App mode
    assert client.get("/api/v1/meta").json()["github"]["mode"] == "app"


def test_app_requires_a_valid_key(client):
    s = get_settings()
    s.github_app_private_key = s.github_app_private_key_path = ""
    assert client.post(URL, json={"auth_method": "app", "app_id": "1"}).status_code == 400
    bad = client.post(URL, json={"auth_method": "app", "app_id": "1", "app_private_key": "-----BEGIN PRIVATE KEY-----\nnope\n-----END PRIVATE KEY-----"})
    assert bad.status_code == 400 and "valid RSA" in bad.json()["detail"]
    assert client.post(URL, json={"auth_method": "app", "app_id": "1", "app_private_key": "garbage"}).status_code == 400


def test_writes_require_api_key_when_one_is_set(client):
    get_settings().app_api_key = "admin-key"
    assert client.get(URL).json()["locked"] is True
    assert client.post(URL, json=_pat()).status_code == 401
    assert client.delete(URL).status_code == 401
    assert client.post(f"{URL}/test").status_code == 401
    assert client.post(URL, json=_pat(), headers={"X-API-Key": "admin-key"}).status_code == 200


def test_disconnect_clears_credentials(client, app):
    client.post(URL, json=_pat(webhook_secret="to-be-removed-secret"))
    r = client.delete(URL)
    assert r.status_code == 200
    cur = r.json()["current"]
    assert cur["auth_method"] == "disabled" and not cur["has_token"] and not cur["has_webhook_secret"]
    assert app.state.github.client.enabled is False
    assert client.get("/api/v1/meta").json()["github"]["mode"] == "disabled"
    assert post_webhook(client, "ping", {"zen": "x"}).status_code == 503   # no secret -> refuses


def test_test_endpoint_reports_identity_orgs_and_repos(client, monkeypatch):
    client.post(URL, json=_pat(review_repos=["acme/api", "acme/missing"]))

    async def fake_get(api, path, token):
        assert token == "ghp_new_token_value"
        if path == "/user":
            return 200, {"login": "qa-bot"}
        if path.startswith("/user/orgs"):
            return 200, [{"login": "acme"}, {"login": "labs"}]
        if path == "/repos/acme/api":
            return 200, {}
        return 404, None

    monkeypatch.setattr(cfg_routes, "_gh_get", fake_get)
    res = client.post(f"{URL}/test").json()
    assert res["identity"] == "qa-bot (bot token)"
    assert res["orgs"] == ["acme", "labs"]
    assert [(r["repo"], r["ok"]) for r in res["repos"]] == [("acme/api", True), ("acme/missing", False)]
    assert res["ok"] is False and "review repository" in res["detail"]


def test_test_endpoint_bad_credentials_and_disconnected(client, monkeypatch):
    async def reject(api, path, token):
        return 401, None

    monkeypatch.setattr(cfg_routes, "_gh_get", reject)
    client.post(URL, json=_pat())
    res = client.post(f"{URL}/test").json()
    assert res["ok"] is False and "rejected" in res["detail"]
    client.delete(URL)
    assert "Not connected" in client.post(f"{URL}/test").json()["detail"]


def test_installation_lookup_is_app_mode_only(client, app):
    import asyncio

    client.post(URL, json=_pat())
    assert asyncio.run(app.state.github.client.installation_for("acme/api")) is None
