"""Gail middleware bridge for Refiner provider and orchestration calls.

The bridge keeps the Refiner-side provider interface stable while delegating LLM,
neuromorphic, and orchestration decisions to Gail over HTTP.
"""

from __future__ import annotations

import json
import logging
import os
import uuid
from typing import Any, Dict, List, Optional, Sequence

import requests

from refiner.llm_providers import (
    LLMError,
    LLMProvider,
    LLMQuotaError,
    LLMResponse,
    _extract_openai_usage,
    _env_bool,
    _env_int,
    _http_get,
    _http_post,
    _log_token_usage,
    _request_billing_context,
)


logger = logging.getLogger(__name__)


def gail_base_url() -> Optional[str]:
    value = os.getenv("REFINER_GAIL_BASE_URL") or os.getenv("GAIL_BASE_URL")
    if not value:
        return None
    cleaned = str(value).strip().rstrip("/")
    return cleaned or None


def gail_api_token() -> Optional[str]:
    value = os.getenv("REFINER_GAIL_API_TOKEN") or os.getenv("GAIL_API_TOKEN")
    cleaned = str(value or "").strip()
    return cleaned or None


def gail_enabled() -> bool:
    raw = os.getenv("REFINER_GAIL_ENABLED")
    if raw is not None:
        return _env_bool("REFINER_GAIL_ENABLED", False)
    return bool(gail_base_url())


def gail_route_direct_requests() -> bool:
    return _env_bool("REFINER_GAIL_ROUTE_DIRECT_REQUESTS", True)


def gail_direct_workflow() -> str:
    value = str(os.getenv("REFINER_GAIL_DIRECT_WORKFLOW") or "direct").strip().lower()
    return value or "direct"


def gail_direct_role() -> str:
    value = str(os.getenv("REFINER_GAIL_DIRECT_ROLE") or "assistant").strip().lower()
    return value or "assistant"


def gail_direct_include_configured() -> bool:
    return _env_bool("REFINER_GAIL_DIRECT_INCLUDE_CONFIGURED", True)


def gail_direct_selection_mode() -> Optional[str]:
    value = str(os.getenv("REFINER_GAIL_DIRECT_SELECTION_MODE") or "").strip().lower()
    return value or None


def gail_direct_max_candidates() -> Optional[int]:
    raw = str(os.getenv("REFINER_GAIL_DIRECT_MAX_CANDIDATES") or "").strip()
    if not raw:
        return None
    try:
        return max(1, int(raw))
    except Exception:
        return None


def gail_request_timeout(timeout: Optional[int]) -> int:
    """Keep the Refiner HTTP deadline aligned with Gail's bounded candidate path."""
    configured = _env_int(
        "REFINER_GAIL_REQUEST_TIMEOUT_SECONDS",
        _env_int("LLM_TIMEOUT_SECONDS", 60),
    )
    ceiling = max(1, configured)
    if timeout is None:
        return ceiling
    return max(1, min(int(timeout), ceiling))


def gail_request_retries() -> int:
    """Gail owns provider fallback; avoid replaying a whole orchestration wave."""
    return max(0, _env_int("REFINER_GAIL_MAX_RETRIES", 0))


def gail_workflow_preserve_provider_hints() -> bool:
    return _env_bool("REFINER_GAIL_WORKFLOW_PRESERVE_PROVIDER_HINTS", False)


# Gail substitutes this output budget when a request omits max_tokens.
GAIL_DEFAULT_OUTPUT_TOKENS = 16_384


def gail_prompt_chars_per_token() -> int:
    """Characters per token used to estimate prompt size (Gail's default is 3)."""
    return max(1, _env_int("REFINER_GAIL_PROMPT_CHARS_PER_TOKEN", 3))


def gail_prompt_safety_margin_tokens() -> int:
    """Chat-template and tokeniser margin (Gail reserves 1,024 tokens by default)."""
    return max(0, _env_int("REFINER_GAIL_PROMPT_SAFETY_MARGIN_TOKENS", 1024))


def gail_prompt_headroom_tokens() -> int:
    """Extra input headroom so small estimator differences never trigger compaction."""
    return max(0, _env_int("REFINER_GAIL_PROMPT_HEADROOM_TOKENS", 128))


def gail_min_output_tokens() -> int:
    """Smallest output budget Refiner keeps when a prompt nearly fills the window."""
    return max(1, _env_int("REFINER_GAIL_MIN_OUTPUT_TOKENS", 2048))


def _message_text_chars(messages: Sequence[Dict[str, Any]]) -> int:
    total = 0
    for message in messages or []:
        if not isinstance(message, dict):
            continue
        content = message.get("content")
        if isinstance(content, str):
            total += len(content)
        elif isinstance(content, list):
            for part in content:
                if isinstance(part, dict) and isinstance(part.get("text"), str):
                    total += len(part["text"])
    return total


def bound_output_tokens_for_context(
    max_tokens: Optional[int],
    *,
    system: Optional[str],
    messages: Sequence[Dict[str, Any]],
    context_window: int,
) -> Optional[int]:
    """Cap ``max_tokens`` so the prompt and the output fit one context window.

    Gail compacts any request whose estimated input plus ``max_tokens`` exceeds
    the selected model's context window.  It keeps the requested output budget
    and shortens the prompt in the middle, down to a 2,048-token input floor.
    With a 16,384-token local model, a 16,384-token output request therefore
    reduced every ~20k-character project-solver prompt to its first and last
    ~2,700 characters: the JSON plan schema, the requirements and the work
    item were dropped, and the planner returned untyped steps that the solver
    rejected as "no actionable steps".

    The prompt is the part a caller cannot recover from, so reserve it first
    and give the output whatever remains, using the same conservative
    estimate as Gail.  A caller's smaller budget is never raised, and ``None``
    is kept when Gail's default output budget already fits.
    """
    requested = GAIL_DEFAULT_OUTPUT_TOKENS if max_tokens is None else int(max_tokens)
    if requested <= 0:
        return max_tokens
    window = max(1, int(context_window))
    chars_per_token = gail_prompt_chars_per_token()
    input_chars = len(system or "") + _message_text_chars(messages)
    input_tokens = -(-input_chars // chars_per_token)
    margin = min(gail_prompt_safety_margin_tokens(), window // 4)
    available = window - margin - gail_prompt_headroom_tokens() - input_tokens
    bound = max(min(gail_min_output_tokens(), requested), available)
    if requested <= bound:
        return max_tokens
    logger.info(
        "Bounded Gail output budget from %s to %s tokens to keep an estimated %s-token prompt "
        "inside the %s-token context window.",
        requested,
        bound,
        input_tokens,
        window,
    )
    return bound


def gail_status(*, candidate_limit: int = 20, probe_engines: bool = False, probe_providers: bool = False) -> Dict[str, Any]:
    client = _require_gail_client()
    query = f"limit={max(1, int(candidate_limit))}&probe_engines={str(bool(probe_engines)).lower()}&probe_providers={str(bool(probe_providers)).lower()}"
    response = _http_get(
        f"{client['base_url']}/v1/status/orchestration?{query}",
        headers=_headers(client["token"]),
        timeout=_env_int("LLM_TIMEOUT_SECONDS", 30),
        max_retries=1,
    )
    return _decode_json_response(response, provider="gail")


class GailProvider(LLMProvider):
    """LLMProvider-compatible proxy that targets the Gail middleware service."""

    def __init__(
        self,
        *,
        mode: str,
        direct_provider: Optional[str] = None,
        direct_model: Optional[str] = None,
        direct_api_key: Optional[str] = None,
        direct_access_token: Optional[str] = None,
        provider_base_url: Optional[str] = None,
        workflow: Optional[str] = None,
        role: Optional[str] = None,
        preferred_provider: Optional[str] = None,
        preferred_model: Optional[str] = None,
        preferred_api_key: Optional[str] = None,
        preferred_access_token: Optional[str] = None,
        fallback_provider: Optional[str] = None,
        fallback_model: Optional[str] = None,
        fallback_api_key: Optional[str] = None,
        fallback_access_token: Optional[str] = None,
        include_configured: Optional[bool] = None,
        selection_mode: Optional[str] = None,
        max_candidates: Optional[int] = None,
        inter_request_gap: float = 0.0,
    ) -> None:
        super().__init__(inter_request_gap=inter_request_gap)
        client = _require_gail_client()
        self.gail_base_url = client["base_url"]
        self.gail_api_token = client["token"]
        self.gail_mode = str(mode or "direct").strip().lower() or "direct"
        self.gail_source_provider = str(direct_provider or preferred_provider or "gail").strip().lower() or "gail"
        self.gail_source_model = str(direct_model or preferred_model or "").strip() or None
        self.gail_source_api_key = str(direct_api_key or preferred_api_key or "").strip() or None
        self.gail_source_access_token = str(direct_access_token or preferred_access_token or "").strip() or None
        self.gail_source_base_url = str(provider_base_url or "").strip() or None
        self.workflow = str(workflow or "").strip().lower() or None
        self.role = str(role or "").strip().lower() or None
        self.preferred_provider = str(preferred_provider or "").strip().lower() or None
        self.preferred_model = str(preferred_model or "").strip() or None
        self.preferred_api_key = str(preferred_api_key or "").strip() or None
        self.preferred_access_token = str(preferred_access_token or "").strip() or None
        self.fallback_provider = str(fallback_provider or "").strip().lower() or None
        self.fallback_model = str(fallback_model or "").strip() or None
        self.fallback_api_key = str(fallback_api_key or "").strip() or None
        self.fallback_access_token = str(fallback_access_token or "").strip() or None
        self.include_configured = include_configured
        self.selection_mode = str(selection_mode or "").strip().lower() or None
        self.max_candidates = max_candidates
        self.name = (
            f"refiner_ai:{self.workflow}:{self.role}"
            if self.gail_mode == "workflow" and self.workflow and self.role
            else self.gail_source_provider
        )
        self.model = self.gail_source_model or "gail"
        self.gail_passthrough = True

    def _predict_impl(
        self,
        messages: List[Dict[str, Any]],
        max_tokens: Optional[int] = None,
        temperature: float = 0.2,
        system: Optional[str] = None,
        timeout: Optional[int] = None,
        reasoning_effort: Optional[str] = None,
    ) -> LLMResponse:
        request_timeout = gail_request_timeout(timeout)
        max_tokens = bound_output_tokens_for_context(
            max_tokens,
            system=system,
            messages=messages,
            context_window=self.get_context_window(),
        )
        if self.gail_mode == "workflow" or gail_route_direct_requests():
            payload = self._build_completion_payload(
                messages=messages,
                max_tokens=max_tokens,
                temperature=temperature,
                system=system,
                timeout=request_timeout,
                reasoning_effort=reasoning_effort,
            )
            data = self._post_json("/v1/llm/complete", payload, timeout=request_timeout)
        else:
            payload = {
                "request_id": str(uuid.uuid4()),
                "provider": self.gail_source_provider,
                "model": self.gail_source_model,
                "api_key": self.gail_source_api_key,
                "access_token": self.gail_source_access_token,
                "base_url": self.gail_source_base_url,
                "messages": list(messages or []),
                "system": system,
                "max_tokens": max_tokens,
                "temperature": temperature,
                "timeout_seconds": request_timeout,
                "reasoning_effort": reasoning_effort,
            }
            data = self._post_json("/v1/llm/direct-complete", payload, timeout=request_timeout)
        response = LLMResponse(
            text=str(data.get("text") or ""),
            raw=data if isinstance(data, dict) else {"raw": data},
            latency_ms=_optional_int(data.get("latency_ms")),
            provider=str(data.get("provider") or self.gail_source_provider),
            model=str(data.get("model") or self.gail_source_model or self.model),
        )
        selected_billing = self._billing_metadata_for_provider(response.provider)
        if selected_billing:
            self.billing_metadata = dict(selected_billing)
        usage_provider = response.provider or self.gail_source_provider
        usage_model = response.model or self.gail_source_model or self.model
        local_billing = _gail_selected_local_billing(data)
        if local_billing:
            # Gail served the request from a self-hosted endpoint, so no
            # platform credential was consumed.  Without this, a local
            # llama.cpp profile reported as provider "openai" falls back to
            # chargeable/unknown and every solver job is debited.
            with _request_billing_context(
                metadata=local_billing,
                billing_map={str(usage_provider or "").strip().lower(): local_billing},
            ):
                _log_token_usage(usage_provider, usage_model, _gail_response_usage(data))
        else:
            _log_token_usage(usage_provider, usage_model, _gail_response_usage(data))
        self.model = response.model or self.model
        return response

    def _build_completion_payload(
        self,
        *,
        messages: List[Dict[str, Any]],
        max_tokens: Optional[int],
        temperature: float,
        system: Optional[str],
        timeout: Optional[int],
        reasoning_effort: Optional[str],
    ) -> Dict[str, Any]:
        workflow_mode = self.gail_mode == "workflow"
        include_configured = self.include_configured
        if include_configured is None and not workflow_mode:
            include_configured = gail_direct_include_configured()
        selection_mode = self.selection_mode
        if not selection_mode and not workflow_mode:
            selection_mode = gail_direct_selection_mode()
        max_candidates = self.max_candidates
        # Workflow callers use the same bounded Refiner bridge settings as
        # direct callers.  Leaving this unset makes Gail fan out across its
        # full global pool, so one slow native model can consume the entire
        # request deadline before the solver gets a response.
        if max_candidates is None:
            max_candidates = gail_direct_max_candidates()
        # The Refiner deployment uses fastest mode to avoid selecting a
        # capacity-degraded native endpoint for long-running solver work.
        # Apply that bridge setting to workflow requests too; otherwise the
        # workflow path silently falls back to Gail's quality-ranked default
        # and can spend its whole deadline walking slow candidates.
        if not selection_mode:
            selection_mode = gail_direct_selection_mode()
        has_explicit_request_credentials = any(
            str(value or "").strip()
            for value in (
                self.preferred_api_key,
                self.preferred_access_token,
                self.fallback_api_key,
                self.fallback_access_token,
                self.gail_source_api_key,
                self.gail_source_access_token,
            )
        )
        has_explicit_provider_hints = any(
            str(value or "").strip()
            for value in (
                self.preferred_model,
                self.fallback_model,
            )
        )
        preserve_provider_hints = (
            not workflow_mode
            or include_configured is False
            or has_explicit_request_credentials
            or has_explicit_provider_hints
            or gail_workflow_preserve_provider_hints()
        )
        preferred_provider = self.preferred_provider or self.gail_source_provider
        preferred_model = self.preferred_model or self.gail_source_model
        preferred_api_key = self.preferred_api_key or self.gail_source_api_key
        preferred_access_token = self.preferred_access_token or self.gail_source_access_token
        fallback_provider = self.fallback_provider
        fallback_model = self.fallback_model
        fallback_api_key = self.fallback_api_key
        fallback_access_token = self.fallback_access_token
        base_url = self.gail_source_base_url
        if workflow_mode and not preserve_provider_hints:
            preferred_provider = None
            preferred_model = None
            preferred_api_key = None
            preferred_access_token = None
            fallback_provider = None
            fallback_model = None
            fallback_api_key = None
            fallback_access_token = None
            base_url = None
        return {
            "request_id": str(uuid.uuid4()),
            "workflow": self.workflow or gail_direct_workflow(),
            "role": self.role or gail_direct_role(),
            "preferred_provider": preferred_provider,
            "preferred_model": preferred_model,
            "preferred_api_key": preferred_api_key,
            "preferred_access_token": preferred_access_token,
            "fallback_provider": fallback_provider,
            "fallback_model": fallback_model,
            "fallback_api_key": fallback_api_key,
            "fallback_access_token": fallback_access_token,
            "base_url": base_url,
            "include_configured": include_configured,
            "selection_mode": selection_mode,
            "max_candidates": max_candidates,
            "messages": list(messages or []),
            "system": system,
            "max_tokens": max_tokens,
            "temperature": temperature,
            "timeout_seconds": timeout,
            "reasoning_effort": reasoning_effort,
        }

    def transcribe(self, file_path: str, timeout: Optional[int] = None) -> str:
        with open(file_path, "rb") as handle:
            files = {
                "file": (
                    os.path.basename(file_path),
                    handle,
                    "application/octet-stream",
                )
            }
            data = {
                "provider": self.gail_source_provider,
                "model": self.gail_source_model or "",
            }
            if self.gail_source_api_key:
                data["api_key"] = self.gail_source_api_key
            if self.gail_source_access_token:
                data["access_token"] = self.gail_source_access_token
            if self.gail_source_base_url:
                data["base_url"] = self.gail_source_base_url
            if timeout is not None:
                data["timeout_seconds"] = str(timeout)
            headers = _headers(self.gail_api_token)
            headers.pop("Content-Type", None)
            resp = requests.post(
                f"{self.gail_base_url}/v1/llm/transcribe",
                headers=headers,
                files=files,
                data=data,
                timeout=timeout or _env_int("LLM_TIMEOUT_SECONDS", 180),
            )
        payload = _decode_json_response(resp, provider="gail")
        return str(payload.get("text") or "")

    def health_check(self, timeout: Optional[int] = None) -> Dict[str, Any]:
        resp = _http_get(
            f"{self.gail_base_url}/healthz",
            headers=_headers(self.gail_api_token),
            timeout=timeout or _env_int("LLM_TIMEOUT_SECONDS", 30),
            max_retries=1,
        )
        try:
            data = resp.json()
        except Exception:
            data = {}
        return {
            "ok": resp.status_code < 300,
            "status_code": resp.status_code,
            "latency_ms": None,
            "message": str(data.get("service") or data.get("message") or resp.text[:200] or "gail"),
        }

    def get_context_window(self) -> int:
        return max(
            4096,
            _env_int(
                "REFINER_GAIL_CONTEXT_WINDOW",
                _env_int("GAIL_CONTEXT_WINDOW", 128000),
            ),
        )

    def _post_json(self, path: str, payload: Dict[str, Any], *, timeout: Optional[int]) -> Dict[str, Any]:
        response = _http_post(
            f"{self.gail_base_url}{path}",
            headers=_headers(self.gail_api_token, request_id=str(payload.get("request_id") or "")),
            json_payload=payload,
            timeout=timeout or gail_request_timeout(None),
            max_retries=gail_request_retries(),
        )
        return _decode_json_response(response, provider="gail")

    def _billing_metadata_for_provider(self, provider: Optional[str]) -> Optional[Dict[str, Any]]:
        normalized_provider = str(provider or "").strip().lower()
        billing_map = getattr(self, "billing_metadata_map", None)
        if isinstance(billing_map, dict):
            metadata = billing_map.get(normalized_provider)
            if isinstance(metadata, dict):
                return dict(metadata)
        metadata = getattr(self, "billing_metadata", None)
        if isinstance(metadata, dict):
            return dict(metadata)
        return None


def build_direct_provider(
    name: str,
    *,
    model: Optional[str] = None,
    base_url: Optional[str] = None,
    inter_request_gap: float = 0.0,
    api_key: Optional[str] = None,
    access_token: Optional[str] = None,
) -> GailProvider:
    return GailProvider(
        mode="direct",
        direct_provider=name,
        direct_model=model,
        direct_api_key=api_key,
        direct_access_token=access_token,
        provider_base_url=base_url,
        inter_request_gap=inter_request_gap,
    )


def build_workflow_provider(
    *,
    workflow: str,
    role: str,
    preferred_provider: Optional[str],
    preferred_model: Optional[str],
    preferred_api_key: Optional[str] = None,
    preferred_access_token: Optional[str] = None,
    fallback_provider: Optional[str] = None,
    fallback_model: Optional[str] = None,
    fallback_api_key: Optional[str] = None,
    fallback_access_token: Optional[str] = None,
    base_url: Optional[str] = None,
    include_configured: Optional[bool] = None,
    inter_request_gap: float = 0.0,
    selection_mode: Optional[str] = None,
    max_candidates: Optional[int] = None,
) -> GailProvider:
    return GailProvider(
        mode="workflow",
        workflow=workflow,
        role=role,
        preferred_provider=preferred_provider,
        preferred_model=preferred_model,
        preferred_api_key=preferred_api_key,
        preferred_access_token=preferred_access_token,
        fallback_provider=fallback_provider,
        fallback_model=fallback_model,
        fallback_api_key=fallback_api_key,
        fallback_access_token=fallback_access_token,
        provider_base_url=base_url,
        include_configured=include_configured,
        selection_mode=selection_mode,
        max_candidates=max_candidates,
        inter_request_gap=inter_request_gap,
    )


def build_workflow_provider_from_candidates(
    candidates: Sequence[Optional[LLMProvider]],
    *,
    workflow: str,
    role: str,
    include_configured: Optional[bool] = None,
    base_url: Optional[str] = None,
    inter_request_gap: float = 0.0,
    selection_mode: Optional[str] = None,
    max_candidates: Optional[int] = None,
) -> GailProvider:
    existing = [provider for provider in candidates if provider is not None]
    primary = _provider_spec_from_instance(existing[0]) if existing else {}
    fallback = _provider_spec_from_instance(existing[1]) if len(existing) > 1 else {}
    return build_workflow_provider(
        workflow=workflow,
        role=role,
        preferred_provider=primary.get("provider"),
        preferred_model=primary.get("model"),
        preferred_api_key=primary.get("api_key"),
        preferred_access_token=primary.get("access_token"),
        fallback_provider=fallback.get("provider"),
        fallback_model=fallback.get("model"),
        fallback_api_key=fallback.get("api_key"),
        fallback_access_token=fallback.get("access_token"),
        base_url=base_url or primary.get("base_url"),
        include_configured=include_configured,
        inter_request_gap=inter_request_gap,
        selection_mode=selection_mode,
        max_candidates=max_candidates,
    )


def _provider_spec_from_instance(provider: LLMProvider) -> Dict[str, Optional[str]]:
    if getattr(provider, "gail_passthrough", False):
        return {
            "provider": getattr(provider, "gail_source_provider", None),
            "model": getattr(provider, "gail_source_model", None),
            "api_key": getattr(provider, "gail_source_api_key", None),
            "access_token": getattr(provider, "gail_source_access_token", None),
            "base_url": getattr(provider, "gail_source_base_url", None),
        }
    return {
        "provider": str(getattr(provider, "name", "") or "").strip().lower() or None,
        "model": str(getattr(provider, "model", "") or "").strip() or None,
        "api_key": str(getattr(provider, "api_key", "") or "").strip() or None,
        "access_token": str(getattr(provider, "access_token", "") or "").strip() or None,
        "base_url": str(getattr(provider, "base_url", "") or "").strip() or None,
    }


def _headers(token: Optional[str], request_id: Optional[str] = None) -> Dict[str, str]:
    headers = {"Content-Type": "application/json"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    if request_id:
        headers["X-Request-ID"] = request_id
    return headers


def _require_gail_client() -> Dict[str, Optional[str]]:
    base_url = gail_base_url()
    if not base_url:
        raise LLMError("Gail is enabled but REFINER_GAIL_BASE_URL/GAIL_BASE_URL is not configured")
    return {"base_url": base_url, "token": gail_api_token()}


def _decode_json_response(resp: requests.Response, *, provider: str) -> Dict[str, Any]:
    try:
        payload = resp.json()
    except Exception:
        payload = {"message": resp.text[:500]}
    if resp.status_code == 429 or _payload_indicates_quota(payload):
        raise LLMQuotaError(str(payload.get("message") or payload.get("error") or "Gail quota exceeded"))
    if resp.status_code >= 400:
        raise LLMError(str(payload.get("message") or payload.get("error") or f"{provider} request failed: {resp.status_code}"))
    if not isinstance(payload, dict):
        raise LLMError(f"{provider} returned a non-object JSON payload")
    return payload


def _payload_indicates_quota(payload: Any) -> bool:
    if not isinstance(payload, dict):
        return False
    if payload.get("quota") is True:
        return True
    text = " ".join(
        str(value)
        for value in (
            payload.get("message"),
            payload.get("error"),
            payload.get("type"),
            payload.get("code"),
        )
        if value is not None
    ).lower()
    compact = "".join(ch for ch in text if not ch.isspace())
    return (
        "too many requests" in text
        or "rate limit" in text
        or "rate_limit" in text
        or "http 429" in text
        or "status 429" in text
        or "status:429" in compact
        or 'status":429' in compact
    )


def _gail_response_usage(data: Dict[str, Any]) -> Optional[Dict[str, Optional[int]]]:
    """Read Gail's normalised usage, falling back to the upstream provider body."""
    usage = _extract_openai_usage(data)
    if usage and any(value is not None for value in usage.values()):
        return usage
    raw = data.get("raw") if isinstance(data, dict) else None
    raw_usage = _extract_openai_usage(raw) if isinstance(raw, dict) else None
    if raw_usage and any(value is not None for value in raw_usage.values()):
        return raw_usage
    return usage


def _gail_selected_local_billing(data: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """Return local billing metadata when Gail's selected candidate is self-hosted."""
    trace = data.get("trace") if isinstance(data, dict) else None
    selected = trace.get("selected") if isinstance(trace, dict) else None
    if not isinstance(selected, dict):
        return None
    specialties = {
        str(item).strip().lower() for item in selected.get("specialties") or [] if isinstance(item, str)
    }
    provider = str(selected.get("provider") or "").strip().lower()
    if "local" in specialties or provider == "ollama":
        return {"credential_source": "local", "chargeable": False}
    return None


def _optional_int(value: Any) -> Optional[int]:
    try:
        if value is None:
            return None
        return int(value)
    except Exception:
        return None
