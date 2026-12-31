"""Execution settings stay with the server, also when they arrive as runner flags."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

import refiner.refiner_web as refiner_web
from refiner.runtime import job_policy as jp


@pytest.fixture
def build(tmp_path, monkeypatch):
    """Take a payload through submission and return the runner's command line."""
    manager = object.__new__(refiner_web.JobManager)
    monkeypatch.setattr(manager, "_resolve_project_root", lambda _job: str(tmp_path), raising=False)
    monkeypatch.setattr(manager, "_resolve_requirements", lambda _job: None, raising=False)

    def _build(trust, **fields):
        payload = dict(fields, workflow="project_solver", project_name="demo", requirements_text="x")
        refiner_web._apply_job_submission_policy(payload, "alice", trust)
        jp.stamp_job_trust(payload, job_id="job-1", owner="alice", trust=trust, secret=refiner_web.app.secret_key)
        job = SimpleNamespace(
            job_id="job-1",
            owner="alice",
            payload=payload,
            output_paths={},
            events_path=str(tmp_path / "events.jsonl"),
            append_log=lambda message: None,
        )
        return manager._build_command(job)

    return _build


def test_a_user_cannot_turn_commands_on_with_a_runner_flag(build):
    with pytest.raises(jp.JobPolicyError) as refused:
        build("user", extra_args="--project-run")
    assert refused.value.to_response()["field"] == "extra_args"
    assert "--project-run" in refused.value.message


@pytest.mark.parametrize("trust", ["admin", "service"])
def test_privileged_jobs_keep_the_flag(build, trust):
    assert "--project-run" in build(trust, extra_args="--project-run")


def test_the_field_and_the_flag_follow_the_same_rule(build):
    assert "--project-run" not in build("user", project_run=True)
    assert "--project-run" in build("admin", project_run=True)
    execution_flags = {"--" + key.replace("_", "-") for key in jp.EXECUTION_PAYLOAD_KEYS}
    assert not execution_flags & set(jp.USER_EXTRA_ARG_FLAGS)


def test_other_flags_still_work_for_a_user(build):
    command = build("user", extra_args="--llm-timeout 120 --verbose")
    assert command[-3:] == ["--llm-timeout", "120", "--verbose"]
