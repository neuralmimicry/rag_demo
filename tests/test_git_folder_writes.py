"""Only git writes to its own folder: the editor, the solver and a job's paths leave it alone."""

from __future__ import annotations

import os
from types import SimpleNamespace

import pytest

import refiner.refiner_web as refiner_web
from refiner.runtime.git_safety import in_git_folder
from refiner.runtime.job_policy import JobPolicyError, require_within
from refiner.workflows.solver.project_solver import _apply_step

INSIDE = [".git", ".git/config", ".GIT/config", "sub/.git/config", "link/config", "deep/link/config", ".git/new/file"]
OUTSIDE = ["notes.md", ".gitignore", ".github/workflows/ci.yml", ".gitattributes", "sub/git/config", "plain/file"]


@pytest.fixture
def repo(tmp_path):
    root = tmp_path / "repo"
    for folder in (".git/info", "deep", "real"):
        (root / folder).mkdir(parents=True)
    (root / ".git" / "config").write_text("[core]\n", encoding="utf-8")
    (root / "notes.md").write_text("notes\n", encoding="utf-8")
    os.symlink(".git", root / "link")
    os.symlink("../.git", root / "deep" / "link")
    os.symlink("real", root / "plain")
    return root


def _files(repo):
    return {str(path.relative_to(repo)) for path in repo.rglob("*")}, (repo / ".git" / "config").read_text(encoding="utf-8")


@pytest.mark.parametrize("path", INSIDE)
def test_every_spelling_and_link_is_recognised(repo, path):
    assert in_git_folder(str(repo / path))
    with pytest.raises(JobPolicyError, match="git's own folder"):
        require_within(str(repo / path), str(repo), "requirements_relpath")


@pytest.mark.parametrize("path", OUTSIDE)
def test_other_names_are_not_affected(repo, path):
    assert not in_git_folder(str(repo / path))
    assert require_within(str(repo / path), str(repo), "requirements_relpath")


# -- the file editor -------------------------------------------------------


@pytest.fixture(params=["alice", "root"], ids=["owner", "administrator"])
def editor(request, repo, monkeypatch):
    job = SimpleNamespace(append_log=lambda message: None, persist=lambda force=False: None)
    monkeypatch.setattr(refiner_web, "manager", SimpleNamespace(get_job=lambda job_id: job))
    monkeypatch.setattr(refiner_web, "_current_user", lambda: request.param)
    for name in ("_can_view_job", "_can_manage_job"):
        monkeypatch.setattr(refiner_web, name, lambda user, job: True)
    monkeypatch.setattr(refiner_web, "_editor_allowed", lambda job: True)
    monkeypatch.setattr(refiner_web, "_editor_root_by_id", lambda job, root_id: {"id": "repo", "path": str(repo)})

    def call(view, method, **payload):
        with refiner_web.app.test_request_context(method=method, json={"root": "repo", **payload}):
            answer = view("job-1")
        response, status = answer if isinstance(answer, tuple) else (answer, 200)
        return status, response.get_json()

    return SimpleNamespace(
        save=lambda path: call(refiner_web.job_editor_file, "PUT", path=path, content="x"),
        run=lambda action, **payload: call(refiner_web.job_editor_ops, "POST", action=action, **payload),
    )


@pytest.mark.parametrize("path", INSIDE)
def test_the_editor_leaves_gits_folder_alone(editor, repo, path):
    before = _files(repo)
    refused = (400, {"error": "The editor leaves git's own folder alone."})
    assert editor.save(path) == refused
    assert editor.run("create", path=path, content="x") == refused
    assert editor.run("mkdir", path=path) == refused
    assert editor.run("delete", path=path, force=True) == refused
    for action in ("move", "rename"):
        assert editor.run(action, path=path, new_path="moved") == refused
        assert editor.run(action, path="notes.md", new_path=path) == refused
    assert _files(repo) == before


def test_the_editor_still_works_elsewhere(editor, repo):
    assert editor.save("notes.md")[0] == 200
    assert editor.run("create", path=".gitignore", content="x")[0] == 200
    assert editor.run("mkdir", path=".github/workflows")[0] == 200
    assert editor.run("move", path="notes.md", new_path="plain/notes.md")[0] == 200
    assert editor.run("delete", path=".gitignore")[0] == 200
    assert (repo / "real" / "notes.md").read_text(encoding="utf-8") == "x"


# -- the solver's file steps -----------------------------------------------


def _step(repo, **step):
    log = []
    _apply_step(str(repo), step, allow_run=False, actions_log=log)
    return log


@pytest.mark.parametrize("path", INSIDE)
@pytest.mark.parametrize(
    "step",
    [
        {"type": "write_file", "content": "x", "overwrite": True},
        {"type": "append_file", "content": "x"},
        {"type": "replace_in_file", "find": "[core]", "replace": "x"},
        {"type": "create_dir"},
    ],
    ids=lambda step: step["type"],
)
def test_the_solver_leaves_gits_folder_alone(repo, path, step):
    before = _files(repo)
    log = _step(repo, path=path, **step)
    assert _files(repo) == before
    assert any("git's own folder" in line for line in log), log


@pytest.mark.parametrize("path", ["app.py", ".github/dependabot.yml", ".gitignore"])
def test_the_solver_still_writes_elsewhere(repo, path):
    _step(repo, type="write_file", path=path, content="x\n")
    assert (repo / path).exists()
