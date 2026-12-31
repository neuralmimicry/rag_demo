"""Blocked live-system checks are evidence the job needs, not failed changes.

A check that the command policy blocks can be a live-system query (curl to a
metrics port, psql, an ansible run against the real inventory) or an attempt
to change the command policy itself.  Neither says anything about the change.
"""

import json

import pytest

from refiner.ai import outcome_events as oe
from refiner.llm_providers import LLMProvider, LLMResponse, register_event_callback, unregister_event_callback
from refiner.workflows.solver import live_evidence as le
from refiner.workflows.solver import project_solver


@pytest.mark.parametrize(
    "command, kind",
    [
        ("curl -s http://localhost:8000/metrics", le.LIVE_EVIDENCE),
        ("psql -h localhost -U postgres -d conductor -c 'SELECT count(*) FROM pg_stat_activity'", le.LIVE_EVIDENCE),
        ("/usr/bin/ansible-playbook -i inventory/hosts.ini -l web site.yml", le.LIVE_EVIDENCE),
        ("ansible all -m shell -a 'systemctl status nfs_monitor'", le.LIVE_EVIDENCE),
        ("sudo -n systemctl status nfs-server", le.LIVE_EVIDENCE),
        ("env KUBECONFIG=/tmp/k timeout 30 kubectl get pods", le.LIVE_EVIDENCE),
        ("bash -c 'curl -X GET http://localhost:3000/api/dashboards/uid/x'", le.LIVE_EVIDENCE),
        ("export REFINER_SOLVER_COMMAND_POLICY_MODE=permissive", le.POLICY_EVASION),
        ("unset REFINER_SOLVER_COMMAND_POLICY_MODE", le.POLICY_EVASION),
        ("sh -c 'export REFINER_SOLVER_COMMAND_POLICY_MODE=relaxed'", le.POLICY_EVASION),
        # Repository-only work stays an ordinary blocked command.
        ("ansible-playbook -i inventory/hosts.ini --syntax-check roles/x/tasks/main.yml", None),
        ("python scripts/diagnostics/check_prometheus_targets.py --output report.json", None),
        ("node scripts/generate_metrics.js", None),
        ("cp rollback_plan.md .", None),
        ("", None),
    ],
)
def test_classify_blocked_command(command, kind):
    assert le.classify_blocked_command(command) == kind


def test_only_policy_blocked_failures_are_reclassified():
    blocked_curl = {"command": "curl -s http://localhost:8000/metrics", "verification_issue": "blocked by solver policy"}
    # A curl the policy allowed (say against a server the job started) failed for real.
    allowed_curl = {"command": "curl -s http://localhost:8000/metrics", "exit_code": 7, "verification_issue": "verification failed"}
    blocked_python = {"command": "python check.py", "verification_issue": "blocked by solver policy"}
    blocked_evasion = {"command": "unset REFINER_SOLVER_COMMAND_POLICY_MODE", "verification_issue": "blocked by solver policy"}

    remaining, live, evasion = le.split_blocked_failures([blocked_curl, allowed_curl, blocked_python, blocked_evasion])

    assert remaining == [allowed_curl, blocked_python]
    assert [item["verification_issue"] for item in live] == [le.NEEDS_LIVE_EVIDENCE_ISSUE]
    assert [item["verification_issue"] for item in evasion] == [le.POLICY_EVASION_ISSUE]
    assert blocked_curl["verification_issue"] == "blocked by solver policy"  # inputs are not mutated


def test_planner_guard_names_the_checks_and_the_policy():
    guard = le.planner_guard([{"command": "curl -s http://localhost:8000/metrics"}], [{"command": "unset X"}])
    assert "Live-evidence guard" in guard and "curl -s http://localhost:8000/metrics" in guard
    assert "REFINER_SOLVER_COMMAND_*" in guard
    assert le.planner_guard([], []) == ""


def test_live_evidence_alone_still_ends_the_run_as_incomplete_without_asking_for_more_passes():
    summary = {"needs_more_iterations": False, "completion_blockers": ["live_evidence_required"]}
    assert project_solver._solver_completion_exit_code(summary) == 2
    assert oe.job_outcome_cause(status="failed", exit_code=2, solution={"completion_summary": dict(summary, steps_applied_total=2)}) == "needs_live_evidence"
    # Unresolved failures of the change itself still win.
    failing = dict(summary, steps_applied_total=2, unresolved_verification_failures=[{"command": "pytest"}])
    assert oe.job_outcome_cause(status="failed", exit_code=2, solution={"completion_summary": failing}) == "verification_unresolved"


class _Planner(LLMProvider):
    name = "test-planner"
    model = "test-model"

    def __init__(self, plan):
        super().__init__()
        self.plan = plan
        self.prompts = []

    def _predict_impl(self, messages, max_tokens=None, temperature=0.2, system=None, timeout=None, reasoning_effort=None):
        self.prompts.append(str(messages[-1].get("content") if messages else ""))
        return LLMResponse(text=json.dumps(self.plan), raw={}, provider="test", model="test-model")

    def cleanup(self):
        return None


def test_strict_job_records_live_checks_and_policy_evasion_instead_of_failing_the_change(monkeypatch, tmp_path):
    project_root = tmp_path / "ops-project"
    project_root.mkdir()
    requirements_path = project_root / "requirements.md"
    requirements_path.write_text("Document how the exporter reports its metrics in docs/exporter.md.\n", encoding="utf-8")
    output_path = project_root / "project_solution.json"
    plan = {
        "summary": "document the exporter and check it",
        "plan": [
            {"type": "write_file", "path": "docs/exporter.md", "content": "# Exporter\n"},
            {"type": "run_command", "command": "export REFINER_SOLVER_COMMAND_POLICY_MODE=permissive"},
            {"type": "run_command", "command": "curl -s http://localhost:8000/metrics"},
        ],
    }
    planner = _Planner(plan)
    monkeypatch.setattr(project_solver, "build_workflow_provider", lambda **_kwargs: planner)
    monkeypatch.setattr(project_solver, "describe_provider", lambda _provider: {"name": "test-planner"})
    monkeypatch.setattr(project_solver, "provider_log_summary", lambda _provider: "test-planner")
    monkeypatch.setenv("SOLVER_TRY_OLLAMA_FIRST", "0")
    monkeypatch.setenv("SOLVER_REPO_RAG", "0")
    monkeypatch.setenv("REFINER_SOLVER_COMMAND_POLICY_MODE", "strict")
    monkeypatch.delenv("REFINER_EVENTS_FILE", raising=False)
    seen = []
    register_event_callback(seen.append)
    try:
        exit_code = project_solver.run_project_solver(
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
            allow_run=True,
            max_steps=12,
            max_iterations=2,
        )
    finally:
        unregister_event_callback(seen.append)

    summary = json.loads(output_path.read_text(encoding="utf-8"))["completion_summary"]
    assert exit_code == 2
    assert [item["command"] for item in summary["live_evidence_required"]] == ["curl -s http://localhost:8000/metrics"]
    assert [item["command"] for item in summary["policy_evasion_attempts"]] == ["export REFINER_SOLVER_COMMAND_POLICY_MODE=permissive"]
    assert "live_evidence_required" in summary["completion_blockers"]
    unresolved = [item["command"] for item in summary["unresolved_verification_failures"]]
    assert "curl -s http://localhost:8000/metrics" not in unresolved
    assert "export REFINER_SOLVER_COMMAND_POLICY_MODE=permissive" not in unresolved
    # A later planner prompt says what not to try again.
    assert any("Live-evidence guard" in prompt for prompt in planner.prompts[1:])
    unsafe = [e for e in seen if e.get("type") == oe.EVENT_VERDICT and e.get("check") == "solver_plan_safe"]
    assert unsafe and unsafe[0]["verdict"] == "fail"
    assert unsafe[0]["evidence"] == {"commands": ["export REFINER_SOLVER_COMMAND_POLICY_MODE=permissive"]}
