"""Cloudera AI Inference service support.

A Cloudera AI Inference endpoint speaks the OpenAI wire protocol, so ``OpenAIClient`` does the
talking. What differs from a third-party provider is everything around it:

* **Auth.** Inside a Cloudera AI workspace the credential is a short-lived JWT the platform keeps
  fresh in a file (``/tmp/jwt``), not a static API key. ``CdpTokenAuth`` re-reads it on every
  request, so a long-running app never holds an expired token. A static key still works
  (``AGENTICQA_CLOUDERA_AI_API_KEY``), and wins when set.
* **Endpoint URL.** The endpoint page shows ``.../v1/chat/completions``. ``normalize_endpoint``
  turns whatever was pasted into the ``.../v1`` base the OpenAI SDK needs.
* **TLS.** Workspaces often sit behind a private CA, so an optional CA bundle is honored.
* **Models.** ``list_models`` asks the endpoint what it serves, so the model name need not be guessed.
"""

from __future__ import annotations

import json
import logging
import os
from collections.abc import Generator
from pathlib import Path
from urllib.parse import urlparse

import httpx

log = logging.getLogger("agenticqa.llm")

DEFAULT_TOKEN_PATH = "/tmp/jwt"  # where a Cloudera AI workspace keeps its current access token
_SUFFIXES = ("/chat/completions", "/completions", "/models")


def normalize_endpoint(url: str) -> str:
    """The OpenAI-style base URL (ending ``/v1``) for whatever the user pasted.

    Accepts the base, the full ``.../v1/chat/completions`` shown on the endpoint page, or a URL
    missing ``/v1``. Raises ``ValueError`` when it is not an http(s) URL.
    """
    u = (url or "").strip().rstrip("/")
    if not u:
        raise ValueError("An endpoint URL is required.")
    parsed = urlparse(u)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        raise ValueError("The endpoint must be a full URL starting with https://.")
    changed = True
    while changed:
        changed = False
        for suffix in _SUFFIXES:
            if u.endswith(suffix):
                u = u[: -len(suffix)].rstrip("/")
                changed = True
    return u if u.endswith("/v1") else u + "/v1"


def read_token(path: str) -> str:
    """The access token in ``path``: a JSON file with ``access_token``, or the bare token. '' if unreadable."""
    if not path:
        return ""
    try:
        text = Path(path).read_text(encoding="utf-8").strip()
    except OSError:
        return ""
    if text.startswith("{"):
        try:
            data = json.loads(text)
        except ValueError:
            return ""
        return str(data.get("access_token") or data.get("token") or "").strip()
    return text


class CdpTokenAuth(httpx.Auth):
    """Sets ``Authorization: Bearer <token>`` on every request, from the freshest source.

    Order: the static key, then the workspace token file (re-read when it changes on disk), then
    ``fallback``. The token is looked up per request so a rotated JWT is picked up without a restart.
    """

    def __init__(self, static_key: str = "", token_path: str = "", fallback: str = "") -> None:
        self._static = static_key.strip()
        self._path = token_path
        self._fallback = fallback.strip()
        self._cached: tuple[float, str] = (-1.0, "")

    def _file_token(self) -> str:
        if not self._path:
            return ""
        try:
            mtime = os.stat(self._path).st_mtime
        except OSError:
            return ""
        if mtime != self._cached[0]:
            self._cached = (mtime, read_token(self._path))
        return self._cached[1]

    def token(self) -> str:
        return self._static or self._file_token() or self._fallback

    @property
    def source(self) -> str:
        """Which credential is active: ``api_key``, ``workspace_token``, or ``none``."""
        if self._static:
            return "api_key"
        if self._file_token():
            return "workspace_token"
        return "api_key" if self._fallback else "none"

    def auth_flow(self, request: httpx.Request) -> Generator[httpx.Request, httpx.Response, None]:
        tok = self.token()
        if tok:
            request.headers["Authorization"] = f"Bearer {tok}"
        yield request


def tls_verify(ca_bundle: str) -> str | bool:
    """httpx ``verify`` value: the CA bundle path when given, else the system default."""
    return ca_bundle or True


def build_http_client(auth: CdpTokenAuth, *, ca_bundle: str = "", timeout: float = 40.0) -> httpx.Client:
    return httpx.Client(auth=auth, verify=tls_verify(ca_bundle), timeout=timeout)


async def list_models(base_url: str, auth: CdpTokenAuth, *, ca_bundle: str = "") -> tuple[int, list[str]]:
    """Ask ``{base_url}/models`` what the endpoint serves. Returns (HTTP status, model ids); status 0 = unreachable."""
    try:
        async with httpx.AsyncClient(auth=auth, verify=tls_verify(ca_bundle), timeout=15.0) as c:
            r = await c.get(f"{base_url}/models")
    except Exception as exc:  # noqa: BLE001
        log.warning("model listing failed: %s", exc.__class__.__name__)
        return 0, []
    if r.status_code != 200:
        return r.status_code, []
    try:
        data = r.json().get("data") or []
    except ValueError:
        return 200, []
    return 200, sorted({str(m.get("id")) for m in data if isinstance(m, dict) and m.get("id")})
