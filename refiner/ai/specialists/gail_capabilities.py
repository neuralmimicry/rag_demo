"""Per-model capabilities that Gail advertises in its model listing.

Gail's ``GET /v1/models`` lists the models it can route to.  Newer Gail
builds add per-model capabilities to each card: the context window
(``context_window_tokens``), whether tool calls are passed natively to the
model, ``json_schema`` response formats and thinking control.  Older builds
list the models without them.

Refiner reads the listing to size prompts for the model a request actually
names, and to decide whether it may send OpenAI ``tools`` (the agentic
solver) or must fall back to a plain-text action protocol.  Everything here
is tolerant: an unreachable Gail, an old card shape or a missing field all
mean "not advertised", and callers keep their configured defaults.

The listing is cached per Gail base URL for
``REFINER_GAIL_MODEL_CAPABILITIES_TTL_SECONDS`` (default 300 s); a failed
lookup is cached for at most 60 s so a Gail restart is not hammered.
``REFINER_GAIL_MODEL_CAPABILITIES=0`` turns the lookup off.
"""

from __future__ import annotations

from dataclasses import dataclass, field
import logging
import os
import threading
import time
from typing import Any, Callable, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

logger = logging.getLogger(__name__)

#: Smallest advertised window Refiner trusts; anything smaller is treated as bad data.
MIN_TRUSTED_CONTEXT_WINDOW = 1024

_WINDOW_KEYS = (
    "context_window_tokens",
    "context_window",
    "context_length",
    "max_context_tokens",
    "max_context_length",
    "n_ctx",
)
_NATIVE_TOOL_KEYS = (
    "native_tools",
    "native_tool_calls",
    "tool_calls",
    "tools",
    "supports_tools",
    "function_calling",
)
_JSON_SCHEMA_KEYS = ("json_schema", "structured_output", "response_format", "supports_json_schema")
_THINKING_KEYS = ("thinking", "reasoning", "supports_thinking")
_TRUE_STRINGS = {"1", "true", "yes", "on", "native", "passthrough", "supported", "full"}


@dataclass(frozen=True)
class ModelCapabilities:
    """What Gail advertises for one model (``None``/``False`` when it does not say)."""

    model: str
    context_window_tokens: Optional[int] = None
    native_tools: bool = False
    json_schema: bool = False
    thinking: bool = False
    matched_ids: Tuple[str, ...] = field(default_factory=tuple)


def capabilities_enabled() -> bool:
    raw = os.getenv("REFINER_GAIL_MODEL_CAPABILITIES")
    if raw is None:
        return True
    return str(raw).strip().lower() not in {"0", "false", "no", "off"}


def _env_float(name: str, default: float) -> float:
    try:
        value = float(str(os.getenv(name, default)).strip())
    except (TypeError, ValueError):
        return default
    return value if value >= 0 else default


def capabilities_ttl_seconds() -> float:
    return _env_float("REFINER_GAIL_MODEL_CAPABILITIES_TTL_SECONDS", 300.0)


def capabilities_timeout_seconds() -> float:
    return max(0.5, _env_float("REFINER_GAIL_MODEL_CAPABILITIES_TIMEOUT_SECONDS", 5.0))


_CACHE_LOCK = threading.Lock()
# base URL -> (expires_at monotonic, cards or None)
_CACHE: Dict[str, Tuple[float, Optional[List[Dict[str, Any]]]]] = {}


def clear_cache() -> None:
    with _CACHE_LOCK:
        _CACHE.clear()


def _default_fetch(base_url: str, token: Optional[str]) -> Optional[List[Dict[str, Any]]]:
    from refiner.llm_providers import _http_get  # late import: avoids a cycle at import time

    headers = {"Content-Type": "application/json"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    response = _http_get(
        f"{base_url}/v1/models",
        headers=headers,
        timeout=capabilities_timeout_seconds(),
        max_retries=0,
    )
    if getattr(response, "status_code", 500) >= 300:
        return None
    payload = response.json()
    data = payload.get("data") if isinstance(payload, dict) else payload
    if not isinstance(data, list):
        return None
    return [card for card in data if isinstance(card, dict)]


#: Indirection so tests (and offline runs) can replace the HTTP call.
fetch_model_cards: Callable[[str, Optional[str]], Optional[List[Dict[str, Any]]]] = _default_fetch
_monotonic = time.monotonic


def cached_model_cards(base_url: Optional[str], token: Optional[str]) -> Optional[List[Dict[str, Any]]]:
    """Gail's model cards for ``base_url``, cached; ``None`` when unavailable."""
    if not base_url or not capabilities_enabled():
        return None
    now = _monotonic()
    with _CACHE_LOCK:
        cached = _CACHE.get(base_url)
        if cached and cached[0] > now:
            return cached[1]
    try:
        cards = fetch_model_cards(base_url, token)
    except Exception as exc:  # network errors, bad JSON, LLMError
        logger.debug("Gail model listing unavailable at %s: %s", base_url, exc)
        cards = None
    ttl = capabilities_ttl_seconds()
    expires = now + (ttl if cards is not None else min(ttl, 60.0))
    with _CACHE_LOCK:
        _CACHE[base_url] = (expires, cards)
    return cards


def _layers(card: Mapping[str, Any]) -> Iterable[Mapping[str, Any]]:
    """The places a card may carry capabilities, most specific first."""
    metadata = card.get("metadata") if isinstance(card.get("metadata"), Mapping) else {}
    for candidate in (
        card.get("capabilities"),
        metadata.get("capabilities") if isinstance(metadata, Mapping) else None,
        metadata,
        card,
    ):
        if isinstance(candidate, Mapping):
            yield candidate


def _first(card: Mapping[str, Any], keys: Sequence[str]) -> Any:
    for layer in _layers(card):
        for key in keys:
            if key in layer and layer[key] is not None:
                return layer[key]
    return None


def _as_window(value: Any) -> Optional[int]:
    if isinstance(value, Mapping):
        value = value.get("tokens") or value.get("max") or value.get("value")
    if isinstance(value, bool) or value is None:
        return None
    try:
        tokens = int(float(value))
    except (TypeError, ValueError):
        return None
    return tokens if tokens >= MIN_TRUSTED_CONTEXT_WINDOW else None


def _as_flag(value: Any) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, Mapping):
        for key in ("native", "supported", "enabled", "passthrough"):
            if key in value:
                return _as_flag(value[key])
        return False
    if isinstance(value, (int, float)):
        return bool(value)
    if isinstance(value, str):
        return value.strip().lower() in _TRUE_STRINGS
    return False


def _card_names(card: Mapping[str, Any]) -> List[str]:
    names: List[str] = []
    card_id = str(card.get("id") or "").strip()
    if card_id:
        names.append(card_id.lower())
    for layer in _layers(card):
        for key in ("model", "resolved_model", "configured_model"):
            value = layer.get(key)
            if isinstance(value, str) and value.strip():
                names.append(value.strip().lower())
    return names


def _matches(card: Mapping[str, Any], model: str, provider: Optional[str]) -> bool:
    wanted = model.strip().lower()
    if not wanted:
        return False
    qualified = f"{provider.strip().lower()}/{wanted}" if provider else None
    for name in _card_names(card):
        if name == wanted or (qualified and name == qualified) or name.endswith("/" + wanted):
            return True
    return False


def capabilities_for_model(
    cards: Optional[Sequence[Mapping[str, Any]]],
    model: Optional[str],
    *,
    provider: Optional[str] = None,
) -> Optional[ModelCapabilities]:
    """Merge every card that names ``model``; ``None`` if no card does.

    The same model can be served by several endpoints with different
    settings, so the smallest advertised window wins and a capability counts
    only when every matching card advertises it.
    """
    if not cards or not model:
        return None
    matched = [card for card in cards if isinstance(card, Mapping) and _matches(card, model, provider)]
    if not matched:
        return None
    windows = [w for w in (_as_window(_first(card, _WINDOW_KEYS)) for card in matched) if w]
    return ModelCapabilities(
        model=model,
        context_window_tokens=min(windows) if windows else None,
        native_tools=all(_as_flag(_first(card, _NATIVE_TOOL_KEYS)) for card in matched),
        json_schema=all(_as_flag(_first(card, _JSON_SCHEMA_KEYS)) for card in matched),
        thinking=all(_as_flag(_first(card, _THINKING_KEYS)) for card in matched),
        matched_ids=tuple(str(card.get("id") or "") for card in matched),
    )


__all__ = [
    "MIN_TRUSTED_CONTEXT_WINDOW",
    "ModelCapabilities",
    "cached_model_cards",
    "capabilities_enabled",
    "capabilities_for_model",
    "capabilities_timeout_seconds",
    "capabilities_ttl_seconds",
    "clear_cache",
    "fetch_model_cards",
]
