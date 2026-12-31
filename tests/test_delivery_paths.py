"""The folders, deletes and approvals of the delivery pipeline."""

import json
import logging
import os
from pathlib import Path

import pytest

from refiner.integrations.vcs import workflow as vcs_workflow
from refiner.runtime.env import JOB_USER_SECRET_NAMES_ENV
from refiner.workflows import project_files
from refiner.workflows.delivery import pipeline
from refiner.workflows.project_files import ConfigPaths, is_single_name, path_without_links

VERSION = "v1"


@pytest.fixture(autouse=True)
def _log_every_path_again(monkeypatch):
    monkeypatch.delenv(JOB_USER_SECRET_NAMES_ENV, raising=False)
    monkeypatch.setattr(pipeline, "_git_version", lambda _root: VERSION)
    project_files._log_skipped.cache_clear()


@pytest.fixture
def project(tmp_path):
    root = tmp_path / "project"
    root.mkdir()
    (root / "README.md").write_text("demo\n", encoding="utf-8")
    return root


@pytest.fixture
def elsewhere(tmp_path):
    folder = tmp_path / "elsewhere"
    folder.mkdir()
    (folder / "keep.txt").write_text("kept\n", encoding="utf-8")
    return folder


@pytest.fixture
def run(project, tmp_path):
    """Run the pipeline with a config that lies in the project, or outside of it."""

    def _run(config, *, given_from_outside=False, allow_run=False, **options):
        config = {"stages": [{"name": "test", "commands": []}], **config}
        path = (tmp_path if given_from_outside else project) / "pipeline.json"
        path.write_text(json.dumps(config), encoding="utf-8")
        options.setdefault("output_path", str(tmp_path / "report.json"))
        pipeline.run_delivery_pipeline(str(project), config_path=str(path), allow_run=allow_run, **options)
        if options["output_path"] is None:
            return None
        return json.loads((tmp_path / "report.json").read_text(encoding="utf-8"))

    return _run


def _contents(folder):
    return {
        str(path.relative_to(folder)): path.read_text(encoding="utf-8")
        for path in sorted(folder.rglob("*"))
        if path.is_file()
    }


KEPT = {"keep.txt": "kept\n"}

# --- names -----------------------------------------------------------------


@pytest.mark.parametrize("name", ["", " ", ".", "..", "a/b", "/a", "a/", "../a", "a\\b", "a\0b"])
def test_these_names_are_not_a_single_folder_name(name):
    assert not is_single_name(name)


@pytest.mark.parametrize("name", ["a", ".ok", "...", "a..b", "unit tests", "v1.2-3"])
def test_these_names_are_a_single_folder_name(name):
    assert is_single_name(name)


@pytest.mark.parametrize("name", ["..", ".", "../../x", "a/b", "/x"])
@pytest.mark.parametrize("given_from_outside", [False, True])
def test_a_stage_name_is_a_single_folder_name(run, name, given_from_outside):
    with pytest.raises(ValueError, match="must be a single folder name"):
        run({"stages": [{"name": name, "commands": []}]}, given_from_outside=given_from_outside)


@pytest.mark.parametrize("tag", ["..", ".", "-..-", "../..", "/"])
def test_a_version_is_a_single_folder_name(run, monkeypatch, tag):
    monkeypatch.setattr(pipeline, "_git_version", lambda _root: tag)

    version = run({})["version"]

    assert is_single_name(version)
    assert version in {"unknown", "..-.."}


# --- folders of the config -------------------------------------------------

FOLDERS = {
    "output_dir": ("output_dir", "delivery_pipeline_output"),
    "workspace_root": ("workspace_root", "delivery_pipeline_output/workspaces"),
    "artifacts_root": ("artifacts_root", "delivery_pipeline_output/artifacts"),
    "approvals": ("approvals_dir", "delivery_pipeline_output/approvals"),
}


def _folder_config(key, value):
    return {key: {"base_dir": value} if key == "approvals" else value}


@pytest.mark.parametrize("key", FOLDERS)
@pytest.mark.parametrize("value", ["{elsewhere}/new", "../elsewhere/new", "link/new"])
def test_a_config_of_the_project_keeps_its_folders_in_the_project(run, project, elsewhere, caplog, key, value):
    (project / "link").symlink_to(elsewhere)

    with caplog.at_level(logging.WARNING):
        report = run(_folder_config(key, value.format(elsewhere=elsewhere)))

    reported, default = FOLDERS[key]
    assert report[reported] == str(project / default)
    assert _contents(elsewhere) == KEPT and os.listdir(elsewhere) == ["keep.txt"]
    lines = [record.getMessage() for record in caplog.records if record.name == project_files.logger.name]
    name = "new" if value.startswith("{") else value
    assert lines.count(f"Skipped {name!r}: it is not part of the project.") == 1
    assert not any(str(elsewhere) in line for line in lines)


@pytest.mark.parametrize("key", FOLDERS)
def test_a_link_inside_the_project_keeps_working(run, project, key):
    (project / "real").mkdir()
    (project / "link").symlink_to(project / "real")

    report = run(_folder_config(key, "link/new"))

    assert report[FOLDERS[key][0]] == str(project / "real" / "new")
    assert (project / "real" / "new").is_dir()


@pytest.mark.parametrize("key", FOLDERS)
def test_a_config_from_outside_may_name_absolute_folders(run, project, elsewhere, key):
    reported = FOLDERS[key][0]

    assert run(_folder_config(key, str(elsewhere / "new")), given_from_outside=True)[reported] == str(
        elsewhere / "new"
    )
    assert (elsewhere / "new").is_dir()
    # A relative folder starts at the project and stays there.
    assert run(_folder_config(key, "../elsewhere/other"), given_from_outside=True)[reported] == str(
        project / FOLDERS[key][1]
    )
    assert not (elsewhere / "other").exists()


def test_a_config_is_of_the_project_by_its_place_or_its_target(project, elsewhere, monkeypatch):
    (elsewhere / "pipeline.json").write_text("{}", encoding="utf-8")
    (project / "own.json").write_text("{}", encoding="utf-8")
    (project / "linked.json").symlink_to(elsewhere / "pipeline.json")
    (elsewhere / "linked.json").symlink_to(project / "own.json")

    def _allowed(path):
        return ConfigPaths.for_config(str(project), str(path)).allow_absolute

    assert not _allowed(project / "own.json")
    assert not _allowed(project / "linked.json")
    assert not _allowed(elsewhere / "linked.json")
    assert _allowed(elsewhere / "pipeline.json")
    monkeypatch.setenv(JOB_USER_SECRET_NAMES_ENV, "")
    assert not _allowed(elsewhere / "pipeline.json")


@pytest.mark.parametrize("folder", ["", "/workspaces", "/artifacts", "/approvals"])
def test_a_default_folder_that_leads_out_gets_the_next_name(run, project, elsewhere, folder):
    link = project / f"delivery_pipeline_output{folder}"
    link.parent.mkdir(exist_ok=True)
    link.symlink_to(elsewhere)

    report = run({"versioning": {"write_file": True, "file": "VERSION"}})

    assert report["status"] == "planned"
    assert str(project / f"delivery_pipeline_output{folder}_2") in {
        report["output_dir"], report["workspace_root"], report["artifacts_root"], report["approvals_dir"]
    }
    assert _contents(elsewhere) == KEPT and os.listdir(elsewhere) == ["keep.txt"]


def test_the_configured_output_folder_of_the_solver(project, elsewhere):
    workspace = project / "delivery_pipeline_output" / "workspaces" / VERSION / "test"
    workspace.mkdir(parents=True)
    (project / "link").symlink_to(elsewhere)

    def _choose(configured, given="given", allow_absolute=False):
        return pipeline._solver_output_dir(
            configured, given, solver_root=str(workspace), paths=ConfigPaths(str(project), allow_absolute)
        )

    assert _choose("generated") == str(workspace / "generated")
    assert _choose(str(project / "generated")) == str(project / "generated")
    assert _choose(None) == _choose("") == "given"
    assert _choose(str(elsewhere)) == _choose("../out") == _choose(str(project / "link")) == "given"
    assert _choose(str(elsewhere), given=None) is None
    assert _choose(str(elsewhere), allow_absolute=True) == str(elsewhere)
    assert _choose("../out", allow_absolute=True) == "given"


# --- files that the pipeline writes ----------------------------------------


@pytest.mark.parametrize("location", ["output", "project"])
def test_the_version_file_is_written_in_the_project(run, project, elsewhere, location):
    def _write(name):
        return run({"versioning": {"write_file": True, "file": name, "location": location}})["version_file"]

    (project / "link").symlink_to(elsewhere / "keep.txt")
    base = project if location == "project" else project / "delivery_pipeline_output"

    assert _write("info/VERSION") == str(base / "info" / "VERSION")
    assert (base / "info" / "VERSION").read_text(encoding="utf-8") == f"{VERSION}\n"
    for name in (str(elsewhere / "keep.txt"), "../../elsewhere/keep.txt", str(project / "link")):
        assert _write(name) is None
    assert _contents(elsewhere) == KEPT


def test_the_report_and_the_context_files_do_not_follow_links_that_lead_out(run, project, elsewhere):
    output = project / "delivery_pipeline_output"
    paths = ConfigPaths(str(project))
    output.mkdir()
    for name in (f"pipeline_report_{VERSION}.json", "rag", "solver_context", "security_issues.jsonl"):
        (output / name).symlink_to(elsewhere / "keep.txt" if "." in name else elsewhere)

    run({}, output_path=None)
    rag = pipeline._write_rag_context(
        paths=paths, output_dir=str(output), stage_name="test", query="q", matches=[], context="c",
        context_file=str(elsewhere / "keep.txt"),
    )
    context = pipeline._write_solver_context(
        paths=paths, output_dir=str(output), project_root=str(project), solver_workspace=None,
        stage_name="test", command="true", failure_type="any", failure_summary="",
    )
    issues = pipeline._append_security_issue(
        str(output), paths=paths, stage_name="test", command_results=[], remediation_results=[]
    )

    assert (output / f"pipeline_report_{VERSION}_2.json").is_file()
    assert rag == {
        "context_path": str(output / "rag_2" / "test_context.md"),
        "meta_path": str(output / "rag_2" / "test_matches.json"),
    }
    assert context == str(output / "solver_context_2" / "test_failure_context.md")
    assert issues == str(output / "security_issues_2.jsonl")
    assert _contents(elsewhere) == KEPT


@pytest.mark.parametrize(
    "context_file, written",
    [("notes/new/context.md", "notes/new/context.md"), ("../../elsewhere/new/context.md", "rag/test_context.md")],
)
def test_the_folder_of_a_context_file_is_created_in_the_project_only(run, project, elsewhere, context_file, written):
    stage = {"name": "test", "commands": [], "rag": {"query": "demo", "context_file": context_file}}

    report = run({"rag": {"enabled": True}, "stages": [stage]}, allow_run=True)

    context_path = project / "delivery_pipeline_output" / written
    assert report["stages"][0]["rag"]["context_path"] == str(context_path)
    assert context_path.is_file()
    assert [path.name for path in elsewhere.iterdir()] == ["keep.txt"]


def test_our_own_config_writes_each_context_file_where_it_is_announced(project):
    config = json.loads((Path(__file__).resolve().parents[1] / "delivery_pipeline.json").read_text(encoding="utf-8"))
    output = str(project / config["output_dir"])
    written, announced = {}, {}
    for stage in config["stages"]:
        context_file = (stage.get("rag") or {}).get("context_file")
        if context_file:
            written[stage["name"]] = ConfigPaths(str(project)).resolve(context_file, base=output)
        for call in stage.get("mcp_calls") or []:
            notes_path = (call.get("arguments") or {}).get("notes_path")
            if notes_path:
                announced[stage["name"]] = pipeline._render_template(notes_path, {"output_dir": output})

    assert written and announced
    assert {os.path.dirname(path) for path in written.values()} == {os.path.join(output, "rag")}
    assert announced == {name: written.get(name) for name in announced}


# --- the workspace of a stage ----------------------------------------------


def _workspaces(project):
    return project / "delivery_pipeline_output" / "workspaces"


def test_a_workspace_is_deleted_and_filled_again(run, project):
    stale = _workspaces(project) / VERSION / "test" / "stale.txt"
    stale.parent.mkdir(parents=True)
    stale.write_text("stale\n", encoding="utf-8")

    assert run({"clean_workspaces": False})["status"] == "planned"
    assert stale.exists()
    report = run({"clean_workspaces": True})

    assert report["status"] == "planned"
    assert "cleaned existing workspace" in report["stages"][0]["notes"]
    assert not stale.exists()
    assert (stale.parent / "README.md").is_file()


@pytest.mark.parametrize("given_from_outside", [False, True])
@pytest.mark.parametrize("target", ["outside", "inside"])
@pytest.mark.parametrize("linked", [VERSION, f"{VERSION}/test"])
def test_a_workspace_behind_a_link_is_never_deleted(
    run, project, elsewhere, linked, target, given_from_outside
):
    folder = elsewhere if target == "outside" else project / "docs"
    for name in ("", "test"):
        (folder / name).mkdir(exist_ok=True)
        (folder / name / "keep.txt").write_text("kept\n", encoding="utf-8")
    before = _contents(folder)
    root = elsewhere.parent / "operator" if given_from_outside else _workspaces(project)
    link = root / linked
    link.parent.mkdir(parents=True)
    link.symlink_to(folder)

    report = run({"clean_workspaces": True, "workspace_root": str(root)}, given_from_outside=given_from_outside)

    assert report["workspace_root"] == str(root)
    assert report["status"] == "failed"
    assert report["stages"][0]["status"] == "failed"
    assert any("there is a link in the path of its workspace" in note for note in report["stages"][0]["notes"])
    assert _contents(folder) == before
    assert link.is_symlink()


def test_the_delete_checks_the_path_again(project, elsewhere):
    link = _workspaces(project) / VERSION / "test"
    link.parent.mkdir(parents=True)
    link.symlink_to(elsewhere)

    with pytest.raises(RuntimeError, match="it is not deleted"):
        pipeline._resolve_stage_workspace(
            pipeline.PipelineStage(name="test"), project_root=str(project),
            output_dir=str(_workspaces(project).parent), workspace_root=str(_workspaces(project)), version=VERSION, clean_workspaces=True, ignore=None, overlay_root=None, overlay_enabled=False,
        )
    assert _contents(elsewhere) == KEPT


def test_the_deleted_folder_is_always_below_the_workspace_root(tmp_path):
    (tmp_path / "real").mkdir()
    (tmp_path / "root").symlink_to(tmp_path / "real")

    assert path_without_links(str(tmp_path / "root"), "v1", "a") == os.path.realpath(tmp_path / "real" / "v1" / "a")
    for names in ((), ("..",), ("v1", ".."), (".", "."), ("v1", ""), ("v1/../..", "a"), ("v1/b", "a"), (str(tmp_path), "a")):
        assert path_without_links(str(tmp_path / "root"), *names) is None


def test_a_workspace_that_is_kept_may_be_a_link_inside_the_project(run, project, elsewhere):
    link = _workspaces(project) / VERSION / "test"
    link.parent.mkdir(parents=True)
    (project / "real").mkdir()
    link.symlink_to(project / "real")

    assert run({"extra_ignored": ["real"]})["status"] == "planned"
    assert (project / "real" / "README.md").is_file()

    link.unlink()
    link.symlink_to(elsewhere)
    report = run({})

    assert report["status"] == "failed"
    assert any("leads out of the workspace folder" in note for note in report["stages"][0]["notes"])
    assert _contents(elsewhere) == KEPT


def test_a_copy_does_not_write_through_a_link_that_leads_out(run, project, elsewhere):
    (project / "docs").mkdir()
    (project / "docs" / "keep.txt").write_text("from the project\n", encoding="utf-8")
    workspace = _workspaces(project) / VERSION / "test"
    workspace.mkdir(parents=True)
    (workspace / "README.md").symlink_to(elsewhere / "keep.txt")
    (workspace / "docs").symlink_to(elsewhere)

    assert run({})["status"] == "planned"

    assert _contents(elsewhere) == KEPT
    assert _contents(workspace)["README.md"] == "demo\n"
    assert _contents(workspace)[os.path.join("docs", "keep.txt")] == "from the project\n"


FOLDER_CONFIGS = [
    {"output_dir": "real/new"},
    {"output_dir": "link/new"},
    {"output_dir": "real"},
    {"output_dir": "link"},
    {"output_dir": "."},
    {"workspace_root": "real/new"},
    {"workspace_root": "link/new"},
    {"workspace_root": "link"},
    {"workspace_root": "."},
    {"output_dir": "link/new", "workspace_root": "docs/spaces"},
]


@pytest.mark.parametrize("config", FOLDER_CONFIGS, ids=json.dumps)
def test_a_copy_never_contains_itself(run, project, config):
    for folder in ("real", "docs"):
        (project / folder).mkdir()
        (project / folder / "own.txt").write_text(folder, encoding="utf-8")
    (project / "link").symlink_to(project / "real")
    (project / "docs" / "back").symlink_to(project)
    (project / "docs" / "other").symlink_to(project / "real")

    # The second run finds the workspace of the first one, and a file in each own folder.
    for _ in range(2):
        report = run(config)
        assert report["status"] == "planned"
        for folder in {report["output_dir"], report["workspace_root"]} - {str(project)}:
            with open(os.path.join(folder, "of_the_pipeline.txt"), "w", encoding="utf-8") as handle:
                handle.write("own\n")

    workspace = os.path.join(report["workspace_root"], VERSION, "test")
    copied = {
        os.path.relpath(os.path.join(root, name), workspace)
        for root, _dirs, names in os.walk(workspace)
        for name in names
    }
    assert {"README.md", os.path.join("docs", "own.txt")} <= copied
    # No workspace, no report and no second copy of the project in the copy.
    assert not [name for name in copied if VERSION in name.split(os.sep) or os.path.join("back", "") in name]
    assert len([name for name in copied if name.endswith("README.md")]) == 1
    assert not [name for name in copied if name.endswith("of_the_pipeline.txt")]


@pytest.mark.parametrize("config, kept", [
    ({"workspace_root": "docs/spaces"}, {"docs/own.txt", "real/own.txt", "link/own.txt"}),
    ({"output_dir": "link/new"}, {"docs/own.txt", "link/own.txt"}),
])
def test_files_next_to_an_own_folder_are_copied(run, project, config, kept):
    for folder in ("real", "docs"):
        (project / folder).mkdir()
        (project / folder / "own.txt").write_text(folder, encoding="utf-8")
    (project / "link").symlink_to(project / "real")

    report = run(config)

    workspace = os.path.join(report["workspace_root"], VERSION, "test")
    assert all(os.path.isfile(os.path.join(workspace, name)) for name in kept)


# --- artifacts -------------------------------------------------------------


def _collect(project, *artifacts):
    workspace = _workspaces(project) / VERSION / "test"
    workspace.mkdir(parents=True, exist_ok=True)
    return pipeline._collect_artifacts(
        pipeline.PipelineStage(name="test", artifacts=list(artifacts)),
        project_root=str(project),
        workspace=str(workspace),
        artifacts_root=str(project / "artifacts"),
        version=VERSION,
    )


def test_artifacts_are_copied(project):
    workspace = _workspaces(project) / VERSION / "test"
    (workspace / "build" / "lib").mkdir(parents=True)
    (workspace / "build" / "lib" / "a.txt").write_text("a\n", encoding="utf-8")
    (workspace / "coverage.xml").write_text("<x/>\n", encoding="utf-8")
    (workspace / "dist").symlink_to(workspace / "build")
    target = project / "artifacts" / VERSION / "test"

    result = _collect(project, "coverage.xml", "dist/", "build/lib/a.txt", "missing")

    assert result == [
        {"path": "coverage.xml", "status": "copied", "dest": str(target / "coverage.xml")},
        {"path": "dist/", "status": "copied", "dest": str(target / "dist")},
        {"path": "build/lib/a.txt", "status": "copied", "dest": str(target / "build" / "lib" / "a.txt")},
        {"path": "missing", "status": "missing"},
    ]
    assert _contents(target) == {
        "coverage.xml": "<x/>\n",
        os.path.join("dist", "lib", "a.txt"): "a\n",
        os.path.join("build", "lib", "a.txt"): "a\n",
    }


def test_artifacts_stay_in_the_artifacts_folder(project, elsewhere):
    workspace = _workspaces(project) / VERSION / "test"
    workspace.mkdir(parents=True)
    (workspace / "keep.txt").write_text("from the stage\n", encoding="utf-8")
    (workspace / "link.txt").symlink_to(elsewhere / "keep.txt")
    (workspace.parent / "other.txt").write_text("other\n", encoding="utf-8")
    target = project / "artifacts" / VERSION / "test"
    target.mkdir(parents=True)
    (target / "keep.txt").symlink_to(elsewhere / "keep.txt")

    result = _collect(project, str(elsewhere / "keep.txt"), "../other.txt", "link.txt", "keep.txt")

    assert [item["status"] for item in result] == ["skipped", "skipped", "skipped", "copied"]
    assert _contents(project / "artifacts") == {os.path.join(VERSION, "test", "keep.txt"): "from the stage\n"}
    assert _contents(elsewhere) == KEPT


def test_artifacts_are_not_written_behind_a_link(project, elsewhere):
    workspace = _workspaces(project) / VERSION / "test"
    workspace.mkdir(parents=True)
    (workspace / "a.txt").write_text("a\n", encoding="utf-8")
    (project / "artifacts").mkdir()
    (project / "artifacts" / VERSION).symlink_to(elsewhere)

    assert _collect(project, "a.txt") == [{"path": "a.txt", "status": "skipped"}]
    assert os.listdir(elsewhere) == ["keep.txt"]


def test_artifacts_do_not_contain_the_artifacts_folder(project):
    (project / "artifacts").mkdir()

    for _ in range(2):
        result = pipeline._collect_artifacts(
            pipeline.PipelineStage(name="test", artifacts=["."]), project_root=str(project), workspace=str(project),
            artifacts_root=str(project / "artifacts"), version=VERSION,
        )

    assert [item["status"] for item in result] == ["copied"]
    assert _contents(project / "artifacts") == {os.path.join(VERSION, "test", "README.md"): "demo\n"}


# --- approvals -------------------------------------------------------------


def _approval_run(run, stage, **config):
    report = run(
        {"stages": [{"name": "deploy", "commands": [], "requires_approval": True, **stage}], **config},
        allow_run=True,
    )
    result = report["stages"][0]
    return report["status"], result["approval_required"], result["approval_present"], result["approval_file"]


REFUSED = ["{elsewhere}/deploy.ok", "../elsewhere/deploy.ok", "link/deploy.ok", "linked.ok"]


@pytest.fixture
def approved_elsewhere(project, elsewhere):
    (elsewhere / "deploy.ok").write_text("ok\n", encoding="utf-8")
    (project / "link").symlink_to(elsewhere)
    (project / "linked.ok").symlink_to(elsewhere / "deploy.ok")
    return elsewhere


@pytest.mark.parametrize("approval_file", REFUSED)
def test_an_approval_file_that_is_not_allowed_never_approves(run, project, approved_elsewhere, approval_file):
    stage = {"approval_file": approval_file.format(elsewhere=approved_elsewhere)}
    default = project / "delivery_pipeline_output" / "approvals" / "deploy.ok"

    assert _approval_run(run, stage) == ("blocked", True, False, str(default))

    default.write_text("ok\n", encoding="utf-8")
    assert _approval_run(run, stage)[2:] == (True, str(default))


@pytest.mark.parametrize("base_dir", ["{elsewhere}", "../elsewhere", "link"])
def test_an_approvals_folder_that_is_not_allowed_never_approves(run, project, approved_elsewhere, base_dir):
    approvals = {"base_dir": base_dir.format(elsewhere=approved_elsewhere)}
    default = project / "delivery_pipeline_output" / "approvals" / "deploy.ok"

    assert _approval_run(run, {}, approvals=approvals) == ("blocked", True, False, str(default))


def test_a_default_approval_that_leads_out_never_approves(run, project, approved_elsewhere):
    approvals = project / "delivery_pipeline_output" / "approvals"
    approvals.mkdir(parents=True)
    (approvals / "deploy.ok").symlink_to(approved_elsewhere / "deploy.ok")

    assert _approval_run(run, {}) == ("blocked", True, False, "")


@pytest.mark.parametrize("suffix", ["/../../../README.md", "/x", "\0"])
def test_the_suffix_of_an_approval_cannot_name_another_file(run, project, suffix):
    default = project / "delivery_pipeline_output" / "approvals" / "deploy.ok"

    assert _approval_run(run, {}, approvals={"default_suffix": suffix}) == ("blocked", True, False, str(default))


@pytest.mark.parametrize("stage", [{"approval_file": "docs/yes"}, {"approval_file": "inside/yes"}, {}])
def test_an_approval_in_the_project_approves(run, project, stage):
    (project / "docs").mkdir()
    (project / "inside").symlink_to(project / "docs")
    (project / "docs" / "yes").write_text("ok\n", encoding="utf-8")
    approvals = project / "delivery_pipeline_output" / "approvals"
    approvals.mkdir(parents=True)
    if not stage:
        (approvals / "deploy.ok").symlink_to(project / "docs" / "yes")

    status, required, present, _path = _approval_run(run, stage)

    assert (required, present) == (True, True)
    assert status == "success"


@pytest.mark.parametrize("approval_file", [".", "docs", "delivery_pipeline_output/approvals"])
def test_a_folder_is_not_an_approval(run, project, approval_file):
    (project / "docs").mkdir()
    (project / "delivery_pipeline_output" / "approvals" / "deploy.ok").mkdir(parents=True)

    for stage in ({"approval_file": approval_file}, {}):
        status, required, present, _path = _approval_run(run, stage)
        assert (status, required, present) == ("blocked", True, False)


def test_an_approval_that_a_config_from_outside_names_is_used(run, approved_elsewhere):
    config = {"stages": [{
        "name": "deploy", "commands": [], "requires_approval": True,
        "approval_file": str(approved_elsewhere / "deploy.ok"),
    }]}

    assert run(config, given_from_outside=True, allow_run=True)["stages"][0]["approval_present"] is True
    (approved_elsewhere / "deploy.ok").unlink()
    assert run(config, given_from_outside=True, allow_run=True)["status"] == "blocked"


@pytest.mark.parametrize("approval_file", [None, *REFUSED])
def test_git_steps_wait_for_an_allowed_approval(project, approved_elsewhere, monkeypatch, approval_file):
    monkeypatch.setattr(vcs_workflow, "_is_git_repo", lambda _root: True)
    monkeypatch.setattr(vcs_workflow, "_current_branch", lambda _root: "main")
    monkeypatch.setattr(vcs_workflow, "_status_porcelain", lambda _root: "")
    monkeypatch.setattr(vcs_workflow, "_get_remote_url", lambda _root, _remote: None)
    config = {"enabled": True, "requires_approval": True, "ensure_remote": False}
    if approval_file:
        config["approval_file"] = approval_file.format(elsewhere=approved_elsewhere)
    approvals = project / "approvals"
    approvals.mkdir()

    def _run(**options):
        return vcs_workflow.run_vcs_workflow(
            str(project), config=config, version=VERSION, allow_run=True, **options
        )

    # Without a place for the approval there is no approval.
    assert _run().status == "blocked"
    result = _run(approvals_dir=str(approvals))
    assert (result.status, result.details["approval_present"]) == ("blocked", False)
    assert result.details["blocked_reason"] == "approval missing"

    (approvals / "vcs.ok").write_text("ok\n", encoding="utf-8")
    result = _run(approvals_dir=str(approvals))
    assert result.details["approval_present"] is True
    assert result.details.get("blocked_reason") is None
