"""The solver and the delivery pipeline write below the project only."""

import json
import logging
import os
from pathlib import Path
import subprocess
import sys

import pytest

from refiner import project_solver
from refiner.llm_providers import LLMError
from refiner.workflows import project_files
from refiner.workflows.delivery import pipeline
from refiner.workflows.project_files import resolve_project_dir, resolve_project_file, usable_project_path
from refiner.workflows.solver.command_policy import evaluate_command_policy
from refiner.workflows.solver.memory import SolverEpisode

REPOSITORY = Path(__file__).resolve().parent.parent


@pytest.fixture(autouse=True)
def _log_every_path_again():
    project_files._log_skipped.cache_clear()


@pytest.fixture
def project(tmp_path):
    root = tmp_path / "project"
    root.mkdir()
    return root


@pytest.fixture
def elsewhere(tmp_path):
    folder = tmp_path / "elsewhere"
    folder.mkdir()
    (folder / "keep.txt").write_text("kept\n", encoding="utf-8")
    return folder


def _skipped(caplog):
    return [record.getMessage() for record in caplog.records if record.name == project_files.logger.name]


def _contents(folder):
    return {
        str(path.relative_to(folder)): path.read_text(encoding="utf-8")
        for path in sorted(folder.rglob("*"))
        if path.is_file()
    }


# --- the shared check ------------------------------------------------------


def test_a_link_inside_the_project_is_resolved(project):
    (project / "real").mkdir()
    (project / "real" / "notes.md").write_text("notes\n", encoding="utf-8")
    (project / "docs").symlink_to(project / "real")

    assert resolve_project_file(str(project), "docs/notes.md") == os.path.realpath(project / "real" / "notes.md")
    assert resolve_project_dir(str(project), "docs") == str(project / "real")
    assert usable_project_path(str(project), "docs") == str(project / "real")


@pytest.mark.parametrize("path", ["link.txt", "docs/keep.txt", "docs/new/file.txt", "../elsewhere/keep.txt"])
def test_a_path_that_leads_out_is_skipped_and_logged_once(project, elsewhere, caplog, path):
    (project / "link.txt").symlink_to(elsewhere / "keep.txt")
    (project / "docs").symlink_to(elsewhere)

    with caplog.at_level(logging.WARNING):
        assert resolve_project_file(str(project), path) is None
        assert resolve_project_dir(str(project), path) is None

    assert _skipped(caplog) == [f"Skipped {path!r}: it is not part of the project."]


def test_the_log_line_has_no_absolute_path(project, elsewhere, caplog):
    (project / "docs").symlink_to(elsewhere)

    with caplog.at_level(logging.WARNING):
        assert resolve_project_file(str(project), str(project / "docs" / "keep.txt")) is None
        assert resolve_project_file(str(project), str(elsewhere / "keep.txt")) is None

    assert _skipped(caplog) == [
        "Skipped 'docs/keep.txt': it is not part of the project.",
        "Skipped 'keep.txt': it is not part of the project.",
    ]


def test_a_folder_with_a_similar_name_is_not_the_project(project, tmp_path):
    (tmp_path / "project-2").mkdir()

    assert resolve_project_file(str(project), str(tmp_path / "project-2")) is None
    assert resolve_project_file(str(project), str(project)) == os.path.realpath(project)


def test_a_project_that_is_reached_through_a_link_keeps_its_paths(project, tmp_path):
    (tmp_path / "current").symlink_to(project)

    assert resolve_project_dir(str(tmp_path / "current"), "out") == str(tmp_path / "current" / "out")


def test_the_next_name_is_used_when_the_own_folder_leads_out(project, elsewhere):
    (project / "out").symlink_to(elsewhere)
    (project / "out_2").symlink_to(elsewhere / "missing")
    (project / "report.json").symlink_to(elsewhere / "keep.txt")

    assert usable_project_path(str(project), "out") == str(project / "out_3")
    assert usable_project_path(str(project), "report.json") == str(project / "report_2.json")
    assert usable_project_path(str(project), "new") == str(project / "new")


# --- the solver's output folder --------------------------------------------


def _find(text, project):
    return project_solver._find_existing_output_dir_from_requirements(text, str(project))


@pytest.mark.parametrize("text", ["Write the files to {root}/out please", "Write to ./out", "Use the output folder"])
def test_a_named_folder_of_the_project_is_used(project, text):
    (project / "out").mkdir()
    (project / "output").mkdir()

    found = _find(text.format(root=project), project)

    assert found == str(project / ("output" if "output folder" in text else "out"))


def test_the_end_of_a_relative_path_is_not_an_absolute_path(project, elsewhere, caplog):
    (project / "out").mkdir()

    with caplog.at_level(logging.WARNING):
        # "src/app" must not select a folder "/app".
        assert _find(f"Change src{elsewhere}/index.ts and src{elsewhere}", project) is None
        assert _find(f"Change src{project}/out", project) is None

    assert _skipped(caplog) == []


@pytest.mark.parametrize("text", ["Write to {elsewhere}", "Write to ../elsewhere", "Write to ./link", "Use the output folder"])
def test_a_folder_outside_the_project_is_not_used(project, elsewhere, caplog, text):
    (project / "link").symlink_to(elsewhere)
    (project / "output").symlink_to(elsewhere)

    with caplog.at_level(logging.WARNING):
        assert _find(text.format(elsewhere=elsewhere), project) is None

    assert len(_skipped(caplog)) == 1


def test_a_named_link_inside_the_project_gives_the_folder_itself(project):
    (project / "generated").mkdir()
    (project / "output").symlink_to(project / "generated")

    assert _find("Use the output folder", project) == str(project / "generated")


class _FailingPlanner:
    name = "test-planner"
    model = "test-model"

    def predict(self, *_args, **_kwargs):
        raise LLMError("HTTP POST failed: Read timed out")

    def cleanup(self):
        return None


@pytest.fixture
def run_solver(project, tmp_path, monkeypatch):
    monkeypatch.setattr(project_solver, "build_workflow_provider", lambda **_kwargs: _FailingPlanner())
    monkeypatch.setattr(project_solver, "describe_provider", lambda _provider: {"name": "test-planner"})
    monkeypatch.setattr(project_solver, "provider_log_summary", lambda _provider: "test-planner")
    monkeypatch.setenv("SOLVER_TRY_OLLAMA_FIRST", "0")

    def _run(**options):
        report = tmp_path / "report.json"
        project_solver.run_project_solver(
            str(project),
            requirements_path=str(project / "REQUIREMENTS.md"),
            output_path=str(report),
            llm_provider="openai",
            llm_model="test-model",
            ollama_base_url=None,
            llm_max_tokens=128,
            llm_temperature=0.2,
            llm_timeout=5,
            llm_reasoning_effort=None,
            llm_api_key=None,
            max_steps=2,
            max_iterations=1,
            **options,
        )
        return json.loads(report.read_text(encoding="utf-8"))

    return _run


def test_the_solver_uses_its_default_folder(project, run_solver):
    (project / "REQUIREMENTS.md").write_text("REQ-001: Add a login page.\n", encoding="utf-8")

    assert run_solver()["solver_workspace"] == "project_solver_output"
    assert (project / "project_solver_output").is_dir()


def test_the_solver_never_works_in_a_folder_outside_the_project(project, elsewhere, run_solver):
    (project / "REQUIREMENTS.md").write_text(
        f"REQ-001: Add a login page in {elsewhere} and use the workspace.\n", encoding="utf-8"
    )
    (project / "workspace").symlink_to(elsewhere)
    (project / "project_solver_output").symlink_to(elsewhere)

    report = run_solver()

    assert report["solver_workspace"] == "project_solver_output_2"
    assert (project / "project_solver_output_2").is_dir()
    assert _contents(elsewhere) == {"keep.txt": "kept\n"}


def test_the_solver_works_in_a_folder_that_the_requirements_name(project, run_solver):
    (project / "REQUIREMENTS.md").write_text("REQ-001: Add a login page. Write to ./generated\n", encoding="utf-8")
    (project / "real").mkdir()
    (project / "generated").symlink_to(project / "real")

    report = run_solver()

    assert report["solver_workspace"] == "real"
    assert report["solver_workspace_implied"] is True


def test_a_relative_output_folder_has_to_be_in_the_project(project, elsewhere, run_solver):
    (project / "REQUIREMENTS.md").write_text("REQ-001: Add a login page.\n", encoding="utf-8")
    (project / "link").symlink_to(elsewhere)
    (project / "real").mkdir()
    (project / "inside").symlink_to(project / "real")

    for path in ("../elsewhere", "link", "link/new"):
        with pytest.raises(ValueError, match="must be inside the project root"):
            run_solver(project_output_dir=path)
    assert run_solver(project_output_dir="inside")["solver_workspace"] == "real"
    assert _contents(elsewhere) == {"keep.txt": "kept\n"}


def test_an_output_folder_given_in_the_job_may_be_outside(project, tmp_path, run_solver):
    (project / "REQUIREMENTS.md").write_text("REQ-001: Add a login page.\n", encoding="utf-8")

    report = run_solver(project_output_dir=str(tmp_path / "given"))

    assert report["solver_workspace"] == str(tmp_path / "given")
    assert (tmp_path / "given").is_dir()


def test_the_configured_output_folder_has_to_be_in_the_project(project, elsewhere):
    workspace = project / "delivery_pipeline_output" / "workspaces" / "v1" / "test"
    workspace.mkdir(parents=True)
    (project / "link").symlink_to(elsewhere)

    def _choose(configured, given="given"):
        return pipeline._solver_output_dir(
            configured, given, solver_root=str(workspace), project_root=str(project)
        )

    assert _choose("generated") == str(workspace / "generated")
    assert _choose(str(project / "generated")) == os.path.realpath(project / "generated")
    assert _choose(None) == _choose("") == "given"
    assert _choose(str(elsewhere)) == _choose("../out") == _choose(str(project / "link")) == "given"
    assert _choose(str(elsewhere), given=None) is None


# --- the solver's own files ------------------------------------------------


def _record_state(project):
    """Write both state files, as a run does."""

    project_solver._solver_episode_store(str(project)).record(
        SolverEpisode(
            episode_id="1",
            source_path="REQUIREMENTS.md",
            iteration=1,
            created_at="2026-01-01T00:00:00Z",
            outcome="success",
            summary="done",
        )
    )
    project_solver._solver_command_trust_store(str(project)).record(
        evaluate_command_policy("python -m pytest -q"), success=True, exit_code=0
    )


def test_the_solver_keeps_its_state_in_the_project(project):
    _record_state(project)

    assert set(_contents(project)) == {".refiner/solver_episodes.jsonl", ".refiner/command_trust.json"}


@pytest.mark.parametrize("linked", [".refiner", ".refiner/solver_episodes.jsonl"])
def test_state_that_leads_out_of_the_project_lasts_for_the_run(project, elsewhere, linked):
    link = project / linked
    link.parent.mkdir(exist_ok=True)
    link.symlink_to(elsewhere if linked == ".refiner" else elsewhere / "keep.txt")

    _record_state(project)

    path = project_solver._solver_state_path(str(project), "solver_episodes.jsonl")
    assert os.path.basename(path) == "solver_episodes.jsonl"
    assert not path.startswith((str(project), str(elsewhere)))
    assert os.path.isfile(path)
    assert _contents(elsewhere) == {"keep.txt": "kept\n"}


def test_the_state_of_a_run_is_one_folder_that_is_removed(project, elsewhere):
    (project / ".refiner").symlink_to(elsewhere)
    code = (
        "import os, sys\n"
        "from refiner import project_solver\n"
        "paths = [project_solver._solver_state_path(sys.argv[1], name) for name in ('a.json', 'b.json')]\n"
        "folder, = {os.path.dirname(path) for path in paths}\n"
        "open(paths[0], 'w').close()\n"
        "print(folder)\n"
    )

    result = subprocess.run(
        [sys.executable, "-c", code, str(project)], cwd=REPOSITORY, capture_output=True, text=True, check=True
    )

    folder = result.stdout.strip().splitlines()[-1]
    assert os.path.basename(folder).startswith("refiner-state-")
    assert not os.path.exists(folder)


def test_gitignore_is_extended_in_the_project_only(project, elsewhere):
    (project / ".git").mkdir()
    (project / ".gitignore").symlink_to(elsewhere / "keep.txt")
    actions = []

    assert project_solver._ensure_gitignore(str(project), actions) is None
    assert actions == ["Left .gitignore as it is: it is not part of the project."]
    assert _contents(elsewhere) == {"keep.txt": "kept\n"}

    (project / "shared.gitignore").write_text("*.log\n", encoding="utf-8")
    (project / ".gitignore").unlink()
    (project / ".gitignore").symlink_to(project / "shared.gitignore")

    assert project_solver._ensure_gitignore(str(project), actions)["changed"] is True
    assert (project / ".gitignore").is_symlink()
    assert ".refiner/" in (project / "shared.gitignore").read_text(encoding="utf-8")


def test_the_default_result_file_is_in_the_project(project, elsewhere, monkeypatch):
    from refiner.runtime import run_refiner

    (project / "project_solution.json").symlink_to(elsewhere / "keep.txt")
    seen = []
    monkeypatch.setattr(
        project_solver, "run_project_solver", lambda _root, **options: seen.append(options["output_path"]) or 0
    )

    for output in (None, str(elsewhere / "given.json")):
        run_refiner._run_project_solver(
            project_root=str(project),
            requirements_path=None,
            output=output,
            llm_provider="openai",
            llm_model="test-model",
        )

    assert seen == [str(project / "project_solution_2.json"), str(elsewhere / "given.json")]
