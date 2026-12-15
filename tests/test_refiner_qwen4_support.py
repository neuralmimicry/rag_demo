"""Qwen4 (qwen4:35b-a3b, a mixture-of-experts model) in Refiner.

Covers model-name parsing, capability hints, the Ollama inventory and
fallback, the `qwen-latest` family alias on both the direct Ollama path and
the Gail path (including Gail's fallback when it cannot serve the alias),
the LocalDraft provider that uses the alias, and Ollama's
architecture-prefixed context length.
"""

import json
import time
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from refiner.llm_providers import LLMError, OllamaProvider, get_provider
from refiner.refiner_ai_model_inventory import (
    _DEFAULT_MODEL_HINTS,
    QWEN4_MODEL,
    _active_parameter_billions_from_model_name,
    _infer_capabilities_from_model_name,
    _parameter_billions_from_model_name,
    configured_candidate_models,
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


def _degraded_body():
    body = _chat_body(resolved_model="degraded_safety", provider="gail")
    body["id"] = "chatcmpl_degraded_0001"
    return body


@pytest.fixture(autouse=True)
def _no_held_back_aliases():
    from refiner import refiner_ai_gail

    refiner_ai_gail._GAIL_ALIAS_HELD_BACK_UNTIL.clear()
    yield
    refiner_ai_gail._GAIL_ALIAS_HELD_BACK_UNTIL.clear()


def _route_gail(monkeypatch, alias_answer):
    """Fake Gail: the alias route gives ``alias_answer``, /v1/llm/* a normal answer."""
    from refiner import refiner_ai_gail

    calls = []

    def _fake_post(url, *, headers, json_payload, timeout, max_retries):
        calls.append((url.rsplit("/v1/", 1)[-1], json_payload))
        if url.endswith("/v1/chat/completions"):
            if isinstance(alias_answer, Exception):
                raise alias_answer
            return alias_answer
        return _FakeResponse({"text": "drafted", "provider": "ollama", "model": "qwen2.5-coder:7b", "latency_ms": 30})

    monkeypatch.setattr(refiner_ai_gail, "_http_post", _fake_post)
    return calls


def test_gail_degraded_alias_answer_without_a_safe_replacement_is_an_error(monkeypatch):
    _enable_gail(monkeypatch)
    calls = _route_gail(monkeypatch, _FakeResponse(_degraded_body()))

    # Without a model, Gail's "openai" provider could pick a hosted,
    # chargeable model, so there is no fallback.
    provider = get_provider("openai", model="qwen-latest")
    with pytest.raises(LLMError) as exc:
        provider.predict([{"role": "user", "content": "Plan the fix."}])
    assert "qwen-latest" in str(exc.value)
    assert [route for route, _ in calls] == ["chat/completions"]


@pytest.mark.parametrize(
    "alias_answer",
    [
        _FakeResponse(_degraded_body()),
        _FakeResponse({"error": "unknown model qwen-latest"}, status_code=400),
    ],
    ids=["degraded", "unknown-model"],
)
def test_gail_unserved_alias_falls_back_to_gails_own_ollama_model(monkeypatch, alias_answer):
    """LocalDraft through Gail keeps working while Gail cannot resolve qwen-latest."""
    _enable_gail(monkeypatch)
    calls = _route_gail(monkeypatch, alias_answer)

    provider = get_provider("ollama", model="qwen-latest")
    response = provider.predict([{"role": "user", "content": "Draft it."}])

    assert response.text == "drafted"
    assert [route for route, _ in calls] == ["chat/completions", "llm/complete"]
    fallback = calls[1][1]
    assert fallback["preferred_provider"] == "ollama"
    # No model: Gail uses its default for its self-hosted Ollama.
    assert fallback["preferred_model"] is None
    # The alias stays the provider's model, so it is asked for again later.
    assert provider.gail_source_model == "qwen-latest"


def test_gail_unserved_alias_is_held_back_then_retried(monkeypatch):
    _enable_gail(monkeypatch)
    from refiner import refiner_ai_gail

    now = [1000.0]
    monkeypatch.setattr(refiner_ai_gail, "_monotonic", lambda: now[0])
    monkeypatch.setenv("REFINER_GAIL_ALIAS_RETRY_SECONDS", "300")
    calls = _route_gail(monkeypatch, _FakeResponse(_degraded_body()))
    provider = get_provider("ollama", model="qwen-latest")

    provider.predict([{"role": "user", "content": "one"}])
    now[0] += 299
    provider.predict([{"role": "user", "content": "two"}])
    now[0] += 2
    provider.predict([{"role": "user", "content": "three"}])

    assert [route for route, _ in calls] == [
        "chat/completions",
        "llm/complete",
        # Held back: straight to Gail's ordinary route.
        "llm/complete",
        # The window is over: the alias is tried again.
        "chat/completions",
        "llm/complete",
    ]


def test_gail_unserved_alias_falls_back_to_the_model_it_replaced(monkeypatch):
    _enable_gail(monkeypatch)
    monkeypatch.setenv("REFINER_GAIL_QWEN_ALIAS", "qwen-latest")
    calls = _route_gail(monkeypatch, _FakeResponse({"error": "no healthy endpoint"}, status_code=503))

    provider = build_workflow_provider(
        workflow="project_solver",
        role="planner",
        preferred_provider="openai",
        preferred_model="qwen3.5:9b",
    )
    assert provider.gail_source_model == "qwen-latest"
    provider.predict([{"role": "user", "content": "Plan the fix."}])

    assert [route for route, _ in calls] == ["chat/completions", "llm/complete"]
    assert calls[1][1]["preferred_provider"] == "openai"
    assert calls[1][1]["preferred_model"] == "qwen3.5:9b"


def test_gail_alias_timeout_is_not_treated_as_an_unserved_alias(monkeypatch):
    _enable_gail(monkeypatch)
    calls = _route_gail(monkeypatch, LLMError("HTTP POST failed after 1 attempts: read timed out"))

    provider = get_provider("ollama", model="qwen-latest")
    with pytest.raises(LLMError) as exc:
        provider.predict([{"role": "user", "content": "Plan the fix."}])
    assert "timed out" in str(exc.value)
    # Gail did not answer, so the ordinary route is not tried on top.
    assert [route for route, _ in calls] == ["chat/completions"]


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


# --- LocalDraft follows the newest installed Qwen -------------------------------

REPO_CONFIG = Path(__file__).resolve().parents[1] / "config.json"


def _local_draft_spec():
    cfg = json.loads(REPO_CONFIG.read_text(encoding="utf-8"))
    specs = list(cfg.get("llm_providers") or []) + list((cfg.get("ai_orchestration") or {}).get("providers") or [])
    return next(spec for spec in specs if spec.get("name") == "LocalDraft")


def test_local_draft_asks_for_the_newest_installed_qwen():
    spec = _local_draft_spec()
    assert spec["provider"] == "ollama"
    assert spec["model"] == "qwen-latest"


def test_a_configured_alias_is_listed_as_qwen4_not_as_a_model(monkeypatch, tmp_path):
    config = tmp_path / "config.json"
    config.write_text(
        json.dumps({"ai_orchestration": {"providers": [_local_draft_spec()]}}),
        encoding="utf-8",
    )
    for key in ("OLLAMA_MODEL", "OLLAMA_DEFAULT_MODEL", "SOLVER_OLLAMA_MODEL"):
        monkeypatch.delenv(key, raising=False)

    assert [entry["model"] for entry in configured_candidate_models(str(config))] == [QWEN4_MODEL]
    monkeypatch.setenv("OLLAMA_MODEL", "qwen-latest")
    assert [entry["model"] for entry in configured_candidate_models(str(config))] == [QWEN4_MODEL, QWEN4_MODEL]


def _installed(model, size_bytes, parameter_billions, capabilities):
    return {
        "model": model,
        "installed": True,
        "aliases": [model],
        "size_bytes": size_bytes,
        "parameter_billions": parameter_billions,
        "capabilities": capabilities,
    }


def test_local_draft_works_before_qwen4_and_moves_to_it_once_installed(monkeypatch, tmp_path):
    from refiner.refiner_ai_model_inventory import build_model_inventory_snapshot

    config = tmp_path / "config.json"
    config.write_text(
        json.dumps({"ai_orchestration": {"enabled": True, "providers": [_local_draft_spec()]}}),
        encoding="utf-8",
    )
    for key in ("OLLAMA_MODEL", "OLLAMA_DEFAULT_MODEL", "SOLVER_OLLAMA_MODEL"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("REFINER_AI_MODEL_INVENTORY_PATH", str(tmp_path / "inventory.json"))
    monkeypatch.setattr(
        "refiner_ai_model_inventory.host_resource_snapshot",
        lambda _path=None: {
            "memory": {"total_bytes": 64 * 1024 ** 3, "available_bytes": 56 * 1024 ** 3, "budget_bytes": 48 * 1024 ** 3},
            "disk": {"path": str(tmp_path), "total_bytes": 500 * 1024 ** 3, "free_bytes": 200 * 1024 ** 3, "budget_bytes": 150 * 1024 ** 3},
            "gpu": {"available": False, "total_bytes": None, "free_bytes": None, "device_count": 0, "probed": False},
        },
    )
    # Every request sees a fresh inventory, as after a poll.
    monkeypatch.setattr("refiner_ai_model_inventory._snapshot_stale", lambda _snapshot, _poll: True)
    installed = [_installed("qwen2.5-coder:7b", 4_700_000_000, 7.0, ["chat", "reasoning", "code"])]
    monkeypatch.setattr(
        "refiner_ai_model_inventory.fetch_ollama_tags",
        lambda _base_url, timeout=None: {"ok": True, "status_code": 200, "latency_ms": 5, "message": "ok", "models": list(installed)},
    )

    def _resolve():
        return resolve_ollama_model_for_request(
            "qwen-latest",
            prompt_text="Draft the change.",
            config_path=str(config),
            base_url="http://ollama.local:11434",
        )

    # Before Qwen4 is installed: the newest installed Qwen serves, and Qwen4
    # is the download candidate. The alias is not listed as a model.
    snapshot = build_model_inventory_snapshot(str(config), base_url="http://ollama.local:11434")
    models = {entry["model"]: entry for entry in snapshot["models"]}
    assert "qwen-latest" not in models and "qwen-latest:latest" not in models
    assert models[QWEN4_MODEL]["download_recommended"] is True
    # Listed for LocalDraft (the alias) as well as for the default hints.
    assert "ai_orchestration" in models[QWEN4_MODEL]["sources"]
    before = _resolve()
    assert before["selected_model"] == "qwen2.5-coder:7b"
    assert before["reason"] == "family_alias_resolved"

    # Once Qwen4 is installed, the same alias moves to it.
    installed.append(_installed(QWEN4_MODEL, 32_897_838_496, 35.0, ["chat", "reasoning", "code"]))
    after = _resolve()
    assert after["selected_model"] == QWEN4_MODEL
    assert after["reason"] == "family_alias_resolved"
