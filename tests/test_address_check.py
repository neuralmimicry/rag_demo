"""The form of an e-mail address, and the message that is sent to it when a job ends."""

from __future__ import annotations

import flask
import pytest

if not hasattr(flask.Flask, "test_client"):
    pytest.skip("Flask integration tests require a real Flask runtime", allow_module_level=True)

from refiner import refiner_web

GOOD = ["jo@example.test", "jo@mail.example.test", "jo+jobs@example.test", "jo.smith@example.test"]
BAD = {
    "empty": "",
    "no at sign": "jo.example.test",
    "two at signs": "jo@home@example.test",
    "two at signs together": "jo@@example.test",
    "space in the name": "jo smith@example.test",
    "space in the domain": "jo@example .test",
    "space in front": " jo@example.test",
    "space at the end": "jo@example.test ",
    "newline at the end": "jo@example.test\n",
    "second header": "jo@example.test\nBcc: other@example.test",
    "no dot in the domain": "jo@example",
    "nothing before the at sign": "@example.test",
    "backslash instead of a dot": "jo@example\\test",
}


@pytest.mark.parametrize("address", GOOD)
def test_ordinary_addresses_pass(address):
    assert refiner_web.EMAIL_RE.match(address)


@pytest.mark.parametrize("address", BAD.values(), ids=BAD.keys())
def test_other_text_is_refused(address):
    assert not refiner_web.EMAIL_RE.match(address)


def _finish_job(monkeypatch, address):
    """End a job whose owner is away; return the job and the messages it sent."""
    sent = []
    monkeypatch.setattr(refiner_web, "_is_user_active", lambda _owner: False)
    monkeypatch.setattr(refiner_web, "_send_email", lambda recipient, _subject, _body: sent.append(recipient))
    monkeypatch.setattr(refiner_web.Job, "persist", lambda _job, **_kwargs: None)
    job = refiner_web.Job(job_id="address-test", payload={"workflow": "jira_stats"}, owner="jo")
    job.status = "completed"
    job.notify_email = address
    refiner_web.manager._maybe_notify(job)
    return job, sent


def test_job_message_goes_to_an_ordinary_address(monkeypatch):
    job, sent = _finish_job(monkeypatch, "jo+jobs@mail.example.test")
    assert sent == ["jo+jobs@mail.example.test"]
    assert job.notified_at and job.notification_error is None


@pytest.mark.parametrize("address", [BAD["newline at the end"], BAD["second header"], BAD["two at signs"]])
def test_job_message_is_not_sent_to_other_text(monkeypatch, address):
    job, sent = _finish_job(monkeypatch, address)
    assert sent == []
    assert job.notified_at is None
    assert job.notification_error == "Invalid notification email."


def test_job_message_has_one_line_for_each_fact(monkeypatch):
    messages = []

    class Server:
        def __init__(self, *_args, **_kwargs):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *_exc):
            return False

        def ehlo(self):
            pass

        def send_message(self, message):
            messages.append(message)

    settings = dict(host="mail.example.test", port=25, timeout=5, use_ssl=False, use_tls=False, user="", password="")
    monkeypatch.setattr(refiner_web, "_smtp_config", lambda: {**settings, "sender": "refiner@example.test"})
    monkeypatch.setattr(refiner_web.smtplib, "SMTP", Server)
    monkeypatch.setattr(refiner_web, "_is_user_active", lambda _owner: False)
    monkeypatch.setattr(refiner_web.Job, "persist", lambda _job, **_kwargs: None)
    job = refiner_web.Job(job_id="address-test", payload={"workflow": "jira_stats"}, owner="jo")
    job.status, job.project_name, job.exit_code = "failed", "Demo", 1
    job.notify_email = "jo@example.test"
    job.finished_at = "2026-01-01T00:00:00Z"

    refiner_web.manager._maybe_notify(job)

    (message,) = messages
    assert (message["To"], message["Subject"]) == ("jo@example.test", "Refiner job failed: Demo")
    assert message.get_content().splitlines() == [
        "Refiner job update:",
        "- Job ID: address-test",
        "- Project: Demo",
        "- Workflow: jira_stats",
        "- Status: failed",
        "- Finished: 2026-01-01T00:00:00Z",
        "- Exit Code: 1",
    ]
