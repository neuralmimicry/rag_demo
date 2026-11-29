"""Refiner retries Gail's fast adaptive-backoff 503, and nothing else.

Production keeps ``REFINER_GAIL_MAX_RETRIES=0`` because Gail owns provider
fallback and a replayed request can cost a full 900 s candidate budget.  Gail
returns "all suitable providers are currently in adaptive backoff" before it
dispatches to any provider, so project_solver's recovery-planning call (and
every other Gail call) may wait out that window and ask again, within bounds.
"""

import pytest
import requests
from requests.structures import CaseInsensitiveDict

from refiner import refiner_ai_gail
from refiner.llm_providers import LLMError, LLMQuotaError, _http_post


ADAPTIVE_BACKOFF_BODY = {
    "error": "upstream_error",
    "message": (
        "all suitable providers are currently in adaptive backoff; "
        "retry after the recorded mitigation window"
    ),
    "provider": "gail",
    "quota": False,
    "timeout": False,
}

SUCCESS_BODY = {
    "text": '{"summary": "retry the command", "plan": []}',
    "provider": "openai",
    "model": "qwen3.5:9b",
    "latency_ms": 900,
}


class _Response:
    def __init__(self, payload, status_code=200, headers=None):
        self._payload = payload
        self.status_code = status_code
        self.headers = CaseInsensitiveDict(headers or {})
        self.text = str(payload)[:500]

    def json(self):
        return self._payload


class _Clock:
    def __init__(self):
        self.now = 1000.0
        self.sleeps = []

    def monotonic(self):
        return self.now

    def sleep(self, seconds):
        self.sleeps.append(seconds)
        self.now += seconds


def _backoff_error(response):
    error = LLMError(f"HTTP POST failed after 1 attempts, status 503: {response.text[:200]}")
    error.status_code = response.status_code
    error.response = response
    return error


def _install(monkeypatch, outcomes, *, response_seconds=0.2):
    """Replace Gail's HTTP POST with scripted outcomes and a fake clock.

    Each outcome is a response (returned, as ``_http_post`` does for success),
    or a 503 response that ``_http_post`` raises as LLMError, the way it does
    in production with ``max_retries=0``.
    """
    monkeypatch.setenv("REFINER_GAIL_ENABLED", "1")
    monkeypatch.setenv("REFINER_GAIL_BASE_URL", "https://gail.internal.example")
    monkeypatch.setenv("REFINER_GAIL_API_TOKEN", "bridge-secret")
    monkeypatch.delenv("REFINER_GAIL_MAX_RETRIES", raising=False)
    for name in (
        "REFINER_GAIL_BACKOFF_RETRY_ATTEMPTS",
        "REFINER_GAIL_BACKOFF_RETRY_BASE_SECONDS",
        "REFINER_GAIL_BACKOFF_RETRY_MAX_DELAY_SECONDS",
        "REFINER_GAIL_BACKOFF_RETRY_MAX_TOTAL_SECONDS",
        "REFINER_GAIL_BACKOFF_RETRY_MAX_RESPONSE_SECONDS",
    ):
        monkeypatch.delenv(name, raising=False)
    clock = _Clock()
    monkeypatch.setattr(refiner_ai_gail, "_monotonic", clock.monotonic)
    monkeypatch.setattr(refiner_ai_gail, "_backoff_sleep", clock.sleep)
    # Remove jitter so the schedule is exact.
    monkeypatch.setattr(refiner_ai_gail.random, "uniform", lambda low, high: 0.0)
    remaining = list(outcomes)
    calls = []

    def _fake_post(url, *, headers, json_payload, timeout=None, session=None, max_retries=None):
        calls.append({"url": url, "payload": json_payload, "max_retries": max_retries, "timeout": timeout})
        outcome = remaining.pop(0)
        seconds = response_seconds(len(calls)) if callable(response_seconds) else response_seconds
        clock.now += seconds
        if isinstance(outcome, Exception):
            raise outcome
        if outcome.status_code == 503:
            raise _backoff_error(outcome)
        return outcome

    monkeypatch.setattr(refiner_ai_gail, "_http_post", _fake_post)
    return clock, calls


def _solver_reviewer():
    # The provider project_solver hands to _plan_recovery_steps.
    return refiner_ai_gail.GailProvider(mode="workflow", workflow="project_solver", role="reviewer")


def _predict(provider):
    return provider.predict(
        [{"role": "user", "content": "Command failures: ... Respond with JSON only."}],
        system="You are a senior engineer debugging failed shell commands.",
        max_tokens=2048,
        timeout=1200,
    )


def test_adaptive_backoff_503_is_retried_until_gail_dispatches(monkeypatch):
    clock, calls = _install(
        monkeypatch,
        [
            _Response(ADAPTIVE_BACKOFF_BODY, status_code=503),
            _Response(ADAPTIVE_BACKOFF_BODY, status_code=503),
            _Response(SUCCESS_BODY),
        ],
    )

    response = _predict(_solver_reviewer())

    assert response.text == SUCCESS_BODY["text"]
    assert len(calls) == 3
    assert clock.sleeps == [15.0, 30.0]
    # Gail still owns provider fallback: Refiner never adds its own replay.
    assert {call["max_retries"] for call in calls} == {0}
    assert {call["payload"]["workflow"] for call in calls} == {"project_solver"}
    assert {call["payload"]["role"] for call in calls} == {"reviewer"}
    # One logical request: the retry reuses Gail's request id.
    assert len({call["payload"]["request_id"] for call in calls}) == 1


def test_retries_are_bounded_by_attempts_and_the_original_error_surfaces(monkeypatch):
    clock, calls = _install(monkeypatch, [_Response(ADAPTIVE_BACKOFF_BODY, status_code=503)] * 10)

    with pytest.raises(LLMError) as excinfo:
        _predict(_solver_reviewer())

    assert "adaptive backoff" in str(excinfo.value)
    assert len(calls) == 5  # first attempt + 4 retries
    assert clock.sleeps == [15.0, 30.0, 60.0, 60.0]
    assert sum(clock.sleeps) <= 180.0


def test_total_wait_is_capped(monkeypatch):
    clock, calls = _install(monkeypatch, [_Response(ADAPTIVE_BACKOFF_BODY, status_code=503)] * 10)
    monkeypatch.setenv("REFINER_GAIL_BACKOFF_RETRY_ATTEMPTS", "10")
    monkeypatch.setenv("REFINER_GAIL_BACKOFF_RETRY_MAX_TOTAL_SECONDS", "50")

    with pytest.raises(LLMError):
        _predict(_solver_reviewer())

    # 15 + 30 = 45; the third wait is cut to the 5 s that remain.
    assert clock.sleeps == [15.0, 30.0, 5.0]
    assert len(calls) == 4


def test_slow_adaptive_backoff_response_is_never_replayed(monkeypatch):
    clock, calls = _install(
        monkeypatch,
        [_Response(ADAPTIVE_BACKOFF_BODY, status_code=503), _Response(SUCCESS_BODY)],
        response_seconds=900.0,
    )

    with pytest.raises(LLMError, match="adaptive backoff"):
        _predict(_solver_reviewer())

    assert len(calls) == 1
    assert clock.sleeps == []


def test_fast_response_threshold_is_configurable(monkeypatch):
    clock, calls = _install(
        monkeypatch,
        [_Response(ADAPTIVE_BACKOFF_BODY, status_code=503), _Response(SUCCESS_BODY)],
        response_seconds=31.0,
    )
    monkeypatch.setenv("REFINER_GAIL_BACKOFF_RETRY_MAX_RESPONSE_SECONDS", "30")

    with pytest.raises(LLMError):
        _predict(_solver_reviewer())

    assert len(calls) == 1


@pytest.mark.parametrize(
    "status_code,body",
    [
        # Other Gail 503s (for example a saturated workload pool) are not retried.
        (503, {"error": "upstream_error", "message": "solver workload pool is saturated; retry after 500ms", "provider": "gail"}),
        # Same wording on a different status is not Gail's fast-fail.
        (502, dict(ADAPTIVE_BACKOFF_BODY)),
        # A timeout or quota failure is never replayed.
        (503, dict(ADAPTIVE_BACKOFF_BODY, timeout=True)),
        (503, dict(ADAPTIVE_BACKOFF_BODY, error="request_error")),
        (504, {"error": "upstream_error", "message": "candidate timed out", "provider": "gail", "timeout": True}),
    ],
)
def test_other_failures_are_not_retried(monkeypatch, status_code, body):
    response = _Response(body, status_code=status_code)
    clock, calls = _install(monkeypatch, [_backoff_error(response), _Response(SUCCESS_BODY)])

    with pytest.raises(LLMError):
        _predict(_solver_reviewer())

    assert len(calls) == 1
    assert clock.sleeps == []


def test_transport_errors_are_not_retried(monkeypatch):
    clock, calls = _install(
        monkeypatch,
        [
            LLMError("HTTP POST failed after 1 attempts: ('Connection aborted.', RemoteDisconnected())"),
            _Response(SUCCESS_BODY),
        ],
    )

    with pytest.raises(LLMError, match="Connection aborted"):
        _predict(_solver_reviewer())

    assert len(calls) == 1


def test_retry_after_header_is_honoured(monkeypatch):
    clock, calls = _install(
        monkeypatch,
        [
            _Response(ADAPTIVE_BACKOFF_BODY, status_code=503, headers={"Retry-After": "7"}),
            _Response(SUCCESS_BODY),
        ],
    )

    _predict(_solver_reviewer())

    assert clock.sleeps == [7.0]


def test_mitigation_window_in_body_is_honoured(monkeypatch):
    clock, calls = _install(
        monkeypatch,
        [
            _Response(dict(ADAPTIVE_BACKOFF_BODY, retry_after_ms=42_000), status_code=503),
            _Response(SUCCESS_BODY),
        ],
    )

    _predict(_solver_reviewer())

    assert clock.sleeps == [42.0]


def test_window_longer_than_the_remaining_budget_stops_retrying(monkeypatch):
    clock, calls = _install(
        monkeypatch,
        [
            _Response(ADAPTIVE_BACKOFF_BODY, status_code=503, headers={"Retry-After": "600"}),
            _Response(SUCCESS_BODY),
        ],
    )

    with pytest.raises(LLMError):
        _predict(_solver_reviewer())

    assert len(calls) == 1
    assert clock.sleeps == []


def test_retry_can_be_disabled(monkeypatch):
    clock, calls = _install(
        monkeypatch,
        [_Response(ADAPTIVE_BACKOFF_BODY, status_code=503), _Response(SUCCESS_BODY)],
    )
    monkeypatch.setenv("REFINER_GAIL_BACKOFF_RETRY_ATTEMPTS", "0")

    with pytest.raises(LLMError, match="adaptive backoff"):
        _predict(_solver_reviewer())

    assert len(calls) == 1


def test_direct_complete_path_also_retries(monkeypatch):
    clock, calls = _install(
        monkeypatch,
        [_Response(ADAPTIVE_BACKOFF_BODY, status_code=503), _Response(SUCCESS_BODY)],
    )
    monkeypatch.setenv("REFINER_GAIL_ROUTE_DIRECT_REQUESTS", "0")
    provider = refiner_ai_gail.GailProvider(mode="direct", direct_provider="openai", direct_model="qwen3.5:9b")

    _predict(provider)

    assert [call["url"].rsplit("/", 1)[-1] for call in calls] == ["direct-complete", "direct-complete"]
    assert clock.sleeps == [15.0]


class _Session:
    def __init__(self, response):
        self.response = response
        self.calls = 0

    def post(self, url, headers=None, data=None, timeout=None):
        self.calls += 1
        return self.response


def test_http_post_keeps_the_final_response_on_the_error():
    response = _Response(ADAPTIVE_BACKOFF_BODY, status_code=503)
    session = _Session(response)

    with pytest.raises(LLMError) as excinfo:
        _http_post(
            "https://gail.internal.example/v1/llm/complete",
            headers={},
            json_payload={},
            session=session,
            max_retries=0,
        )

    assert session.calls == 1
    assert excinfo.value.status_code == 503
    assert excinfo.value.response is response
    assert "adaptive backoff" in str(excinfo.value)


def test_http_post_quota_error_keeps_the_final_response():
    response = _Response({"error": "rate_limit"}, status_code=429)

    with pytest.raises(LLMQuotaError) as excinfo:
        _http_post(
            "https://gail.internal.example/v1/llm/complete",
            headers={},
            json_payload={},
            session=_Session(response),
            max_retries=0,
        )

    assert excinfo.value.status_code == 429
    assert excinfo.value.response is response


def test_http_post_transport_error_has_no_response():
    class _BrokenSession:
        def post(self, *args, **kwargs):
            raise requests.exceptions.ConnectionError("Connection aborted.")

    with pytest.raises(LLMError) as excinfo:
        _http_post(
            "https://gail.internal.example/v1/llm/complete",
            headers={},
            json_payload={},
            session=_BrokenSession(),
            max_retries=0,
        )

    assert getattr(excinfo.value, "response", None) is None
