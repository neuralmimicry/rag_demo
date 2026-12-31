"""The solver and the delivery pipeline read files of the project only."""

import json
import logging
import os

import pytest

from refiner import project_solver
from refiner.runtime.env import JOB_USER_SECRET_NAMES_ENV
from refiner.workflows import project_files
from refiner.workflows.delivery import pipeline
from refiner.workflows.project_files import ConfigPaths
from refiner.workflows.solver import repo_context

INSIDE = "INSIDE_MARK"
OUTSIDE = "OUTSIDE_MARK"


@pytest.fixture(autouse=True)
def _log_every_path_again(monkeypatch):
    monkeypatch.delenv(JOB_USER_SECRET_NAMES_ENV, raising=False)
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
    return folder


def _skipped(caplog):
    return [record.getMessage() for record in caplog.records if record.name == project_files.logger.name]


def _source(text, path="requirements.md"):
    return project_solver.RequirementSource(
        path=path, requirements_text=text, requirement_lines=[], todo_lines=[], context_excerpt=""
    )


def _module_registry(root):
    steps = {"requirements.md": [{"is_code": True, "path": "module.py", "summary": "step"}]}
    return project_solver._build_module_registry(None, steps, str(root))


# reader -> (file that it reads, content with a mark, call)
PYTHON = '"""{mark} sample."""\nassert True  # {mark}\n'
READERS = {
    "requirements": ("README.md", "The page must show {mark}.\n", lambda root: project_solver.scan_project_requirements(root)),
    "todo lines": ("app.py", "# TODO: add {mark}\n", lambda root: project_solver.scan_project_requirements(root)),
    "sample code": ("sample_app.py", PYTHON, lambda root: project_solver._collect_sample_code_map(root)),
    "helper modules": (
        "helper.py", 'def {mark}():\n    """{mark}"""\n', lambda root: project_solver._collect_helper_module_summaries(root)
    ),
    "evaluation data": ("eval_data.json", '[{{"{mark}": 1}}]', lambda root: project_solver._collect_eval_data_schema(root)),
    "related tests": (
        "tests/test_task1.py", "assert '{mark}'\n", lambda root: project_solver._collect_related_test_snippets("task1.md", root)
    ),
    "named files": (
        "docs/notes.md", "{mark}\n",
        lambda root: project_solver._collect_explicit_file_excerpts(_source("Change docs/notes.md"), root),
    ),
    "repository index": (
        "src/app.py", "def {mark}():\n    pass\n",
        lambda root: [vars(item) for item in repo_context.RepoIndex.build(root).files],
    ),
    "module registry": ("module.py", PYTHON, _module_registry),
    "documents": (
        "docs/runbook.md", "{mark}\n",
        lambda root: pipeline._resolve_rag_documents(ConfigPaths(root), {"auto_sources": True}, []),
    ),
    "named documents": (
        "notes/plan.txt", "{mark}\n",
        lambda root: pipeline._resolve_rag_documents(
            ConfigPaths(root), {"auto_sources": False, "sources": ["notes/plan.txt"]}, []
        ),
    ),
}


@pytest.mark.parametrize("reader", READERS)
def test_a_file_of_the_project_is_read(project, reader):
    name, content, read = READERS[reader]
    (project / name).parent.mkdir(exist_ok=True)
    (project / name).write_text(content.format(mark=INSIDE), encoding="utf-8")

    assert INSIDE in repr(read(str(project)))


@pytest.mark.parametrize("reader", READERS)
def test_a_link_to_a_file_of_the_project_is_read(project, reader):
    name, content, read = READERS[reader]
    (project / "real").mkdir()
    (project / "real" / f"kept{os.path.splitext(name)[1]}").write_text(content.format(mark=INSIDE), encoding="utf-8")
    (project / name).parent.mkdir(exist_ok=True)
    (project / name).symlink_to(project / "real" / f"kept{os.path.splitext(name)[1]}")

    found = read(str(project))

    assert INSIDE in repr(found)
    assert os.path.basename(name) in repr(found)


@pytest.mark.parametrize("reader", READERS)
def test_a_link_that_leads_out_is_skipped(project, elsewhere, caplog, reader):
    name, content, read = READERS[reader]
    (elsewhere / "file").write_text(content.format(mark=OUTSIDE), encoding="utf-8")
    (project / name).parent.mkdir(exist_ok=True)
    (project / name).symlink_to(elsewhere / "file")

    with caplog.at_level(logging.WARNING):
        found = read(str(project))

    assert OUTSIDE not in repr(found)
    assert _skipped(caplog) == [f"Skipped {name!r}: it is not part of the project."]


@pytest.mark.parametrize("reader", ["related tests", "named files", "named documents"])
def test_a_folder_link_in_a_longer_path_is_resolved(project, elsewhere, reader):
    name, content, read = READERS[reader]
    folder, file_name = name.split("/")
    (project / "real").mkdir()
    for place, mark in ((elsewhere, OUTSIDE), (project / "real", INSIDE)):
        (place / file_name).write_text(content.format(mark=mark), encoding="utf-8")

    (project / folder).symlink_to(elsewhere)
    assert OUTSIDE not in repr(read(str(project)))
    (project / folder).unlink()
    (project / folder).symlink_to(project / "real")
    assert INSIDE in repr(read(str(project)))


def test_the_data_folder_is_listed_in_the_project_only(project, elsewhere):
    (elsewhere / "outside.pdf").write_text("a\n", encoding="utf-8")
    (project / "real").mkdir()
    (project / "real" / "inside.pdf").write_text("a\n", encoding="utf-8")

    (project / "data").symlink_to(elsewhere)
    assert project_solver._collect_dataset_summary(str(project))["files"] == []
    (project / "data").unlink()
    (project / "data").symlink_to(project / "real")
    assert project_solver._collect_dataset_summary(str(project))["files"] == ["inside.pdf"]


def test_the_solver_workspace_may_link_to_the_project(project, elsewhere):
    workspace = elsewhere / "workspace"
    workspace.mkdir()
    (project / "README.md").write_text(f"The page must show {INSIDE}.\n", encoding="utf-8")
    (elsewhere / "file").write_text(f"The page must show {OUTSIDE}.\n", encoding="utf-8")
    (workspace / "README.md").symlink_to(project / "README.md")
    (workspace / "SPEC.md").symlink_to(elsewhere / "file")

    found = repr(project_solver._scan_requirements_root(
        str(workspace), root_display="workspace", max_files=9, max_file_bytes=9000, max_context_files=9,
        max_code_files=9, extra_roots=(str(project),),
    ))

    assert INSIDE in found and OUTSIDE not in found


# --- paths in the config ---------------------------------------------------


@pytest.mark.parametrize("path", ["{elsewhere}/plan.txt", "../elsewhere/plan.txt", "link/plan.txt"])
@pytest.mark.parametrize("as_entry", [str, lambda path: {"path": path}], ids=["text", "entry"])
def test_documents_that_a_config_names_are_in_the_project(project, elsewhere, caplog, path, as_entry):
    (elsewhere / "plan.txt").write_text(OUTSIDE, encoding="utf-8")
    (project / "own.txt").write_text(INSIDE, encoding="utf-8")
    (project / "link").symlink_to(elsewhere)
    path = path.format(elsewhere=elsewhere)
    sources = {"auto_sources": False, "sources": [as_entry(path), as_entry("own.txt")]}

    def _read(allow_absolute):
        docs = pipeline._resolve_rag_documents(ConfigPaths(str(project), allow_absolute), sources, [])
        return [doc.text for doc in docs]

    with caplog.at_level(logging.WARNING):
        assert _read(False) == [INSIDE]
    lines = _skipped(caplog)
    assert len(lines) == 1 and str(elsewhere) not in lines[0]
    # A config that was given from outside may name an absolute path.
    assert _read(True) == ([OUTSIDE, INSIDE] if os.path.isabs(path) else [INSIDE])


@pytest.fixture
def run(project, tmp_path, monkeypatch):
    """Run the pipeline once with a config that lies in the project."""

    monkeypatch.setattr(pipeline, "_git_version", lambda _root: "v1")

    def _run(config, **options):
        (project / "pipeline.json").write_text(
            json.dumps({"stages": [{"name": "test", "commands": []}], **config}), encoding="utf-8"
        )
        pipeline.run_delivery_pipeline(
            str(project), config_path=str(project / "pipeline.json"), output_path=str(tmp_path / "report.json"),
            **options,
        )
        return json.loads((tmp_path / "report.json").read_text(encoding="utf-8"))

    return _run


@pytest.mark.parametrize("path, used", [
    ("{elsewhere}/plan.md", False), ("../elsewhere/plan.md", False), ("link/plan.md", False), ("linked.md", False),
    ("own.md", True), ("inside/own.md", True),
])
def test_the_requirements_of_the_solver_are_in_the_project(run, project, elsewhere, monkeypatch, path, used):
    (elsewhere / "plan.md").write_text(OUTSIDE, encoding="utf-8")
    (project / "docs").mkdir()
    for place in (project, project / "docs"):
        (place / "own.md").write_text(INSIDE, encoding="utf-8")
    (project / "link").symlink_to(elsewhere)
    (project / "linked.md").symlink_to(elsewhere / "plan.md")
    (project / "inside").symlink_to(project / "docs")
    seen = []
    monkeypatch.setattr(pipeline, "run_project_solver", lambda _root, **options: seen.append(options) or 1)

    run(
        {
            "stages": [{"name": "test", "commands": ["exit 1"]}],
            "auto_recover": False,
            "solver_fallback": {
                "enabled": True, "on_failure_types": ["any"], "llm_provider": "openai",
                "requirements_path": path.format(elsewhere=elsewhere),
            },
        },
        allow_run=True,
    )

    assert len(seen) == 1
    with open(seen[0]["requirements_path"], encoding="utf-8") as handle:
        text = handle.read()
    assert OUTSIDE not in text
    assert (text == INSIDE) is used


# --- copies ----------------------------------------------------------------


def _contents(folder):
    return {
        str(path.relative_to(folder)): path.read_text(encoding="utf-8")
        for path in sorted(folder.rglob("*"))
        if path.is_file()
    }


def _links(root, elsewhere):
    """A folder with a file, links that stay in it and links that lead out of it."""

    (elsewhere / "secret.txt").write_text(OUTSIDE, encoding="utf-8")
    (root / "src").mkdir(parents=True)
    (root / "src" / "own.txt").write_text(INSIDE, encoding="utf-8")
    (root / "file.txt").symlink_to(root / "src" / "own.txt")
    (root / "folder").symlink_to(root / "src")
    (root / "out.txt").symlink_to(elsewhere / "secret.txt")
    (root / "out").symlink_to(elsewhere)
    (root / "src" / "nested.txt").symlink_to(elsewhere / "secret.txt")
    (root / "src" / "missing.txt").symlink_to(elsewhere / "missing.txt")


COPIED = {"file.txt": INSIDE, os.path.join("folder", "own.txt"): INSIDE, os.path.join("src", "own.txt"): INSIDE}


def test_a_stage_workspace_has_files_of_the_project_only(run, project, elsewhere, caplog):
    _links(project, elsewhere)

    with caplog.at_level(logging.WARNING):
        report = run({})

    copied = _contents(project / "delivery_pipeline_output" / "workspaces" / "v1" / "test")
    assert copied.pop("pipeline.json")
    assert copied == COPIED
    assert report["status"] == "planned"
    assert sorted(_skipped(caplog)) == [
        f"Skipped {name!r}: it is not part of the project."
        for name in ("folder/missing.txt", "folder/nested.txt", "out", "out.txt", "src/missing.txt", "src/nested.txt")
    ]


@pytest.mark.parametrize("given", [False, True])
def test_the_overlay_is_a_folder_of_the_project_or_the_given_one(run, project, elsewhere, tmp_path, given):
    overlay = tmp_path / "overlay"
    _links(overlay, elsewhere)
    (tmp_path / "solution.json").write_text(json.dumps({"solver_workspace": str(overlay)}), encoding="utf-8")
    options = {"project_output_dir": str(overlay)} if given else {}

    report = run({}, project_solution_path=str(tmp_path / "solution.json"), **options)

    copied = _contents(project / "delivery_pipeline_output" / "workspaces" / "v1" / "test")
    copied.pop("pipeline.json")
    assert copied == (COPIED if given else {})
    assert report["solver_summary"]["solver_workspace_path"] == (str(overlay) if given else None)


@pytest.mark.parametrize("name, used", [("generated", True), ("inside", True), ("link", False), ("../elsewhere", False)])
def test_the_overlay_that_a_result_names(run, project, elsewhere, tmp_path, name, used):
    (project / "generated").mkdir()
    (project / "generated" / "new.txt").write_text(INSIDE, encoding="utf-8")
    (elsewhere / "new.txt").write_text(OUTSIDE, encoding="utf-8")
    (project / "inside").symlink_to(project / "generated")
    (project / "link").symlink_to(elsewhere)
    (tmp_path / "solution.json").write_text(json.dumps({"solver_workspace": name}), encoding="utf-8")

    run({}, project_solution_path=str(tmp_path / "solution.json"))

    copied = _contents(project / "delivery_pipeline_output" / "workspaces" / "v1" / "test")
    assert copied.get("new.txt") == (INSIDE if used else None)
    assert OUTSIDE not in "".join(copied.values())


def test_an_artifact_folder_is_copied_without_links_that_lead_out(tmp_path, project, elsewhere):
    workspace = tmp_path / "workspaces" / "test"
    _links(workspace / "dist", elsewhere)
    (workspace / "build.txt").write_text(INSIDE, encoding="utf-8")
    (workspace / "dist" / "build.txt").symlink_to(workspace / "build.txt")

    result = pipeline._collect_artifacts(
        pipeline.PipelineStage(name="test", artifacts=["dist"]),
        project_root=str(project), workspace=str(workspace), artifacts_root=str(project / "artifacts"), version="v1",
    )

    assert [item["status"] for item in result] == ["copied"]
    assert _contents(project / "artifacts" / "v1" / "test" / "dist") == {**COPIED, "build.txt": INSIDE}


def test_a_link_in_the_workspace_that_stays_in_the_project_is_followed(run, project):
    (project / "real").mkdir()
    (project / "docs").mkdir()
    (project / "docs" / "guide.txt").write_text(INSIDE, encoding="utf-8")
    workspace = project / "delivery_pipeline_output" / "workspaces" / "v1" / "test"
    workspace.mkdir(parents=True)
    (workspace / "docs").symlink_to(project / "real")

    assert run({})["status"] == "planned"

    assert (workspace / "docs").is_symlink()
    assert (project / "real" / "guide.txt").read_text(encoding="utf-8") == INSIDE
