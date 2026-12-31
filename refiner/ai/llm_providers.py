"""
Lightweight LLM provider adapters: OpenAI, Gemini, and Ollama.

No heavy SDK dependencies; uses requests to call HTTP endpoints.

Environment variables:
- OPENAI_API_KEY
- NVIDIA_API_KEY
- GEMINI_API_KEY
- OLLAMA_BASE_URL (optional, defaults to http://localhost:11434)
OpenAI timeout overrides (optional):
- OPENAI_TIMEOUT_SECONDS (default: LLM_TIMEOUT_SECONDS or 180)
- OPENAI_HIGH_REASONING_TIMEOUT (default 300)
- OPENAI_XHIGH_REASONING_TIMEOUT (default 600)
- OPENAI_CONNECT_TIMEOUT_SECONDS (default 10)
- OPENAI_READ_TIMEOUT_SECONDS (override read timeout if set)
- OPENAI_MAX_RETRIES (override LLM_MAX_RETRIES for OpenAI requests)

Robustness env defaults (optional):
- LLM_TIMEOUT_SECONDS (default 180)
- LLM_MAX_RETRIES (default 2)
- LLM_BACKOFF_BASE (seconds, default 0.5)
- LLM_BACKOFF_MAX (seconds, default 8)

Public factory:
- get_provider(name: str, model: str | None = None, base_url: str | None = None) -> LLMProvider
"""
from __future__ import annotations

from dataclasses import dataclass, field
from contextlib import contextmanager
from contextvars import ContextVar
from typing import Callable, Dict, Any, Optional, List, Tuple
import os
import time
import hashlib
import json
import requests
import random
import logging
import re
import threading

from refiner.refiner_ai_model_inventory import family_alias_family, resolve_ollama_model_for_request
from refiner.runtime.env import is_trusted_llm_endpoint
from refiner.ai.outcome_events import current_job_id, new_call_id, selection_event

logger = logging.getLogger(__name__)

ALLOWED_REASONING_EFFORT = {"none", "low", "medium", "high", "xhigh"}


def _env_bool(name: str, default: bool = False) -> bool:
    raw = os.getenv(name)
    if raw is None:
        return default
    cleaned = str(raw).strip().lower()
    if cleaned in ("1", "true", "yes", "on"):
        return True
    if cleaned in ("0", "false", "no", "off"):
        return False
    return default


def _openai_service_tier(kind: str) -> Optional[str]:
    if kind == "responses":
        tier = os.getenv("OPENAI_RESPONSES_SERVICE_TIER") or os.getenv("OPENAI_SERVICE_TIER")
    else:
        tier = os.getenv("OPENAI_CHAT_SERVICE_TIER") or os.getenv("OPENAI_SERVICE_TIER")
    if tier:
        tier = str(tier).strip()
    return tier or None


def _effort_rank(effort: Optional[str]) -> int:
    if not effort:
        return 0
    lowered = str(effort).strip().lower()
    if lowered in ("none", ""):
        return 0
    if lowered == "low":
        return 1
    if lowered == "medium":
        return 2
    if lowered == "high":
        return 3
    if lowered == "xhigh":
        return 4
    return 0


def _total_input_chars(messages: List[Dict[str, Any]], system: Optional[str]) -> int:
    total = len(system or "")
    for msg in messages or []:
        if not isinstance(msg, dict):
            continue
        total += len(str(msg.get("content", "")))
    return total


def _estimate_tokens_from_chars(chars: int) -> int:
    return max(1, int(chars / 4)) if chars else 0


def _should_use_background_auto(
    *,
    total_chars: int,
    estimated_tokens: int,
    max_tokens: Optional[int],
    reasoning_effort: Optional[str],
    service_tier: Optional[str],
    base_timeout: int,
) -> Tuple[bool, List[str]]:
    if not _env_bool("OPENAI_BACKGROUND_AUTO", True):
        return False, ["auto_disabled"]
    reasons: List[str] = []
    min_chars = _env_int("OPENAI_BACKGROUND_AUTO_MIN_INPUT_CHARS", 20000)
    min_tokens = _env_int("OPENAI_BACKGROUND_AUTO_MIN_INPUT_TOKENS", 4000)
    min_output = _env_int("OPENAI_BACKGROUND_AUTO_MIN_OUTPUT_TOKENS", 1200)
    min_chars_reasoning = _env_int("OPENAI_BACKGROUND_AUTO_MIN_CHARS_FOR_REASONING", 12000)
    min_chars_flex = _env_int("OPENAI_BACKGROUND_AUTO_MIN_CHARS_FLEX", 8000)
    min_timeout = _env_int("OPENAI_BACKGROUND_AUTO_MIN_TIMEOUT_SECONDS", 120)
    min_effort = os.getenv("OPENAI_BACKGROUND_AUTO_MIN_REASONING", "medium")
    effort_rank = _effort_rank(reasoning_effort)
    min_effort_rank = _effort_rank(min_effort)

    if max_tokens and max_tokens >= min_output:
        reasons.append(f"max_tokens>={min_output}")
    if total_chars >= min_chars:
        reasons.append(f"input_chars>={min_chars}")
    if estimated_tokens >= min_tokens:
        reasons.append(f"input_tokens>={min_tokens}")
    if effort_rank >= min_effort_rank and total_chars >= min_chars_reasoning:
        reasons.append(f"reasoning_{reasoning_effort or 'none'}+chars>={min_chars_reasoning}")
    if service_tier and service_tier.lower() == "flex" and total_chars >= min_chars_flex:
        reasons.append(f"flex_chars>={min_chars_flex}")
    if base_timeout <= min_timeout and effort_rank >= min_effort_rank:
        reasons.append(f"timeout<={min_timeout}s")

    return bool(reasons), reasons

_REQUEST_CATEGORY: ContextVar[str] = ContextVar("llm_request_category", default="llm")
_REQUEST_BILLING_METADATA: ContextVar[Optional[Dict[str, Any]]] = ContextVar(
    "llm_request_billing_metadata",
    default=None,
)
_REQUEST_BILLING_MAP: ContextVar[Optional[Dict[str, Dict[str, Any]]]] = ContextVar(
    "llm_request_billing_map",
    default=None,
)
_TOKEN_TOTALS: Dict[str, Dict[str, int]] = {}
_TOKEN_TOTALS_LOCK = threading.Lock()
_USAGE_EVENT_FILE_LOCK = threading.Lock()
_EVENT_CALLBACKS: List[Callable[[Dict[str, Any]], None]] = []
_EVENT_CALLBACKS_LOCK = threading.Lock()
_PRICING_CACHE_LOCK = threading.Lock()
_PRICING_CACHE_RAW = None
_PRICING_CACHE_VALUE: Dict[str, Any] = {}
_PROVIDER_BILLING_CACHE_LOCK = threading.Lock()
_PROVIDER_BILLING_CACHE_RAW = None
_PROVIDER_BILLING_CACHE_VALUE: Dict[str, Dict[str, Any]] = {}


@contextmanager
def request_category(label: Optional[str]):
    token = _REQUEST_CATEGORY.set(label or "llm")
    try:
        yield
    finally:
        _REQUEST_CATEGORY.reset(token)


def _normalize_provider_name(value: Optional[str]) -> str:
    cleaned = str(value or "").strip().lower()
    if cleaned in {"gpt", "chatgpt"}:
        return "openai"
    if cleaned == "google":
        return "gemini"
    if cleaned in {"nim", "nvidia_nim"}:
        return "nvidia"
    return cleaned


def _normalize_credential_source(value: Any) -> str:
    cleaned = str(value or "").strip().lower()
    if cleaned in {"user", "user_key", "userkey"}:
        return "user_key"
    if cleaned in {"service", "service_key", "servicekey"}:
        return "service_key"
    if cleaned == "local":
        return "local"
    return "unknown"


def _coerce_chargeable(value: Any, *, provider: Optional[str], credential_source: str) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return bool(value)
    cleaned = str(value or "").strip().lower()
    if cleaned in {"1", "true", "yes", "on", "y"}:
        return True
    if cleaned in {"0", "false", "no", "off", "n"}:
        return False
    normalized_provider = _normalize_provider_name(provider)
    if credential_source in {"user_key", "local"}:
        return False
    return normalized_provider not in {"", "ollama"}


def _default_billing_metadata(provider: Optional[str]) -> Dict[str, Any]:
    normalized_provider = _normalize_provider_name(provider)
    if normalized_provider == "ollama":
        return {"credential_source": "local", "chargeable": False}
    return {
        "credential_source": "unknown",
        "chargeable": normalized_provider not in {"", "ollama"},
    }


def _normalize_billing_metadata(value: Any, *, provider: Optional[str] = None) -> Optional[Dict[str, Any]]:
    if not isinstance(value, dict):
        return None
    credential_source = _normalize_credential_source(value.get("credential_source"))
    return {
        "credential_source": credential_source,
        "chargeable": _coerce_chargeable(
            value.get("chargeable"),
            provider=provider,
            credential_source=credential_source,
        ),
    }


def _normalize_billing_map(value: Any) -> Dict[str, Dict[str, Any]]:
    normalized: Dict[str, Dict[str, Any]] = {}
    if not isinstance(value, dict):
        return normalized
    for provider, metadata in value.items():
        provider_name = _normalize_provider_name(provider)
        if not provider_name:
            continue
        cleaned = _normalize_billing_metadata(metadata, provider=provider_name)
        if cleaned:
            normalized[provider_name] = cleaned
    return normalized


def _copy_billing_map(value: Dict[str, Dict[str, Any]]) -> Dict[str, Dict[str, Any]]:
    return {provider: dict(metadata or {}) for provider, metadata in (value or {}).items()}


def _provider_billing_from_env() -> Dict[str, Dict[str, Any]]:
    global _PROVIDER_BILLING_CACHE_RAW, _PROVIDER_BILLING_CACHE_VALUE
    raw = os.getenv("REFINER_LLM_PROVIDER_BILLING") or ""
    with _PROVIDER_BILLING_CACHE_LOCK:
        if raw == _PROVIDER_BILLING_CACHE_RAW:
            return _copy_billing_map(_PROVIDER_BILLING_CACHE_VALUE)
        try:
            payload = json.loads(raw) if raw else {}
        except Exception:
            payload = {}
        normalized = _normalize_billing_map(payload)
        _PROVIDER_BILLING_CACHE_RAW = raw
        _PROVIDER_BILLING_CACHE_VALUE = normalized
        return _copy_billing_map(normalized)


@contextmanager
def _request_billing_context(
    *,
    metadata: Any = None,
    billing_map: Any = None,
):
    normalized_metadata = _normalize_billing_metadata(metadata)
    normalized_map = _normalize_billing_map(billing_map)
    metadata_token = _REQUEST_BILLING_METADATA.set(normalized_metadata)
    map_token = _REQUEST_BILLING_MAP.set(normalized_map or None)
    try:
        yield
    finally:
        _REQUEST_BILLING_METADATA.reset(metadata_token)
        _REQUEST_BILLING_MAP.reset(map_token)


def _resolve_billing_metadata(
    provider: Optional[str],
    *,
    fallback: Any = None,
    billing_map: Any = None,
) -> Dict[str, Any]:
    provider_name = _normalize_provider_name(provider)
    current_map = _normalize_billing_map(billing_map)
    if not current_map:
        try:
            current_map = _normalize_billing_map(_REQUEST_BILLING_MAP.get())
        except LookupError:
            current_map = {}
    if provider_name and provider_name in current_map:
        return dict(current_map[provider_name])
    env_map = _provider_billing_from_env()
    if provider_name and provider_name in env_map:
        return dict(env_map[provider_name])
    if not current_map:
        try:
            current_metadata = _normalize_billing_metadata(_REQUEST_BILLING_METADATA.get(), provider=provider_name)
        except LookupError:
            current_metadata = None
        if current_metadata:
            return current_metadata
    fallback_metadata = _normalize_billing_metadata(fallback, provider=provider_name)
    if fallback_metadata:
        return fallback_metadata
    return _default_billing_metadata(provider_name)


def _hash(s: str) -> str:
    return hashlib.sha256(s.encode("utf-8")).hexdigest()[:16]


def _normalize_reasoning_effort(value: Optional[str]) -> Optional[str]:
    if value is None:
        return None
    cleaned = str(value).strip()
    if not cleaned:
        return None
    return cleaned.lower()


def _normalize_openai_model_name(model: Optional[str]) -> str:
    cleaned = str(model or "").strip().lower()
    if not cleaned:
        return ""
    for sep in ("/", ":"):
        if sep not in cleaned:
            continue
        prefix, remainder = cleaned.split(sep, 1)
        if prefix == "openai" and remainder.strip():
            return remainder.strip()
    return cleaned


def _normalize_openai_base_url(value: Optional[str], default: str) -> str:
    cleaned = str(value or default).strip()
    if not cleaned:
        cleaned = default
    return cleaned.rstrip("/")


def _openai_compatible_endpoint(base_url: str, path: str) -> str:
    return f"{base_url.rstrip('/')}/{path.lstrip('/')}"


def _openai_model_supports_reasoning_effort(model: Optional[str]) -> bool:
    """Conservatively allow reasoning only on model families known to accept it."""

    cleaned = _normalize_openai_model_name(model)
    if not cleaned:
        return False
    return cleaned.startswith(("o1", "o3", "o4", "codex"))


def _validate_reasoning_effort(effort: Optional[str], *, model: Optional[str]) -> List[str]:
    issues: List[str] = []
    if effort is None:
        return issues
    if effort not in ALLOWED_REASONING_EFFORT:
        issues.append(f"reasoning.effort '{effort}' is not in {sorted(ALLOWED_REASONING_EFFORT)}")
    if effort == "xhigh" and model and "codex" not in model.lower():
        issues.append("reasoning.effort 'xhigh' used with non-codex model")
    return issues


def _normalize_prompt_cache_retention(value: Optional[str]) -> Optional[str]:
    if value is None:
        return None
    cleaned = str(value).strip().lower()
    if not cleaned:
        return None
    if cleaned in {"in_memory", "in-memory"}:
        return "in_memory"
    if cleaned in {"24h", "24hr", "24hrs", "24hours"}:
        return "24h"
    return None


def _build_prompt_cache_key(
    system: Optional[str],
    messages: List[Dict[str, Any]],
    *,
    model: Optional[str] = None,
    kind: str = "responses",
) -> Optional[str]:
    explicit = (
        os.getenv("OPENAI_PROMPT_CACHE_KEY")
        or os.getenv("PROMPT_CACHE_KEY")
        or os.getenv("LLM_PROMPT_CACHE_KEY")
    )
    if explicit:
        return explicit
    auto = _env_bool("OPENAI_PROMPT_CACHE_KEY_AUTO", _env_bool("PROMPT_CACHE_KEY_AUTO", True))
    if not auto:
        return None
    mode = os.getenv("OPENAI_PROMPT_CACHE_KEY_MODE", "system").strip().lower()
    basis = ""
    if mode == "model":
        basis = model or ""
    elif mode == "prefix":
        basis = system or ""
        if messages:
            first = messages[0].get("content") if isinstance(messages[0], dict) else ""
            if isinstance(first, str):
                basis = f"{basis}\n{first[:512]}"
    else:
        basis = system or ""
    if not basis:
        return None
    return f"pcache:{_hash(f'{kind}:{basis}')}"


def _current_request_category() -> str:
    try:
        value = _REQUEST_CATEGORY.get()
    except LookupError:
        value = "llm"
    return value or "llm"


def _coerce_int(value: Any) -> Optional[int]:
    try:
        if value is None:
            return None
        return int(value)
    except Exception:
        return None


def _extract_openai_usage(data: Dict[str, Any]) -> Optional[Dict[str, Optional[int]]]:
    if not isinstance(data, dict):
        return None
    usage = data.get("usage")
    if not isinstance(usage, dict):
        return None
    # OpenAI Responses (input/output_tokens), OpenAI Chat Completions
    # (prompt/completion_tokens) and Gail's normalised TokenUsage
    # (prompt/completion/total/cached) all reach this extractor.
    prompt = _coerce_int(usage.get("input_tokens"))
    if prompt is None:
        prompt = _coerce_int(usage.get("prompt_tokens"))
    if prompt is None:
        prompt = _coerce_int(usage.get("prompt"))
    completion = _coerce_int(usage.get("output_tokens"))
    if completion is None:
        completion = _coerce_int(usage.get("completion_tokens"))
    if completion is None:
        completion = _coerce_int(usage.get("completion"))
    total = _coerce_int(usage.get("total_tokens"))
    if total is None:
        total = _coerce_int(usage.get("total"))
    if total is None and (prompt is not None or completion is not None):
        total = (prompt or 0) + (completion or 0)
    cached = None
    details = usage.get("prompt_tokens_details")
    if isinstance(details, dict):
        cached = _coerce_int(details.get("cached_tokens"))
    if cached is None:
        cached = _coerce_int(usage.get("cached"))
    return {"prompt": prompt, "completion": completion, "total": total, "cached": cached}


def _extract_gemini_usage(data: Dict[str, Any]) -> Optional[Dict[str, Optional[int]]]:
    if not isinstance(data, dict):
        return None
    usage = data.get("usageMetadata") or data.get("usage_metadata")
    if not isinstance(usage, dict):
        return None
    prompt = _coerce_int(usage.get("promptTokenCount"))
    completion = _coerce_int(usage.get("candidatesTokenCount"))
    total = _coerce_int(usage.get("totalTokenCount"))
    if total is None and (prompt is not None or completion is not None):
        total = (prompt or 0) + (completion or 0)
    return {"prompt": prompt, "completion": completion, "total": total}


def _extract_ollama_usage(data: Dict[str, Any]) -> Optional[Dict[str, Optional[int]]]:
    if not isinstance(data, dict):
        return None
    prompt = _coerce_int(data.get("prompt_eval_count"))
    completion = _coerce_int(data.get("eval_count"))
    total = None
    if prompt is not None or completion is not None:
        total = (prompt or 0) + (completion or 0)
    if total is None:
        total = _coerce_int(data.get("total_tokens"))
    if prompt is None and completion is None and total is None:
        return None
    return {"prompt": prompt, "completion": completion, "total": total}


def _format_token_value(value: Optional[int]) -> str:
    return "?" if value is None else str(value)


def _usage_event_enabled() -> bool:
    return _env_bool("REFINER_EMIT_USAGE_EVENTS", False)


def _usage_events_file() -> Optional[str]:
    value = os.getenv("REFINER_EVENTS_FILE")
    if not value:
        return None
    cleaned = str(value).strip()
    return cleaned or None


def _iso_now() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def register_event_callback(callback: Callable[[Dict[str, Any]], None]) -> None:
    """Register a process-local callback for structured LLM events."""
    if not callable(callback):
        raise TypeError("callback must be callable")
    with _EVENT_CALLBACKS_LOCK:
        if callback not in _EVENT_CALLBACKS:
            _EVENT_CALLBACKS.append(callback)


def unregister_event_callback(callback: Callable[[Dict[str, Any]], None]) -> None:
    """Remove a previously registered structured event callback."""
    with _EVENT_CALLBACKS_LOCK:
        try:
            _EVENT_CALLBACKS.remove(callback)
        except ValueError:
            return


def _emit_structured_event(event: Dict[str, Any]) -> None:
    if _usage_event_enabled():
        try:
            print("__RAG_EVENT__ " + json.dumps(event, ensure_ascii=True, sort_keys=True), flush=True)
        except Exception:
            pass
    events_file = _usage_events_file()
    if events_file:
        # Keep a job-local JSONL copy so shared-storage artifacts still show
        # provider activity even when stdout is truncated or unavailable.
        try:
            os.makedirs(os.path.dirname(events_file), exist_ok=True)
        except Exception:
            pass
        with _USAGE_EVENT_FILE_LOCK:
            try:
                with open(events_file, "a", encoding="utf-8") as handle:
                    handle.write(json.dumps(event, ensure_ascii=True, sort_keys=True) + "\n")
            except Exception:
                logger.debug("Failed to append usage event to %s", events_file)
    with _EVENT_CALLBACKS_LOCK:
        callbacks = list(_EVENT_CALLBACKS)
    for callback in callbacks:
        try:
            callback(dict(event))
        except Exception:
            logger.debug("Structured event callback failed for %s", event.get("type"))


def _load_pricing_config() -> Dict[str, Any]:
    global _PRICING_CACHE_RAW, _PRICING_CACHE_VALUE
    raw = os.getenv("REFINER_LLM_PRICING") or ""
    with _PRICING_CACHE_LOCK:
        if raw == _PRICING_CACHE_RAW:
            return dict(_PRICING_CACHE_VALUE)
        try:
            payload = json.loads(raw) if raw else {}
        except Exception:
            payload = {}
        _PRICING_CACHE_RAW = raw
        _PRICING_CACHE_VALUE = payload if isinstance(payload, dict) else {}
        return dict(_PRICING_CACHE_VALUE)


def _pricing_entry(provider: str, model: Optional[str]) -> Optional[Dict[str, Any]]:
    payload = _load_pricing_config()
    if not payload:
        return None
    model_key = str(model or "").strip()
    provider_key = str(provider or "").strip()
    candidates = [
        f"{provider_key}/{model_key}" if provider_key and model_key else "",
        f"{provider_key}:{model_key}" if provider_key and model_key else "",
        model_key,
        f"provider:{provider_key}" if provider_key else "",
        "default",
    ]
    for key in candidates:
        if key and isinstance(payload.get(key), dict):
            return dict(payload.get(key) or {})
    models = payload.get("models")
    if model_key and isinstance(models, dict) and isinstance(models.get(model_key), dict):
        return dict(models.get(model_key) or {})
    providers = payload.get("providers")
    if provider_key and isinstance(providers, dict) and isinstance(providers.get(provider_key), dict):
        return dict(providers.get(provider_key) or {})
    default_entry = payload.get("default")
    if isinstance(default_entry, dict):
        return dict(default_entry)
    return None


def _rate_denominator(unit: Optional[str]) -> float:
    cleaned = str(unit or "per_1m_tokens").strip().lower()
    if cleaned in {"per_1k_tokens", "per_1k", "1k"}:
        return 1_000.0
    return 1_000_000.0


def _compute_usage_cost(provider: str, model: Optional[str], usage: Dict[str, Optional[int]]) -> Optional[Dict[str, Any]]:
    pricing = _pricing_entry(provider, model)
    if not pricing:
        return None
    denominator = _rate_denominator(pricing.get("unit"))
    try:
        prompt_rate = float(pricing.get("prompt") or 0.0)
        completion_rate = float(pricing.get("completion") or 0.0)
        cached_rate = float(pricing.get("cached") or pricing.get("prompt_cached") or prompt_rate)
    except Exception:
        return None
    prompt = max(_coerce_int(usage.get("prompt")) or 0, 0)
    completion = max(_coerce_int(usage.get("completion")) or 0, 0)
    cached = max(_coerce_int(usage.get("cached")) or 0, 0)
    prompt_non_cached = max(prompt - cached, 0)
    amount = (
        (prompt_non_cached * prompt_rate)
        + (completion * completion_rate)
        + (cached * cached_rate)
    ) / denominator
    currency = str(pricing.get("currency") or "USD").strip().upper() or "USD"
    return {
        "amount": round(amount, 8),
        "currency": currency,
    }


def _emit_usage_event(event: Dict[str, Any]) -> None:
    _emit_structured_event(event)


def _sanitize_error_detail(value: Any, *, max_length: int = 240) -> Optional[str]:
    text = " ".join(str(value or "").split())
    if not text:
        return None
    if len(text) > max_length:
        return text[: max_length - 3].rstrip() + "..."
    return text


@dataclass
class _LLMRequestObserver:
    provider: str
    category: str
    input_chars: int
    estimated_input_tokens: int
    max_tokens: Optional[int]
    reasoning_effort: Optional[str]
    started_at: float = field(default_factory=time.time)
    emitted: bool = False
    call_id: str = field(default_factory=new_call_id)

    @classmethod
    def begin(
        cls,
        provider: str,
        messages: List[Dict[str, Any]],
        system: Optional[str],
        *,
        max_tokens: Optional[int],
        reasoning_effort: Optional[str],
    ) -> "_LLMRequestObserver":
        input_chars = _total_input_chars(messages, system)
        return cls(
            provider=provider,
            category=_current_request_category(),
            input_chars=input_chars,
            estimated_input_tokens=_estimate_tokens_from_chars(input_chars),
            max_tokens=_coerce_int(max_tokens),
            reasoning_effort=_normalize_reasoning_effort(reasoning_effort),
        )

    def _emit(
        self,
        *,
        provider: Optional[str] = None,
        model: Optional[str],
        outcome: str,
        error_class: Optional[str] = None,
        error_detail: Optional[str] = None,
        billing_metadata: Any = None,
    ) -> None:
        if self.emitted:
            return
        self.emitted = True
        effective_provider = str(provider or self.provider or "unknown").strip() or "unknown"
        billing = _resolve_billing_metadata(effective_provider, fallback=billing_metadata)
        event = {
            "type": "llm_request",
            "ts": time.time(),
            "at": _iso_now(),
            "call_id": self.call_id,
            "provider": effective_provider,
            "model": str(model or "unknown").strip() or "unknown",
            "category": self.category,
            "outcome": outcome,
            "latency_ms": max(0, int((time.time() - self.started_at) * 1000)),
            "input_chars": self.input_chars,
            "estimated_input_tokens": self.estimated_input_tokens,
            "max_tokens": self.max_tokens,
            "reasoning_effort": self.reasoning_effort,
            "credential_source": billing.get("credential_source"),
            "chargeable": bool(billing.get("chargeable", False)),
        }
        if error_class:
            event["error_class"] = error_class
        if error_detail:
            event["error_detail"] = error_detail
        job_id = current_job_id()
        if job_id:
            event["job_id"] = job_id
        _emit_structured_event(event)

    def success(self, *, provider: Optional[str], model: Optional[str], billing_metadata: Any = None) -> None:
        self._emit(
            provider=provider,
            model=model,
            outcome="success",
            billing_metadata=billing_metadata,
        )

    def failure(
        self,
        *,
        provider: Optional[str],
        model: Optional[str],
        exc: Exception,
        billing_metadata: Any = None,
    ) -> None:
        outcome = "quota_error" if isinstance(exc, LLMQuotaError) else "error"
        self._emit(
            provider=provider,
            model=model,
            outcome=outcome,
            error_class=exc.__class__.__name__,
            error_detail=_sanitize_error_detail(exc),
            billing_metadata=billing_metadata,
        )


def _log_token_usage(provider: str, model: Optional[str], usage: Optional[Dict[str, Optional[int]]]) -> None:
    if not usage:
        return
    category = _current_request_category()
    billing = _resolve_billing_metadata(provider)
    prompt = usage.get("prompt")
    completion = usage.get("completion")
    total = usage.get("total")
    cached = usage.get("cached")
    total_for_add = total
    if total_for_add is None and (prompt is not None or completion is not None):
        total_for_add = (prompt or 0) + (completion or 0)

    with _TOKEN_TOTALS_LOCK:
        totals = _TOKEN_TOTALS.setdefault(category, {"prompt": 0, "completion": 0, "total": 0})
        if prompt is not None:
            totals["prompt"] += prompt
        if completion is not None:
            totals["completion"] += completion
        if total_for_add is not None:
            totals["total"] += total_for_add
        running = dict(totals)

    cost = _compute_usage_cost(provider, model, usage)
    event = {
        "type": "token_usage",
        "ts": time.time(),
        "at": _iso_now(),
        "provider": provider,
        "model": model or "unknown",
        "category": category,
        "usage": {
            "prompt": prompt,
            "completion": completion,
            "total": total_for_add,
            "cached": cached,
        },
        "running_total": running,
        "cost": cost,
        "credential_source": billing.get("credential_source"),
        "chargeable": bool(billing.get("chargeable", False)),
    }
    _emit_usage_event(event)

    cached_note = f" cached={_format_token_value(cached)}" if cached is not None else ""
    billing_note = (
        f" source={billing.get('credential_source')} chargeable={str(bool(billing.get('chargeable', False))).lower()}"
    )
    logger.info(
        "Token usage [%s] %s/%s: sent=%s received=%s used=%s%s%s | running total [%s]: sent=%s received=%s used=%s",
        category,
        provider,
        model or "unknown",
        _format_token_value(prompt),
        _format_token_value(completion),
        _format_token_value(total_for_add),
        cached_note,
        billing_note,
        category,
        running.get("prompt", 0),
        running.get("completion", 0),
        running.get("total", 0),
    )


def _messages_to_responses_input(messages: List[Dict[str, Any]], system: Optional[str]) -> List[Dict[str, Any]]:
    input_items: List[Dict[str, Any]] = []
    if system:
        input_items.append({"role": "system", "content": system})
    for msg in messages:
        role = msg.get("role") if isinstance(msg, dict) else None
        content = msg.get("content") if isinstance(msg, dict) else msg
        if role is None:
            role = "user"
        if not isinstance(content, str):
            try:
                content = json.dumps(content)
            except Exception:
                content = str(content)
        input_items.append({"role": role, "content": content})
    return input_items


def _extract_openai_response_text(data: Dict[str, Any]) -> str:
    if not isinstance(data, dict):
        return ""
    text = data.get("output_text")
    if isinstance(text, str) and text.strip():
        return text
    output = data.get("output") or []
    chunks: List[str] = []

    def _extract_text(value: Any) -> None:
        if value is None:
            return
        if isinstance(value, str):
            if value.strip():
                chunks.append(value)
            return
        if isinstance(value, dict):
            if isinstance(value.get("text"), str):
                if value.get("text").strip():
                    chunks.append(value.get("text"))
                return
            if isinstance(value.get("text"), dict):
                nested = value.get("text")
                if isinstance(nested.get("value"), str) and nested.get("value").strip():
                    chunks.append(nested.get("value"))
                return
            if isinstance(value.get("output_text"), str) and value.get("output_text").strip():
                chunks.append(value.get("output_text"))
                return
            if isinstance(value.get("refusal"), str) and value.get("refusal").strip():
                chunks.append(value.get("refusal"))
                return
            if isinstance(value.get("summary"), str) and value.get("summary").strip():
                chunks.append(value.get("summary"))
                return
            content = value.get("content")
            if isinstance(content, (list, dict, str)):
                _extract_text(content)
            return
        if isinstance(value, list):
            for item in value:
                _extract_text(item)
            return

    if isinstance(output, list):
        for item in output:
            _extract_text(item)
    return "\n".join([c for c in chunks if isinstance(c, str) and c.strip()])


def _summarize_openai_payload(payload: Dict[str, Any], *, kind: str) -> Dict[str, Any]:
    summary: Dict[str, Any] = {"kind": kind}
    if not isinstance(payload, dict):
        summary["invalid_payload"] = True
        return summary
    summary["model"] = payload.get("model")
    try:
        summary["payload_bytes"] = len(json.dumps(payload))
    except Exception:
        summary["payload_bytes"] = None
    if kind == "chat":
        msgs = payload.get("messages", [])
        summary["message_count"] = len(msgs) if isinstance(msgs, list) else 0
        summary["roles"] = [m.get("role") for m in msgs if isinstance(m, dict)][:5]
        summary["total_chars"] = sum(
            len(str(m.get("content", ""))) for m in msgs if isinstance(m, dict)
        )
        summary["temperature"] = payload.get("temperature")
    else:
        inputs = payload.get("input", [])
        summary["input_count"] = len(inputs) if isinstance(inputs, list) else 0
        summary["roles"] = [m.get("role") for m in inputs if isinstance(m, dict)][:5]
        summary["total_chars"] = sum(
            len(str(m.get("content", ""))) for m in inputs if isinstance(m, dict)
        )
        summary["reasoning_effort"] = payload.get("reasoning", {}).get("effort") if isinstance(payload.get("reasoning"), dict) else None
        summary["temperature"] = payload.get("temperature")
    if "max_tokens" in payload:
        summary["max_tokens"] = payload.get("max_tokens")
    if "max_output_tokens" in payload:
        summary["max_output_tokens"] = payload.get("max_output_tokens")
    return summary


def _check_openai_payload_semantics(payload: Dict[str, Any], *, kind: str) -> List[str]:
    issues: List[str] = []
    if not isinstance(payload, dict):
        return ["payload is not a dict"]
    model = payload.get("model")
    effort = None
    if kind == "chat":
        messages = payload.get("messages")
        if not isinstance(messages, list) or not messages:
            issues.append("messages is empty")
        total_chars = sum(
            len(str(m.get("content", ""))) for m in messages if isinstance(m, dict)
        ) if isinstance(messages, list) else 0
        if total_chars == 0:
            issues.append("messages content is empty")
    else:
        inputs = payload.get("input")
        if not isinstance(inputs, list) or not inputs:
            issues.append("input is empty")
        total_chars = sum(
            len(str(m.get("content", ""))) for m in inputs if isinstance(m, dict)
        ) if isinstance(inputs, list) else 0
        if total_chars == 0:
            issues.append("input content is empty")
        reasoning = payload.get("reasoning")
        if isinstance(reasoning, dict):
            effort = reasoning.get("effort")
    issues.extend(_validate_reasoning_effort(effort, model=model if isinstance(model, str) else None))
    return issues


def _validate_openai_chat_payload(payload: Dict[str, Any]) -> List[str]:
    issues: List[str] = []
    if not isinstance(payload, dict):
        return ["payload is not a dict"]
    model = payload.get("model")
    if not isinstance(model, str) or not model.strip():
        issues.append("model must be a non-empty string")
    messages = payload.get("messages")
    if not isinstance(messages, list):
        issues.append("messages must be a list")
        return issues
    for idx, msg in enumerate(messages):
        if not isinstance(msg, dict):
            issues.append(f"messages[{idx}] is not a dict")
            continue
        if "role" not in msg or not isinstance(msg.get("role"), str):
            issues.append(f"messages[{idx}].role must be a string")
        if "content" not in msg or not isinstance(msg.get("content"), str):
            issues.append(f"messages[{idx}].content must be a string")
    return issues


def _validate_openai_responses_payload(payload: Dict[str, Any]) -> List[str]:
    issues: List[str] = []
    if not isinstance(payload, dict):
        return ["payload is not a dict"]
    model = payload.get("model")
    if not isinstance(model, str) or not model.strip():
        issues.append("model must be a non-empty string")
    input_items = payload.get("input")
    if not isinstance(input_items, list):
        issues.append("input must be a list")
        return issues
    for idx, item in enumerate(input_items):
        if not isinstance(item, dict):
            issues.append(f"input[{idx}] is not a dict")
            continue
        if "role" not in item or not isinstance(item.get("role"), str):
            issues.append(f"input[{idx}].role must be a string")
        if "content" not in item or not isinstance(item.get("content"), str):
            issues.append(f"input[{idx}].content must be a string")
    reasoning = payload.get("reasoning")
    if reasoning is not None and not isinstance(reasoning, dict):
        issues.append("reasoning must be an object when provided")
    if isinstance(reasoning, dict) and "effort" in reasoning and not isinstance(reasoning.get("effort"), str):
        issues.append("reasoning.effort must be a string")
    return issues


class LLMError(RuntimeError):
    pass


class LLMQuotaError(LLMError):
    """Raised when the LLM provider returns a 429 (Quota Exceeded) error."""
    pass


@dataclass
class LLMResponse:
    text: str
    raw: Dict[str, Any]
    latency_ms: Optional[int] = None
    provider: Optional[str] = None
    model: Optional[str] = None
    # Set by LLMProvider.predict: joins this answer's llm_request,
    # llm_selection and llm_verdict events.
    call_id: Optional[str] = None


class LLMProvider:
    name: str
    model: str

    def __init__(self, inter_request_gap: float = 0.0):
        self.inter_request_gap = inter_request_gap
        self._last_request_time = 0.0
        self._lock = threading.Lock()

    def _wait_for_gap(self):
        """Ensures that the configured inter-request gap is respected."""
        if self.inter_request_gap <= 0:
            return

        with self._lock:
            now = time.time()
            elapsed = now - self._last_request_time
            if elapsed < self.inter_request_gap:
                delay = self.inter_request_gap - elapsed
                logger.info(f"Respecting LLM inter-request gap: sleeping {delay:.2f}s")
                time.sleep(delay)
            self._last_request_time = time.time()

    def predict(
        self,
        messages: List[Dict[str, Any]],
        max_tokens: Optional[int] = None,
        temperature: float = 0.2,
        system: Optional[str] = None,
        timeout: Optional[int] = None,
        reasoning_effort: Optional[str] = None,
    ) -> LLMResponse:
        self._wait_for_gap()
        observer = _LLMRequestObserver.begin(
            self.name,
            messages,
            system,
            max_tokens=max_tokens,
            reasoning_effort=reasoning_effort,
        )
        provider_name = getattr(self, "name", None)
        provider_billing = getattr(self, "billing_metadata", None)
        provider_billing_map = getattr(self, "billing_metadata_map", None)
        if not provider_billing_map and provider_billing:
            provider_billing_map = {str(provider_name or "").strip().lower(): provider_billing}
        with _request_billing_context(
            metadata=provider_billing,
            billing_map=provider_billing_map,
        ):
            try:
                response = self._predict_impl(
                    messages,
                    max_tokens=max_tokens,
                    temperature=temperature,
                    system=system,
                    timeout=timeout,
                    reasoning_effort=reasoning_effort,
                )
            except Exception as exc:
                observer.failure(
                    provider=provider_name,
                    model=getattr(self, "model", None),
                    exc=exc,
                    billing_metadata=_resolve_billing_metadata(
                        provider_name,
                        fallback=getattr(self, "billing_metadata", None),
                        billing_map=getattr(self, "billing_metadata_map", None),
                    ),
                )
                raise
        if not isinstance(response, LLMResponse):
            exc = LLMError("provider returned an invalid response object")
            observer.failure(
                provider=provider_name,
                model=getattr(self, "model", None),
                exc=exc,
                billing_metadata=_resolve_billing_metadata(
                    provider_name,
                    fallback=getattr(self, "billing_metadata", None),
                    billing_map=getattr(self, "billing_metadata_map", None),
                ),
            )
            raise exc
        if not response.provider:
            response.provider = self.name
        if not response.model:
            response.model = getattr(self, "model", None)
        response.call_id = observer.call_id
        observer.success(
            provider=response.provider or provider_name,
            model=response.model or getattr(self, "model", None),
            billing_metadata=_resolve_billing_metadata(
                response.provider or provider_name,
                fallback=getattr(self, "billing_metadata", None),
                billing_map=getattr(self, "billing_metadata_map", None),
            ),
        )
        selection = selection_event(response.raw, call_id=observer.call_id, category=observer.category)
        if selection is not None:
            _emit_structured_event(selection)
        return response

    def _predict_impl(
        self,
        messages: List[Dict[str, Any]],
        max_tokens: Optional[int] = None,
        temperature: float = 0.2,
        system: Optional[str] = None,
        timeout: Optional[int] = None,
        reasoning_effort: Optional[str] = None,
    ) -> LLMResponse:
        raise NotImplementedError

    def transcribe(self, file_path: str, timeout: Optional[int] = None) -> str:
        """Transcribe audio/video to text."""
        raise NotImplementedError

    def health_check(self, timeout: Optional[int] = None) -> Dict[str, Any]:
        """
        Perform a lightweight availability probe for the provider.
        Returns a dict: {"ok": bool, "status_code": int|None, "latency_ms": int|None, "message": str}
        """
        raise NotImplementedError

    def estimate_tokens(self, text: str) -> int:
        # Simple heuristic: ~1 token ≈ 4 chars in English
        return max(1, int(len(text) / 4))

    def get_context_window(self) -> int:
        """Returns the context window size for the model."""
        return 4096


def _env_int(name: str, default: int) -> int:
    try:
        return int(os.getenv(name, str(default)))
    except Exception:
        return default


def _env_optional_int(name: str) -> Optional[int]:
    raw = os.getenv(name)
    if raw is None:
        return None
    cleaned = str(raw).strip()
    if not cleaned:
        return None
    try:
        return int(cleaned)
    except Exception:
        return None


def _openai_timeout_tuple(base_timeout: int, service_tier: Optional[str] = None) -> tuple[int, int]:
    connect_timeout = _env_int("OPENAI_CONNECT_TIMEOUT_SECONDS", 10)
    read_override = _env_optional_int("OPENAI_READ_TIMEOUT_SECONDS")
    read_timeout = base_timeout
    if read_override is not None:
        read_timeout = max(read_timeout, read_override)
    if service_tier and service_tier.lower() == "flex":
        flex_timeout = _env_int("OPENAI_FLEX_TIMEOUT_SECONDS", 900)
        read_timeout = max(read_timeout, flex_timeout)
    return (connect_timeout, read_timeout)


def _env_float(name: str, default: float) -> float:
    try:
        return float(os.getenv(name, str(default)))
    except Exception:
        return default


def _should_retry(status: Optional[int], exc: Optional[Exception]) -> bool:
    if exc is not None:
        # Network issues/timeouts
        return True
    if status is None:
        return False
    # Retry on 429 and 5xx
    return status == 429 or (500 <= status < 600)


def _retry_after_seconds(resp: Optional[requests.Response]) -> Optional[float]:
    if not resp:
        return None
    val = resp.headers.get("Retry-After")
    if not val:
        return None
    try:
        return float(val)
    except Exception:
        return None


def _http_post(
    url: str,
    *,
    headers: Dict[str, str],
    json_payload: Dict[str, Any],
    timeout: Optional[object] = None,
    session: Optional[requests.Session] = None,
    max_retries: Optional[int] = None,
) -> requests.Response:
    """
    POST with exponential backoff + jitter on transient errors.
    Honors Retry-After when present. Raises LLMError after exhausting retries.
    """
    max_retries = _env_int("LLM_MAX_RETRIES", 2) if max_retries is None else max_retries
    base = _env_float("LLM_BACKOFF_BASE", 0.5)
    backoff_max = _env_float("LLM_BACKOFF_MAX", 8.0)
    tmt = timeout if timeout is not None else _env_int("LLM_TIMEOUT_SECONDS", 180)

    logger.debug(f"HTTP POST to {url} (timeout={tmt})")
    if logger.isEnabledFor(logging.DEBUG):
        # Avoid serializing large payloads if not in debug
        logger.debug(f"Payload: {json.dumps(json_payload)[:1000]}...")

    attempt = 0
    last_exc: Optional[Exception] = None
    last_status: Optional[int] = None
    last_resp: Optional[requests.Response] = None
    while True:
        try:
            post_fn = session.post if session is not None else requests.post
            resp = post_fn(url, headers=headers, data=json.dumps(json_payload), timeout=tmt)
            last_resp = resp
            last_status = resp.status_code
            if resp.status_code < 300:
                if logger.isEnabledFor(logging.DEBUG):
                    req_id = resp.headers.get("x-request-id") or resp.headers.get("x-request-id".title())
                    proc_ms = resp.headers.get("openai-processing-ms")
                    if req_id or proc_ms:
                        logger.debug(
                            "HTTP response meta: request_id=%s openai_processing_ms=%s",
                            req_id,
                            proc_ms,
                        )
                logger.debug(f"HTTP POST success (status={resp.status_code})")
                return resp
            if not _should_retry(resp.status_code, None):
                # Non-retryable status
                logger.debug(f"HTTP POST failed with non-retriable status {resp.status_code}")
                return resp
        except requests.exceptions.RequestException as e:
            last_exc = e
            resp = None
            last_status = None

        if attempt >= max_retries:
            if last_exc:
                raise LLMError(f"HTTP POST failed after {attempt+1} attempts: {last_exc}")
            else:
                text = (last_resp.text[:200] if last_resp is not None else "")
                if last_status == 429:
                    error: LLMError = LLMQuotaError(
                        f"HTTP POST failed after {attempt+1} attempts, status 429: {text}"
                    )
                else:
                    error = LLMError(f"HTTP POST failed after {attempt+1} attempts, status {last_status}: {text}")
                # Keep the final response on the error so a caller can apply a
                # status-specific policy (for example, Gail's adaptive-backoff
                # 503) without parsing the truncated message text.
                error.status_code = last_status
                error.response = last_resp
                raise error

        # Compute sleep seconds from either Retry-After or exponential backoff
        ra = _retry_after_seconds(last_resp)
        if ra is not None:
            delay = min(backoff_max, ra)
        else:
            delay = min(backoff_max, base * (2 ** attempt))
            # add jitter 0-200ms
            delay += random.uniform(0, 0.2)
        
        logger.info(f"Retrying LLM request in {delay:.2f}s (attempt {attempt+1}/{max_retries+1}) due to {last_exc or f'HTTP {last_status}'}")
        time.sleep(delay)
        attempt += 1


def _http_get(
    url: str,
    *,
    headers: Dict[str, str],
    timeout: Optional[object] = None,
    session: Optional[requests.Session] = None,
    max_retries: Optional[int] = None,
) -> requests.Response:
    """
    GET with exponential backoff + jitter on transient errors.
    Honors Retry-After when present. Raises LLMError after exhausting retries.
    """
    max_retries = _env_int("LLM_MAX_RETRIES", 2) if max_retries is None else max_retries
    base = _env_float("LLM_BACKOFF_BASE", 0.5)
    backoff_max = _env_float("LLM_BACKOFF_MAX", 8.0)
    tmt = timeout if timeout is not None else _env_int("LLM_TIMEOUT_SECONDS", 180)

    logger.debug(f"HTTP GET to {url} (timeout={tmt})")

    attempt = 0
    last_exc: Optional[Exception] = None
    last_status: Optional[int] = None
    last_resp: Optional[requests.Response] = None
    while True:
        try:
            get_fn = session.get if session is not None else requests.get
            resp = get_fn(url, headers=headers, timeout=tmt)
            last_resp = resp
            last_status = resp.status_code
            if resp.status_code < 300:
                if logger.isEnabledFor(logging.DEBUG):
                    req_id = resp.headers.get("x-request-id") or resp.headers.get("x-request-id".title())
                    proc_ms = resp.headers.get("openai-processing-ms")
                    if req_id or proc_ms:
                        logger.debug(
                            "HTTP response meta: request_id=%s openai_processing_ms=%s",
                            req_id,
                            proc_ms,
                        )
                logger.debug(f"HTTP GET success (status={resp.status_code})")
                return resp
            if not _should_retry(resp.status_code, None):
                logger.debug(f"HTTP GET failed with non-retriable status {resp.status_code}")
                return resp
        except requests.exceptions.RequestException as e:
            last_exc = e
            resp = None
            last_status = None

        if attempt >= max_retries:
            if last_exc:
                raise LLMError(f"HTTP GET failed after {attempt+1} attempts: {last_exc}")
            else:
                text = (last_resp.text[:200] if last_resp is not None else "")
                if last_status == 429:
                    raise LLMQuotaError(f"HTTP GET failed after {attempt+1} attempts, status 429: {text}")
                raise LLMError(f"HTTP GET failed after {attempt+1} attempts, status {last_status}: {text}")

        ra = _retry_after_seconds(last_resp)
        if ra is not None:
            delay = min(backoff_max, ra)
        else:
            delay = min(backoff_max, base * (2 ** attempt))
            delay += random.uniform(0, 0.2)
        logger.info(f"Retrying LLM request in {delay:.2f}s (attempt {attempt+1}/{max_retries+1}) due to {last_exc or f'HTTP {last_status}'}")
        time.sleep(delay)
        attempt += 1


def _extract_error_message(resp: requests.Response) -> str:
    if resp is None:
        return ""
    text = resp.text or ""
    try:
        data = resp.json()
    except Exception:
        return text
    if isinstance(data, dict):
        err = data.get("error")
        if isinstance(err, dict):
            code = str(err.get("code") or "")
            msg = str(err.get("message") or "")
            if code or msg:
                return f"{code} {msg}".strip()
        msg = data.get("message")
        if isinstance(msg, str) and msg:
            return msg
    return text


def _is_model_not_found(resp: requests.Response) -> bool:
    if resp is None:
        return False
    if resp.status_code not in (400, 404, 422):
        return False
    message = _extract_error_message(resp)
    haystack = (message or resp.text or "").lower()
    if not haystack:
        return False
    if "model_not_found" in haystack or "not_found" in haystack:
        return True
    if "model" in haystack and ("not found" in haystack or "does not exist" in haystack or "unknown" in haystack or "not supported" in haystack):
        return True
    return False


def _is_openai_reasoning_effort_unsupported(resp: requests.Response) -> bool:
    if resp is None:
        return False
    if resp.status_code not in (400, 404, 422):
        return False
    message = _extract_error_message(resp)
    haystack = (message or resp.text or "").lower()
    if "reasoning.effort" not in haystack:
        return False
    return (
        "unsupported parameter" in haystack
        or "not supported" in haystack
        or "unknown parameter" in haystack
    )


def _is_cached_content_error(resp: requests.Response) -> bool:
    if resp is None:
        return False
    if resp.status_code not in (400, 403, 404):
        return False
    message = _extract_error_message(resp)
    haystack = (message or resp.text or "").lower()
    if not haystack:
        return False
    if "cachedcontent" in haystack or "cached content" in haystack:
        if "not found" in haystack or "permission denied" in haystack or "invalid" in haystack:
            return True
    return False


def _extract_async_request_id(data: Any) -> Optional[str]:
    if not isinstance(data, dict):
        return None
    for key in ("requestId", "request_id", "id"):
        value = data.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
    return None


def _poll_openai_compatible_status(
    *,
    provider: str,
    base_url: str,
    request_id: str,
    headers: Dict[str, str],
    timeout: Optional[object],
    session: Optional[requests.Session],
    max_retries: Optional[int],
) -> Dict[str, Any]:
    poll_interval = max(0.5, _env_float("OPENAI_BACKGROUND_POLL_INTERVAL_SECONDS", 10.0))
    started = time.time()
    hard_timeout = 2 * (
        timeout[1] if isinstance(timeout, tuple) and len(timeout) > 1 else int(timeout or _env_int("LLM_TIMEOUT_SECONDS", 180))
    )
    status_url = _openai_compatible_endpoint(base_url, f"status/{request_id}")
    while True:
        if time.time() - started > hard_timeout:
            raise LLMError(f"{provider} async status polling timed out after {hard_timeout}s")
        resp = _http_get(
            status_url,
            headers=headers,
            timeout=timeout,
            session=session,
            max_retries=max_retries,
        )
        if resp.status_code == 202:
            time.sleep(poll_interval)
            continue
        if resp.status_code >= 300:
            raise LLMError(f"{provider} async status error {resp.status_code}: {resp.text[:200]}")
        return resp.json()


class OpenAIProvider(LLMProvider):
    def __init__(
        self,
        model: Optional[str] = None,
        inter_request_gap: float = 0.0,
        api_key: Optional[str] = None,
        *,
        base_url: Optional[str] = None,
        provider_name: str = "openai",
        api_key_env: str = "OPENAI_API_KEY",
        model_env: str = "OPENAI_MODEL",
        default_model_env: str = "OPENAI_DEFAULT_MODEL",
        base_url_env: str = "OPENAI_BASE_URL",
        default_base_url: str = "https://api.openai.com/v1",
        default_model: str = "gpt-4o-mini",
        supports_responses: Optional[bool] = None,
        supports_transcriptions: Optional[bool] = None,
        supports_prompt_cache: Optional[bool] = None,
        supports_service_tier: Optional[bool] = None,
        async_status_enabled: Optional[bool] = None,
    ):
        super().__init__(inter_request_gap=inter_request_gap)
        self.name = str(provider_name or "openai").strip().lower() or "openai"
        self.default_model = os.getenv(default_model_env, default_model)
        self.model = model or os.getenv(model_env, self.default_model)
        self.base_url = _normalize_openai_base_url(
            base_url or os.getenv(base_url_env),
            default_base_url,
        )
        self.api_key_source = "param" if api_key else "env"
        self.api_key = api_key or os.getenv(api_key_env)
        if not self.api_key:
            raise LLMError(f"{api_key_env} not set")
        default_openai_cloud = self.name == "openai" and self.base_url == "https://api.openai.com/v1"
        self.supports_responses = default_openai_cloud if supports_responses is None else bool(supports_responses)
        self.supports_transcriptions = (
            default_openai_cloud if supports_transcriptions is None else bool(supports_transcriptions)
        )
        self.supports_prompt_cache = (
            default_openai_cloud if supports_prompt_cache is None else bool(supports_prompt_cache)
        )
        self.supports_service_tier = (
            default_openai_cloud if supports_service_tier is None else bool(supports_service_tier)
        )
        self.async_status_enabled = (
            (self.name != "openai") if async_status_enabled is None else bool(async_status_enabled)
        )
        self._session = requests.Session()
        self._unsupported_reasoning_logged = set()

    def _predict_impl(
        self,
        messages: List[Dict[str, Any]],
        max_tokens: Optional[int] = None,
        temperature: float = 0.2,
        system: Optional[str] = None,
        timeout: Optional[int] = None,
        reasoning_effort: Optional[str] = None,
    ) -> LLMResponse:
        effort = _normalize_reasoning_effort(reasoning_effort)
        responses_forced = _env_bool("OPENAI_USE_RESPONSES", False)
        effective_effort = effort if _openai_model_supports_reasoning_effort(self.model) else None
        if effort and effective_effort is None and self.model not in self._unsupported_reasoning_logged:
            logger.info(
                "OpenAI model %s does not support reasoning.effort; omitting it for this request.",
                self.model,
            )
            self._unsupported_reasoning_logged.add(self.model)
        use_responses = self.supports_responses and (responses_forced or bool(effective_effort))
        service_tier = _openai_service_tier("responses" if use_responses else "chat") if self.supports_service_tier else None
        headers = {"Authorization": f"Bearer {self.api_key}", "Content-Type": "application/json"}
        base_timeout = timeout or _env_int("OPENAI_TIMEOUT_SECONDS", _env_int("LLM_TIMEOUT_SECONDS", 180))
        if effective_effort in {"high", "xhigh"}:
            base_timeout = max(base_timeout, _env_int("OPENAI_HIGH_REASONING_TIMEOUT", 300))
        if effective_effort == "xhigh":
            base_timeout = max(base_timeout, _env_int("OPENAI_XHIGH_REASONING_TIMEOUT", 600))
        openai_max_retries = _env_optional_int("OPENAI_MAX_RETRIES")
        openai_timeout = _openai_timeout_tuple(base_timeout, service_tier=service_tier)
        total_chars = _total_input_chars(messages, system)
        estimated_tokens = _estimate_tokens_from_chars(total_chars)
        if use_responses:
            url = _openai_compatible_endpoint(self.base_url, "responses")
            max_tokens_override = max_tokens
            effort_override = effective_effort
            empty_retry_used = False
            incomplete_retry_used = False
            reasoning_retry_used = False
            replay_attempted = False
            replay_response_id: Optional[str] = None
            replay_prompt: Optional[str] = None
            force_prompt_cache_retention: Optional[str] = None
            disable_prompt_cache = False
            replay_enabled = _env_bool("OPENAI_RESPONSES_REPLAY_INCOMPLETE", True)
            background_forced = _env_bool("OPENAI_RESPONSES_BACKGROUND", False) or _env_bool("OPENAI_BACKGROUND", False)
            background_enabled, background_reasons = _should_use_background_auto(
                total_chars=total_chars,
                estimated_tokens=estimated_tokens,
                max_tokens=max_tokens_override,
                reasoning_effort=effort_override,
                service_tier=service_tier,
                base_timeout=base_timeout,
            )
            if background_forced:
                background_enabled = True
                background_reasons = ["forced"]
            poll_interval = _env_float("OPENAI_BACKGROUND_POLL_INTERVAL_SECONDS", 20.0)
            poll_timeout_default = max(base_timeout, 600)
            poll_timeout = _env_int("OPENAI_BACKGROUND_POLL_TIMEOUT_SECONDS", poll_timeout_default)
            poll_timeout_multiplier = _env_float("OPENAI_BACKGROUND_POLL_TIMEOUT_MULTIPLIER", 2.0)
            if background_enabled:
                logger.debug(
                    "OpenAI responses background enabled: poll_interval=%.2fs poll_timeout=%ss multiplier=%.2f service_tier=%s reasons=%s",
                    poll_interval,
                    poll_timeout,
                    poll_timeout_multiplier,
                    service_tier or "default",
                    ",".join(background_reasons) if background_reasons else "auto",
                )

            def _poll_background(response_id: str) -> Dict[str, Any]:
                if not response_id:
                    raise LLMError("OpenAI background polling requested but response id missing.")
                start_time = time.time()
                last_status = None
                last_log_time = 0.0
                extended_timeout = False
                logger.debug("OpenAI background polling started: response_id=%s", response_id)
                while True:
                    elapsed = time.time() - start_time
                    multiplier = poll_timeout_multiplier if poll_timeout_multiplier and poll_timeout_multiplier > 1 else 2.0
                    hard_timeout = poll_timeout * multiplier if poll_timeout else None
                    if poll_timeout and elapsed > (hard_timeout if extended_timeout else poll_timeout):
                        raise LLMError(
                            f"OpenAI background poll timed out after {elapsed:.1f}s "
                            f"(timeout={poll_timeout}s, extended={extended_timeout})."
                        )
                    poll_resp = _http_get(
                        f"{url}/{response_id}",
                        headers=headers,
                        timeout=openai_timeout,
                        session=self._session,
                        max_retries=openai_max_retries,
                    )
                    if poll_resp.status_code >= 300:
                        raise LLMError(f"OpenAI background poll failed {poll_resp.status_code}: {poll_resp.text[:200]}")
                    data = poll_resp.json()
                    status = data.get("status") if isinstance(data, dict) else None
                    if logger.isEnabledFor(logging.DEBUG):
                        logger.debug(
                            "OpenAI background poll tick: status=%s elapsed=%.1fs",
                            status,
                            elapsed,
                        )
                    now = time.time()
                    if status and (status != last_status or now - last_log_time >= 30):
                        logger.info(
                            "OpenAI background status=%s elapsed=%.1fs",
                            status,
                            elapsed,
                        )
                        last_status = status
                        last_log_time = now
                    if poll_timeout and elapsed > poll_timeout and not extended_timeout:
                        if status == "in_progress":
                            extended_timeout = True
                            if hard_timeout:
                                logger.info(
                                    "Extending OpenAI background poll timeout to %.1fs due to in_progress status.",
                                    hard_timeout,
                                )
                        else:
                            raise LLMError(
                                f"OpenAI background poll timed out after {elapsed:.1f}s "
                                f"(timeout={poll_timeout}s, status={status})."
                            )
                    if status in ("completed", "failed", "cancelled", "incomplete"):
                        return data
                    time.sleep(poll_interval)

            def _build_payload() -> Dict[str, Any]:
                use_replay = bool(replay_response_id and replay_prompt)
                if use_replay:
                    replay_items: List[Dict[str, str]] = []
                    if system:
                        replay_items.append({"role": "system", "content": system})
                    replay_items.append({"role": "user", "content": replay_prompt})
                    payload: Dict[str, Any] = {
                        "model": self.model,
                        "input": replay_items,
                    }
                else:
                    payload = {
                        "model": self.model,
                        "input": _messages_to_responses_input(messages, system),
                    }
                if use_replay:
                    payload["previous_response_id"] = replay_response_id
                    payload["store"] = True
                if effort_override:
                    payload["reasoning"] = {"effort": effort_override}
                if max_tokens_override:
                    payload["max_output_tokens"] = max_tokens_override
                if service_tier and self.supports_service_tier:
                    payload["service_tier"] = service_tier
                if background_enabled:
                    payload["background"] = True
                    payload["store"] = True
                if effort_override in (None, "", "none"):
                    payload["temperature"] = temperature
                if self.supports_prompt_cache and not use_replay and not disable_prompt_cache:
                    cache_key = _build_prompt_cache_key(system, messages, model=self.model, kind="responses")
                    if cache_key:
                        payload["prompt_cache_key"] = cache_key
                    cache_retention = _normalize_prompt_cache_retention(
                        os.getenv("OPENAI_PROMPT_CACHE_RETENTION") or os.getenv("PROMPT_CACHE_RETENTION")
                    )
                    if cache_retention is None and force_prompt_cache_retention:
                        cache_retention = force_prompt_cache_retention
                    if cache_retention:
                        payload["prompt_cache_retention"] = cache_retention
                issues = _validate_openai_responses_payload(payload)
                issues.extend(_check_openai_payload_semantics(payload, kind="responses"))
                if issues:
                    logger.warning(f"OpenAI responses payload issues: {issues}")
                    if os.getenv("OPENAI_STRICT_PAYLOAD", "").strip().lower() in ("1", "true", "yes"):
                        raise LLMError(f"OpenAI responses payload validation failed: {issues}")
                return payload

            for attempt in range(3):
                payload = _build_payload()
                if logger.isEnabledFor(logging.DEBUG):
                    summary = _summarize_openai_payload(payload, kind="responses")
                    logger.debug(
                        "OpenAI request (responses) summary: %s",
                        json.dumps(summary, default=str),
                    )
                    logger.debug(
                        "OpenAI request (responses) meta: model=%s api_key_hash=%s source=%s timeout=%s",
                        self.model,
                        _hash(self.api_key),
                        self.api_key_source,
                        openai_timeout,
                    )
                start = time.time()
                try:
                    resp = _http_post(
                        url,
                        headers=headers,
                        json_payload=payload,
                        timeout=openai_timeout,
                        session=self._session,
                        max_retries=openai_max_retries,
                    )
                except LLMError as exc:
                    if logger.isEnabledFor(logging.DEBUG):
                        logger.debug(
                            "OpenAI request (responses) failed: %s | summary=%s",
                            exc,
                            _summarize_openai_payload(payload, kind="responses"),
                        )
                    raise
                latency_ms = int((time.time() - start) * 1000)
                if resp.status_code == 202 and self.async_status_enabled:
                    try:
                        accepted = resp.json()
                    except Exception as exc:
                        raise LLMError(f"{self.name} async response was not valid JSON: {exc}")
                    request_id = _extract_async_request_id(accepted)
                    if not request_id:
                        raise LLMError(f"{self.name} async response missing request id")
                    data = _poll_openai_compatible_status(
                        provider=self.name,
                        base_url=self.base_url,
                        request_id=request_id,
                        headers=headers,
                        timeout=openai_timeout,
                        session=self._session,
                        max_retries=openai_max_retries,
                    )
                    if isinstance(data, dict) and data.get("model"):
                        self.model = str(data.get("model"))
                elif resp.status_code >= 300:
                    if (
                        effort_override
                        and not reasoning_retry_used
                        and _is_openai_reasoning_effort_unsupported(resp)
                    ):
                        logger.warning(
                            "OpenAI model %s rejected reasoning.effort=%s; retrying without reasoning metadata.",
                            self.model,
                            effort_override,
                        )
                        reasoning_retry_used = True
                        effort_override = None
                        continue
                    if replay_response_id and replay_prompt:
                        message = _extract_error_message(resp)
                        haystack = (message or resp.text or "").lower()
                        if resp.status_code in (400, 404, 422) and (
                            "previous_response_id" in haystack
                            or "response_id" in haystack
                            or "unknown" in haystack
                            or "unrecognized" in haystack
                            or "unsupported" in haystack
                        ):
                            logger.info(
                                "OpenAI replay unsupported; retrying with full prompt and prompt cache."
                            )
                            replay_response_id = None
                            replay_prompt = None
                            force_prompt_cache_retention = force_prompt_cache_retention or "in_memory"
                            continue
                    if not disable_prompt_cache:
                        message = _extract_error_message(resp)
                        haystack = (message or resp.text or "").lower()
                        if resp.status_code in (400, 403, 404, 422) and (
                            "prompt_cache" in haystack
                            or "prompt cache" in haystack
                            or "cache_key" in haystack
                            or "cache retention" in haystack
                        ):
                            logger.info(
                                "OpenAI prompt cache rejected; retrying without prompt cache."
                            )
                            disable_prompt_cache = True
                            force_prompt_cache_retention = None
                            continue
                    if attempt == 0 and _is_model_not_found(resp) and self.model != self.default_model:
                        logger.warning(
                            "OpenAI model not found (%s); falling back to default model %s.",
                            self.model,
                            self.default_model,
                        )
                        self.model = self.default_model
                        continue
                    raise LLMError(f"OpenAI error {resp.status_code}: {resp.text[:200]}")
                else:
                    data = resp.json()
                if isinstance(data, dict) and data.get("error"):
                    raise LLMError(f"OpenAI responses error: {data.get('error')}")
                if background_enabled and isinstance(data, dict):
                    status = data.get("status")
                    if status in ("queued", "in_progress"):
                        data = _poll_background(str(data.get("id") or ""))
                _log_token_usage(self.name, self.model, _extract_openai_usage(data))
                text = _extract_openai_response_text(data)
                if not isinstance(text, str):
                    text = str(text)
                if isinstance(data, dict):
                    incomplete = data.get("incomplete_details")
                    reason = incomplete.get("reason") if isinstance(incomplete, dict) else None
                    if reason == "max_output_tokens":
                        usage = _extract_openai_usage(data) or {}
                        current_max = payload.get("max_output_tokens") or max_tokens_override or 0
                        recommended = None
                        output_tokens = usage.get("completion")
                        if isinstance(incomplete, dict):
                            for key in (
                                "recommended",
                                "recommended_max_output_tokens",
                                "recommended_output_tokens",
                                "recommended_max_tokens",
                            ):
                                recommended = _coerce_int(incomplete.get(key))
                                if recommended:
                                    break
                            if output_tokens is None:
                                output_tokens = _coerce_int(incomplete.get("output_tokens"))
                        bump = _env_int("OPENAI_RESPONSES_RETRY_EXTRA_TOKENS", 512)
                        if not recommended:
                            if current_max:
                                recommended = max(current_max * 2, current_max + bump)
                            elif output_tokens:
                                recommended = max(output_tokens * 2, output_tokens + bump)
                            else:
                                recommended = _env_int("OPENAI_RESPONSES_MIN_OUTPUT_TOKENS", 10240)
                        logger.warning(
                            "OpenAI response incomplete due to max_output_tokens; output_tokens=%s max_output_tokens=%s recommended=%s",
                            output_tokens,
                            current_max or "unknown",
                            recommended or "increase max_output_tokens",
                        )
                        if (
                            not incomplete_retry_used
                            and _env_bool("OPENAI_RESPONSES_AUTO_RETRY_INCOMPLETE", True)
                        ):
                            incomplete_retry_used = True
                            cap = _env_int("OPENAI_RESPONSES_RETRY_MAX_OUTPUT_TOKENS", 49152)
                            target = recommended or 0
                            if current_max and target <= current_max:
                                target = max(current_max + bump, current_max * 2)
                            if cap and current_max and cap < current_max:
                                logger.info(
                                    "OpenAI retry cap %s lower than current max_output_tokens %s; ignoring cap for this retry.",
                                    cap,
                                    current_max,
                                )
                                cap = current_max
                            if cap:
                                target = min(target, cap)
                            if current_max and target < current_max:
                                target = current_max
                            if target and target != current_max:
                                max_tokens_override = target
                                force_prompt_cache_retention = force_prompt_cache_retention or "in_memory"
                                if replay_enabled and not replay_attempted and data.get("id"):
                                    replay_attempted = True
                                    replay_response_id = str(data.get("id"))
                                    replay_prompt = os.getenv(
                                        "OPENAI_RESPONSES_REPLAY_PROMPT",
                                        "Replay your previous answer in full, preserving the exact format. "
                                        "Do not omit steps or add commentary.",
                                    )
                                    logger.info(
                                        "Retrying OpenAI response via replay; max_output_tokens=%s",
                                        max_tokens_override,
                                    )
                                else:
                                    logger.info(
                                        "Retrying OpenAI response after incomplete output; max_output_tokens=%s",
                                        max_tokens_override,
                                    )
                                continue
                if not text:
                    status = data.get("status") if isinstance(data, dict) else None
                    output_len = None
                    if isinstance(data, dict) and isinstance(data.get("output"), list):
                        output_len = len(data.get("output"))
                    error = data.get("error") if isinstance(data, dict) else None
                    incomplete = data.get("incomplete_details") if isinstance(data, dict) else None
                    incomplete_reason = None
                    if isinstance(incomplete, dict):
                        incomplete_reason = incomplete.get("reason")
                    output_types = None
                    if isinstance(data, dict) and isinstance(data.get("output"), list):
                        output_types = [
                            item.get("type")
                            for item in data.get("output")
                            if isinstance(item, dict) and item.get("type")
                        ]
                    allow_empty = os.getenv("OPENAI_ALLOW_EMPTY_TEXT", "").strip().lower() in ("1", "true", "yes")
                    if (
                        not allow_empty
                        and not empty_retry_used
                        and incomplete_reason == "max_output_tokens"
                    ):
                        empty_retry_used = True
                        current_max = payload.get("max_output_tokens") or max_tokens_override or 0
                        base = current_max or _env_int("OPENAI_RESPONSES_MIN_OUTPUT_TOKENS", 10240)
                        multiplier = _env_int("OPENAI_RESPONSES_RETRY_MULTIPLIER", 2)
                        extra = _env_int("OPENAI_RESPONSES_RETRY_EXTRA_TOKENS", 512)
                        cap = _env_int("OPENAI_RESPONSES_RETRY_MAX_OUTPUT_TOKENS", 49152)
                        target = max(base * max(1, multiplier), base + extra)
                        if cap and current_max and cap < current_max:
                            logger.info(
                                "OpenAI empty-text retry cap %s lower than current max_output_tokens %s; ignoring cap for this retry.",
                                cap,
                                current_max,
                            )
                            cap = current_max
                        max_tokens_override = min(target, cap)
                        if _env_bool("OPENAI_RESPONSES_RETRY_LOWER_EFFORT", True) and effort_override in {"medium", "high", "xhigh"}:
                            effort_override = "low"
                        logger.info(
                            "OpenAI responses returned empty text (reason=%s); retrying with max_output_tokens=%s effort=%s",
                            incomplete_reason,
                            max_tokens_override,
                            effort_override,
                        )
                        continue
                    logger.warning(
                        "OpenAI responses payload returned empty text; status=%s output_len=%s error=%s incomplete=%s output_types=%s keys=%s",
                        status,
                        output_len,
                        error,
                        incomplete,
                        output_types,
                        list(data.keys()) if isinstance(data, dict) else None,
                    )
                    if not allow_empty:
                        raise LLMError(
                            "OpenAI responses returned empty text "
                            f"(status={status}, incomplete={incomplete}, output_types={output_types})"
                        )
                logger.debug(f"OpenAI Response (responses): {text[:500]}...")
                return LLMResponse(text=text, raw=data, latency_ms=latency_ms, provider=self.name, model=self.model)

        url = _openai_compatible_endpoint(self.base_url, "chat/completions")
        if system:
            messages = [{"role": "system", "content": system}] + messages

        def _build_chat_payload() -> Dict[str, Any]:
            payload = {
                "model": self.model,
                "messages": messages,
                "temperature": temperature,
            }
            if max_tokens:
                payload["max_tokens"] = max_tokens
            if service_tier and self.supports_service_tier:
                payload["service_tier"] = service_tier
            if self.supports_prompt_cache:
                cache_key = _build_prompt_cache_key(system, messages, model=self.model, kind="chat")
                if cache_key:
                    payload["prompt_cache_key"] = cache_key
                cache_retention = _normalize_prompt_cache_retention(
                    os.getenv("OPENAI_PROMPT_CACHE_RETENTION") or os.getenv("PROMPT_CACHE_RETENTION")
                )
                if cache_retention:
                    payload["prompt_cache_retention"] = cache_retention
            issues = _validate_openai_chat_payload(payload)
            issues.extend(_check_openai_payload_semantics(payload, kind="chat"))
            if issues:
                logger.warning(f"OpenAI chat payload issues: {issues}")
                if os.getenv("OPENAI_STRICT_PAYLOAD", "").strip().lower() in ("1", "true", "yes"):
                    raise LLMError(f"OpenAI chat payload validation failed: {issues}")
            return payload

        for attempt in range(2):
            payload = _build_chat_payload()
            if logger.isEnabledFor(logging.DEBUG):
                summary = _summarize_openai_payload(payload, kind="chat")
                logger.debug(
                    "OpenAI request (chat) summary: %s",
                    json.dumps(summary, default=str),
                )
                logger.debug(
                    "OpenAI request (chat) meta: model=%s api_key_hash=%s source=%s timeout=%s",
                    self.model,
                    _hash(self.api_key),
                    self.api_key_source,
                    openai_timeout,
                )
            start = time.time()
            try:
                resp = _http_post(
                    url,
                    headers=headers,
                    json_payload=payload,
                    timeout=openai_timeout,
                    session=self._session,
                    max_retries=openai_max_retries,
                )
            except LLMError as exc:
                if logger.isEnabledFor(logging.DEBUG):
                    logger.debug(
                        "OpenAI request (chat) failed: %s | summary=%s",
                        exc,
                        _summarize_openai_payload(payload, kind="chat"),
                        )
                raise
            latency_ms = int((time.time() - start) * 1000)
            if resp.status_code == 202 and self.async_status_enabled:
                try:
                    accepted = resp.json()
                except Exception as exc:
                    raise LLMError(f"{self.name} async response was not valid JSON: {exc}")
                request_id = _extract_async_request_id(accepted)
                if not request_id:
                    raise LLMError(f"{self.name} async response missing request id")
                data = _poll_openai_compatible_status(
                    provider=self.name,
                    base_url=self.base_url,
                    request_id=request_id,
                    headers=headers,
                    timeout=openai_timeout,
                    session=self._session,
                    max_retries=openai_max_retries,
                )
                if isinstance(data, dict) and data.get("model"):
                    self.model = str(data.get("model"))
            elif resp.status_code >= 300:
                if attempt == 0 and _is_model_not_found(resp) and self.model != self.default_model:
                    logger.warning(
                        "OpenAI model not found (%s); falling back to default model %s.",
                        self.model,
                        self.default_model,
                    )
                    self.model = self.default_model
                    continue
                raise LLMError(f"OpenAI error {resp.status_code}: {resp.text[:200]}")
            else:
                data = resp.json()
            _log_token_usage(self.name, self.model, _extract_openai_usage(data))
            text = ""
            try:
                choices = data.get("choices") or []
                if choices:
                    msg = choices[0].get("message") or {}
                    text = msg.get("content") or ""
            except Exception:
                text = ""
            if not isinstance(text, str):
                text = str(text)
            if not text:
                logger.warning(
                    "OpenAI chat payload returned empty text; keys=%s",
                    list(data.keys()) if isinstance(data, dict) else None,
                )

            logger.debug(f"OpenAI Response: {text[:500]}...")
            return LLMResponse(text=text, raw=data, latency_ms=latency_ms, provider=self.name, model=self.model)

    def transcribe(self, file_path: str, timeout: Optional[int] = None) -> str:
        if not self.supports_transcriptions:
            raise LLMError(f"{self.name} does not support audio transcription in Refiner")
        url = _openai_compatible_endpoint(self.base_url, "audio/transcriptions")
        headers = {"Authorization": f"Bearer {self.api_key}"}
        # Note: requests handles multipart/form-data when files is provided
        tmt = timeout or _env_int("LLM_TIMEOUT_SECONDS", 60)
        try:
            with open(file_path, "rb") as f:
                files = {"file": (os.path.basename(file_path), f)}
                data = {"model": "whisper-1"}
                resp = requests.post(url, headers=headers, files=files, data=data, timeout=tmt)
                resp.raise_for_status()
                return resp.json().get("text", "")
        except Exception as e:
            raise LLMError(f"OpenAI transcription failed: {e}")

    def health_check(self, timeout: Optional[int] = None) -> Dict[str, Any]:
        url = _openai_compatible_endpoint(self.base_url, "models")
        headers = {"Authorization": f"Bearer {self.api_key}", "Content-Type": "application/json"}
        timeout_value = _openai_timeout_tuple(timeout or _env_int("LLM_TIMEOUT_SECONDS", 60))
        start = time.time()
        try:
            resp = _http_get(
                url,
                headers=headers,
                timeout=timeout_value,
                session=self._session,
                max_retries=_env_optional_int("OPENAI_MAX_RETRIES"),
            )
            latency_ms = int((time.time() - start) * 1000)
            ok = resp.status_code < 300
            if ok or self.name == "openai":
                return {
                    "ok": ok,
                    "status_code": resp.status_code,
                    "latency_ms": latency_ms,
                    "message": "ok" if ok else resp.text[:200],
                }
            probe_url = _openai_compatible_endpoint(self.base_url, "chat/completions")
            probe_payload = {
                "model": self.model,
                "messages": [{"role": "user", "content": "ping"}],
                "max_tokens": 1,
                "temperature": 0.0,
            }
            start = time.time()
            probe = _http_post(
                probe_url,
                headers=headers,
                json_payload=probe_payload,
                timeout=timeout_value,
                session=self._session,
                max_retries=_env_optional_int("OPENAI_MAX_RETRIES"),
            )
            latency_ms = int((time.time() - start) * 1000)
            if probe.status_code == 202 and self.async_status_enabled:
                try:
                    accepted = probe.json()
                except Exception as exc:
                    raise LLMError(f"{self.name} async health probe was not valid JSON: {exc}")
                request_id = _extract_async_request_id(accepted)
                if not request_id:
                    return {
                        "ok": False,
                        "status_code": probe.status_code,
                        "latency_ms": latency_ms,
                        "message": "async health probe missing request id",
                    }
                data = _poll_openai_compatible_status(
                    provider=self.name,
                    base_url=self.base_url,
                    request_id=request_id,
                    headers=headers,
                    timeout=timeout_value,
                    session=self._session,
                    max_retries=_env_optional_int("OPENAI_MAX_RETRIES"),
                )
                return {
                    "ok": True,
                    "status_code": 200,
                    "latency_ms": latency_ms,
                    "message": str(data.get("status") or "ok"),
                }
            return {
                "ok": probe.status_code < 300,
                "status_code": probe.status_code,
                "latency_ms": latency_ms,
                "message": "ok" if probe.status_code < 300 else _extract_error_message(probe)[:200],
            }
        except Exception as e:
            latency_ms = int((time.time() - start) * 1000)
            return {"ok": False, "status_code": None, "latency_ms": latency_ms, "message": str(e)}

    def get_context_window(self) -> int:
        model = self.model.lower()
        if "gpt-4o" in model: # covers gpt-4o, gpt-4o-mini
            return 128000
        if "gpt-4-turbo" in model:
            return 128000
        if "gpt-4" in model:
            if "32k" in model:
                return 32768
            return 8192
        if "gpt-3.5-turbo" in model:
            if "16k" in model:
                return 16385
            return 4096
        if "o1-" in model:
            return 128000
        if any(token in model for token in ("moonshotai/", "kimi", "minimaxai/", "minimax", "deepseek-ai/", "deepseek", "z-ai/", "glm")):
            return 128000
        return super().get_context_window()


class GeminiProvider(LLMProvider):
    def __init__(self, model: Optional[str] = None, inter_request_gap: float = 0.0, api_key: Optional[str] = None, access_token: Optional[str] = None):
        super().__init__(inter_request_gap=inter_request_gap)
        self.name = "gemini"
        self.default_model = os.getenv("GEMINI_DEFAULT_MODEL", "gemini-2.5-flash")
        self.model = model or os.getenv("GEMINI_MODEL", self.default_model)
        self.api_key = api_key or os.getenv("GEMINI_API_KEY")
        self.access_token = access_token or os.getenv("GEMINI_ACCESS_TOKEN") or os.getenv("GOOGLE_ACCESS_TOKEN")
        if not self.api_key and not self.access_token:
            raise LLMError("Neither GEMINI_API_KEY nor GEMINI_ACCESS_TOKEN (or GOOGLE_ACCESS_TOKEN) is set")
        self._cached_contents: Dict[str, str] = {}
        self._created_cached_contents: List[str] = []
        self._cache_lock = threading.Lock()
        self._disable_cached_content = False
        self._cached_override_name: Optional[str] = None

    def _gemini_headers(self) -> Dict[str, str]:
        headers = {"Content-Type": "application/json"}
        if self.api_key:
            headers["x-goog-api-key"] = self.api_key
        elif self.access_token:
            headers["Authorization"] = f"Bearer {self.access_token}"
        return headers

    def _gemini_model_name(self) -> str:
        model = self.model or ""
        return model if model.startswith("models/") else f"models/{model}"

    def _explicit_cache_enabled(self) -> bool:
        if _env_bool("GEMINI_EXPLICIT_CACHE", True) is False:
            return False
        if self._disable_cached_content:
            return False
        return True

    def _min_cache_tokens(self) -> int:
        override = os.getenv("GEMINI_CACHE_MIN_TOKENS")
        if override:
            try:
                value = int(override)
                if value > 0:
                    return value
            except Exception:
                pass
        model = (self.model or "").lower()
        if "pro" in model and "flash" not in model:
            return 4096
        return 1024

    def _cache_seed_text(self, system: Optional[str], *, force_min_tokens: bool = False) -> str:
        seed = os.getenv("GEMINI_CACHE_SEED", "")
        base = seed.strip() if seed else "."
        if not force_min_tokens:
            return base
        min_tokens = self._min_cache_tokens()
        base_tokens = self.estimate_tokens(base) if base else 0
        missing = max(0, min_tokens - base_tokens)
        if missing <= 0:
            return base
        target_chars = missing * 8
        filler = "x " * (target_chars // 2 + 1)
        return f"{base}\n{filler[:target_chars]}"

    def _cached_content_key(self, system: Optional[str]) -> str:
        model_key = self._gemini_model_name()
        return _hash(f"{model_key}::{system or 'gemini-default-cache'}")

    def _evict_cached_content(self, system: Optional[str], name: Optional[str]) -> None:
        key = self._cached_content_key(system)
        with self._cache_lock:
            if key in self._cached_contents and (name is None or self._cached_contents.get(key) == name):
                self._cached_contents.pop(key, None)
            if name and name in self._created_cached_contents:
                try:
                    self._created_cached_contents.remove(name)
                except ValueError:
                    pass

    def _cache_ttl(self) -> Optional[str]:
        ttl = os.getenv("GEMINI_CACHE_TTL")
        if ttl:
            return ttl
        hours = os.getenv("GEMINI_CACHE_TTL_HOURS")
        if hours:
            try:
                hours_val = int(hours)
                if hours_val > 0:
                    return f"{hours_val * 3600}s"
            except Exception:
                pass
        return None

    def _create_cached_content(self, system: Optional[str]) -> Optional[str]:
        if not self._explicit_cache_enabled():
            return None
        override = os.getenv("GEMINI_CACHED_CONTENT") or os.getenv("GEMINI_CACHED_CONTENT_NAME")
        if override:
            self._cached_override_name = override
            return override
        cache_key = self._cached_content_key(system)
        with self._cache_lock:
            if cache_key in self._cached_contents:
                return self._cached_contents[cache_key]
        url = "https://generativelanguage.googleapis.com/v1beta/cachedContents"
        headers = self._gemini_headers()

        def _attempt_create(force_min_tokens: bool) -> Tuple[Optional[str], Optional[requests.Response]]:
            payload: Dict[str, Any] = {
                "model": self._gemini_model_name(),
                "contents": [
                    {"role": "user", "parts": [{"text": self._cache_seed_text(system, force_min_tokens=force_min_tokens)}]}
                ],
            }
            if system:
                payload["systemInstruction"] = {"parts": [{"text": system}]}
            ttl = self._cache_ttl()
            if ttl and re.match(r"^\d+s$", ttl):
                payload["ttl"] = ttl
            elif ttl:
                logger.warning(f"GEMINI_CACHE_TTL ignored (invalid format): {ttl}")
            try:
                resp = requests.post(url, headers=headers, json=payload, timeout=20)
                if resp.status_code >= 300:
                    return None, resp
                data = resp.json()
                name = data.get("name")
                return name, resp
            except Exception as exc:
                logger.warning(f"Gemini cachedContent creation failed: {exc}")
                return None, None

        base_seed = self._cache_seed_text(system, force_min_tokens=False)
        base_total = self.estimate_tokens((system or "") + "\n" + base_seed)
        force_min = base_total < self._min_cache_tokens()
        name, resp = _attempt_create(force_min_tokens=force_min)
        if not name and resp is not None and _is_model_not_found(resp) and self.model != self.default_model:
            logger.warning(
                "Gemini cachedContent model not found (%s); falling back to default model %s.",
                self.model,
                self.default_model,
            )
            self.model = self.default_model
            name, resp = _attempt_create(force_min_tokens=True)
        if not name and resp is not None and resp.status_code == 400:
            logger.debug(f"Gemini cachedContent create returned 400; retrying with padded seed. Body: {resp.text[:200]}")
            name, resp = _attempt_create(force_min_tokens=True)
        if not name:
            if resp is not None and resp.status_code >= 300:
                logger.warning(
                    "Gemini cachedContent creation failed (status=%s): %s",
                    resp.status_code,
                    (resp.text or "")[:200],
                )
            return None
        with self._cache_lock:
            self._cached_contents[cache_key] = name
            self._created_cached_contents.append(name)
        return name

    def cleanup(self) -> None:
        if not self._created_cached_contents:
            return
        headers = self._gemini_headers()
        for name in list(self._created_cached_contents):
            try:
                url = f"https://generativelanguage.googleapis.com/v1beta/{name}"
                resp = requests.delete(url, headers=headers, timeout=10)
                if resp.status_code >= 300:
                    logger.debug(f"Gemini cachedContent delete failed ({resp.status_code}): {name}")
            except Exception:
                continue
        self._created_cached_contents = []

    def _predict_impl(
        self,
        messages: List[Dict[str, Any]],
        max_tokens: Optional[int] = None,
        temperature: float = 0.2,
        system: Optional[str] = None,
        timeout: Optional[int] = None,
        reasoning_effort: Optional[str] = None,
    ) -> LLMResponse:
        # Gemini generateContent expects a contents list of role/parts
        # We use v1beta as it supports newer models and reasoning features
        headers = self._gemini_headers()

        contents = []
        for m in messages:
            role = m.get("role", "user")
            content = m.get("content", "")
            if isinstance(content, str):
                contents.append({"role": role, "parts": [{"text": content}]})
            elif isinstance(content, list):
                # Handle multimodal content if provided
                parts = []
                for part in content:
                    if part.get("type") == "text":
                        parts.append({"text": part.get("text")})
                    elif part.get("type") == "image_url":
                        # Gemini expects base64 in a slightly different way
                        # For simplicity, we'll assume the URL is a data URL
                        url_val = part.get("image_url", {}).get("url", "")
                        if url_val.startswith("data:"):
                            mime, b64 = url_val.split(";base64,")
                            mime = mime.replace("data:", "")
                            parts.append({"inline_data": {"mime_type": mime, "data": b64}})
                contents.append({"role": role, "parts": parts})

        def _wants_json() -> bool:
            if os.getenv("GEMINI_JSON_MODE", "").strip().lower() in ("1", "true", "yes"):
                return True
            text_parts = [system or ""]
            for m in messages:
                content = m.get("content")
                if isinstance(content, str):
                    text_parts.append(content)
            combined = " ".join(text_parts).lower()
            return "json" in combined and ("return json" in combined or "json only" in combined or "schema" in combined)

        def _build_payload(skip_cache: bool) -> Tuple[Dict[str, Any], Optional[str]]:
            generation_config: Dict[str, Any] = {"temperature": temperature}
            if _wants_json():
                generation_config["responseMimeType"] = "application/json"
            payload = {"contents": contents, "generationConfig": generation_config}
            cached_content = None
            if not skip_cache and self._explicit_cache_enabled():
                cached_content = self._create_cached_content(system)
            if cached_content and not skip_cache:
                payload["cachedContent"] = cached_content
            elif system:
                payload["systemInstruction"] = {"parts": [{"text": system}]}
            if max_tokens:
                payload["generationConfig"]["maxOutputTokens"] = max_tokens
            return payload, cached_content

        skip_cache = False
        for attempt in range(2):
            payload, cached_content = _build_payload(skip_cache=skip_cache)
            url = f"https://generativelanguage.googleapis.com/v1beta/models/{self.model}:generateContent"
            start = time.time()
            resp = _http_post(url, headers=headers, json_payload=payload, timeout=timeout)
            latency_ms = int((time.time() - start) * 1000)
            if resp.status_code >= 300:
                if attempt == 0 and cached_content and _is_cached_content_error(resp):
                    if cached_content == self._cached_override_name:
                        logger.warning(
                            "Gemini cachedContent override rejected (%s); disabling cachedContent for this run.",
                            cached_content,
                        )
                        self._disable_cached_content = True
                    else:
                        logger.warning(
                            "Gemini cachedContent invalid (%s); recreating cache and retrying without it.",
                            cached_content,
                        )
                        self._evict_cached_content(system, cached_content)
                    skip_cache = True
                    continue
                if attempt == 0 and _is_model_not_found(resp) and self.model != self.default_model:
                    logger.warning(
                        "Gemini model not found (%s); falling back to default model %s.",
                        self.model,
                        self.default_model,
                    )
                    self.model = self.default_model
                    continue
                raise LLMError(f"Gemini error {resp.status_code}: {resp.text[:200]}")
            data = resp.json()
            _log_token_usage(self.name, self.model, _extract_gemini_usage(data))
            candidates = data.get("candidates", [])
            text = ""
            if candidates:
                parts = candidates[0].get("content", {}).get("parts", [])
                text = "".join(p.get("text", "") for p in parts)
            if not isinstance(text, str):
                text = str(text)
            
            logger.debug(f"Gemini Response: {text[:500]}...")
            return LLMResponse(text=text, raw=data, latency_ms=latency_ms, provider=self.name, model=self.model)

    def transcribe(self, file_path: str, timeout: Optional[int] = None) -> str:
        # Gemini also supports audio/video, but via standard generateContent with file upload/data.
        # For now, we'll implement it as a prediction with a specific prompt.
        import base64
        import mimetypes
        mime_type, _ = mimetypes.guess_type(file_path)
        if not mime_type:
            mime_type = "audio/mpeg"
        
        with open(file_path, "rb") as f:
            data = base64.b64encode(f.read()).decode("utf-8")
        
        messages = [{
            "role": "user",
            "content": [
                {"type": "text", "text": "Please transcribe this audio/video file exactly."},
                {"type": "image_url", "image_url": {"url": f"data:{mime_type};base64,{data}"}} # Re-using image_url structure for simplicity
            ]
        }]
        # We need to adjust predict to handle this generic structure
        resp = self.predict(messages, timeout=timeout)
        return resp.text

    def health_check(self, timeout: Optional[int] = None) -> Dict[str, Any]:
        # call models:list style endpoint
        url = "https://generativelanguage.googleapis.com/v1beta/models"
        headers = {}
        if self.api_key:
            headers["x-goog-api-key"] = self.api_key
        elif self.access_token:
            headers["Authorization"] = f"Bearer {self.access_token}"
            
        start = time.time()
        try:
            resp = requests.get(url, headers=headers, timeout=timeout or _env_int("LLM_TIMEOUT_SECONDS", 60))
            latency_ms = int((time.time() - start) * 1000)
            ok = resp.status_code < 300
            return {"ok": ok, "status_code": resp.status_code, "latency_ms": latency_ms, "message": "ok" if ok else resp.text[:200]}
        except Exception as e:
            latency_ms = int((time.time() - start) * 1000)
            return {"ok": False, "status_code": None, "latency_ms": latency_ms, "message": str(e)}

    def get_context_window(self) -> int:
        model = self.model.lower()
        if "pro" in model:
            if "1.5" in model or "2.0" in model or "2.5" in model:
                return 2000000
            if "1.0" in model:
                return 32768
        if "flash" in model:
            return 1000000
        # Default fallbacks
        if "gemini-1.5" in model or "gemini-2.0" in model or "gemini-2.5" in model:
            return 1000000
        return super().get_context_window()


class OllamaProvider(LLMProvider):
    def __init__(self, model: Optional[str] = None, base_url: Optional[str] = None, inter_request_gap: float = 0.0, **kwargs):
        super().__init__(inter_request_gap=inter_request_gap)
        self.name = "ollama"
        self.default_model = os.getenv("OLLAMA_DEFAULT_MODEL", "llama3.2")
        self.model = model or os.getenv("OLLAMA_MODEL", self.default_model)
        self.base_url = (base_url or os.getenv("OLLAMA_BASE_URL") or "http://localhost:11434").rstrip("/")

    def _predict_impl(
        self,
        messages: List[Dict[str, Any]],
        max_tokens: Optional[int] = None,
        temperature: float = 0.2,
        system: Optional[str] = None,
        timeout: Optional[int] = None,
        reasoning_effort: Optional[str] = None,
    ) -> LLMResponse:
        # Collapse messages into a single prompt for /api/generate
        # Note: Ollama /api/chat is better for multimodal, but we are using /api/generate here
        # For simplicity, we'll keep generate but ideally it should use chat
        prompt = ""
        images = []
        for m in messages:
            content = m.get("content", "")
            role = m.get("role", "user")
            if isinstance(content, str):
                prompt += f"{role}: {content}\n"
            elif isinstance(content, list):
                for part in content:
                    if part.get("type") == "text":
                        prompt += f"{role}: {part.get('text')}\n"
                    elif part.get("type") == "image_url":
                        url_val = part.get("image_url", {}).get("url", "")
                        if url_val.startswith("data:"):
                            _, b64 = url_val.split(";base64,")
                            images.append(b64)
        
        if system:
            prompt = f"System: {system}\n" + prompt
        # A family alias (qwen-latest) is resolved again on every request, so
        # the provider follows newer installed generations instead of
        # keeping the model it first resolved to.
        requested_model = getattr(self, "_family_alias", None) or self.model
        resolution = resolve_ollama_model_for_request(
            requested_model,
            prompt_text=f"{system or ''}\n{prompt}",
            base_url=self.base_url,
        )
        selected_model = str(resolution.get("selected_model") or "").strip()
        if not selected_model:
            recommended_downloads = [str(item).strip() for item in (resolution.get("recommended_downloads") or []) if str(item).strip()]
            recommendation_text = f" Recommended downloads: {', '.join(recommended_downloads)}." if recommended_downloads else ""
            raise LLMError(
                f"Ollama model {requested_model} is not safely available locally and auto-pull is disabled."
                f"{recommendation_text}"
            )
        if family_alias_family(requested_model):
            # Keep the alias even when no family member is ready and an
            # ordinary fallback serves this request.
            self._family_alias = requested_model
        if resolution.get("reason") == "family_alias_resolved":
            if selected_model != self.model:
                logger.info("Ollama model family alias %s resolved to %s.", requested_model, selected_model)
            self.model = selected_model
        elif selected_model != requested_model:
            logger.warning(
                "Ollama model %s is not safely available locally; using installed fallback %s (%s).",
                requested_model,
                selected_model,
                resolution.get("reason") or "fallback",
            )
            self.model = selected_model
        url = f"{self.base_url}/api/generate"
        def _build_payload() -> Dict[str, Any]:
            payload = {
                "model": self.model,
                "prompt": prompt,
                "options": {"temperature": temperature},
                "stream": False,
            }
            if images:
                payload["images"] = images
            return payload
            
        # Ollama may not support explicit max_tokens uniformly across models; omit if None
        for attempt in range(2):
            payload = _build_payload()
            start = time.time()
            try:
                resp = _http_post(url, headers={"Content-Type": "application/json"}, json_payload=payload, timeout=timeout)
            except LLMError as e:
                raise LLMError(f"Ollama connection error: {e}")
            latency_ms = int((time.time() - start) * 1000)
            if resp.status_code >= 300:
                if attempt == 0 and _is_model_not_found(resp) and self.model != self.default_model:
                    logger.warning(
                        "Ollama model not found (%s); falling back to default model %s.",
                        self.model,
                        self.default_model,
                    )
                    self.model = self.default_model
                    continue
                raise LLMError(f"Ollama error {resp.status_code}: {resp.text[:200]}")
            data = resp.json()
            _log_token_usage(self.name, self.model, _extract_ollama_usage(data))
            text = data.get("response", "")
            if not isinstance(text, str):
                text = str(text)
            
            if not text:
                logger.debug(f"Ollama returned an empty response. Full data: {data}")
            else:
                logger.debug(f"Ollama Response: {text[:500]}...")
                
            return LLMResponse(text=text, raw=data, latency_ms=latency_ms, provider=self.name, model=self.model)

    def transcribe(self, file_path: str, timeout: Optional[int] = None) -> str:
        raise NotImplementedError("Ollama transcription not yet implemented in this adapter.")

    def health_check(self, timeout: Optional[int] = None) -> Dict[str, Any]:
        url = f"{self.base_url}/api/tags"
        start = time.time()
        try:
            resp = requests.get(url, timeout=timeout or _env_int("LLM_TIMEOUT_SECONDS", 60))
            latency_ms = int((time.time() - start) * 1000)
            ok = resp.status_code < 300
            return {"ok": ok, "status_code": resp.status_code, "latency_ms": latency_ms, "message": "ok" if ok else resp.text[:200]}
        except Exception as e:
            latency_ms = int((time.time() - start) * 1000)
            return {"ok": False, "status_code": None, "latency_ms": latency_ms, "message": str(e)}

    def get_context_window(self) -> int:
        url = f"{self.base_url}/api/show"
        payload = {"name": self.model}
        try:
            # We use requests directly here to avoid retries/backoff for a metadata call
            resp = requests.post(url, json=payload, timeout=5)
            if resp.status_code == 200:
                data = resp.json()
                
                # 1. Check for num_ctx in parameters
                parameters = data.get("parameters", "")
                if parameters:
                    match = re.search(r"num_ctx\s+(\d+)", parameters)
                    if match:
                        return int(match.group(1))
                
                # 2. Check model info. Ollama prefixes the key with the GGUF
                # architecture: llama.context_length, qwen35.context_length,
                # qwen4exp.context_length.
                model_info = data.get("model_info", {})
                if model_info:
                    ctx = model_info.get("llama.context_length") or model_info.get("context_length")
                    if not ctx:
                        arch = str(model_info.get("general.architecture") or "").strip()
                        if arch:
                            ctx = model_info.get(f"{arch}.context_length")
                    if not ctx:
                        ctx = next(
                            (value for key, value in model_info.items() if str(key).endswith(".context_length")),
                            None,
                        )
                    if ctx:
                        return int(ctx)
        except Exception:
            pass
            
        # 3. Fallbacks based on known models
        m = self.model.lower()
        if "llama3" in m:
            return 8192
        if "phi3" in m:
            return 128000
        if "mistral" in m:
            return 32768
        if "qwen" in m:
            # Qwen 2.5 and later hold at least 32k tokens (Qwen4: 1M).
            return 32768

        return super().get_context_window()


def _configured_endpoint_only(provider: str, base_url: Optional[str]) -> Optional[str]:
    """Return ``base_url`` only when the operator configured it for ``provider``.

    Callers pass one ``base_url`` to every provider in a workflow, and it can
    come from the user (a job's ``ollama_base_url``, a delivery config's
    ``solver.ollama_base_url``).  The OpenAI-compatible client sends an API
    key with every request and falls back to the server's
    ``<PROVIDER>_API_KEY``, so an unconfigured URL is dropped and the
    provider keeps its configured endpoint.  See
    :func:`refiner.runtime.env.is_trusted_llm_endpoint`.
    """
    if not base_url:
        return None
    if is_trusted_llm_endpoint(provider, base_url):
        return base_url
    logger.warning(
        "Ignoring base_url for %s: it is not a configured endpoint, and the provider sends an API key",
        provider,
    )
    return None


def get_provider(name: Optional[str], model: Optional[str] = None, base_url: Optional[str] = None, inter_request_gap: float = 0.0, **kwargs) -> Optional[LLMProvider]:
    if not name:
        return None
    name = name.lower().strip()
    if name in ("nim", "nvidia_nim"):
        name = "nvidia"
    try:
        from refiner.refiner_ai_gail import build_direct_provider as _build_gail_direct_provider, gail_enabled as _gail_enabled

        if _gail_enabled():
            return _build_gail_direct_provider(
                name,
                model=model,
                base_url=base_url,
                inter_request_gap=inter_request_gap,
                api_key=kwargs.get("api_key"),
                access_token=kwargs.get("access_token"),
            )
    except Exception as exc:
        logger.debug("Gail direct-provider bridge unavailable, falling back to local providers: %s", exc)
    if name in ("openai", "chatgpt", "gpt"):
        return OpenAIProvider(model=model, inter_request_gap=inter_request_gap, **kwargs)
    if name in ("nvidia",):
        return OpenAIProvider(
            model=model,
            inter_request_gap=inter_request_gap,
            base_url=_configured_endpoint_only("nvidia", base_url),
            provider_name="nvidia",
            api_key_env="NVIDIA_API_KEY",
            model_env="NVIDIA_MODEL",
            default_model_env="NVIDIA_DEFAULT_MODEL",
            base_url_env="NVIDIA_BASE_URL",
            default_base_url="https://integrate.api.nvidia.com/v1",
            default_model="moonshotai/kimi-k2-instruct-0905",
            supports_responses=False,
            supports_transcriptions=False,
            supports_prompt_cache=False,
            supports_service_tier=False,
            async_status_enabled=True,
            **kwargs,
        )
    if name in ("gemini", "google"):
        return GeminiProvider(model=model, inter_request_gap=inter_request_gap, **kwargs)
    if name in ("ollama",):
        return OllamaProvider(model=model, base_url=base_url, inter_request_gap=inter_request_gap, **kwargs)
    raise LLMError(f"Unknown provider: {name}")
