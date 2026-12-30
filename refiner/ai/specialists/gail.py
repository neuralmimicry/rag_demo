"""Gail middleware bridge for Refiner provider and orchestration calls.

The bridge keeps the Refiner-side provider interface stable while delegating LLM,
neuromorphic, and orchestration decisions to Gail over HTTP.
"""

from __future__ import annotations

import json
import logging
import math
import os
import random
import re
import time
import uuid
from email.utils import parsedate_to_datetime
from typing import Any, Dict, List, Optional, Sequence, Tuple

import requests

from refiner.runtime.env import is_trusted_llm_endpoint
from refiner.ai.model_inventory import FAMILY_ALIASES, family_alias_family, qwen_generation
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
from refiner.llm_providers import _LLMRequestObserver, _resolve_billing_metadata
from refiner.ai.specialists.gail_capabilities import (
    ModelCapabilities,
    cached_model_cards,
    capabilities_for_model,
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


# Providers whose models run on the estate's own hardware. Gail reports a
# llama.cpp endpoint as provider "openai" with an Ollama-style tag
# (`qwen3.5:9b`), so that combination counts too.
_SELF_HOSTED_PROVIDERS = frozenset({"ollama", "llamacpp", "llama.cpp", "llama_cpp", "local"})


def gail_qwen_family_alias() -> Optional[str]:
    """Gail family alias that Qwen model picks use, when enabled.

    ``REFINER_GAIL_QWEN_ALIAS=qwen-latest`` makes every self-hosted Qwen pick
    routed through Gail ask for the newest healthy Qwen generation instead
    of a fixed version. Off by default: Gail resolves the alias only when
    its model rotation is enabled.
    """
    value = str(os.getenv("REFINER_GAIL_QWEN_ALIAS") or "").strip().lower()
    return value if family_alias_family(value) == "qwen" else None


def is_self_hosted_qwen(provider: Optional[str], model: Optional[str]) -> bool:
    name = str(model or "").strip().lower()
    if not name or family_alias_family(name):
        return False
    if qwen_generation(name) is None and not name.startswith("qwen"):
        return False
    source = str(provider or "").strip().lower()
    if source in _SELF_HOSTED_PROVIDERS:
        return True
    return source == "openai" and ":" in name and "/" not in name


def prefer_gail_family_alias(provider: Optional[str], model: Optional[str]) -> Optional[str]:
    """Replace a self-hosted Qwen model with the Gail family alias when enabled."""
    alias = gail_qwen_family_alias()
    if alias and is_self_hosted_qwen(provider, model):
        return alias
    return model


class GailAliasUnresolved(LLMError):
    """Gail answered, but could not serve a model family alias.

    Gail resolves aliases only while its model rotation is enabled and an
    endpoint of the family is healthy; otherwise it returns an error or a
    degraded placeholder.
    """


# Gail base URL and alias -> monotonic time until which the alias is not
# asked for again, after Gail could not serve it.
_GAIL_ALIAS_HELD_BACK_UNTIL: Dict[Tuple[str, str], float] = {}


def gail_alias_retry_seconds() -> int:
    """Seconds before Refiner asks Gail again for an alias it could not serve."""
    return max(0, _env_int("REFINER_GAIL_ALIAS_RETRY_SECONDS", 300))


def gail_family_alias(model: Optional[str]) -> Optional[str]:
    """The Gail family alias a model name is (``qwen-latest``), else ``None``."""
    name = str(model or "").strip().lower()
    if name.endswith(":latest"):
        name = name[: -len(":latest")]
    return name if name in FAMILY_ALIASES else None


def _replace_family_alias_models(payload: Dict[str, Any], replacement: Optional[str]) -> None:
    """Put ``replacement`` wherever a Gail request payload names a family alias."""
    for key in ("model", "preferred_model", "fallback_model"):
        if key in payload and gail_family_alias(payload.get(key)):
            payload[key] = replacement


def _completion_from_openai_chat(body: Dict[str, Any], *, alias: str) -> Dict[str, Any]:
    """Map Gail's OpenAI chat completion body onto its /v1/llm completion shape.

    Gail adds a ``gail`` object with the provider and model that served the
    request and the routing trace, which Refiner's usage and billing read.
    """
    gail = body.get("gail") if isinstance(body.get("gail"), dict) else {}
    if gail.get("resolved_model") == "degraded_safety" or str(body.get("id") or "").startswith("chatcmpl_degraded_"):
        raise GailAliasUnresolved(
            f"Gail has no healthy endpoint for model family alias {alias} and returned a degraded placeholder."
        )
    choices = body.get("choices") if isinstance(body.get("choices"), list) else []
    message = choices[0].get("message") if choices and isinstance(choices[0], dict) else None
    if not isinstance(message, dict):
        raise GailAliasUnresolved(f"Gail returned no message for model family alias {alias}.")
    text = message.get("content")
    return {
        "text": text if isinstance(text, str) else "",
        "provider": gail.get("provider"),
        "model": gail.get("resolved_model") or body.get("model") or alias,
        "latency_ms": gail.get("latency_ms"),
        "request_id": gail.get("request_id"),
        "trace": gail.get("trace"),
        "usage": body.get("usage"),
        "raw": body,
    }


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


def _env_seconds(name: str, default: float) -> float:
    raw = os.getenv(name)
    if raw is None or not str(raw).strip():
        return default
    try:
        value = float(str(raw).strip())
    except ValueError:
        return default
    if not math.isfinite(value) or value < 0:
        return default
    return value


def gail_backoff_retry_attempts() -> int:
    """Extra attempts after Gail's fast adaptive-backoff 503 (0 disables the retry).

    ``REFINER_GAIL_MAX_RETRIES`` stays at 0 in production because Gail owns
    provider fallback and a replayed request can cost a full candidate budget.
    Gail's adaptive-backoff 503 is different: Gail returns it before it
    dispatches to any provider, so waiting and asking again is cheap.
    """
    return max(0, _env_int("REFINER_GAIL_BACKOFF_RETRY_ATTEMPTS", 4))


def gail_backoff_retry_base_seconds() -> float:
    """First wait after an adaptive-backoff 503; later waits double."""
    return _env_seconds("REFINER_GAIL_BACKOFF_RETRY_BASE_SECONDS", 15.0)


def gail_backoff_retry_max_delay_seconds() -> float:
    """Ceiling for one exponential wait (a Gail Retry-After hint may exceed it)."""
    return _env_seconds("REFINER_GAIL_BACKOFF_RETRY_MAX_DELAY_SECONDS", 60.0)


def gail_backoff_retry_max_total_seconds() -> float:
    """Total time one request may spend waiting between adaptive-backoff retries."""
    return _env_seconds("REFINER_GAIL_BACKOFF_RETRY_MAX_TOTAL_SECONDS", 180.0)


def gail_backoff_retry_max_response_seconds() -> float:
    """Retry only a 503 that Gail returned within this many seconds.

    Gail can spend up to its provider health-probe timeout (30 s in
    production) ranking candidates before it answers, so the default leaves
    room for that, while staying far below the 900 s candidate budget.  A
    response slower than this is never replayed.
    """
    return _env_seconds("REFINER_GAIL_BACKOFF_RETRY_MAX_RESPONSE_SECONDS", 45.0)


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


def _prompt_and_output_room(
    *,
    system: Optional[str],
    messages: Sequence[Dict[str, Any]],
    context_window: int,
) -> Tuple[int, int]:
    """Estimated prompt tokens, and the tokens left for output in the window.

    The same conservative estimate Gail applies before it compacts a prompt.
    The room can be negative when the prompt alone is too large.
    """
    window = max(1, int(context_window))
    chars_per_token = gail_prompt_chars_per_token()
    input_chars = len(system or "") + _message_text_chars(messages)
    input_tokens = -(-input_chars // chars_per_token)
    margin = min(gail_prompt_safety_margin_tokens(), window // 4)
    return input_tokens, window - margin - gail_prompt_headroom_tokens() - input_tokens


def output_room_for_context(
    *,
    system: Optional[str],
    messages: Sequence[Dict[str, Any]],
    context_window: int,
) -> int:
    """All the output tokens a prompt leaves in a model's context window.

    For a caller that needs as much room as the model can give, such as a
    reasoning model that thinks before it writes a structured answer: the
    budget follows the model's window and the prompt's size instead of a
    fixed number. Never below ``gail_min_output_tokens()``.
    """
    _input_tokens, available = _prompt_and_output_room(system=system, messages=messages, context_window=context_window)
    return max(gail_min_output_tokens(), available)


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
    input_tokens, available = _prompt_and_output_room(system=system, messages=messages, context_window=window)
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
        alias_fallback_model: Optional[str] = None,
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
        if self.gail_source_base_url and not is_trusted_llm_endpoint(
            self.preferred_provider or self.gail_source_provider,
            self.gail_source_base_url,
        ):
            # The endpoint was not configured by the operator, so it may have
            # come from the user (a job's ollama_base_url, a delivery config).
            # Never send it Refiner-held credentials: Gail would otherwise be
            # asked to call it with the platform's key.  Gail applies its own
            # endpoint policy on top (security.allowed_request_endpoints).
            self._drop_request_credentials()
        self.include_configured = include_configured
        self.selection_mode = str(selection_mode or "").strip().lower() or None
        self.max_candidates = max_candidates
        self.name = (
            f"refiner_ai:{self.workflow}:{self.role}"
            if self.gail_mode == "workflow" and self.workflow and self.role
            else self.gail_source_provider
        )
        # The concrete model a family alias replaced (REFINER_GAIL_QWEN_ALIAS),
        # used when Gail cannot serve the alias.
        fallback_for_alias = str(alias_fallback_model or "").strip() or None
        self.alias_fallback_model = None if gail_family_alias(fallback_for_alias) else fallback_for_alias
        self.model = self.gail_source_model or "gail"
        self.gail_passthrough = True

    def _drop_request_credentials(self) -> None:
        """Remove every API key and access token this provider would send."""
        self.gail_source_api_key = None
        self.gail_source_access_token = None
        self.preferred_api_key = None
        self.preferred_access_token = None
        self.fallback_api_key = None
        self.fallback_access_token = None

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
        alias = gail_family_alias(self.gail_source_model)
        can_replace_alias, alias_replacement = self._family_alias_replacement()
        data: Optional[Dict[str, Any]] = None
        if alias and not (can_replace_alias and self._family_alias_held_back(alias)):
            try:
                data = self._complete_family_alias(
                    alias,
                    messages=messages,
                    max_tokens=max_tokens,
                    system=system,
                    temperature=temperature,
                    timeout=request_timeout,
                    reasoning_effort=reasoning_effort,
                )
            except GailAliasUnresolved as exc:
                if not can_replace_alias:
                    raise
                self._hold_back_family_alias(alias)
                logger.warning(
                    "%s Asking Gail for %s instead for the next %ss.",
                    exc,
                    alias_replacement or f"its default {self.preferred_provider or self.gail_source_provider} model",
                    gail_alias_retry_seconds(),
                )
        if data is None and (self.gail_mode == "workflow" or gail_route_direct_requests()):
            payload = self._build_completion_payload(
                messages=messages,
                max_tokens=max_tokens,
                temperature=temperature,
                system=system,
                timeout=request_timeout,
                reasoning_effort=reasoning_effort,
            )
            if alias:
                _replace_family_alias_models(payload, alias_replacement)
            data = self._post_json("/v1/llm/complete", payload, timeout=request_timeout)
        elif data is None:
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
            if alias:
                _replace_family_alias_models(payload, alias_replacement)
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

    def _complete_family_alias(
        self,
        alias: str,
        *,
        messages: List[Dict[str, Any]],
        max_tokens: Optional[int],
        system: Optional[str],
        temperature: float,
        timeout: Optional[int],
        reasoning_effort: Optional[str],
    ) -> Dict[str, Any]:
        """Ask Gail's OpenAI-compatible route for a family alias.

        Only that route resolves aliases: Gail pins the request to a healthy
        endpoint serving the family's newest generation. No credentials or
        endpoint are sent, since the alias always means Gail's own
        self-hosted endpoints.
        """
        chat_messages: List[Dict[str, Any]] = []
        if system:
            chat_messages.append({"role": "system", "content": system})
        chat_messages.extend(list(messages or []))
        payload: Dict[str, Any] = {
            "request_id": str(uuid.uuid4()),
            "model": alias,
            "messages": chat_messages,
            "max_tokens": max_tokens,
            "temperature": temperature,
            "stream": False,
        }
        if reasoning_effort:
            payload["reasoning"] = {"effort": reasoning_effort}
        if self.workflow:
            payload["workflow"] = self.workflow
        if self.role:
            payload["role"] = self.role
        try:
            body = self._post_json("/v1/chat/completions", payload, timeout=timeout)
        except LLMQuotaError:
            raise
        except LLMError as exc:
            # Gail answered with an error status (unknown model, no healthy
            # endpoint). Timeouts and connection failures carry no status and
            # are not alias problems, so they propagate unchanged.
            if getattr(exc, "status_code", None) is None:
                raise
            raise GailAliasUnresolved(f"Gail could not serve model family alias {alias}: {exc}") from exc
        return _completion_from_openai_chat(body if isinstance(body, dict) else {}, alias=alias)

    def _family_alias_replacement(self) -> Tuple[bool, Optional[str]]:
        """What to ask Gail for when it cannot serve a family alias.

        The concrete model the alias replaced, if any. Otherwise, for a
        self-hosted provider, no model, so Gail uses its default model for
        that provider. Any other provider has no safe replacement: without a
        model, Gail could pick a hosted, chargeable one.
        """
        if self.alias_fallback_model:
            return True, self.alias_fallback_model
        provider = self.preferred_provider or self.gail_source_provider
        if str(provider or "").strip().lower() in _SELF_HOSTED_PROVIDERS:
            return True, None
        return False, None

    def _family_alias_held_back(self, alias: str) -> bool:
        until = _GAIL_ALIAS_HELD_BACK_UNTIL.get((self.gail_base_url or "", alias))
        return until is not None and _monotonic() < until

    def _hold_back_family_alias(self, alias: str) -> None:
        _GAIL_ALIAS_HELD_BACK_UNTIL[(self.gail_base_url or "", alias)] = _monotonic() + gail_alias_retry_seconds()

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
        """The context window of the model(s) this provider asks Gail for.

        Gail advertises ``context_window_tokens`` per model in its model
        listing.  The advertised window of the requested model wins (the
        smallest one when a fallback model or the last routed model also
        applies); a model Gail does not describe uses the configured
        ``REFINER_GAIL_CONTEXT_WINDOW`` / ``GAIL_CONTEXT_WINDOW``.  Assuming a
        window larger than the routed model's made Gail cut every solver
        prompt to its 2,048-token floor (28 Nov 2026), so the smaller value
        always wins.
        """
        configured = self._configured_context_window()
        advertised = self.advertised_context_window()
        if advertised is None:
            return configured
        return advertised

    @staticmethod
    def _configured_context_window() -> int:
        return max(
            4096,
            _env_int(
                "REFINER_GAIL_CONTEXT_WINDOW",
                _env_int("GAIL_CONTEXT_WINDOW", 128000),
            ),
        )

    def _requested_models(self) -> List[Tuple[Optional[str], str]]:
        """``(provider, model)`` pairs Gail may route this provider's requests to.

        Mirrors the routing fields the request payload actually carries, so a
        workflow request whose provider hints are dropped counts as
        ``gail-auto`` (any model in Gail's pool).
        """
        pairs: List[Tuple[Optional[str], str]] = []
        if self.gail_mode == "workflow" or gail_route_direct_requests():
            payload = self._build_completion_payload(
                messages=[],
                max_tokens=None,
                temperature=0.0,
                system=None,
                timeout=None,
                reasoning_effort=None,
            )
            primary = (payload.get("preferred_provider"), payload.get("preferred_model"))
            fallback = (payload.get("fallback_provider"), payload.get("fallback_model"))
        else:
            primary = (self.gail_source_provider, self.gail_source_model)
            fallback = (None, None)
        primary_model = str(primary[1] or "").strip()
        pairs.append((primary[0], primary_model) if primary_model else (None, "gail-auto"))
        fallback_model = str(fallback[1] or "").strip()
        if fallback_model:
            pairs.append((fallback[0], fallback_model))
        return pairs

    def model_capabilities(self) -> Tuple[List[ModelCapabilities], bool]:
        """Advertised capabilities of the requested models, and whether all are described."""
        cards = cached_model_cards(self.gail_base_url, self.gail_api_token)
        if not cards:
            return [], False
        found: List[ModelCapabilities] = []
        all_described = True
        for provider, model in self._requested_models():
            caps = capabilities_for_model(cards, model, provider=provider)
            if caps is None:
                all_described = False
            else:
                found.append(caps)
        routed = str(self.model or "").strip()
        if routed and routed != "gail" and all(routed != caps.model for caps in found):
            # The model Gail last routed to is an observation, not a request:
            # it narrows the window when described and is ignored otherwise.
            caps = capabilities_for_model(cards, routed)
            if caps is not None:
                found.append(caps)
        return found, all_described

    def advertised_context_window(self) -> Optional[int]:
        """The smallest window Gail advertises for the requested models, if any."""
        found, all_described = self.model_capabilities()
        windows = [caps.context_window_tokens for caps in found if caps.context_window_tokens]
        if not windows:
            return None
        if not all_described:
            # A requested model Gail does not describe keeps the configured window.
            windows.append(self._configured_context_window())
        return min(windows)

    def supports_native_tools(self) -> bool:
        """True when Gail advertises native tool calls for every model it may route to."""
        found, all_described = self.model_capabilities()
        return bool(found) and all_described and all(caps.native_tools for caps in found)

    def complete_with_tools(
        self,
        messages: List[Dict[str, Any]],
        tools: List[Dict[str, Any]],
        *,
        max_tokens: Optional[int] = None,
        temperature: float = 0.2,
        system: Optional[str] = None,
        timeout: Optional[int] = None,
        reasoning_effort: Optional[str] = None,
        tool_choice: Any = "auto",
        session_key: Optional[str] = None,
    ) -> LLMResponse:
        """One turn of a native tool conversation through Gail.

        Sends OpenAI ``tools`` as Gail ``extensions`` on the same routed
        request ``predict`` uses (workflow/role routing, preferred and
        fallback models, adaptive-backoff retries).  Assistant messages may
        carry ``tool_calls`` and results go back as ``role: "tool"``
        messages.  The reply's ``tool_calls`` are in ``response.raw``.  Use
        only when :meth:`supports_native_tools` is true: an older Gail turns
        tools into a prompt hint and drops ``tool`` messages.
        """
        self._wait_for_gap()
        observer = _LLMRequestObserver.begin(
            self.name,
            messages,
            system,
            max_tokens=max_tokens,
            reasoning_effort=reasoning_effort,
        )
        provider_billing = getattr(self, "billing_metadata", None)
        provider_billing_map = getattr(self, "billing_metadata_map", None)
        if not provider_billing_map and provider_billing:
            provider_billing_map = {str(self.name or "").strip().lower(): provider_billing}
        with _request_billing_context(metadata=provider_billing, billing_map=provider_billing_map):
            try:
                response = self._complete_with_tools_impl(
                    messages,
                    tools,
                    max_tokens=max_tokens,
                    temperature=temperature,
                    system=system,
                    timeout=timeout,
                    reasoning_effort=reasoning_effort,
                    tool_choice=tool_choice,
                    session_key=session_key,
                )
            except Exception as exc:
                observer.failure(
                    provider=self.name,
                    model=self.model,
                    exc=exc,
                    billing_metadata=_resolve_billing_metadata(
                        self.name,
                        fallback=getattr(self, "billing_metadata", None),
                        billing_map=getattr(self, "billing_metadata_map", None),
                    ),
                )
                raise
        observer.success(
            provider=response.provider or self.name,
            model=response.model or self.model,
            billing_metadata=_resolve_billing_metadata(
                response.provider or self.name,
                fallback=getattr(self, "billing_metadata", None),
                billing_map=getattr(self, "billing_metadata_map", None),
            ),
        )
        return response

    def _complete_with_tools_impl(
        self,
        messages: List[Dict[str, Any]],
        tools: List[Dict[str, Any]],
        *,
        max_tokens: Optional[int],
        temperature: float,
        system: Optional[str],
        timeout: Optional[int],
        reasoning_effort: Optional[str],
        tool_choice: Any,
        session_key: Optional[str],
    ) -> LLMResponse:
        request_timeout = gail_request_timeout(timeout)
        # Tool definitions and earlier tool calls are prompt tokens too.
        sizing_parts = [system or "", json.dumps(tools, separators=(",", ":"))]
        for message in messages or []:
            if isinstance(message, dict) and message.get("tool_calls"):
                sizing_parts.append(json.dumps(message["tool_calls"], separators=(",", ":")))
        max_tokens = bound_output_tokens_for_context(
            max_tokens,
            system="\n".join(sizing_parts),
            messages=messages,
            context_window=self.get_context_window(),
        )
        extensions: Dict[str, Any] = {"tools": list(tools or []), "tool_choice": tool_choice}
        if session_key:
            extensions["prompt_cache_key"] = str(session_key)
        if self.gail_mode == "workflow" or gail_route_direct_requests():
            payload = self._build_completion_payload(
                messages=messages,
                max_tokens=max_tokens,
                temperature=temperature,
                system=system,
                timeout=request_timeout,
                reasoning_effort=reasoning_effort,
            )
            path = "/v1/llm/complete"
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
            path = "/v1/llm/direct-complete"
        payload["extensions"] = extensions
        data = self._post_json(path, payload, timeout=request_timeout)
        if not isinstance(data, dict):
            data = {"raw": data}
        response = LLMResponse(
            text=str(data.get("text") or ""),
            raw=data,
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
            # Same rule as ``_predict_impl``: a self-hosted endpoint consumed
            # no platform credential, so the usage is not chargeable.
            with _request_billing_context(
                metadata=local_billing,
                billing_map={str(usage_provider or "").strip().lower(): local_billing},
            ):
                _log_token_usage(usage_provider, usage_model, _gail_response_usage(data))
        else:
            _log_token_usage(usage_provider, usage_model, _gail_response_usage(data))
        self.model = response.model or self.model
        return response

    def _post_json(self, path: str, payload: Dict[str, Any], *, timeout: Optional[int]) -> Dict[str, Any]:
        url = f"{self.gail_base_url}{path}"
        headers = _headers(self.gail_api_token, request_id=str(payload.get("request_id") or ""))
        request_timeout = timeout or gail_request_timeout(None)
        retries_allowed = gail_backoff_retry_attempts()
        retries_used = 0
        waited_seconds = 0.0
        while True:
            started = _monotonic()
            failure: Optional[LLMError] = None
            try:
                response = _http_post(
                    url,
                    headers=headers,
                    json_payload=payload,
                    timeout=request_timeout,
                    max_retries=gail_request_retries(),
                )
            except LLMError as exc:
                failure = exc
                response = getattr(exc, "response", None)
            elapsed_seconds = max(0.0, _monotonic() - started)
            delay = None
            if retries_used < retries_allowed:
                delay = _gail_backoff_retry_delay(
                    response,
                    elapsed_seconds=elapsed_seconds,
                    retry_index=retries_used,
                    waited_seconds=waited_seconds,
                )
            if delay is None:
                if failure is not None:
                    raise failure
                return _decode_json_response(response, provider="gail")
            retries_used += 1
            waited_seconds += delay
            logger.warning(
                "Gail answered %s in %.1fs: every suitable provider is in adaptive backoff; "
                "retrying in %.1fs (retry %s/%s, request_id=%s, workflow=%s, role=%s).",
                path,
                elapsed_seconds,
                delay,
                retries_used,
                retries_allowed,
                payload.get("request_id"),
                payload.get("workflow"),
                payload.get("role"),
            )
            _backoff_sleep(delay)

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
        direct_model=prefer_gail_family_alias(name, model),
        direct_api_key=api_key,
        direct_access_token=access_token,
        provider_base_url=base_url,
        inter_request_gap=inter_request_gap,
        alias_fallback_model=model,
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
    alias_fallback_model: Optional[str] = None,
) -> GailProvider:
    return GailProvider(
        mode="workflow",
        workflow=workflow,
        role=role,
        preferred_provider=preferred_provider,
        preferred_model=prefer_gail_family_alias(preferred_provider, preferred_model),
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
        alias_fallback_model=alias_fallback_model or preferred_model,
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
        alias_fallback_model=primary.get("alias_fallback_model"),
    )


def _provider_spec_from_instance(provider: LLMProvider) -> Dict[str, Optional[str]]:
    if getattr(provider, "gail_passthrough", False):
        return {
            "provider": getattr(provider, "gail_source_provider", None),
            "model": getattr(provider, "gail_source_model", None),
            "api_key": getattr(provider, "gail_source_api_key", None),
            "access_token": getattr(provider, "gail_source_access_token", None),
            "base_url": getattr(provider, "gail_source_base_url", None),
            "alias_fallback_model": getattr(provider, "alias_fallback_model", None),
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
        error = LLMError(str(payload.get("message") or payload.get("error") or f"{provider} request failed: {resp.status_code}"))
        error.status_code = resp.status_code
        raise error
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


# Indirections so tests can drive the retry loop without real time passing.
_monotonic = time.monotonic
_backoff_sleep = time.sleep

_RETRY_AFTER_MESSAGE_RE = re.compile(
    r"retry after (\d+(?:\.\d+)?)\s*(ms|milliseconds|s|secs?|seconds)\b",
    re.IGNORECASE,
)


def _gail_adaptive_backoff_payload(response: Any) -> Optional[Dict[str, Any]]:
    """Return Gail's error body when ``response`` is its adaptive-backoff 503.

    Gail answers ``503 upstream_error`` with "all suitable providers are
    currently in adaptive backoff" when it found no candidate it may dispatch
    to, before it calls any provider.  Every other failure (timeouts, quota,
    provider errors, other 503s) is left to the caller unchanged.
    """
    if response is None or getattr(response, "status_code", None) != 503:
        return None
    try:
        payload = response.json()
    except Exception:
        return None
    if not isinstance(payload, dict):
        return None
    if str(payload.get("error") or "").strip().lower() != "upstream_error":
        return None
    if "adaptive backoff" not in str(payload.get("message") or "").lower():
        return None
    if payload.get("quota") is True or payload.get("timeout") is True:
        return None
    return payload


def _seconds_from_value(value: Any, *, scale: float = 1.0) -> Optional[float]:
    if value is None or isinstance(value, bool):
        return None
    try:
        seconds = float(value) * scale
    except (TypeError, ValueError):
        return None
    if not math.isfinite(seconds) or seconds < 0:
        return None
    return seconds


def _gail_retry_after_hint(response: Any, payload: Dict[str, Any]) -> Optional[float]:
    """Read a mitigation window from Retry-After or the error body, if Gail sent one."""
    headers = getattr(response, "headers", None) or {}
    try:
        header = headers.get("Retry-After")
    except Exception:
        header = None
    if header is not None and str(header).strip():
        text = str(header).strip()
        seconds = _seconds_from_value(text)
        if seconds is None:
            try:
                seconds = max(0.0, parsedate_to_datetime(text).timestamp() - time.time())
            except (TypeError, ValueError, IndexError, OverflowError):
                seconds = None
        if seconds is not None:
            return seconds
    for key, scale in (("retry_after_seconds", 1.0), ("retry_after_ms", 0.001), ("retry_after", 1.0)):
        seconds = _seconds_from_value(payload.get(key), scale=scale)
        if seconds is not None:
            return seconds
    match = _RETRY_AFTER_MESSAGE_RE.search(str(payload.get("message") or ""))
    if match:
        scale = 0.001 if match.group(2).lower() in ("ms", "milliseconds") else 1.0
        return _seconds_from_value(match.group(1), scale=scale)
    return None


def _gail_backoff_retry_delay(
    response: Any,
    *,
    elapsed_seconds: float,
    retry_index: int,
    waited_seconds: float,
) -> Optional[float]:
    """Seconds to wait before retrying Gail's fast adaptive-backoff 503, or ``None``.

    The retry is bounded three ways: only a 503 returned within
    ``REFINER_GAIL_BACKOFF_RETRY_MAX_RESPONSE_SECONDS`` qualifies (so a long
    request is never replayed), the caller limits the number of retries, and
    the waits together never exceed ``REFINER_GAIL_BACKOFF_RETRY_MAX_TOTAL_SECONDS``.
    """
    payload = _gail_adaptive_backoff_payload(response)
    if payload is None:
        return None
    max_response_seconds = gail_backoff_retry_max_response_seconds()
    if elapsed_seconds > max_response_seconds:
        logger.warning(
            "Not retrying Gail's adaptive-backoff 503: it took %.1fs, above the %.1fs fast-failure limit.",
            elapsed_seconds,
            max_response_seconds,
        )
        return None
    remaining = gail_backoff_retry_max_total_seconds() - max(0.0, waited_seconds)
    hint = _gail_retry_after_hint(response, payload)
    if hint is not None:
        # Retrying before Gail's own window ends would only fail again, so a
        # hint that does not fit the remaining budget ends the retries.
        delay = max(1.0, hint)
        return delay if delay <= remaining else None
    base = gail_backoff_retry_base_seconds()
    delay = max(1.0, min(gail_backoff_retry_max_delay_seconds(), base * (2 ** max(0, retry_index))))
    # Concurrent solver jobs hit the same backoff window; spread their retries.
    delay += random.uniform(0.0, delay * 0.1)
    delay = min(delay, remaining)
    if delay < 1.0:
        return None
    return delay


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
