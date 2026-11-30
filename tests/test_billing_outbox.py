"""REFINER-G06: failed Billing writes are kept durably and replayed.

Before the fix a failed Billing call logged a warning, wrote the local ledger
and was never sent to Billing again.
"""

import json
import os
from types import SimpleNamespace

import flask
import pytest

from refiner.runtime.billing_outbox import (
    KIND_PAYMENT_CAPTURE,
    KIND_TOKEN_EVENT,
    BillingOutbox,
    is_duplicate_error,
)

HAS_REAL_FLASK = hasattr(flask.Flask, "test_client")
if HAS_REAL_FLASK:
    from refiner import refiner_web  # noqa: E402


class _Clock:
    def __init__(self, now=1000.0):
        self.now = now

    def __call__(self):
        return self.now


# -- outbox unit tests -----------------------------------------------------------


def test_enqueue_is_durable_and_idempotent(tmp_path):
    outbox = BillingOutbox(str(tmp_path))
    assert outbox.enqueue(KIND_TOKEN_EVENT, "req-1", {"delta": -5}) is True
    assert outbox.enqueue(KIND_TOKEN_EVENT, "req-1", {"delta": -5}) is False
    files = os.listdir(tmp_path / "pending")
    assert len(files) == 1
    record = json.loads((tmp_path / "pending" / files[0]).read_text())
    assert record["key"] == "req-1" and record["args"] == {"delta": -5}
    assert os.listdir(tmp_path / "tmp") == []
    # A new process (another replica, or a restart) sees the same backlog.
    assert BillingOutbox(str(tmp_path)).stats()["pending"] == 1


def test_replay_delivers_in_order_and_removes_events(tmp_path):
    clock = _Clock()
    outbox = BillingOutbox(str(tmp_path), clock=clock)
    outbox.enqueue(KIND_TOKEN_EVENT, "a", {"n": 1})
    clock.now += 1
    outbox.enqueue(KIND_PAYMENT_CAPTURE, "b", {"n": 2})
    seen = []
    result = outbox.replay(lambda kind, args: seen.append((kind, args["n"])))
    assert seen == [(KIND_TOKEN_EVENT, 1), (KIND_PAYMENT_CAPTURE, 2)]
    assert result["delivered"] == 2
    assert outbox.stats()["pending"] == 0
    assert outbox.stats()["delivered_total"] == 2


def test_failed_replay_backs_off_and_keeps_the_event(tmp_path):
    clock = _Clock()
    outbox = BillingOutbox(str(tmp_path), base_backoff_sec=30, max_backoff_sec=100, clock=clock)
    outbox.enqueue(KIND_TOKEN_EVENT, "a", {})

    def down(kind, args):
        raise ConnectionError("billing unreachable")

    assert outbox.replay(down)["failed"] == 1
    assert outbox.replay(down) == {"delivered": 0, "duplicate": 0, "failed": 0, "skipped": 0}  # backing off
    clock.now += 31
    assert outbox.replay(down)["failed"] == 1  # second attempt
    clock.now += 59
    assert outbox.replay(down)["failed"] == 0  # next delay is 60 s
    clock.now += 2
    assert outbox.replay(lambda k, a: None)["delivered"] == 1
    stats = outbox.stats()
    assert stats["pending"] == 0 and stats["failed_attempts_total"] == 2


def test_already_processed_request_counts_as_delivered(tmp_path):
    outbox = BillingOutbox(str(tmp_path))
    outbox.enqueue(KIND_TOKEN_EVENT, "a", {})

    def dup(kind, args):
        raise RuntimeError("chain error: request_id 'refiner:a' already processed")

    assert is_duplicate_error(RuntimeError("request_id 'x' already processed"))
    assert outbox.replay(dup)["duplicate"] == 1
    assert outbox.stats()["pending"] == 0


def test_a_claimed_event_is_not_delivered_twice_and_stale_claims_return(tmp_path):
    clock = _Clock()
    first = BillingOutbox(str(tmp_path), claim_ttl_sec=60, clock=clock)
    second = BillingOutbox(str(tmp_path), claim_ttl_sec=60, clock=clock)
    first.enqueue(KIND_TOKEN_EVENT, "a", {})
    deliveries = []

    def slow(kind, args):
        # While the first replica is delivering, a second one runs.
        deliveries.append("first")
        assert second.replay(lambda k, a: deliveries.append("second"))["delivered"] == 0

    first.replay(slow)
    assert deliveries == ["first"]
    # A replica that died mid-delivery leaves a claim; it is retried after the TTL.
    first.enqueue(KIND_TOKEN_EVENT, "b", {})
    name = os.listdir(tmp_path / "pending")[0]
    os.rename(tmp_path / "pending" / name, tmp_path / "inflight" / name)
    os.utime(tmp_path / "inflight" / name, (clock.now, clock.now))
    assert second.replay(lambda k, a: None)["delivered"] == 0
    clock.now += 61
    assert second.replay(lambda k, a: None)["delivered"] == 1


# -- Refiner integration -----------------------------------------------------------

requires_flask = pytest.mark.skipif(not HAS_REAL_FLASK, reason="Flask integration tests require a real Flask runtime")


@pytest.fixture
def billing_down(tmp_path, monkeypatch):
    calls = []

    class _Billing:
        base_url = "http://billing.internal"
        healthy = False

        def apply_token(self, scope, account_id, **kwargs):
            calls.append(("apply_token", scope, account_id, kwargs))
            if not self.healthy:
                raise ConnectionError("billing unreachable")
            return {"entry": {"type": kwargs["entry_type"], "delta": kwargs["delta"]}}

        def capture_payment(self, user, **kwargs):
            calls.append(("capture_payment", user, kwargs))
            if not self.healthy:
                raise ConnectionError("billing unreachable")
            return {"entry": {"type": "topup", "delta": kwargs["tokens"]}}

    billing = _Billing()
    outbox = BillingOutbox(str(tmp_path / "outbox"))
    local = []
    ledger = SimpleNamespace(record=lambda *args, **kwargs: local.append((args, kwargs)) or {"local": True, "meta": args[3]})
    monkeypatch.setattr(refiner_web, "BILLING_SERVICE", billing)
    monkeypatch.setattr(refiner_web, "BILLING_OUTBOX", outbox)
    monkeypatch.setattr(refiner_web, "CENTRAL_STORE", None)
    monkeypatch.setattr(refiner_web, "token_ledger", ledger)
    monkeypatch.setattr(refiner_web, "team_token_ledger", ledger)
    monkeypatch.setattr(refiner_web, "_chain_enabled", lambda: False)
    monkeypatch.setattr(refiner_web, "_run_external_call", lambda _name, func, *args, **kwargs: func(*args, **{k: v for k, v in kwargs.items() if k != "timeout"}))
    return SimpleNamespace(billing=billing, outbox=outbox, calls=calls, local=local)


@requires_flask
def test_failed_debit_is_queued_and_replayed_with_the_same_request_id(billing_down):
    entry = refiner_web._record_token_event("user", "alice", "debit", -42, {"job_id": "j1"}, request_id="job-debit:j1")
    assert entry["local"] is True  # the caller is not blocked
    assert billing_down.outbox.stats()["pending"] == 1
    billing_down.billing.healthy = True
    result = refiner_web._replay_billing_outbox()
    assert result["delivered"] == 1
    replayed = billing_down.calls[-1]
    assert replayed[0] == "apply_token"
    assert replayed[3]["request_id"] == "job-debit:j1"
    assert replayed[3]["delta"] == -42
    assert replayed[3]["meta"]["billing_replay"] is True
    assert billing_down.outbox.stats()["pending"] == 0


@requires_flask
def test_event_without_request_id_gets_one_before_the_first_attempt(billing_down):
    refiner_web._record_token_event("team", "t1", "grant", 10, {})
    first_attempt = billing_down.calls[0][3]["request_id"]
    assert first_attempt and first_attempt.startswith("refiner-token:")
    billing_down.billing.healthy = True
    refiner_web._replay_billing_outbox()
    assert billing_down.calls[-1][3]["request_id"] == first_attempt


@requires_flask
def test_failed_payment_capture_is_queued_and_replayed(billing_down):
    refiner_web._capture_payment_event("alice", 500, {"payment_id": "pi_1", "amount_minor": 999, "currency": "GBP"}, request_id="pay:pi_1")
    assert billing_down.outbox.stats()["pending"] == 1
    billing_down.billing.healthy = True
    assert refiner_web._replay_billing_outbox()["delivered"] == 1
    kind, user, kwargs = billing_down.calls[-1]
    assert (kind, user, kwargs["tokens"], kwargs["payment_id"], kwargs["request_id"]) == ("capture_payment", "alice", 500, "pi_1", "pay:pi_1")


@requires_flask
def test_successful_billing_call_queues_nothing(billing_down):
    billing_down.billing.healthy = True
    refiner_web._record_token_event("user", "alice", "debit", -1, {}, request_id="r")
    assert billing_down.outbox.stats()["pending"] == 0
    assert billing_down.local == []


@requires_flask
def test_outbox_backlog_is_exported_as_metrics(billing_down):
    if not refiner_web.METRICS_ENABLED:
        pytest.skip("prometheus_client not installed")
    refiner_web._record_token_event("user", "alice", "debit", -1, {}, request_id="metrics-1")
    with refiner_web.app.test_client() as client:
        body = client.get(refiner_web.METRICS_PATH).get_data(as_text=True)
    assert "refiner_billing_outbox_pending 1.0" in body
    assert 'refiner_billing_outbox_enqueued_total{kind="token_event"}' in body
