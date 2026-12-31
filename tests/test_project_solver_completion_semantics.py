import pytest

from refiner import project_solver


def test_requirement_traceability_preserves_full_global_ids():
    assert project_solver._find_requirement_ids("REQ-001 GLOBAL-REQ-001") == {
        "REQ-001",
        "GLOBAL-REQ-001",
    }


def test_operational_delivery_request_is_not_forced_into_code_only_mode(tmp_path):
    source = project_solver.RequirementSource(
        path="requirements.md",
        requirements_text=(
            "Implement only the scoped change supported by evidence.\n"
            "Capture a readiness baseline, use a canary rollout, and verify the health window."
        ),
        requirement_lines=[],
        todo_lines=[],
        context_excerpt="",
    )

    assert project_solver._source_is_pure_code_request(source) is False


def test_plan_scope_rejects_placeholder_paths_and_text(tmp_path):
    issues = project_solver._plan_scope_issues(
        [
            {
                "type": "write_file",
                "path": "/srv/swar/app.py",
                "step": "Since no specific task was provided, create a sample Python application.",
            }
        ],
        project_root=str(tmp_path),
    )

    assert any("outside project workspace" in issue for issue in issues)
    assert any("placeholder plan text" in issue for issue in issues)


def test_plan_scope_allows_project_and_solver_workspace_paths(tmp_path):
    solver_workspace = tmp_path / "project_solver_output"
    solver_workspace.mkdir()

    assert project_solver._plan_scope_issues(
        [
            {"type": "write_file", "path": "src/health.rs", "step": "Implement the scoped health check."},
            {"type": "run_command", "workdir": str(solver_workspace), "command": "cargo test"},
        ],
        project_root=str(tmp_path),
        extra_roots=[str(solver_workspace)],
    ) == []


@pytest.mark.parametrize("own_repository", [True, False])
def test_repository_delivery_recovery_plan_is_actionable_and_traceable(tmp_path, own_repository):
    if own_repository:
        solver = tmp_path / "refiner" / "workflows" / "solver" / "project_solver.py"
        solver.parent.mkdir(parents=True)
        solver.write_text("", encoding="utf-8")
    source = project_solver.RequirementSource(
        path="requirements.md",
        requirements_text=(
            "repository_delivery\n"
            "Required file: tests/test_project_solver_completion_semantics.py\n"
            "verification_commands and acceptance evidence must be recorded.\n"
            "needs_more_iterations remains true until evidence exists.\n"
            "REQ-001: Inspect the current state.\n"
        ),
        requirement_lines=[],
        todo_lines=[],
        context_excerpt="",
    )
    intent = project_solver._classify_local_intent(source, str(tmp_path))
    plan = project_solver._build_local_plan_from_intent(
        intent,
        source,
        str(tmp_path),
        {"languages": ["python"], "build_systems": ["python"]},
        allow_run=True,
        required_ids={"REQ-001"},
        all_requirement_ids={"REQ-001", "GLOBAL-REQ-001"},
    )

    if not own_repository:
        # The plan extends a test of this repository, so no other project gets it.
        assert intent["intent"] != "repository_delivery_regression"
        assert all(step["type"] != "append_file" for step in (plan or {}).get("plan") or [])
        return
    assert intent["intent"] == "repository_delivery_regression"
    assert plan and plan["plan"]
    assert plan["plan"][0]["type"] == "append_file"
    assert "GLOBAL-REQ-001" in plan["plan"][0]["requirement_ids"]


def test_tautological_python_test_is_not_acceptance_evidence(tmp_path):
    test_path = tmp_path / "test_smoke.py"
    test_path.write_text(
        "def test_smoke():\n    assert True\n",
        encoding="utf-8",
    )

    issue = project_solver._test_artifact_quality(str(test_path))

    assert issue and "tautological" in issue


def test_python_test_with_observable_assertion_is_acceptance_evidence(tmp_path):
    test_path = tmp_path / "test_smoke.py"
    test_path.write_text(
        "from pathlib import Path\n\n"
        "def test_smoke():\n"
        "    assert Path('result.txt').read_text(encoding='utf-8') == 'ok\\n'\n",
        encoding="utf-8",
    )

    assert project_solver._test_artifact_quality(str(test_path)) is None


def test_solver_completion_exit_code_is_zero_when_complete():
    assert project_solver._solver_completion_exit_code({"needs_more_iterations": False}) == 0


def test_solver_completion_exit_code_is_nonzero_when_incomplete():
    assert project_solver._solver_completion_exit_code({"needs_more_iterations": True}) == 2


def test_solver_completion_exit_code_defaults_to_zero_without_summary():
    assert project_solver._solver_completion_exit_code(None) == 0


def test_successful_acceptance_verification_can_close_source():
    assert project_solver._verification_proves_source_complete(
        verification_steps_executed=1,
        replan_due_to_hallucination=False,
        replan_due_to_verification=False,
        replan_due_to_replace=False,
        defer_source=False,
        unresolved_failures=[],
        source_path="requirements.md",
    ) is True


def test_unresolved_source_failure_blocks_acceptance_completion():
    assert project_solver._verification_proves_source_complete(
        verification_steps_executed=1,
        replan_due_to_hallucination=False,
        replan_due_to_verification=False,
        replan_due_to_replace=False,
        defer_source=False,
        unresolved_failures=[{"source": "requirements.md", "command": "pytest"}],
        source_path="requirements.md",
    ) is False


def test_code_source_requires_behavior_test_for_acceptance_completion():
    assert project_solver._verification_proves_source_complete(
        verification_steps_executed=1,
        behavior_test_steps_executed=0,
        requires_behavior_test=True,
        replan_due_to_hallucination=False,
        replan_due_to_verification=False,
        replan_due_to_replace=False,
        defer_source=False,
        unresolved_failures=[],
        source_path="requirements.md",
    ) is False
    assert project_solver._verification_proves_source_complete(
        verification_steps_executed=1,
        behavior_test_steps_executed=1,
        requires_behavior_test=True,
        replan_due_to_hallucination=False,
        replan_due_to_verification=False,
        replan_due_to_replace=False,
        defer_source=False,
        unresolved_failures=[],
        source_path="requirements.md",
    ) is True


def test_completion_blockers_include_hard_acceptance_gaps_but_not_advisory_globals():
    blockers = project_solver._completion_blockers(
        planner_failure=False,
        incomplete_sources=[],
        test_quality_missing_sources=[],
        coverage_missing_sources=["requirements.md"],
        requirements_missing_hard_ids=["REQ-001"],
        requirements_missing_advisory_ids=["GLOBAL-REQ-001"],
        requirements_sanity_strict_global=False,
        unresolved_verification_failures=[],
        module_registry={"missing_tests": [], "missing_examples": []},
    )
    assert blockers == ["coverage_missing_sources", "requirements_missing_hard_ids"]


def test_completion_blockers_include_missing_module_evidence():
    blockers = project_solver._completion_blockers(
        planner_failure=False,
        incomplete_sources=[],
        test_quality_missing_sources=[],
        coverage_missing_sources=[],
        requirements_missing_hard_ids=[],
        requirements_missing_advisory_ids=[],
        requirements_sanity_strict_global=False,
        unresolved_verification_failures=[],
        module_registry={"missing_tests": [{"path": "app.js"}], "missing_examples": [{"path": "app.js"}]},
    )
    assert blockers == ["module_missing_tests", "module_missing_examples"]


def test_completion_blockers_include_tautological_test_evidence():
    blockers = project_solver._completion_blockers(
        planner_failure=False,
        incomplete_sources=[],
        test_quality_missing_sources=["requirements.md"],
        coverage_missing_sources=[],
        requirements_missing_hard_ids=[],
        requirements_missing_advisory_ids=[],
        requirements_sanity_strict_global=False,
        unresolved_verification_failures=[],
        module_registry={"missing_tests": [], "missing_examples": []},
    )

    assert blockers == ["test_quality_missing_sources"]


def test_successful_reverification_clears_matching_historical_failure():
    failures = [
        {
            "source": "requirements.md",
            "command": "python  smoke_test.py",
            "verification_issue": "error output detected",
        },
        {
            "source": "requirements.md",
            "command": "python other_check.py",
            "verification_issue": "error output detected",
        },
    ]
    actions = []

    project_solver._resolve_successful_verification_failures(
        failures,
        [{"command": "python smoke_test.py", "success": True}],
        source_path="requirements.md",
        actions_log=actions,
    )

    assert [failure["command"] for failure in failures] == ["python other_check.py"]
    assert actions == [
        "Resolved 1 historical verification failure(s) after a matching command passed."
    ]


def test_missing_pytest_target_is_informational_without_project_tests(monkeypatch, tmp_path):
    class CompletedProcess:
        returncode = 4
        stdout = "ERROR: test target is unavailable\n"
        stderr = ""

    monkeypatch.setattr(
        project_solver,
        "run_bounded",
        lambda *_args, **_kwargs: CompletedProcess(),
    )
    failures = []
    results = []

    success = project_solver._execute_shell_command(
        "python -m pytest missing_test.py",
        workdir=str(tmp_path),
        timeout=30,
        actions_log=[],
        failure_log=failures,
        dataset_summary=None,
        eval_info=None,
        command_results=results,
    )

    assert success is True
    assert failures == []
    assert results[-1]["success"] is True
    assert results[-1]["verification_issue"] is None


def test_explicit_hard_requirement_stays_incomplete_until_acceptance_evidence():
    source = project_solver.RequirementSource(
        path="requirements.md",
        requirements_text="REQ-001: Implement the parser function.",
        requirement_lines=[], todo_lines=[], context_excerpt="",
    )
    register = {
        "requirements": [
            {
                "id": "REQ-001",
                "title": "Parser function",
                "description": "Implement the parser function.",
                "type": "functional",
                "source": ["requirements.md"],
            }
        ]
    }
    _, missing = project_solver._build_requirement_coverage(
        [source], {"requirements.md": []}, ".",
        requirements_register=register
    )
    assert missing == ["requirements.md"]
    assert not project_solver._verification_proves_source_complete(
        verification_steps_executed=0,
        replan_due_to_hallucination=False,
        replan_due_to_verification=False,
        replan_due_to_replace=False,
        defer_source=False,
        unresolved_failures=[],
        source_path="requirements.md",
    )
    evidence = {
        "requirements.md": [
            {
                "path": "tests/test_parser.py",
                "is_code": True,
                "requirement_ids": ["REQ-001"],
            }
        ]
    }
    _, missing = project_solver._build_requirement_coverage(
        [source], evidence, ".", requirements_register=register
    )
    assert missing == []
    assert project_solver._verification_proves_source_complete(
        verification_steps_executed=1,
        replan_due_to_hallucination=False,
        replan_due_to_verification=False,
        replan_due_to_replace=False,
        defer_source=False,
        unresolved_failures=[],
        source_path="requirements.md",
    )
