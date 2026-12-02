"""Runtime model configuration.

GET  /api/v1/config/llm         - the active provider/model + the vendor presets.
POST /api/v1/config/llm         - switch the LLM provider without a restart.
POST /api/v1/config/llm/models  - ask an endpoint which models it serves (fills the model picker).

All vendors are driven over the OpenAI wire protocol: OpenAI and Cloudera AI
Inference speak it natively; Anthropic / Bedrock are reached through an
OpenAI-compatible endpoint (a gateway URL). API keys are held in memory only -
never persisted to disk, returned, or logged. For durable config across
restarts, set the AGENTICQA_* env vars (this is a live override on top).

Cloudera AI Inference needs no API key inside a Cloudera AI workspace: it uses the
workspace's rotating access token. That token is released only to an endpoint chosen
by an authenticated admin (AGENTICQA_APP_API_KEY set and presented), never to a URL
supplied by an anonymous caller, since it would otherwise be sent to that URL.
Writes require the X-API-Key header whenever AGENTICQA_APP_API_KEY is set.
"""

from __future__ import annotations

import logging

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel

from ..llm.cloudera import CdpTokenAuth, build_http_client, list_models, normalize_endpoint
from ..llm.openai_client import OpenAIClient
from .deps import require_api_key

log = logging.getLogger("agenticqa.config")

router = APIRouter(prefix="/api/v1/config", tags=["config"])

VENDORS = [
    {"id": "openai", "label": "OpenAI", "endpoint_hint": "blank = api.openai.com", "model_hint": "gpt-4o", "endpoint_required": False},
    {"id": "cloudera", "label": "Cloudera AI Inference", "endpoint_hint": "paste the endpoint URL, e.g. https://<domain>/namespaces/serving-default/endpoints/<name>/v1", "model_hint": "model id (use Discover models)", "endpoint_required": True, "key_optional": True, "key_hint": "blank = this workspace's access token", "discover": True},
    {"id": "anthropic", "label": "Anthropic", "endpoint_hint": "OpenAI-compatible endpoint URL", "model_hint": "claude-…", "endpoint_required": True},
    {"id": "bedrock", "label": "Amazon Bedrock", "endpoint_hint": "OpenAI-compatible gateway URL", "model_hint": "model id", "endpoint_required": True},
    {"id": "stub", "label": "Heuristic (no model)", "endpoint_hint": "", "model_hint": "", "endpoint_required": False},
]
LABELS = {v["id"]: v["label"] for v in VENDORS}


class LLMConfig(BaseModel):
    provider: str
    model: str = ""
    base_url: str = ""
    api_key: str = ""


class ModelsRequest(BaseModel):
    base_url: str
    api_key: str = ""


def _cloudera_auth(settings, api_key: str) -> CdpTokenAuth:
    """Auth for a Cloudera AI endpoint chosen through the API: the key given, else the workspace token."""
    if not api_key and not settings.app_api_key:
        raise HTTPException(
            status_code=400,
            detail="Without an API key, Cloudera AI Inference uses this workspace's access token, which is only "
                   "released to an endpoint chosen by an authenticated admin. Set AGENTICQA_APP_API_KEY and enter "
                   "it, paste an API key here, or configure the endpoint with AGENTICQA_* env vars.",
        )
    auth = CdpTokenAuth(api_key, settings.cloudera_ai_token_path)
    if not auth.token():
        raise HTTPException(
            status_code=400,
            detail=f"No API key given and no workspace access token found at {settings.cloudera_ai_token_path or '(unset)'}. "
                   "Paste an API key, or run inside a Cloudera AI workspace.",
        )
    return auth


def _endpoint_or_400(url: str) -> str:
    try:
        return normalize_endpoint(url)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from None


@router.get("/llm")
async def get_llm(request: Request) -> dict:
    st = request.app.state
    meta = getattr(st, "llm_meta", None) or {
        "provider": "stub", "label": "Heuristic", "model": None, "base_url": "", "mode": "heuristic"
    }
    return {
        "current": meta, "vendors": VENDORS,
        "locked": bool(st.settings.app_api_key),  # true: writes need the X-API-Key header
        "workspace_token": bool(CdpTokenAuth("", st.settings.cloudera_ai_token_path).token()),
    }


@router.post("/llm/models", dependencies=[Depends(require_api_key)])
async def discover_models(req: ModelsRequest, request: Request) -> dict:
    """Which models does this OpenAI-compatible endpoint serve? (Cloudera AI Inference lists them at /v1/models.)"""
    settings = request.app.state.settings
    endpoint = _endpoint_or_400(req.base_url)
    auth = _cloudera_auth(settings, req.api_key)
    status, models = await list_models(endpoint, auth, ca_bundle=settings.cloudera_ai_ca_bundle)
    detail = {
        200: "" if models else "The endpoint answered but lists no models. Type the model id from its page.",
        0: "Could not reach the endpoint. Check the URL, network egress, and the CA bundle for a private CA.",
        401: "The endpoint rejected the credentials.",
        403: "The endpoint refused this credential (forbidden).",
        404: "Reachable, but the endpoint does not list models. Type the model id from its page.",
    }.get(status, f"The endpoint answered HTTP {status}.")
    return {"ok": status == 200 and bool(models), "endpoint": endpoint, "auth": auth.source,
            "models": models, "detail": detail}


@router.post("/llm", dependencies=[Depends(require_api_key)])
async def set_llm(cfg: LLMConfig, request: Request) -> dict:
    provider = (cfg.provider or "stub").lower()
    st = request.app.state
    base_url = cfg.base_url
    auth_source = "api_key"
    if provider == "stub":
        client = None
    elif provider == "cloudera":
        base_url = _endpoint_or_400(cfg.base_url)
        if not cfg.model:
            raise HTTPException(status_code=400, detail="Enter the model id served by the endpoint (Discover models lists them).")
        auth = _cloudera_auth(st.settings, cfg.api_key)
        auth_source = auth.source
        client = OpenAIClient(
            api_key=auth.token(),
            model=cfg.model,
            base_url=base_url,
            timeout=st.settings.llm_timeout_seconds,
            max_retries=st.settings.llm_max_retries,
            transport_retries=st.settings.llm_transport_retries,
            http_client=build_http_client(
                auth, ca_bundle=st.settings.cloudera_ai_ca_bundle, timeout=st.settings.llm_timeout_seconds
            ),
        )
    else:
        if not cfg.api_key:
            raise HTTPException(status_code=400, detail="An API key is required for this provider.")
        if provider != "openai" and not cfg.base_url:
            raise HTTPException(status_code=400, detail="This provider needs an OpenAI-compatible endpoint URL.")
        client = OpenAIClient(
            api_key=cfg.api_key,
            model=cfg.model or "gpt-4o",
            base_url=cfg.base_url,
            timeout=st.settings.llm_timeout_seconds,
            max_retries=st.settings.llm_max_retries,
        )

    # atomic hot-swap of the pipeline's touch-points
    st.engine.set_touchpoints(*st.touchpoints_from_client(client))
    st.settings.llm_provider = provider
    st.llm_meta = {
        "provider": provider,
        "label": LABELS.get(provider, provider),
        "model": (cfg.model or "gpt-4o") if client else None,
        "base_url": base_url,
        "mode": "model" if client else "heuristic",
        "auth": auth_source if client else None,
    }
    log.info("LLM provider switched to %s (mode=%s) via config API.", provider, st.llm_meta["mode"])
    return {"ok": True, "current": st.llm_meta}
