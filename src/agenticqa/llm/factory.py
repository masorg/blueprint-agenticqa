"""Pick an LLMClient from settings.

Returns ``None`` for the ``stub`` provider (or when a required credential is missing),
which tells ``main.py`` to keep the deterministic heuristic touch-points. ``openai`` and
``mistral`` ride the OpenAI-compatible client against their own endpoints. ``cloudera`` is
Cloudera AI Inference: the same client, but authenticated with the workspace's rotating access
token (or an API key) and a normalized endpoint URL (see ``cloudera.py``). ``anthropic`` is
reserved for a later provider and falls through to ``None`` for now.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass

from ..config import Settings
from .base import LLMClient
from .cloudera import CdpTokenAuth, build_http_client, normalize_endpoint

log = logging.getLogger("agenticqa.llm")


@dataclass(frozen=True)
class LLMTarget:
    """The endpoint a provider name resolves to. ``model`` is what actually gets
    called, so an eval report labels itself from this, never from a guess."""

    provider: str
    api_key: str
    base_url: str
    model: str
    token_path: str = ""   # Cloudera AI: workspace token file used when no API key is set
    ca_bundle: str = ""    # Cloudera AI: PEM bundle for a private CA


def resolve_target(settings: Settings) -> LLMTarget | None:
    """Map ``settings.llm_provider`` to its credentials/endpoint/model, or
    ``None`` if the provider is ``stub`` or unknown."""
    provider = (settings.llm_provider or "stub").lower()

    if provider == "openai":
        return LLMTarget(provider, settings.openai_api_key, settings.openai_base_url, settings.openai_model)
    if provider == "cloudera":
        # Cloudera AI Inference reuses the OpenAI wire protocol via base_url.
        endpoint = settings.cloudera_ai_endpoint or settings.openai_base_url
        try:
            endpoint = normalize_endpoint(endpoint) if endpoint else ""
        except ValueError:
            pass  # keep as typed; build_client refuses an unusable endpoint
        return LLMTarget(
            provider,
            settings.cloudera_ai_api_key or settings.openai_api_key,
            endpoint,
            settings.cloudera_model or settings.openai_model,
            token_path=settings.cloudera_ai_token_path,
            ca_bundle=settings.cloudera_ai_ca_bundle,
        )
    if provider == "mistral":
        return LLMTarget(provider, settings.mistral_api_key, settings.mistral_base_url, settings.mistral_model)
    return None


def build_client(settings: Settings) -> LLMClient | None:
    provider = (settings.llm_provider or "stub").lower()

    if provider == "stub":
        return None

    target = resolve_target(settings)
    if target is None:
        log.warning("Unknown llm_provider=%s; falling back to heuristic stubs.", provider)
        return None

    from .openai_client import OpenAIClient

    if provider == "cloudera":
        return _build_cloudera(settings, target)

    if not target.api_key:
        log.warning(
            "llm_provider=%s but no API key set; falling back to heuristic stubs.",
            provider,
        )
        return None

    return OpenAIClient(
        api_key=target.api_key,
        model=target.model,
        base_url=target.base_url,
        timeout=settings.llm_timeout_seconds,
        max_retries=settings.llm_max_retries,
        transport_retries=settings.llm_transport_retries,
    )


def cloudera_auth(settings: Settings) -> CdpTokenAuth:
    """Per-request auth for Cloudera AI Inference: API key, else the workspace token, else the OpenAI key."""
    return CdpTokenAuth(
        settings.cloudera_ai_api_key, settings.cloudera_ai_token_path, fallback=settings.openai_api_key
    )


def _build_cloudera(settings: Settings, target: LLMTarget) -> LLMClient | None:
    from .openai_client import OpenAIClient

    # Never fall through to api.openai.com: the credential here is a Cloudera one.
    try:
        endpoint = normalize_endpoint(target.base_url)
    except ValueError as exc:
        log.warning("llm_provider=cloudera but the endpoint is unusable (%s); falling back to heuristic stubs.", exc)
        return None
    auth = cloudera_auth(settings)
    if not auth.token():
        log.warning(
            "llm_provider=cloudera but there is no API key and no workspace token at %s; "
            "falling back to heuristic stubs.", settings.cloudera_ai_token_path or "(unset)",
        )
        return None
    log.info("Cloudera AI Inference at %s (auth=%s).", endpoint, auth.source)
    return OpenAIClient(
        api_key=auth.token(),  # placeholder for the SDK; CdpTokenAuth sets the real header per request
        model=target.model,
        base_url=endpoint,
        timeout=settings.llm_timeout_seconds,
        max_retries=settings.llm_max_retries,
        transport_retries=settings.llm_transport_retries,
        http_client=build_http_client(auth, ca_bundle=target.ca_bundle, timeout=settings.llm_timeout_seconds),
    )
