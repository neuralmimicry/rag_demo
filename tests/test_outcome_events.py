"""Selection, verdict and job-outcome events (outcome-grounded selection, R1a).

These events are the ground truth a selector is later measured against, so
the tests check that each one names the answer it is about and that they
join: a verdict carries the ``call_id`` of the ``llm_request`` it judges and
that answer's selection, and a job's outcome carries one cause tag.
"""

import json
import os
from types import SimpleNamespace

import flask
import pytest

from refiner.ai import outcome_events as oe
from refiner.ai import outcome_report
from refiner.llm_providers import (
    LLMProvider,
    LLMResponse,
    register_event_callback,
    unregister_event_callback,
)
from refiner.workflows.solver import project_solver

HAS_REAL_FLASK = hasattr(flask.Flask, "test_client")
if HAS_REAL_FLASK:
    from refiner import refiner_web  # noqa: E402


def _gail_raw(text="{}"):
    """A Gail /v1/llm/complete body with a two-candidate trace."""
    return {
        "request_id": "gail-request-1",
        "text": text,
        "trace": {
            "workflow": "project_solver",
            "role": "planner",
            "selection_mode": "best_quality",
            "returned_early": False,
            "selected": {"candidate_id": "a", "provider": "ollama", "model": "model-a", "host_id": "host-a"},
            "candidates": [
                {"candidate_id": "a", "provider": "ollama", "model": "model-a", "host_id": "host-a",
                 "latency_ms": 900, "quality": 0.8, "score": 0.6, "status": "ok", "specialties": ["local"]},
                {"candidate_id": "b", "provider": "ollama", "model": "model-b", "host_id": "host-b",
                 "latency_ms": 400, "quality": 0.5, "score": 0.4, "status": "ok"},
            ],
        },
    }


class _Provider(LLMProvider):
    name = "test-provider"
    model = "test-model"

    def __init__(self, text="{}", raw=None):
        super().__init__()
        self.text = text
        self.raw = raw
        self.responses = []

    def _predict_impl(self, messages, max_tokens=None, temperature=0.2, system=None, timeout=None, reasoning_effort=None):
        raw = dict(self.raw) if isinstance(self.raw, dict) else {}
        return LLMResponse(text=self.text, raw=raw, provider="ollama", model="model-a")

    def predict(self, *args, **kwargs):
        response = super().predict(*args, **kwargs)
        self.responses.append(response)
        return response

    def cleanup(self):
        return None


@pytest.fixture
def events(monkeypatch):
    monkeypatch.delenv("REFINER_EVENTS_FILE", raising=False)
    monkeypatch.delenv("REFINER_JOB_ID", raising=False)
    seen = []
    register_event_callback(seen.append)
    try:
        yield seen
    finally:
        unregister_event_callback(seen.append)


def _of(seen, kind):
    return [event for event in seen if event.get("type") == kind]


# -- call ids and selections --------------------------------------------------


def test_every_answer_gets_a_call_id_shared_with_its_request_event(events):
    provider = _Provider(text="hello")
    response = provider.predict([{"role": "user", "content": "hi"}])

    assert response.call_id
    requests = _of(events, "llm_request")
    assert [event["call_id"] for event in requests] == [response.call_id]
    # No candidates in the raw payload, so nothing was selected.
    assert _of(events, oe.EVENT_SELECTION) == []


def test_a_gail_trace_is_recorded_as_a_selection(events, monkeypatch):
    monkeypatch.setenv("REFINER_JOB_ID", "job-1")
    provider = _Provider(raw=_gail_raw())
    response = provider.predict([{"role": "user", "content": "plan"}])

    (selection,) = _of(events, oe.EVENT_SELECTION)
    assert selection["call_id"] == response.call_id
    assert selection["job_id"] == "job-1"
    assert selection["selector"] == "gail"
    assert selection["gail_request_id"] == "gail-request-1"
    assert selection["selected"] == {"candidate_id": "a", "provider": "ollama", "model": "model-a", "host_id": "host-a"}
    assert [c["quality"] for c in selection["candidates"]] == [0.8, 0.5]
    # Only the fields the record needs are kept.
    assert "specialties" not in selection["candidates"][0]
    (request,) = _of(events, "llm_request")
    assert request["job_id"] == "job-1"


def test_refiner_orchestration_layer_wins_over_the_childs_gail_trace():
    raw = _gail_raw()
    raw["refiner_ai"] = {
        "workflow": "project_solver",
        "role": "planner",
        "selection_mode": "best_quality",
        "selected": {"candidate_id": "gail:1", "provider": "gail", "model": "gail-auto"},
        "candidates": [
            {"candidate_id": "gail:1", "provider": "gail", "model": "gail-auto", "quality": 1.2, "status": "ok", "call_id": "child-1"},
            {"candidate_id": "ollama:2", "provider": "ollama", "model": "m", "quality": -1.0, "status": "error", "call_id": None},
        ],
    }

    selection = oe.selection_from_raw(raw)

    assert selection["selector"] == "refiner"
    assert selection["candidates"][0]["call_id"] == "child-1"
    assert "call_id" not in selection["candidates"][1]
    assert "gail_request_id" not in selection


def test_orchestration_records_each_childs_call_id(events, tmp_path):
    from refiner.ai.orchestration import ConcurrentLLMProvider, ProviderCandidate, ProviderMetricsStore

    child = _Provider(text='{"ok": true}')
    candidate = ProviderCandidate(provider=child, provider_type="ollama", model="model-a", source="test")
    orchestrator = ConcurrentLLMProvider(
        candidates=[candidate],
        workflow="project_solver",
        role="planner",
        metrics_store=ProviderMetricsStore(str(tmp_path / "metrics.json")),
        selection_mode="best_quality",
        max_candidates=1,
        health_ttl_sec=0.0,
        early_success_enabled=False,
        early_success_settle_sec=0.0,
        early_success_min_quality=0.0,
        candidate_timeout_cap_sec=None,
    )
    response = orchestrator.predict([{"role": "user", "content": "plan"}])

    (child_response,) = child.responses
    outer = [event for event in _of(events, oe.EVENT_SELECTION) if event["call_id"] == response.call_id]
    assert outer and outer[0]["selector"] == "refiner"
    assert outer[0]["candidates"][0]["call_id"] == child_response.call_id
    assert child_response.call_id != response.call_id


# -- verdicts -------------------------------------------------------------------


def test_a_verdict_names_its_answer_and_carries_the_selection(events, monkeypatch):
    monkeypatch.setenv("REFINER_JOB_ID", "job-2")
    response = _Provider(raw=_gail_raw()).predict([{"role": "user", "content": "plan"}])

    event = oe.record_verdict(response, check="solver_plan_usable", verdict="fail", detail="repeated plan", evidence={"repeat_count": 2})

    assert event in _of(events, oe.EVENT_VERDICT)
    assert event["call_id"] == response.call_id
    assert event["job_id"] == "job-2"
    assert event["selection"]["selected"]["host_id"] == "host-a"
    assert event["evidence"] == {"repeat_count": 2}
    assert (event["provider"], event["model"]) == ("ollama", "model-a")


def test_a_verdict_without_an_answer_is_not_recorded_and_a_bad_word_is_an_error(events):
    assert oe.record_verdict(SimpleNamespace(text="x"), check="c", verdict="pass") is None
    assert oe.record_verdict("", check="c", verdict="pass") is None
    assert _of(events, oe.EVENT_VERDICT) == []
    with pytest.raises(ValueError):
        oe.record_verdict("call-1", check="c", verdict="maybe")


def test_solver_judges_the_planner_answer_it_accepted(events, monkeypatch, tmp_path):
    project_root = tmp_path / "docs-project"
    project_root.mkdir()
    requirements_path = project_root / "requirements.md"
    requirements_path.write_text("Write a README.md that describes the project.\n", encoding="utf-8")
    output_path = project_root / "project_solution.json"
    plan = {"summary": "add README", "done": True, "plan": [{"type": "write_file", "path": "README.md", "content": "# Docs\n"}]}
    provider = _Provider(text=json.dumps(plan), raw=_gail_raw())
    monkeypatch.setattr(project_solver, "build_workflow_provider", lambda **_kwargs: provider)
    monkeypatch.setattr(project_solver, "describe_provider", lambda _provider: {"name": "test-provider"})
    monkeypatch.setattr(project_solver, "provider_log_summary", lambda _provider: "test-provider")
    monkeypatch.setenv("SOLVER_TRY_OLLAMA_FIRST", "0")
    monkeypatch.setenv("SOLVER_REPO_RAG", "0")

    project_solver.run_project_solver(
        str(project_root),
        requirements_path=str(requirements_path),
        output_path=str(output_path),
        llm_provider="openai",
        llm_model="test-model",
        ollama_base_url=None,
        llm_max_tokens=128,
        llm_temperature=0.2,
        llm_timeout=5,
        llm_reasoning_effort=None,
        llm_api_key=None,
        max_steps=4,
        max_iterations=1,
    )

    verdicts = _of(events, oe.EVENT_VERDICT)
    call_ids = {response.call_id for response in provider.responses}
    usable = [event for event in verdicts if event["check"] == "solver_plan_usable"]
    assert usable and usable[0]["verdict"] == "pass"
    assert usable[0]["call_id"] in call_ids
    assert usable[0]["evidence"] == {"steps": 1}
    verified = [event for event in verdicts if event["check"] == "solver_plan_verified"]
    assert [event["call_id"] for event in verified] == [usable[0]["call_id"]]
    assert verified[0]["verdict"] in oe.VERDICTS
    assert verified[0]["evidence"]["steps_applied"] >= 1


# -- job outcomes -----------------------------------------------------------------


@pytest.mark.parametrize(
    "kwargs, cause",
    [
        ({"status": "failed", "blocked_error": "missing repository context: the job carries a delivery contract"}, "blocked_no_repository"),
        ({"status": "failed", "blocked_error": "Repo create failed: 401"}, "blocked_starter_repo_create_failed"),
        ({"status": "failed", "blocked_error": "git clone failed: remote: Invalid username or token."}, "blocked_git_auth"),
        ({"status": "failed", "blocked_error": "git clone failed: fatal: repository not found"}, "blocked_git_clone"),
        ({"status": "failed", "blocked_error": "something else"}, "blocked_other"),
        ({"status": "failed", "stage_error": "process_start_failed"}, "process_start_failed"),
        ({"status": "stopped"}, "stopped"),
        ({"status": "completed", "exit_code": 0}, "completed"),
        ({"status": "failed", "finalize_error": "GitHub Actions build gate pending: no verdict yet"}, "finalize_gate_pending"),
        ({"status": "failed", "finalize_error": "GitHub Actions build gate failed: CI failed"}, "finalize_gate_failed"),
        ({"status": "failed", "finalize_error": "push rejected"}, "finalize_failed"),
        ({"status": "failed", "exit_code": 1}, "crash"),
        ({"status": "failed", "exit_code": 0}, "no_report"),
    ],
)
def test_job_outcome_cause(kwargs, cause):
    assert oe.job_outcome_cause(**kwargs) == cause


@pytest.mark.parametrize(
    "solution, cause",
    [
        ({"completion_summary": {"steps_applied_total": 0}, "planner_failure": {"type": "repeated_plan"}}, "planner_repeated_plan"),
        ({"completion_summary": {"steps_applied_total": 0}, "planner_failure": {"type": "empty_plan"}}, "planner_empty_plan"),
        ({"completion_summary": {"steps_applied_total": 0}}, "no_steps"),
        ({"completion_summary": {"steps_applied_total": 3, "unresolved_verification_failures": [{"command": "pytest"}]}}, "verification_unresolved"),
        ({"completion_summary": {"steps_applied_total": 3, "needs_more_iterations": True}}, "incomplete"),
        ({"completion_summary": {"steps_applied_total": 3}}, "failed_other"),
    ],
)
def test_job_outcome_cause_reads_the_solver_report(solution, cause):
    assert oe.job_outcome_cause(status="failed", exit_code=2, solution=solution) == cause


@pytest.mark.skipif(not HAS_REAL_FLASK, reason="requires real Flask")
def test_runner_appends_the_job_outcome_to_the_jobs_events(tmp_path):
    solution_path = tmp_path / "project_solution.json"
    solution_path.write_text(json.dumps({"completion_summary": {"steps_applied_total": 0}, "planner_failure": {"type": "empty_plan"}}))
    events_path = tmp_path / "events.jsonl"
    job = SimpleNamespace(
        job_id="job-3",
        status="failed",
        exit_code=2,
        workflow="project_solver",
        output_paths={"primary": str(solution_path)},
        payload={"protected_rollout": {"targets": ["refiner"]}, "solver_auto_resume_count": 1},
        repo_info={"owner": "example", "repo": "service"},
        events_path=str(events_path),
    )
    manager = object.__new__(refiner_web.JobManager)

    manager._record_job_outcome(job)

    (event,) = oe.read_events(str(events_path))
    assert event["type"] == oe.EVENT_JOB_OUTCOME
    assert (event["job_id"], event["cause"], event["status"], event["exit_code"]) == ("job-3", "planner_empty_plan", "failed", 2)
    assert event["targets"] == ["refiner"]
    assert event["repo"] == "example/service"
    assert event["resume_count"] == 1


@pytest.mark.skipif(not HAS_REAL_FLASK, reason="requires real Flask")
def test_error_texts_in_events_are_masked_before_they_are_cut(events, tmp_path):
    made_up_key = "sk-" + "a1b2" * 8
    # The key lies across the length limit, so cutting first would leave a part of it.
    error = "git clone failed: " + "x" * 190 + " " + made_up_key
    events_path = tmp_path / "events.jsonl"
    job = SimpleNamespace(
        job_id="job-4", status="failed", exit_code=None, workflow="project_solver",
        output_paths={}, payload={}, repo_info=None, events_path=str(events_path),
    )

    object.__new__(refiner_web.JobManager)._record_job_outcome(job, blocked_error=error)
    oe.record_verdict("call-1", check="c", verdict="fail", detail=error)

    (outcome,) = oe.read_events(str(events_path))
    (verdict,) = _of(events, oe.EVENT_VERDICT)
    assert outcome["cause"] == "blocked_git_clone"
    for event in (outcome, verdict):
        assert event["detail"].startswith("git clone failed: x")
        assert event["detail"].endswith(" ***")
        assert "sk-" not in json.dumps(event)


@pytest.mark.skipif(not HAS_REAL_FLASK, reason="requires real Flask")
def test_web_process_verdicts_are_kept_and_job_verdicts_are_not_duplicated(tmp_path, monkeypatch):
    monkeypatch.setattr(refiner_web, "JOB_ROOT", str(tmp_path))
    verdict = {"type": oe.EVENT_VERDICT, "call_id": "c1", "check": "structured_plan_json", "verdict": "pass"}

    monkeypatch.delenv("REFINER_EVENTS_FILE", raising=False)
    refiner_web._handle_inprocess_llm_provider_event(dict(verdict))
    (path,) = list((tmp_path / "outcomes").glob("verdicts-*.jsonl"))
    assert [event["call_id"] for event in oe.read_events(str(path))] == ["c1"]

    # Inside a job process the verdict already goes to the job's events.jsonl.
    monkeypatch.setenv("REFINER_EVENTS_FILE", str(tmp_path / "job" / "events.jsonl"))
    refiner_web._handle_inprocess_llm_provider_event(dict(verdict, call_id="c2"))
    assert [event["call_id"] for event in oe.read_events(str(path))] == ["c1"]


# -- report -------------------------------------------------------------------------


def test_pass_over_fail_probability():
    assert outcome_report.pass_over_fail_probability([0.9, 0.8], [0.1, 0.2]) == 1.0
    assert outcome_report.pass_over_fail_probability([0.1], [0.9]) == 0.0
    assert outcome_report.pass_over_fail_probability([0.5, 0.5], [0.5]) == 0.5
    assert outcome_report.pass_over_fail_probability([0.5], []) is None


def _write_events(path, events):
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "w", encoding="utf-8") as handle:
        for event in events:
            handle.write(json.dumps(event) + "\n")


def test_report_joins_verdicts_outcomes_and_backfills_old_jobs(tmp_path, capsys):
    def selection(quality):
        return {
            "selector": "gail",
            "selected": {"candidate_id": "a", "provider": "ollama", "model": "model-a", "host_id": "host-a"},
            "candidates": [{"candidate_id": "a", "quality": quality, "status": "ok"}],
        }

    new_job = tmp_path / "newjob"
    (new_job / "job.json").parent.mkdir(parents=True)
    (new_job / "job.json").write_text(json.dumps({"id": "newjob", "status": "failed"}))
    _write_events(new_job / "events.jsonl", [
        {"type": oe.EVENT_VERDICT, "call_id": "c1", "check": "solver_plan_usable", "verdict": "pass", "selection": selection(0.9), "at": "2026-12-30T10:00:00Z"},
        {"type": oe.EVENT_VERDICT, "call_id": "c2", "check": "solver_plan_usable", "verdict": "fail", "selection": selection(0.4), "at": "2026-12-30T10:01:00Z"},
        {"type": oe.EVENT_JOB_OUTCOME, "job_id": "newjob", "status": "failed", "cause": "verification_unresolved", "at": "2026-12-30T10:05:00Z"},
    ])
    old_job = tmp_path / "oldjob"
    old_job.mkdir()
    (old_job / "job.json").write_text(json.dumps({"id": "oldjob", "status": "failed", "exit_code": 1, "created_at": "01/11/2026 09:00:00"}))
    (old_job / "job.log").write_text("Starting\nJob blocked: Repo create failed: 401 Bad credentials\n")
    _write_events(tmp_path / "outcomes" / "verdicts-2026-12.jsonl", [
        {"type": oe.EVENT_VERDICT, "call_id": "w1", "check": "structured_plan_json", "verdict": "fail", "provider": "gail", "model": "m", "at": "2026-12-30T11:00:00Z"},
    ])

    report = outcome_report.summarise(outcome_report.collect(str(tmp_path)))

    assert report["jobs"] == 2
    assert report["jobs_by_cause"] == {"verification_unresolved": 1, "blocked_starter_repo_create_failed": 1}
    assert report["jobs_by_cause_source"]["blocked_starter_repo_create_failed"] == {"backfilled": 1}
    assert report["verdicts_by_check"]["solver_plan_usable"] == {"pass": 1, "fail": 1}
    assert report["verdicts_by_answerer"]["ollama/model-a@host-a"]["solver_plan_usable"] == {"pass": 1, "fail": 1}
    assert report["verdicts_by_answerer"]["gail/m"]["structured_plan_json"] == {"fail": 1}
    assert report["quality_score_calibration"]["solver_plan_usable"] == {"answers_with_score": 2, "pass_over_fail_probability": 1.0}

    since = outcome_report.summarise(outcome_report.collect(str(tmp_path), since=outcome_report._parse_time("2026-12-01")))
    assert since["jobs_by_cause"] == {"verification_unresolved": 1}

    assert outcome_report.main(["--job-root", str(tmp_path)]) == 0
    assert "heuristic quality score vs verdict" in capsys.readouterr().out
