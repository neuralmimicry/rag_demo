"""Waiting Billing events are signed and checked before they are sent."""

import json
import logging
import os
import subprocess
import sys
from pathlib import Path

import flask
import pytest

from refiner.runtime import billing_outbox
from refiner.runtime.billing_outbox import KIND_PAYMENT_CAPTURE, KIND_TOKEN_EVENT, BillingOutbox
from refiner.runtime.job_policy import sign_record

KEY = "unit-test-session-key"
ROOT = Path(__file__).resolve().parents[1]
DEBIT = {
    "scope": "user",
    "account_id": "alice",
    "entry_type": "debit",
    "delta": -5,
    "request_id": "job-debit:j1:user",
    "meta": {"job_id": "j1", "ratio": 0.1, "name": "Zoë", "steps": {7: "seven", 10: "ten"}, "none": None},
}


class _Clock:
    now = 1000.0

    def __call__(self):
        return self.now


@pytest.fixture
def outbox(tmp_path):
    return BillingOutbox(str(tmp_path), secret=KEY, clock=_Clock())


def _replay(outbox):
    sent = []
    return sent, outbox.replay(lambda kind, args: sent.append((kind, args)))


def _only_file(outbox, folder="pending"):
    (name,) = os.listdir(os.path.join(outbox.root, folder))
    return Path(outbox.root, folder, name)


def _plant(outbox, name, content, folder="pending"):
    path = Path(outbox.root, folder, name)
    path.parent.mkdir(parents=True, exist_ok=True)
    if not isinstance(content, (str, bytes)):
        content = json.dumps(content)
    path.write_bytes(content if isinstance(content, bytes) else content.encode("utf-8"))
    return path


def _record(**changes):
    record = {"version": 1, "kind": KIND_TOKEN_EVENT, "key": "k", "args": dict(DEBIT, delta=-999)}
    return {**record, "created_at": 0, "attempts": 0, "next_attempt_at": 0, "last_error": "", **changes}


def test_an_event_of_the_server_is_sent_also_after_a_restart(outbox, caplog):
    assert outbox.enqueue(KIND_TOKEN_EVENT, "job-debit:j1:user", DEBIT) is True
    assert outbox.enqueue(KIND_TOKEN_EVENT, "job-debit:j1:user", DEBIT) is False
    sent, result = _replay(BillingOutbox(outbox.root, secret=KEY.encode(), clock=_Clock()))
    assert result == {"delivered": 1, "duplicate": 0, "failed": 0, "skipped": 0, "refused": 0}
    assert sent == [(KIND_TOKEN_EVENT, json.loads(json.dumps(DEBIT)))]
    assert caplog.records == []


def test_a_retried_event_is_signed_again(outbox):
    outbox.enqueue(KIND_TOKEN_EVENT, "a", DEBIT)

    def down(kind, args):
        raise ConnectionError("down")

    assert outbox.replay(down)["failed"] == 1
    assert json.loads(_only_file(outbox).read_text())["attempts"] == 1
    outbox._clock.now += 31
    sent, result = _replay(outbox)
    assert result["delivered"] == 1 and len(sent) == 1


def test_a_file_without_a_signature_is_set_aside_and_reported_once(outbox, caplog):
    grant = _plant(outbox, "one.json", _record(args=dict(DEBIT, entry_type="grant")))
    _plant(outbox, "two.json", _record(args=dict(DEBIT, entry_type="grant")))
    _plant(outbox, "three.json", _record(kind=KIND_PAYMENT_CAPTURE))
    _plant(outbox, "four.json", _record(args={"entry_type": "made-up\nline", "delta": 1}, signature="ab" * 32))
    content = grant.read_text()
    outbox.enqueue(KIND_TOKEN_EVENT, "real", DEBIT)
    assert outbox.stats()["pending"] == 5 and outbox.stats()["refused"] == 0  # looking moves nothing
    with caplog.at_level(logging.INFO):
        sent, result = _replay(outbox)
    assert [args["account_id"] for _kind, args in sent] == ["alice"]
    assert result["delivered"] == 1 and result["refused"] == 4
    (line,) = [record for record in caplog.records if record.levelno >= logging.ERROR]
    assert line.getMessage().endswith(
        ": 2 x grant, no valid signature; 1 x other, no valid signature; 1 x payment_capture, no valid signature"
    )
    assert "made-up" not in caplog.text and "alice" not in caplog.text
    stats = outbox.stats()
    assert (stats["pending"], stats["inflight"], stats["refused"], stats["refused_total"]) == (0, 0, 4, 4)
    kept = [path for path in Path(outbox.refused_dir).iterdir() if path.name.startswith("one.json.")]
    assert [path.read_text() for path in kept] == [content]
    caplog.clear()
    assert _replay(outbox) == ([], {"delivered": 0, "duplicate": 0, "failed": 0, "skipped": 0, "refused": 0})
    assert caplog.records == []


@pytest.mark.parametrize(
    "change",
    [
        {"kind": KIND_PAYMENT_CAPTURE},
        {"key": "other"},
        {"created_at": 1},
        {"attempts": 1},
        {"version": 2},
        {"extra": True},
        {"args": {"delta": -4}},
        {"args": {"entry_type": "topup"}},
        {"args": {"account_id": "bob"}},
        {"args": {"scope": "team"}},
        {"args": {"request_id": "job-debit:j2:user"}},
        {"args": {"meta": {}}},
    ],
    ids=lambda change: "-".join(next(iter(change["args"])) if "args" in change else key for key in change),
)
@pytest.mark.parametrize("folder", ["pending", "inflight"])
def test_any_single_change_makes_the_file_unusable(outbox, change, folder):
    outbox.enqueue(KIND_TOKEN_EVENT, "a", DEBIT)
    path = _only_file(outbox)
    data = json.loads(path.read_text())
    args = dict(data["args"], **change["args"]) if "args" in change else data["args"]
    path.unlink()
    edited = _plant(outbox, path.name, {**data, **change, "args": args}, folder)
    os.utime(edited, (0, 0))  # an old claim goes back to the waiting ones
    sent, result = _replay(outbox)
    assert sent == [] and result["refused"] == 1


@pytest.mark.parametrize(
    "signature",
    [
        sign_record("another-key", "billing-event", _record()),
        sign_record(KEY, "another-purpose", _record()),
        sign_record("", "billing-event", _record()),
        None,
        "",
        17,
        "é" * 64,
        ["a"],
    ],
    ids=["other key", "other purpose", "empty key", "none", "empty", "number", "not ascii", "list"],
)
def test_a_wrong_signature_counts_as_none(outbox, signature):
    _plant(outbox, "x.json", _record(signature=signature))
    sent, result = _replay(outbox)
    assert sent == [] and result["refused"] == 1


@pytest.mark.parametrize(
    "content",
    ["", "{", "[]", "3", "null", "\ud800".encode("utf-8", "surrogatepass"), "[" * 100000, _record(created_at="x"), _record(next_attempt_at=[]), _record(args=5)],
    ids=["empty", "cut", "list", "number", "null", "not text", "deep", "created", "next", "args"],
)
def test_a_damaged_file_does_not_stop_the_others(outbox, content):
    outbox.enqueue(KIND_TOKEN_EVENT, "real", DEBIT)
    _plant(outbox, "0.json", content)
    assert outbox.stats()["oldest_age_seconds"] == 0.0
    sent, result = _replay(outbox)
    assert len(sent) == 1 and result["delivered"] == 1 and result["refused"] == 1


@pytest.mark.parametrize("folder", ["pending", "inflight"])
def test_a_foreign_file_does_not_take_the_place_of_an_event(outbox, folder):
    _plant(outbox, outbox._file_name("job-debit:j1:user"), _record(), folder)
    assert outbox.enqueue(KIND_TOKEN_EVENT, "job-debit:j1:user", DEBIT) is True
    sent, result = _replay(outbox)
    assert [args["delta"] for _kind, args in sent] == [-5] and result["refused"] == 1


def test_the_signature_of_another_event_does_not_count(outbox):
    outbox.enqueue(KIND_TOKEN_EVENT, "a", DEBIT)
    first = _only_file(outbox)
    signature = json.loads(first.read_text())["signature"]
    first.unlink()
    outbox.enqueue(KIND_TOKEN_EVENT, "b", dict(DEBIT, request_id="b"))
    second = _only_file(outbox)
    second.write_text(json.dumps({**json.loads(second.read_text()), "signature": signature}))
    sent, result = _replay(outbox)
    assert sent == [] and result["refused"] == 1


@pytest.mark.parametrize("key", [KEY, None], ids=["key", "no key"])
@pytest.mark.parametrize("entry_type", ["grant", "topup", "refund", "cashout", "sync", "adjust", "Debit", "", None, 5])
def test_only_what_jobs_and_payments_cause_is_sent_without_a_person(tmp_path, caplog, entry_type, key):
    """The type is checked as well as the signature, and without a key too."""
    outbox = BillingOutbox(str(tmp_path), secret=key, clock=_Clock())
    args = dict(DEBIT, entry_type=entry_type, delta=5)
    for number, kind in enumerate([KIND_TOKEN_EVENT, "another_kind"]):
        outbox.enqueue(kind, f"event-{number}", args)
    for name in ("reserve", "release", "debit"):
        outbox.enqueue(KIND_TOKEN_EVENT, name, dict(DEBIT, entry_type=name))
    outbox.enqueue(KIND_PAYMENT_CAPTURE, "payment", {"user": "alice", "tokens": 5})
    outbox.enqueue(KIND_TOKEN_EVENT, "payment as token event", dict(DEBIT, entry_type=KIND_PAYMENT_CAPTURE))
    sent, result = _replay(outbox)
    types = [args.get("entry_type", kind) for kind, args in sent]
    assert sorted(types) == ["debit", KIND_PAYMENT_CAPTURE, "release", "reserve"]
    assert result["refused"] == 3 and len(os.listdir(outbox.refused_dir)) == 3
    assert "a type that never waits" in caplog.text


@pytest.mark.parametrize("key", [KEY, None], ids=["key", "no key"])
@pytest.mark.parametrize("folder", ["pending", "inflight"])
@pytest.mark.parametrize("kind", ["link", "dead link", "folder", "pipe", "closed"])
def test_only_a_plain_file_is_read(tmp_path, kind, folder, key):
    outbox = BillingOutbox(str(tmp_path / "outbox"), secret=key, clock=_Clock())
    outbox.enqueue(KIND_TOKEN_EVENT, "a", DEBIT)
    event = _only_file(outbox)
    path = Path(outbox.root, folder, "x.json")
    if kind == "link":
        event.rename(tmp_path / "moved.json")  # its content would be good
        path.symlink_to(tmp_path / "moved.json")
    elif kind == "dead link":
        path.symlink_to(tmp_path / "nowhere")
    elif kind == "folder":
        path.mkdir()
    elif kind == "pipe":
        os.mkfifo(path)
    else:
        if os.geteuid() == 0:
            pytest.skip("root may read every file")
        path.write_text(event.read_text())
        path.chmod(0)
    os.utime(path, (0, 0), follow_symlinks=False)  # an old claim goes back to the waiting ones
    sent, result = _replay(outbox)
    assert len(sent) == (0 if kind == "link" else 1) and result["refused"] == 1
    assert len(os.listdir(outbox.refused_dir)) == 1


def test_what_was_checked_is_what_is_sent(outbox, monkeypatch):
    """The file is swapped while its signature is checked."""
    outbox.enqueue(KIND_TOKEN_EVENT, "a", DEBIT)
    path = _only_file(outbox)
    changed = json.loads(path.read_text())
    changed["args"]["delta"] = 1000
    real = billing_outbox.record_is_signed

    def swap(*args):
        good = real(*args)
        claimed = Path(outbox.inflight_dir, path.name)
        if claimed.exists():
            claimed.write_text(json.dumps(changed))
        return good

    monkeypatch.setattr(billing_outbox, "record_is_signed", swap)
    sent, result = _replay(outbox)
    assert [args["delta"] for _kind, args in sent] == [-5] and result["delivered"] == 1


def test_a_file_changed_after_the_first_look_is_not_sent(outbox):
    outbox.enqueue(KIND_TOKEN_EVENT, "a", DEBIT)
    outbox.enqueue(KIND_TOKEN_EVENT, "b", dict(DEBIT, request_id="b"))
    sent = []

    def deliver(kind, args):
        sent.append(args["delta"])
        path = _only_file(outbox)
        data = json.loads(path.read_text())
        data["args"]["delta"] = 1000
        path.write_text(json.dumps(data))

    result = outbox.replay(deliver)
    assert sent == [-5] and result["delivered"] == 1 and result["refused"] == 1


def test_an_old_copy_put_back_keeps_its_request_id(outbox):
    """It may be sent again; the ledger knows the request id and books nothing."""
    outbox.enqueue(KIND_TOKEN_EVENT, "job-debit:j1:user", DEBIT)
    path = _only_file(outbox)
    copy = path.read_text()
    _replay(outbox)
    _plant(outbox, "copy.json", copy)

    def known(kind, args):
        assert args["request_id"] == "job-debit:j1:user"
        raise RuntimeError("request_id 'refiner:job-debit:j1:user' already processed")

    assert outbox.replay(known)["duplicate"] == 1
    assert outbox.stats()["pending"] == 0


def test_without_a_key_events_are_not_signed(tmp_path):
    outbox = BillingOutbox(str(tmp_path), clock=_Clock())
    outbox.enqueue(KIND_TOKEN_EVENT, "a", DEBIT)
    assert "signature" not in json.loads(_only_file(outbox).read_text())
    _plant(outbox, "cut.json", "{")
    _plant(outbox, "debit.json", _record(args=DEBIT))
    sent, result = _replay(outbox)
    assert len(sent) == 2 and result["refused"] == 1


SERVER = """
import json, logging, sys
logging.basicConfig(level=logging.WARNING, stream=sys.stderr)
from refiner import refiner_web as web
sent = []
web._run_external_call = lambda name, call, *args, **kwargs: sent.append([kwargs["entry_type"], kwargs["delta"]])
web._enqueue_billing_outbox("token_event", "job-debit:j1:user", json.loads(sys.argv[1]), ConnectionError("down"))
print(json.dumps({"sent": sent, "result": web._replay_billing_outbox()}))
"""


@pytest.mark.skipif(not hasattr(flask.Flask, "test_client"), reason="needs a real Flask runtime")
@pytest.mark.parametrize("key", [KEY, ""])
def test_the_server_signs_with_its_fixed_key(tmp_path, key):
    (tmp_path / "jobs" / "billing_outbox" / "pending").mkdir(parents=True)
    (tmp_path / "jobs" / "billing_outbox" / "pending" / "x.json").write_text(json.dumps(_record()))
    env = {
        "PATH": os.environ.get("PATH", ""),
        "HOME": str(tmp_path),
        "PYTHONPATH": str(ROOT),
        "PYTHONDONTWRITEBYTECODE": "1",
        "REFINER_JOB_DIR": str(tmp_path / "jobs"),
        "REFINER_BILLING_API_BASE": "http://billing.invalid",
        "REFINER_BILLING_OUTBOX_REPLAY_SEC": "3600",
        "REFINER_SECRET_KEY": key,
    }
    done = subprocess.run(
        [sys.executable, "-c", SERVER, json.dumps(DEBIT)],
        cwd=tmp_path, env=env, capture_output=True, text=True, timeout=120,
    )
    assert done.returncode == 0, done.stderr[-2000:]
    out = json.loads(done.stdout.splitlines()[-1])
    assert sorted(out["sent"]) == ([["debit", -5]] if key else [["debit", -999], ["debit", -5]])
    assert out["result"]["refused"] == (1 if key else 0)
    assert ("waiting Billing events cannot be signed" in done.stderr) is (not key)
