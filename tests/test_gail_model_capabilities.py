"""Gail's advertised per-model capabilities: context window and native tools."""

import json

import pytest

from refiner.ai.specialists import gail_capabilities as caps
from refiner.refiner_ai_orchestration import build_workflow_provider


class _FakeResponse:
    def __init__(self, payload, status_code=200):
        self.status_code = status_code
        self._payload = payload
        self.text = ""

    def json(self):
        return self._payload


def _card(model_id, window=None, native_tools=False, **extra):
    card = {"id": model_id, "object": "model", **extra}
    if window is not None or native_tools:
        card["capabilities"] = {
            "context_window_tokens": window,
            "native_tools": native_tools,
            "json_schema": native_tools,
            "thinking": False,
        }
    return card


@pytest.fixture()
def gail(monkeypatch):
    monkeypatch.setenv("REFINER_GAIL_ENABLED", "1")
    monkeypatch.setenv("REFINER_GAIL_BASE_URL", "https://gail.internal.example")
    monkeypatch.setenv("REFINER_GAIL_API_TOKEN", "bridge-secret")
    monkeypatch.setenv("REFINER_GAIL_MODEL_CAPABILITIES", "1")
    monkeypatch.delenv("REFINER_GAIL_CONTEXT_WINDOW", raising=False)
    monkeypatch.delenv("GAIL_CONTEXT_WINDOW", raising=False)
    caps.clear_cache()
    listing = {"cards": [], "calls": 0, "fail": False}

    def _fetch(base_url, token):
        listing["calls"] += 1
        if listing["fail"]:
            raise RuntimeError("connection refused")
        return listing["cards"]

    monkeypatch.setattr(caps, "fetch_model_cards", _fetch)
    yield listing
    caps.clear_cache()


def _solver_provider(model="qwen3.5:9b", **kwargs):
    return build_workflow_provider(
        workflow="project_solver",
        role="planner",
        preferred_provider="openai",
        preferred_model=model,
        **kwargs,
    )


def test_advertised_window_of_the_requested_model_wins(gail):
    gail["cards"] = [_card("gail-auto", 8192), _card("openai/qwen3.5:9b", 16384), _card("qwen3.5:9b", 16384)]
    provider = _solver_provider()

    assert provider.get_context_window() == 16384


def test_smallest_window_wins_across_fallback_and_routed_models(gail):
    gail["cards"] = [_card("qwen4-35b-a3b", 65536), _card("qwen3.5:9b", 16384)]
    provider = _solver_provider("qwen4-35b-a3b", fallback_provider="openai", fallback_model="qwen3.5:9b")
    assert provider.get_context_window() == 16384

    provider = _solver_provider("qwen4-35b-a3b")
    assert provider.get_context_window() == 65536
    provider.model = "qwen3.5:9b"  # Gail last routed the request to the smaller model
    assert provider.get_context_window() == 16384


def test_unrequested_model_uses_gail_auto_aggregate(gail, monkeypatch):
    gail["cards"] = [_card("gail-auto", 12288), _card("qwen3.5:9b", 16384)]
    monkeypatch.setenv("REFINER_GAIL_WORKFLOW_PRESERVE_PROVIDER_HINTS", "0")
    provider = build_workflow_provider(
        workflow="project_solver", role="planner", preferred_provider="openai", preferred_model=None
    )

    assert provider.get_context_window() == 12288


def test_undescribed_model_keeps_the_configured_window(gail, monkeypatch):
    monkeypatch.setenv("REFINER_GAIL_CONTEXT_WINDOW", "16384")
    gail["cards"] = [_card("qwen3.5:9b")]  # an older Gail: no capabilities at all
    assert _solver_provider().get_context_window() == 16384

    gail["cards"] = [_card("other-model", 32768)]
    caps.clear_cache()
    assert _solver_provider().get_context_window() == 16384


def test_configured_window_applies_to_an_undescribed_fallback(gail, monkeypatch):
    monkeypatch.setenv("REFINER_GAIL_CONTEXT_WINDOW", "16384")
    gail["cards"] = [_card("qwen4-35b-a3b", 65536)]
    provider = _solver_provider("qwen4-35b-a3b", fallback_provider="openai", fallback_model="unknown-model")

    assert provider.get_context_window() == 16384


def test_unreachable_gail_falls_back_and_is_negatively_cached(gail, monkeypatch):
    monkeypatch.setenv("REFINER_GAIL_CONTEXT_WINDOW", "16384")
    gail["fail"] = True
    provider = _solver_provider()

    assert provider.get_context_window() == 16384
    assert provider.get_context_window() == 16384
    assert gail["calls"] == 1


def test_listing_is_cached_until_the_ttl_expires(gail, monkeypatch):
    clock = {"now": 1000.0}
    monkeypatch.setattr(caps, "_monotonic", lambda: clock["now"])
    gail["cards"] = [_card("qwen3.5:9b", 16384)]
    provider = _solver_provider()

    assert provider.get_context_window() == 16384
    gail["cards"] = [_card("qwen3.5:9b", 32768)]
    assert provider.get_context_window() == 16384
    clock["now"] += caps.capabilities_ttl_seconds() + 1
    assert provider.get_context_window() == 32768
    assert gail["calls"] == 2


def test_lookup_can_be_turned_off(gail, monkeypatch):
    monkeypatch.setenv("REFINER_GAIL_MODEL_CAPABILITIES", "0")
    gail["cards"] = [_card("qwen3.5:9b", 16384)]

    assert _solver_provider().get_context_window() == 128000
    assert gail["calls"] == 0


@pytest.mark.parametrize(
    "card, window, native",
    [
        ({"id": "m", "capabilities": {"context_window_tokens": 16384, "native_tools": True}}, 16384, True),
        ({"id": "m", "metadata": {"capabilities": {"context_length": "8192", "tools": "native"}}}, 8192, True),
        ({"id": "m", "metadata": {"n_ctx": 4096, "tools": "synthesized"}}, 4096, False),
        ({"id": "m", "context_window": 512}, None, False),  # implausible: ignored
        ({"id": "m", "capabilities": None}, None, False),
        ({"id": "m", "capabilities": {"context_window_tokens": True}}, None, False),
    ],
)
def test_card_parsing_is_tolerant(card, window, native):
    found = caps.capabilities_for_model([card], "m")
    assert found is not None
    assert found.context_window_tokens == window
    assert found.native_tools is native


def test_model_matching_by_provider_prefix_and_metadata():
    cards = [
        {"id": "openai/qwen3.5:9b", "capabilities": {"context_window_tokens": 16384}},
        {"id": "local-a", "metadata": {"model": "Qwen3.5:9B"}, "capabilities": {"context_window_tokens": 8192}},
        {"id": "unrelated", "capabilities": {"context_window_tokens": 4096}},
    ]
    found = caps.capabilities_for_model(cards, "qwen3.5:9b", provider="openai")
    assert found.context_window_tokens == 8192
    assert set(found.matched_ids) == {"openai/qwen3.5:9b", "local-a"}
    assert caps.capabilities_for_model(cards, "missing") is None


def test_native_tools_only_when_every_routed_model_supports_them(gail):
    gail["cards"] = [_card("qwen4-35b-a3b", 65536, native_tools=True), _card("qwen3.5:9b", 16384)]
    assert _solver_provider("qwen4-35b-a3b").supports_native_tools() is True
    assert _solver_provider("qwen4-35b-a3b", fallback_provider="openai", fallback_model="qwen3.5:9b").supports_native_tools() is False
    assert _solver_provider("unknown").supports_native_tools() is False


def test_complete_with_tools_sends_extensions_on_the_routed_request(gail, monkeypatch):
    from refiner import refiner_ai_gail

    gail["cards"] = [_card("qwen4-35b-a3b", 16384, native_tools=True)]
    captured = {}
    usage = []

    def _fake_post(url, *, headers, json_payload, timeout, max_retries):
        captured["url"] = url
        captured["payload"] = json_payload
        return _FakeResponse(
            {
                "text": "Reading the file first.",
                "provider": "openai",
                "model": "qwen4-35b-a3b",
                "tool_calls": [
                    {"id": "call_1", "type": "function", "function": {"name": "read_file", "arguments": '{"path": "a.py"}'}}
                ],
                "usage": {"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15},
            }
        )

    monkeypatch.setattr(refiner_ai_gail, "_http_post", _fake_post)
    monkeypatch.setattr(refiner_ai_gail, "_log_token_usage", lambda *args: usage.append(args))
    provider = _solver_provider("qwen4-35b-a3b")
    tools = [{"type": "function", "function": {"name": "read_file", "parameters": {"type": "object"}}}]
    messages = [
        {"role": "user", "content": "work item"},
        {"role": "assistant", "content": "", "tool_calls": [{"id": "c0", "type": "function", "function": {"name": "list_dir", "arguments": "{}"}}]},
        {"role": "tool", "tool_call_id": "c0", "content": "a.py"},
    ]

    response = provider.complete_with_tools(messages, tools, max_tokens=4096, system="sys", session_key="job-1")

    payload = captured["payload"]
    assert captured["url"].endswith("/v1/llm/complete")
    assert payload["extensions"]["tools"] == tools
    assert payload["extensions"]["prompt_cache_key"] == "job-1"
    assert payload["preferred_model"] == "qwen4-35b-a3b"
    assert payload["workflow"] == "project_solver" and payload["role"] == "planner"
    assert payload["messages"][2] == {"role": "tool", "tool_call_id": "c0", "content": "a.py"}
    assert payload["max_tokens"] <= 16384 - 1024 - 128
    assert response.raw["tool_calls"][0]["function"]["name"] == "read_file"
    assert usage and usage[0][1] == "qwen4-35b-a3b"


def test_tool_definitions_count_against_the_output_budget(gail, monkeypatch):
    from refiner import refiner_ai_gail

    gail["cards"] = [_card("qwen3.5:9b", 16384, native_tools=True)]
    captured = {}
    monkeypatch.setattr(
        refiner_ai_gail,
        "_http_post",
        lambda url, **kw: captured.setdefault("payload", kw["json_payload"]) and _FakeResponse({"text": "ok"}),
    )
    tools = [{"type": "function", "function": {"name": "t", "description": "d" * 21_000, "parameters": {}}}]

    _solver_provider().complete_with_tools([{"role": "user", "content": "hi"}], tools, max_tokens=8192)

    tools_tokens = -(-len(json.dumps(tools, separators=(",", ":"))) // 3)
    assert captured["payload"]["max_tokens"] <= 16384 - 1024 - 128 - tools_tokens


def test_listing_request_uses_the_bridge_token_without_retries(monkeypatch):
    import refiner.llm_providers as llm_providers

    seen = {}

    def _fake_get(url, *, headers, timeout=None, session=None, max_retries=None):
        seen.update(url=url, headers=headers, timeout=timeout, max_retries=max_retries)
        return _FakeResponse({"object": "list", "data": [_card("gail-auto", 16384), "junk"]})

    monkeypatch.setattr(llm_providers, "_http_get", _fake_get)

    cards = caps._default_fetch("https://gail.internal.example", "bridge-secret")

    assert [card["id"] for card in cards] == ["gail-auto"]
    assert seen["url"] == "https://gail.internal.example/v1/models"
    assert seen["headers"]["Authorization"] == "Bearer bridge-secret"
    assert seen["max_retries"] == 0 and seen["timeout"] == 5.0
