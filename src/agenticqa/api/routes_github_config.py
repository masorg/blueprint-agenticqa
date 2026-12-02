"""Connect GitHub from the dashboard (runtime configuration).

GET    /api/v1/config/github       - what is connected (never any secret) + the webhook URL.
POST   /api/v1/config/github       - connect with a bot token or a GitHub App, set the webhook
                                     secret, the org/enterprise allowlist, the repos offered for
                                     review, and the posting mode. Applies live, no restart.
DELETE /api/v1/config/github       - disconnect: drop the credentials and the webhook secret.
POST   /api/v1/config/github/test  - call GitHub with the active credentials and report who we are,
                                     which orgs we can see, and whether each review repo is reachable.

Credentials and the webhook secret are held in memory only: never written to disk, returned, or
logged. For durable config across restarts, set the AGENTICQA_GITHUB_* env vars (this is a live
override on top, the same contract as the model config). The write routes require the X-API-Key
header whenever AGENTICQA_APP_API_KEY is set; the dashboard prompts for it.
"""

from __future__ import annotations

import logging
import re
from types import SimpleNamespace
from typing import Any, Literal

import httpx
import jwt
from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel

from ..github import GitHubAppAuth
from ..github.app_auth import _load_pem
from .deps import get_settings, require_api_key

log = logging.getLogger("agenticqa.github")

router = APIRouter(prefix="/api/v1/config/github", tags=["config"])

MODES = ("enforce", "advisory", "shadow")
_REPO_RE = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
_NAME_RE = re.compile(r"^[A-Za-z0-9_.-]+$")
_APP_ID_RE = re.compile(r"^[A-Za-z0-9_.-]+$")  # numeric App id, or the App's client id
_MIN_SECRET = 8
_DEFAULT_API = "https://api.github.com"


class GitHubConfig(BaseModel):
    auth_method: Literal["pat", "app"]
    token: str = ""             # blank = keep the one already set
    app_id: str = ""            # blank = keep
    app_private_key: str = ""   # PEM text; blank = keep
    webhook_secret: str = ""    # blank = keep
    api_url: str = ""           # blank = api.github.com (GitHub Enterprise Server: https://host/api/v3)
    mode: str = "enforce"
    allowed_orgs: list[str] = []
    allowed_enterprises: list[str] = []
    review_repos: list[str] = []


def _auth_mode(s) -> str:
    if s.github_app_id and (s.github_app_private_key or s.github_app_private_key_path):
        return "app"
    return "pat" if s.github_token else "disabled"


def _state(s) -> dict:
    """Everything the form needs to render. Secrets are reported only as 'is set' flags."""
    return {
        "auth_method": _auth_mode(s),
        "app_id": s.github_app_id,
        "has_token": bool(s.github_token),
        "has_app_key": bool(s.github_app_private_key or s.github_app_private_key_path),
        "has_webhook_secret": bool(s.github_webhook_secret),
        "api_url": s.github_api_url,
        "mode": (s.github_mode or "enforce").lower(),
        "allowed_orgs": sorted(s.allowed_orgs),
        "allowed_enterprises": sorted(s.allowed_enterprises),
        "review_repos": s.review_repos,
        "public_base_url": (s.public_base_url or "").rstrip("/"),
        "locked": bool(s.app_api_key),   # true: writes need the X-API-Key header
        "modes": list(MODES),
    }


def _clean_list(items: list[str], pattern: re.Pattern[str], what: str, *, lower: bool = False) -> list[str]:
    out: list[str] = []
    for raw in items:
        v = (raw or "").strip()
        if not v:
            continue
        if not pattern.match(v):
            raise HTTPException(status_code=400, detail=f"'{v}' is not a valid {what}.")
        v = v.lower() if lower else v
        if v not in out:
            out.append(v)
    return out


def _validate_pem(key: str) -> None:
    pem = _load_pem(SimpleNamespace(github_app_private_key_path="", github_app_private_key=key))
    if not pem:
        raise HTTPException(status_code=400, detail="The App private key is not PEM text (or base64 of a PEM).")
    try:
        jwt.encode({"iss": "check"}, pem, algorithm="RS256")
    except Exception:  # noqa: BLE001 - any failure means the key cannot sign
        raise HTTPException(status_code=400, detail="The App private key is not a valid RSA private key.") from None


def _apply(request: Request) -> None:
    """Push the (already updated) settings into the live GitHub client and service."""
    st = request.app.state
    s = st.settings
    github = getattr(st, "github", None)
    if github is None:
        return
    github.client.reconfigure(
        s.github_token, app_auth=GitHubAppAuth(s), api_url=s.github_api_url or _DEFAULT_API
    )
    github.reconfigure(s)


@router.get("")
async def get_github_config(settings=Depends(get_settings)) -> dict:
    return _state(settings)


@router.post("", dependencies=[Depends(require_api_key)])
async def set_github_config(cfg: GitHubConfig, request: Request) -> dict:
    s = request.app.state.settings

    # ---- validate everything first, then apply, so a bad form changes nothing ----
    api_url = (cfg.api_url or "").strip().rstrip("/") or _DEFAULT_API
    if not api_url.startswith(("https://", "http://")):
        raise HTTPException(status_code=400, detail="API URL must start with https:// (or http://).")
    mode = (cfg.mode or "enforce").lower()
    if mode not in MODES:
        raise HTTPException(status_code=400, detail=f"Mode must be one of {', '.join(MODES)}.")
    orgs = _clean_list(cfg.allowed_orgs, _NAME_RE, "organization name", lower=True)
    enterprises = _clean_list(cfg.allowed_enterprises, _NAME_RE, "enterprise slug", lower=True)
    repos = _clean_list(cfg.review_repos, _REPO_RE, "repository (use owner/name)")
    secret = cfg.webhook_secret.strip()
    if secret and len(secret) < _MIN_SECRET:
        raise HTTPException(status_code=400, detail=f"The webhook secret must be at least {_MIN_SECRET} characters.")

    creds: dict[str, str]
    if cfg.auth_method == "pat":
        token = cfg.token.strip() or s.github_token
        if not token:
            raise HTTPException(status_code=400, detail="A bot token is required.")
        creds = {"github_token": token, "github_app_id": "",
                 "github_app_private_key": "", "github_app_private_key_path": ""}
    else:
        app_id = cfg.app_id.strip() or s.github_app_id
        if not app_id or not _APP_ID_RE.match(app_id):
            raise HTTPException(status_code=400, detail="A GitHub App ID is required.")
        key = cfg.app_private_key.strip()
        if key:
            _validate_pem(key)
            creds = {"github_app_private_key": key, "github_app_private_key_path": ""}
        elif s.github_app_private_key or s.github_app_private_key_path:
            creds = {}  # keep the key already configured (inline or a mounted path)
        else:
            raise HTTPException(status_code=400, detail="The GitHub App private key is required.")
        creds = {**creds, "github_app_id": app_id, "github_token": ""}

    for field, value in {
        **creds,
        "github_api_url": api_url,
        "github_mode": mode,
        "github_allowed_orgs": ",".join(orgs),
        "github_allowed_enterprises": ",".join(enterprises),
        "github_review_repos": ",".join(repos),
        **({"github_webhook_secret": secret} if secret else {}),
    }.items():
        setattr(s, field, value)
    _apply(request)
    log.info("GitHub connection updated via config API (auth=%s, mode=%s, orgs=%d, repos=%d).",
             cfg.auth_method, mode, len(orgs), len(repos))
    return {"ok": True, "current": _state(s)}


@router.delete("", dependencies=[Depends(require_api_key)])
async def disconnect_github(request: Request) -> dict:
    s = request.app.state.settings
    s.github_token = ""
    s.github_app_id = ""
    s.github_app_private_key = ""
    s.github_app_private_key_path = ""
    s.github_webhook_secret = ""
    _apply(request)
    log.info("GitHub disconnected via config API.")
    return {"ok": True, "current": _state(s)}


# ---- connection test --------------------------------------------------------


async def _gh_get(api: str, path: str, token: str) -> tuple[int, Any]:
    """One GET against GitHub. Returns (status, json); status 0 means it could not be reached."""
    headers = {
        "Authorization": f"Bearer {token}",
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
    }
    try:
        async with httpx.AsyncClient(timeout=15.0) as c:
            r = await c.get(f"{api}{path}", headers=headers)
        return r.status_code, (r.json() if r.content else None)
    except Exception as exc:  # noqa: BLE001
        log.warning("GitHub test GET %s failed: %s", path, exc.__class__.__name__)
        return 0, None


def _why(status: int) -> str:
    return {
        0: "GitHub could not be reached (check the API URL and network egress).",
        401: "GitHub rejected the credentials.",
        403: "Forbidden (missing permission, rate limit, or SSO not authorized).",
        404: "Not found, or the credentials cannot see it.",
    }.get(status, f"HTTP {status}")


@router.post("/test", dependencies=[Depends(require_api_key)])
async def test_github(request: Request) -> dict:
    s = request.app.state.settings
    mode = _auth_mode(s)
    result: dict[str, Any] = {
        "auth_method": mode, "ok": False, "identity": "", "detail": "", "orgs": [], "repos": [],
        "webhook_secret_set": bool(s.github_webhook_secret),
    }
    if mode == "disabled":
        result["detail"] = "Not connected. Add a bot token or a GitHub App first."
        return result

    api = (s.github_api_url or _DEFAULT_API).rstrip("/")
    app_auth = GitHubAppAuth(s) if mode == "app" else None

    if mode == "app":
        try:
            app_jwt = app_auth.app_jwt()
        except Exception:  # noqa: BLE001
            result["detail"] = "The App private key cannot sign a token."
            return result
        status, data = await _gh_get(api, "/app", app_jwt)
        if status != 200 or not isinstance(data, dict):
            result["detail"] = _why(status)
            return result
        result["identity"] = f"{data.get('name') or data.get('slug') or 'GitHub App'} (App {data.get('id', s.github_app_id)})"
        _, installs = await _gh_get(api, "/app/installations?per_page=100", app_jwt)
        result["orgs"] = sorted({
            (i.get("account") or {}).get("login", "")
            for i in (installs if isinstance(installs, list) else [])
            if (i.get("account") or {}).get("login")
        })
    else:
        token = s.github_token
        status, data = await _gh_get(api, "/user", token)
        if status != 200 or not isinstance(data, dict):
            result["detail"] = _why(status)
            return result
        result["identity"] = f"{data.get('login', 'token')} (bot token)"
        _, orgs = await _gh_get(api, "/user/orgs?per_page=100", token)
        result["orgs"] = sorted({o.get("login", "") for o in (orgs if isinstance(orgs, list) else []) if o.get("login")})

    result["ok"] = True
    for repo in s.review_repos:
        token = s.github_token
        if app_auth is not None:
            inst = await app_auth.installation_id_for_repo(repo)
            token = await app_auth.installation_token(inst) if inst else ""
            if not token:
                result["repos"].append({"repo": repo, "ok": False, "detail": "The App is not installed on this repository."})
                continue
        status, _data = await _gh_get(api, f"/repos/{repo}", token)
        result["repos"].append({"repo": repo, "ok": status == 200, "detail": "" if status == 200 else _why(status)})
    result["ok"] = all(r["ok"] for r in result["repos"])
    if not result["ok"]:
        result["detail"] = "Connected, but at least one review repository is not reachable."
    return result
