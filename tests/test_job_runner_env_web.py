"""REFINER-G02: the environment the web server gives a job runner process."""

import os
import sys

import flask
import pytest

HAS_REAL_FLASK = hasattr(flask.Flask, "test_client")
if HAS_REAL_FLASK:
    from refiner import refiner_web  # noqa: E402

pytestmark = pytest.mark.skipif(not HAS_REAL_FLASK, reason="Flask integration tests require a real Flask runtime")


class _StopAtSpawn(RuntimeError):
    pass


def test_job_runner_process_gets_no_server_secrets(tmp_path, monkeypatch):
    for name, value in {
        "REFINER_SECRET_KEY": "planted-session-secret",
        "REFINER_AUTH_DB_PASSWORD": "planted-db-password",
        "GITHUB_TOKEN": "planted-github-token",
        "REFINER_MANAGED_IDE_SERVICE_TOKEN": "planted-ide-token",
        "REFINER_CUSTOMERS_API_TOKEN": "planted-customers-token",
    }.items():
        monkeypatch.setenv(name, value)
    monkeypatch.setenv("REFINER_GAIL_BASE_URL", "http://gail.internal")
    monkeypatch.setattr(refiner_web, "JOB_ROOT", str(tmp_path / "jobs"))
    monkeypatch.setattr(refiner_web, "WORKSPACE_ROOT", str(tmp_path / "ws"))
    monkeypatch.setattr(refiner_web, "PROJECTS_ROOT", str(tmp_path / "jobs" / "projects"))
    monkeypatch.setattr(refiner_web, "_get_secret_store", lambda owner: type("S", (), {"get_env": lambda self: {}})())
    monkeypatch.setattr(refiner_web, "_user_settings", lambda owner: {})
    monkeypatch.setattr(refiner_web, "_user_role", lambda owner: "user")
    monkeypatch.setattr(refiner_web.manager, "_settle_tokens", lambda job: None)
    monkeypatch.setattr(refiner_web.manager, "_maybe_notify", lambda job: None)
    captured = {}

    def fake_popen(command, **kwargs):
        captured.update(kwargs)
        raise _StopAtSpawn("stop")

    monkeypatch.setattr(refiner_web.subprocess, "Popen", fake_popen)
    job_dir = tmp_path / "jobs" / "envjob00000000000000000000000000"
    job_dir.mkdir(parents=True)
    job = refiner_web.Job(
        job_id="envjob00000000000000000000000000",
        payload={"workflow": "jira_stats"},
        owner="g02-alice",
        log_path=str(job_dir / "job.log"),
        events_path=str(job_dir / "events.jsonl"),
    )
    job.meta_path = str(job_dir / "job.json")

    refiner_web.manager._run_job(job)

    env = captured["env"]
    for name in (
        "REFINER_SECRET_KEY",
        "REFINER_AUTH_DB_PASSWORD",
        "GITHUB_TOKEN",
        "REFINER_MANAGED_IDE_SERVICE_TOKEN",
        "REFINER_CUSTOMERS_API_TOKEN",
    ):
        assert name not in env, name
    assert env["REFINER_GAIL_BASE_URL"] == "http://gail.internal"
    assert env["REFINER_JOB_HOME"].startswith(str(tmp_path / "ws" / job.job_id))
    assert os.path.isdir(env["REFINER_JOB_HOME"])
    assert env["TMPDIR"] == env["REFINER_JOB_TMPDIR"]
    assert env["REFINER_PROCESS_NON_DUMPABLE"] == "1"
    allowed_path = {
        os.path.dirname(os.path.abspath(sys.executable)),
        "/usr/local/cargo/bin",
        "/usr/local/sbin",
        "/usr/local/bin",
        "/usr/sbin",
        "/usr/bin",
        "/sbin",
        "/bin",
    }
    assert set(env["REFINER_JOB_PATH"].split(os.pathsep)) <= allowed_path
