"""Workflow files in a job's push: who may add or change them."""

from __future__ import annotations

import os
import subprocess
from types import SimpleNamespace

import pytest

import refiner.refiner_web as refiner_web
from refiner.runtime.job_policy import stamp_job_trust

PLATFORM = "platform-access"
OWN = "own-access"
WORKFLOW = ".github/workflows/ci.yml"
INSIDE = "neuralmimicry"
OUTSIDE = "alice"
BRANCH = "refiner/job-1"


def _git(cwd, *args):
    done = subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@example.invalid", *args],
        cwd=cwd,
        check=True,
        capture_output=True,
        text=True,
    )
    return done.stdout.strip()


def _write(repo, files):
    for name, text in files.items():
        path = repo / name
        if text is None:
            path.unlink()
            continue
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")


def _commit(repo, files):
    _write(repo, files)
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "--allow-empty", "-m", "change")


class _Case:
    """A cloned repository on the job's branch; only the remote is replaced."""

    def __init__(self, monkeypatch, tmp_path):
        self.repo = tmp_path / "repo"
        self.manager = object.__new__(refiner_web.JobManager)
        self.pushes = []
        self.logs = []
        self.token = PLATFORM
        self.before_lookup = lambda: None
        real_run = self.manager._git_run

        def run(command, cwd, job, token=None):
            if command[1] in {"ls-remote", "push"}:
                if command[1] == "ls-remote":
                    self.before_lookup()
                if command[1] == "push":
                    self.pushes.append(command)
                return subprocess.CompletedProcess(command, 0, stdout="", stderr="")
            return real_run(command, cwd, job, token=token)

        monkeypatch.setattr(self.manager, "_git_run", run, raising=False)
        monkeypatch.setattr(self.manager, "_get_github_token", lambda job: self.token, raising=False)

    def start(self, base=None, *, trust="user", token=PLATFORM, owner=INSIDE):
        self.repo.mkdir()
        _git(self.repo, "init", "-q", "-b", "main")
        _commit(self.repo, {"README.md": "start\n", **(base or {})})
        _git(self.repo, "checkout", "-q", "-b", BRANCH)
        self.token = token
        payload = {}
        stamp_job_trust(payload, job_id="job-1", owner="alice", trust=trust, secret=refiner_web.app.secret_key)
        self.job = SimpleNamespace(
            job_id="job-1",
            owner="alice",
            payload=payload,
            append_log=self.logs.append,
            repo_info={
                "fork_org": owner,
                "clone_url": f"https://github.com/{owner}/demo.git",
                "default_branch": "main",
                "credential_source": "platform" if token == PLATFORM else "owner_vault",
                "workspace": str(self.repo),
                "branch": BRANCH,
                "source_commit": _git(self.repo, "rev-parse", "HEAD"),
            },
        )
        return self

    def push(self):
        self.manager._git_push(str(self.repo), BRANCH, self.token, self.job)

    def finalize(self):
        self.manager._finalize_repo(self.job)

    def pushed_files(self):
        assert len(self.pushes) == 1
        commit, _, ref = self.pushes[0][-1].partition(":")
        assert ref == f"refs/heads/{self.job.repo_info['branch']}"
        return set(_git(self.repo, "ls-tree", "-r", "--name-only", commit).splitlines())


@pytest.fixture
def case(monkeypatch, tmp_path):
    monkeypatch.setenv("GITHUB_TOKEN", PLATFORM)
    for name in ("GH_TOKEN", "GITHUB_PAT"):
        monkeypatch.delenv(name, raising=False)
    return _Case(monkeypatch, tmp_path)


# -- the push itself: the last gate, whatever made the commits ------------


@pytest.mark.parametrize(
    "base, commits",
    [
        ({}, [{WORKFLOW: "on: push\n"}]),
        ({WORKFLOW: "on: push\n"}, [{WORKFLOW: "on: [push]\n"}]),
        ({WORKFLOW: "on: push\n"}, [{WORKFLOW: None}]),
        ({"ci.yml": "on: push\n"}, [{"ci.yml": None, WORKFLOW: "on: push\n"}]),
        ({}, [{WORKFLOW: "on: push\n"}, {WORKFLOW: None}]),
        ({}, [{WORKFLOW: "on: push\n"}, {"app.py": "print(1)\n"}]),
        ({}, [{".GitHub/Workflows/ci.yml": "on: push\n"}]),
    ],
    ids=["new", "changed", "removed", "renamed into the folder", "added and removed again", "earlier commit", "other spelling"],
)
def test_an_ordinary_job_does_not_push_a_workflow_change(case, base, commits):
    case.start(base)
    for files in commits:
        _commit(case.repo, files)
    with pytest.raises(ValueError, match=r"only an administrator can add or change files in \.github/workflows"):
        case.push()
    assert case.pushes == []


@pytest.mark.parametrize("link", [".github", ".GITHUB", ".github/workflows"])
def test_a_linked_folder_is_refused(case, link):
    case.start({"ci/workflows/ci.yml": "on: push\n"})
    path = case.repo / link
    path.parent.mkdir(exist_ok=True)
    os.symlink("ci" if path.parent == case.repo else "../ci/workflows", path)
    _commit(case.repo, {})
    with pytest.raises(ValueError, match="only an administrator"):
        case.push()
    assert case.pushes == []


def test_an_older_commit_with_other_workflows_is_refused(case):
    case.start({WORKFLOW: "on: push\n"})
    _commit(case.repo, {WORKFLOW: "on: [push]\n"})
    case.job.repo_info["source_commit"] = _git(case.repo, "rev-parse", "HEAD")
    _git(case.repo, "reset", "-q", "--hard", "HEAD~1")
    with pytest.raises(ValueError, match="only an administrator"):
        case.push()


def test_history_rewritten_in_the_workspace_does_not_hide_a_change(case):
    case.start()
    base = case.job.repo_info["source_commit"]
    _commit(case.repo, {WORKFLOW: "on: push\n"})
    head = _git(case.repo, "rev-parse", "HEAD")
    for ref in ("refs/remotes/origin/main", "refs/heads/main"):
        _git(case.repo, "update-ref", ref, head)
    _git(case.repo, "replace", head, base)
    with pytest.raises(ValueError, match="only an administrator"):
        case.push()


def test_a_summary_file_in_the_workspace_does_not_hide_a_change(case):
    """git's commit-graph file repeats each commit's tree, and git trusts it when reading."""
    case.start()
    base = _git(case.repo, "rev-parse", "HEAD^{tree}")
    _commit(case.repo, {WORKFLOW: "on: push\n"})
    tree = _git(case.repo, "rev-parse", "HEAD^{tree}")
    _commit(case.repo, {WORKFLOW: None})
    _git(case.repo, "commit-graph", "write", "--reachable")
    graph = case.repo / ".git" / "objects" / "info" / "commit-graph"
    data = graph.read_bytes()
    assert data.count(bytes.fromhex(tree)) == 1
    graph.unlink()
    graph.write_bytes(data.replace(bytes.fromhex(tree), bytes.fromhex(base)))
    with pytest.raises(ValueError, match="only an administrator"):
        case.push()


def test_the_checked_commit_is_the_one_that_is_pushed(case):
    case.start()
    _commit(case.repo, {"app.py": "print(1)\n"})
    checked = _git(case.repo, "rev-parse", "HEAD")
    case.before_lookup = lambda: _commit(case.repo, {WORKFLOW: "on: push\n"})
    case.push()
    assert _git(case.repo, "rev-parse", "HEAD") != checked
    assert [command[-1] for command in case.pushes] == [f"{checked}:refs/heads/{BRANCH}"]
    assert case.pushed_files() == {"README.md", "app.py"}


@pytest.mark.parametrize(
    "start, change",
    [
        ({}, {"app.py": "print(1)\n"}),
        ({}, {".github/CODEOWNERS": "* @example\n", ".github/actions/x/action.yml": "name: x\n"}),
        ({"base": {WORKFLOW: "on: push\n"}}, {"app.py": "print(1)\n"}),
        ({}, {"docs/.github/workflows/ci.yml": "on: push\n"}),
        ({"trust": "admin"}, {WORKFLOW: "on: push\n"}),
        ({"trust": "service"}, {WORKFLOW: "on: push\n"}),
        ({"token": OWN, "owner": OUTSIDE}, {WORKFLOW: "on: push\n"}),
    ],
    ids=["no workflow", "other .github files", "unchanged workflow", "folder further down", "admin", "service", "own token, own repository"],
)
def test_other_pushes_go_through(case, start, change):
    case.start(**start)
    _commit(case.repo, change)
    case.push()
    assert len(case.pushes) == 1


@pytest.mark.parametrize(
    "token, info",
    [
        (OWN, {}),
        (OWN, {"clone_url": "https://github.com/NeuralMimicry/demo.git", "fork_org": OUTSIDE}),
        (OWN, {"clone_url": "", "fork_org": ""}),
        (PLATFORM, {"clone_url": "https://github.com/alice/demo.git", "fork_org": OUTSIDE}),
    ],
    ids=["own token, our organisation", "other spelling", "owner not known", "platform access elsewhere"],
)
def test_the_rule_covers_our_organisation_and_the_platform_access(case, token, info):
    case.start(token=token)
    case.job.repo_info.update(info)
    _commit(case.repo, {WORKFLOW: "on: push\n"})
    with pytest.raises(ValueError, match="only an administrator"):
        case.push()


@pytest.mark.parametrize("recorded", [None, "", "main", "0" * 40], ids=["none", "empty", "a name", "not in the repository"])
def test_a_push_that_cannot_be_checked_is_refused(case, recorded):
    case.start()
    case.job.repo_info["source_commit"] = recorded
    _commit(case.repo, {"app.py": "print(1)\n"})
    with pytest.raises(ValueError, match="could not be checked"):
        case.push()
    assert case.pushes == []


# -- the commit the job started from ---------------------------------------


def _local_clone(monkeypatch, manager, source):
    def clone(url, workspace, branch, token, job):
        _git(source.parent, "clone", "-q", "--no-local", "--depth", "1", "--branch", branch, str(source), workspace)

    monkeypatch.setattr(manager, "_git_clone", clone, raising=False)


def _source(case):
    case.repo.mkdir()
    _git(case.repo, "init", "-q", "-b", "main")
    _commit(case.repo, {"README.md": "start\n"})
    _commit(case.repo, {"notes.md": "one\n"})
    return case.repo


def _prepared_job(case, trust, **payload):
    payload = {"workflow": "project_solver", **payload}
    stamp_job_trust(payload, job_id="job-1", owner="alice", trust=trust, secret=refiner_web.app.secret_key)
    return SimpleNamespace(
        job_id="job-1", owner="alice", payload=payload, repo_info={}, project_name="demo", append_log=case.logs.append
    )


def test_a_new_starter_repository(case, monkeypatch, tmp_path):
    source = _source(case)
    monkeypatch.setattr(refiner_web, "WORKSPACE_ROOT", str(tmp_path / "ws"))
    monkeypatch.setattr(refiner_web, "_get_secret_store", lambda owner: SimpleNamespace(get_env=lambda: {}))
    monkeypatch.setattr(case.manager, "_ensure_repo_exists", lambda *a, **k: {"default_branch": "main"}, raising=False)
    _local_clone(monkeypatch, case.manager, source)
    case.job = _prepared_job(case, "user", requirements_text="A small demo")
    assert case.manager._maybe_create_starter_repo(case.job) is True
    assert case.job.repo_info["source_commit"] == _git(source, "rev-parse", "HEAD")
    case.repo = tmp_path / "ws" / "job-1" / case.job.repo_info["repo"]
    _write(case.repo, {WORKFLOW: "on: push\n", "app.py": "print(1)\n"})
    case.finalize()
    assert case.pushed_files() == {"README.md", "notes.md", "requirements.md", "app.py"}


def test_an_existing_repository_is_compared_with_its_clone_not_with_a_rollback(case, monkeypatch, tmp_path):
    source = _source(case)
    monkeypatch.setattr(refiner_web, "WORKSPACE_ROOT", str(tmp_path / "ws"))
    monkeypatch.setattr(refiner_web, "_get_secret_store", lambda owner: SimpleNamespace(get_env=lambda: {}))
    monkeypatch.setattr(case.manager, "_github_repo_metadata", lambda *a, **k: {"default_branch": "main"}, raising=False)
    monkeypatch.setattr(case.manager, "_github_branch_protected", lambda *a, **k: False, raising=False)
    monkeypatch.setattr(case.manager, "_assert_rollback_head", lambda *a: None, raising=False)
    monkeypatch.setattr(
        case.manager, "_git_revert_commit", lambda workspace, commit, job: _git(workspace, "commit", "-q", "--allow-empty", "-m", "x"), raising=False
    )
    _local_clone(monkeypatch, case.manager, source)
    job = _prepared_job(
        case, "service", repo=f"{INSIDE}/demo", skip_fork=True, work_branch=BRANCH, rollback_commit="abcdef1"
    )
    case.manager._prepare_repo(job)
    assert job.repo_info["source_commit"] == _git(source, "rev-parse", "HEAD")


# -- the job's end: other files are pushed, the workflow files stay -------


@pytest.mark.parametrize("path", [WORKFLOW, ".GitHub/Workflows/ci.yml"])
@pytest.mark.parametrize("base", [{}, {".github/workflows/old.yml": "on: push\n"}], ids=["first workflow", "one more"])
def test_the_other_files_of_the_job_are_pushed(case, base, path):
    case.start(base)
    _write(case.repo, {path: "on: push\n", "app.py": "print(1)\n"})
    case.finalize()
    assert case.pushed_files() == {"README.md", "app.py", *base}
    assert (case.repo / path).read_text() == "on: push\n"
    notes = [line for line in case.logs if line.startswith("Not pushed: ")]
    assert len(notes) == 1 and path in notes[0] and "Only an administrator" in notes[0]


def test_a_changed_and_a_removed_workflow_stay_as_they_were(case):
    base = {WORKFLOW: "on: push\n", ".github/workflows/old.yml": "on: push\n"}
    case.start(base)
    _write(case.repo, {WORKFLOW: "on: [push]\n", ".github/workflows/old.yml": None, "app.py": "print(1)\n"})
    case.finalize()
    assert case.pushed_files() == {"README.md", "app.py", *base}
    assert _git(case.repo, "show", f"HEAD:{WORKFLOW}") == "on: push"
    assert (case.repo / WORKFLOW).read_text() == "on: [push]\n"


def test_nothing_is_pushed_when_only_workflows_changed(case):
    case.start()
    _write(case.repo, {WORKFLOW: "on: push\n"})
    case.finalize()
    assert case.pushes == []
    assert "No other changes to push." in case.logs
    assert case.job.repo_info["commit_sha"] == case.job.repo_info["source_commit"]
    assert (case.repo / WORKFLOW).exists()


def test_an_administrators_job_pushes_its_workflow(case):
    case.start(trust="admin")
    _write(case.repo, {WORKFLOW: "on: push\n"})
    case.finalize()
    assert WORKFLOW in case.pushed_files()
