"""Qwen4 (qwen4:35b-a3b, a mixture-of-experts model) in Refiner.

Covers model-name parsing, capability hints, the Ollama inventory and
fallback, the `qwen-latest` family alias on both the direct Ollama path and
the Gail path, and Ollama's architecture-prefixed context length.
"""

import time
from unittest.mock import MagicMock, patch

import pytest

from refiner.llm_providers import LLMError, OllamaProvider, get_provider
from refiner.refiner_ai_model_inventory import (
    _DEFAULT_MODEL_HINTS,
    QWEN4_MODEL,
    _active_parameter_billions_from_model_name,
    _infer_capabilities_from_model_name,
    _parameter_billions_from_model_name,
    family_alias_family,
    fetch_ollama_tags,
    qwen_generation,
    resolve_family_alias,
    resolve_ollama_model_for_request,
)
from refiner.refiner_ai_orchestration import build_workflow_provider


@pytest.mark.parametrize(
    "name, total, active, generation",
    [
        ("qwen4:35b-a3b", 35.0, 3.0, 4.0),
        ("qwen4:35b-a3b-q4_K_M", 35.0, 3.0, 4.0),
        ("Qwen4-35B-A3B-Q4_K_M-00001-of-00003.gguf", 35.0, 3.0, 4.0),
        ("qwen3:30b-a3b", 30.0, 3.0, 3.0),
        ("qwen3.5:9b", 9.0, None, 3.5),
        ("qwen2.5-coder:7b", 7.0, None, 2.5),
        ("ollama/qwen3:8b", 8.0, None, 3.0),
        ("qwen-latest", None, None, None),
        ("qwq:32b", 32.0, None, None),
        ("llama3.2", None, None, None),
    ],
)
def test_model_names_parse_total_active_size_and_generation(name, total, active, generation):
    assert _parameter_billions_from_model_name(name) == total
    assert _active_parameter_billions_from_model_name(name) == active
    assert qwen_generation(name) == generation


def test_qwen4_capabilities_and_default_hints():
    assert {"chat", "reasoning", "code"} <= _infer_capabilities_from_model_name(QWEN4_MODEL)
    # Vision needs Qwen4's separate projector, so it is not assumed.
    assert "vision" not in _infer_capabilities_from_model_name(QWEN4_MODEL)
    assert _DEFAULT_MODEL_HINTS["reasoning"][0] == QWEN4_MODEL
    assert _DEFAULT_MODEL_HINTS["code"][0] == QWEN4_MODEL
    # Smaller hosts still get a 7B hint.
    assert "qwen2.5-coder:7b" in _DEFAULT_MODEL_HINTS["code"]


def test_family_alias_names():
    assert family_alias_family("qwen-latest") == "qwen"
    assert family_alias_family("QWEN-LATEST:latest") == "qwen"
    # Bare `qwen` is Ollama's legacy Qwen 1 model, not an alias.
    assert family_alias_family("qwen") is None
    assert family_alias_family(QWEN4_MODEL) is None


def test_ollama_tags_report_moe_active_parameters():
    response = MagicMock()
    response.status_code = 200
    response.content = b"{}"
    response.json.return_value = {
        "models": [
            {
                "name": "qwen4:35b-a3b",
                "size": 32_897_838_496,
                "details": {"family": "qwen4exp", "parameter_size": "35B", "quantization_level": "Q4_K_M"},
            }
        ]
    }
    with patch("refiner_ai_model_inventory.requests.get", return_value=response):
        status = fetch_ollama_tags("http://ollama.local:11434")

    (entry,) = status["models"]
    assert entry["parameter_billions"] == 35.0
    assert entry["active_parameter_billions"] == 3.0
    assert entry["size_bytes"] == 32_897_838_496
    assert {"chat", "reasoning", "code"} <= set(entry["capabilities"])


def _ready(model, relevance=5.0, ready=True):
    return {
        "model": model,
        "installed": True,
        "runtime_ready": ready,
        "fit_status": "ready" if ready else "installed_but_too_large",
        "matched_capabilities": ["chat", "reasoning"],
        "relevance_score": relevance,
    }


def test_family_alias_picks_the_newest_ready_generation():
    models = [_ready("qwen2.5:7b", 9.0), _ready("qwen3.5:9b"), _ready("qwen4:35b-a3b", 4.0), _ready("llama3.2", 12.0)]
    assert resolve_family_alias("qwen-latest", models)["model"] == "qwen4:35b-a3b"
    # A Qwen4 that does not fit memory is skipped for the next generation.
    models[2] = _ready("qwen4:35b-a3b", ready=False)
    assert resolve_family_alias("qwen-latest", models)["model"] == "qwen3.5:9b"
    assert resolve_family_alias("qwen-latest", [_ready("llama3.2")]) is None
    assert resolve_family_alias(QWEN4_MODEL, models) is None


def _snapshot(models):
    return {
        "generated_ts": time.time(),
        "poll_sec": 1800,
        "provider": {"base_url": "http://ollama.local:11434"},
        "models": models,
    }


def test_ollama_fallback_resolves_qwen_latest(monkeypatch):
    snapshot = _snapshot([_ready("qwen3.5:9b", 9.0), _ready("qwen4:35b-a3b", 6.0), _ready("llama3.2", 11.0)])
    monkeypatch.setattr("refiner_ai_model_inventory.load_model_inventory_snapshot", lambda _config=None: snapshot)
    monkeypatch.setattr("refiner_ai_model_inventory._snapshot_stale", lambda _snapshot, _poll: False)

    resolution = resolve_ollama_model_for_request(
        "qwen-latest",
        prompt_text="Plan the fix.",
        base_url="http://ollama.local:11434",
    )

    assert resolution["selected_model"] == "qwen4:35b-a3b"
    assert resolution["reason"] == "family_alias_resolved"


def test_ollama_fallback_for_qwen_latest_without_any_qwen(monkeypatch):
    snapshot = _snapshot([_ready("llama3.2", 11.0)])
    monkeypatch.setattr("refiner_ai_model_inventory.load_model_inventory_snapshot", lambda _config=None: snapshot)
    monkeypatch.setattr("refiner_ai_model_inventory._snapshot_stale", lambda _snapshot, _poll: False)

    resolution = resolve_ollama_model_for_request(
        "qwen-latest",
        prompt_text="Plan the fix.",
        base_url="http://ollama.local:11434",
    )

    # The ordinary safe fallback applies: an installed, ready model.
    assert resolution["selected_model"] == "llama3.2"
    assert resolution["reason"] == "requested_model_missing"


def test_ollama_fallback_accepts_an_installed_qwen4_by_name(monkeypatch):
    snapshot = _snapshot([_ready("qwen4:35b-a3b"), _ready("llama3.2", 11.0)])
    monkeypatch.setattr("refiner_ai_model_inventory.load_model_inventory_snapshot", lambda _config=None: snapshot)
    monkeypatch.setattr("refiner_ai_model_inventory._snapshot_stale", lambda _snapshot, _poll: False)

    resolution = resolve_ollama_model_for_request(
        "qwen4:35b-a3b",
        prompt_text="Plan the fix.",
        base_url="http://ollama.local:11434",
    )

    assert resolution["selected_model"] == "qwen4:35b-a3b"
    assert resolution["reason"] == "requested_model_ready"


@patch("llm_providers._http_post")
@patch("llm_providers.resolve_ollama_model_for_request")
def test_ollama_provider_resolves_the_alias_on_every_request(mock_resolve, mock_post):
    mock_resolve.side_effect = [
        {"selected_model": "qwen3.5:9b", "reason": "family_alias_resolved", "recommended_downloads": []},
        {"selected_model": "qwen4:35b-a3b", "reason": "family_alias_resolved", "recommended_downloads": []},
    ]
    ok = MagicMock()
    ok.status_code = 200
    ok.json.return_value = {"response": "ok"}
    mock_post.return_value = ok

    provider = OllamaProvider(model="qwen-latest", base_url="http://ollama.local:11434")
    first = provider.predict([{"role": "user", "content": "Plan the fix."}])
    second = provider.predict([{"role": "user", "content": "Plan the fix."}])

    assert first.model == "qwen3.5:9b"
    # The second request asks for the alias again, so a newer generation
    # installed in between is picked up.
    assert mock_resolve.call_args_list[1].args[0] == "qwen-latest"
    assert second.model == "qwen4:35b-a3b"
    assert mock_post.call_args.kwargs["json_payload"]["model"] == "qwen4:35b-a3b"


@patch("llm_providers._http_post")
@patch("llm_providers.resolve_ollama_model_for_request")
def test_ollama_provider_keeps_the_alias_through_an_ordinary_fallback(mock_resolve, mock_post):
    mock_resolve.side_effect = [
        {"selected_model": "llama3.2", "reason": "requested_model_missing", "recommended_downloads": []},
        {"selected_model": "qwen4:35b-a3b", "reason": "family_alias_resolved", "recommended_downloads": []},
    ]
    ok = MagicMock()
    ok.status_code = 200
    ok.json.return_value = {"response": "ok"}
    mock_post.return_value = ok

    provider = OllamaProvider(model="qwen-latest", base_url="http://ollama.local:11434")
    assert provider.predict([{"role": "user", "content": "hi"}]).model == "llama3.2"
    # No Qwen was ready the first time; once one is installed the alias finds it.
    assert provider.predict([{"role": "user", "content": "hi"}]).model == "qwen4:35b-a3b"
    assert [call.args[0] for call in mock_resolve.call_args_list] == ["qwen-latest", "qwen-latest"]


@patch("llm_providers.requests.post")
def test_ollama_context_window_reads_the_architecture_prefixed_key(mock_post):
    shown = MagicMock()
    shown.status_code = 200
    shown.json.return_value = {
        "parameters": "",
        "model_info": {"general.architecture": "qwen4exp", "qwen4exp.context_length": 1048576},
    }
    mock_post.return_value = shown

    provider = OllamaProvider(model="qwen4:35b-a3b", base_url="http://ollama.local:11434")
    assert provider.get_context_window() == 1048576


@patch("llm_providers.requests.post", side_effect=RuntimeError("offline"))
def test_ollama_context_window_fallback_for_qwen(_mock_post):
    provider = OllamaProvider(model="qwen4:35b-a3b", base_url="http://ollama.local:11434")
    assert provider.get_context_window() == 32768


# --- Gail ---------------------------------------------------------------------


def _enable_gail(monkeypatch):
    monkeypatch.setenv("REFINER_GAIL_ENABLED", "1")
    monkeypatch.setenv("REFINER_GAIL_BASE_URL", "https://gail.internal.example")
    monkeypatch.setenv("REFINER_GAIL_API_TOKEN", "bridge-secret")


class _FakeResponse:
    def __init__(self, payload, status_code=200):
        self.status_code = status_code
        self._payload = payload
        self.text = ""

    def json(self):
        return self._payload


def _chat_body(**gail):
    return {
        "id": "chatcmpl_req-1",
        "object": "chat.completion",
        "model": "qwen-latest",
        "choices": [{"index": 0, "message": {"role": "assistant", "content": "planned"}, "finish_reason": "stop"}],
        "usage": {"prompt_tokens": 12, "completion_tokens": 3, "total_tokens": 15},
        "gail": {
            "provider": "openai",
            "resolved_model": "qwen4:35b-a3b",
            "request_id": "req-1",
            "latency_ms": 40,
            "trace": {
                "selected": {
                    "provider": "openai",
                    "model": "qwen4:35b-a3b",
                    "specialties": ["llamacpp", "local"],
                }
            },
            **gail,
        },
    }


def test_gail_family_alias_uses_the_openai_route_without_credentials(monkeypatch):
    _enable_gail(monkeypatch)
    captured = {}
    from refiner import refiner_ai_gail

    def _fake_post(url, *, headers, json_payload, timeout, max_retries):
        captured["url"] = url
        captured["headers"] = headers
        captured["json_payload"] = json_payload
        return _FakeResponse(_chat_body())

    monkeypatch.setattr(refiner_ai_gail, "_http_post", _fake_post)

    provider = get_provider("ollama", model="qwen-latest", api_key="should-not-be-sent")
    response = provider.predict(
        [{"role": "user", "content": "Plan the fix."}],
        system="You are helpful.",
        max_tokens=256,
        reasoning_effort="low",
    )

    payload = captured["json_payload"]
    assert captured["url"] == "https://gail.internal.example/v1/chat/completions"
    assert captured["headers"]["Authorization"] == "Bearer bridge-secret"
    assert captured["headers"]["X-Request-ID"] == payload["request_id"]
    assert payload["model"] == "qwen-latest"
    assert payload["messages"][0] == {"role": "system", "content": "You are helpful."}
    assert payload["messages"][1]["content"] == "Plan the fix."
    assert payload["reasoning"] == {"effort": "low"}
    assert payload["stream"] is False
    for key in ("api_key", "access_token", "base_url", "provider"):
        assert key not in payload
    assert response.text == "planned"
    assert response.model == "qwen4:35b-a3b"
    assert response.provider == "openai"


def test_gail_family_alias_usage_is_local_and_not_chargeable(monkeypatch):
    _enable_gail(monkeypatch)
    from refiner import refiner_ai_gail
    from refiner.llm_providers import register_event_callback, unregister_event_callback

    monkeypatch.setattr(refiner_ai_gail, "_http_post", lambda *a, **k: _FakeResponse(_chat_body()))
    events = []

    def _callback(event):
        if isinstance(event, dict) and event.get("type") == "token_usage":
            events.append(event)

    provider = build_workflow_provider(
        workflow="project_solver",
        role="planner",
        preferred_provider="openai",
        preferred_model="qwen-latest",
    )
    register_event_callback(_callback)
    try:
        provider.predict([{"role": "user", "content": "Plan the fix."}])
    finally:
        unregister_event_callback(_callback)

    assert len(events) == 1
    assert events[0]["usage"]["total"] == 15
    assert events[0]["chargeable"] is False
    assert events[0]["credential_source"] == "local"


def test_gail_degraded_alias_answer_is_an_error(monkeypatch):
    _enable_gail(monkeypatch)
    from refiner import refiner_ai_gail

    body = _chat_body(resolved_model="degraded_safety", provider="gail")
    body["id"] = "chatcmpl_degraded_0001"
    monkeypatch.setattr(refiner_ai_gail, "_http_post", lambda *a, **k: _FakeResponse(body))

    provider = get_provider("ollama", model="qwen-latest")
    with pytest.raises(LLMError) as exc:
        provider.predict([{"role": "user", "content": "Plan the fix."}])
    assert "qwen-latest" in str(exc.value)


def test_qwen_picks_keep_their_model_unless_the_alias_is_enabled(monkeypatch):
    _enable_gail(monkeypatch)
    monkeypatch.delenv("REFINER_GAIL_QWEN_ALIAS", raising=False)
    assert get_provider("ollama", model="qwen2.5-coder:7b").gail_source_model == "qwen2.5-coder:7b"

    monkeypatch.setenv("REFINER_GAIL_QWEN_ALIAS", "qwen-latest")
    # Self-hosted Qwen picks become the alias: Ollama tags, and Gail's
    # llama.cpp profiles, which are OpenAI-compatible.
    assert get_provider("ollama", model="qwen2.5-coder:7b").gail_source_model == "qwen-latest"
    assert get_provider("openai", model="qwen3.5:9b").gail_source_model == "qwen-latest"
    workflow = build_workflow_provider(
        workflow="project_solver",
        role="planner",
        preferred_provider="openai",
        preferred_model="qwen3.5:9b",
    )
    assert workflow.gail_source_model == "qwen-latest"
    # Hosted Qwen and other families keep their exact model.
    hosted = get_provider("nvidia", model="qwen/qwen3-235b-a22b", base_url="https://integrate.api.nvidia.com/v1")
    assert hosted.gail_source_model == "qwen/qwen3-235b-a22b"
    assert get_provider("ollama", model="llama3.2").gail_source_model == "llama3.2"
    assert get_provider("openai", model="gpt-4o-mini").gail_source_model == "gpt-4o-mini"

    # An unknown alias value leaves models unchanged.
    monkeypatch.setenv("REFINER_GAIL_QWEN_ALIAS", "qwen")
    assert get_provider("ollama", model="qwen2.5-coder:7b").gail_source_model == "qwen2.5-coder:7b"
