"""A job's branch cannot change workflow files."""

from __future__ import annotations

import os
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

import refiner.refiner_web as refiner_web
from refiner.runtime.job_policy import stamp_job_trust

PLATFORM = "platform-access"
OWN = "own-access"
WORKFLOW = ".github/workflows/ci.yml"
ACTION = ".github/actions/build/action.yml"
REFUSED = r"git push refused: .* A job's branch cannot change workflow files"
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
        if isinstance(text, Path):
            path.symlink_to(text)
            continue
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


EVERY_JOB = pytest.mark.parametrize(
    "start",
    [
        {},
        {"trust": "service"},
        {"trust": "admin"},
        {"token": OWN},
        {"trust": "service", "token": OWN},
        {"trust": "admin", "token": OWN},
        {"owner": OUTSIDE},
        {"trust": "service", "owner": OUTSIDE},
    ],
    ids=[
        "user",
        "service account",
        "administrator",
        "own token, our organisation",
        "service account, own token",
        "administrator, own token",
        "platform access elsewhere",
        "service account, platform access elsewhere",
    ],
)


def _refused(case, match=REFUSED):
    with pytest.raises(ValueError, match=match) as refusal:
        case.push()
    assert case.pushes == []
    return str(refusal.value)


@EVERY_JOB
def test_no_job_pushes_a_workflow_change(case, start):
    """In our organisation with any token, and everywhere with the platform's access."""
    case.start(**start)
    _commit(case.repo, {WORKFLOW: "on: push\n", "app.py": "print(1)\n"})
    message = _refused(case)
    assert WORKFLOW in message and "app.py" not in message and "a person makes it by hand" in message


@pytest.mark.parametrize("trust", ["user", "service", "admin"])
def test_a_repository_elsewhere_with_the_own_token_is_not_affected(case, trust):
    case.start({WORKFLOW: "on: push\n"}, trust=trust, token=OWN, owner=OUTSIDE)
    _write(case.repo, {WORKFLOW: "on: [push]\n", ACTION: "name: x\n", "action.yml": "name: y\n", "app.py": "print(1)\n"})
    case.finalize()
    assert case.pushed_files() == {"README.md", WORKFLOW, ACTION, "action.yml", "app.py"}
    commit = case.pushes[0][-1].partition(":")[0]
    assert _git(case.repo, "show", f"{commit}:{WORKFLOW}") == "on: [push]"


@pytest.mark.parametrize(
    "info",
    [
        {"clone_url": "https://github.com/NeuralMimicry/demo.git", "fork_org": OUTSIDE},
        {"clone_url": "", "fork_org": ""},
        {"clone_url": "", "fork_org": "", "owner": INSIDE},
    ],
    ids=["other spelling", "owner not known", "only the source is recorded"],
)
def test_whose_repository_it_is_follows_the_address_that_is_pushed_to(case, info):
    case.start(trust="service", token=OWN, owner=OUTSIDE)
    case.job.repo_info.update(info)
    _commit(case.repo, {WORKFLOW: "on: push\n"})
    _refused(case)


def test_an_address_that_is_not_allowed_is_refused(case):
    case.start(trust="service", token=OWN, owner=OUTSIDE)
    case.job.repo_info["clone_url"] = "https://example.invalid/alice/demo.git"
    _commit(case.repo, {WORKFLOW: "on: push\n"})
    _refused(case, match="git push refused")
    assert case.manager._workflow_files_are_reserved(OWN, case.job) is True


@pytest.mark.parametrize(
    "name",
    [
        WORKFLOW,
        ".github/workflows/notes.txt",
        ".github/workflows/more/deep.yml",
        ACTION,
        ".github/actions/build/run.sh",
        ".github/scripts/prepare.sh",
        ".github/dependabot.yml",
        "action.yml",
        "action.yaml",
        "tools/build/action.yml",
        "tools/build/action.yaml",
        ".GitHub/Workflows/ci.yml",
        ".GITHUB/actions/build/action.yml",
        "tools/build/Action.YML",
    ],
)
@pytest.mark.parametrize("change", ["new", "changed", "removed", "moved there", "moved away"])
def test_each_kind_of_change_is_refused(case, name, change):
    before = {"new": {}, "changed": {name: "one\n"}, "removed": {name: "one\n"}, "moved there": {"x.txt": "one\n"}, "moved away": {name: "one\n"}}
    after = {
        "new": {name: "one\n"},
        "changed": {name: "two\n"},
        "removed": {name: None},
        "moved there": {"x.txt": None, name: "one\n"},
        "moved away": {name: None, "x.txt": "one\n"},
    }
    case.start(before[change], trust="service")
    _commit(case.repo, after[change])
    assert name in _refused(case)


@pytest.mark.parametrize("name", [WORKFLOW, ACTION, "tools/build/action.yml"])
@pytest.mark.parametrize("later", [{"name": None}, {"app.py": "print(1)\n"}], ids=["added and removed again", "other work after it"])
def test_every_commit_of_the_job_counts(case, name, later):
    case.start(trust="service")
    _commit(case.repo, {"app.py": "print(0)\n"})
    _commit(case.repo, {name: "on: push\n"})
    _commit(case.repo, {name if key == "name" else key: text for key, text in later.items()})
    _refused(case)


def test_a_file_moved_there_in_a_later_commit_is_refused(case):
    case.start(trust="service")
    _commit(case.repo, {"ci/build.yml": "on: push\n"})
    _commit(case.repo, {"ci/build.yml": None, WORKFLOW: "on: push\n"})
    assert WORKFLOW in _refused(case)


def test_a_change_from_a_merged_side_branch_is_refused(case):
    case.start(trust="service")
    _git(case.repo, "checkout", "-q", "-b", "side")
    _commit(case.repo, {WORKFLOW: "on: push\n"})
    _commit(case.repo, {WORKFLOW: None, "side.txt": "1\n"})
    _git(case.repo, "checkout", "-q", BRANCH)
    _commit(case.repo, {"app.py": "print(1)\n"})
    _git(case.repo, "merge", "-q", "--no-edit", "side")
    assert "an earlier commit" in _refused(case)


# -- links and submodules --------------------------------------------------


@pytest.mark.parametrize("link", [".github", ".GITHUB", ".github/workflows", ".github/actions", WORKFLOW, "tools/action.yml"])
def test_a_new_link_is_refused(case, link):
    case.start({"ci/workflows/ci.yml": "on: push\n"}, trust="service")
    _commit(case.repo, {link: Path("/".join([".."] * link.count("/")) or ".") / "ci/workflows/ci.yml"})
    _refused(case)


def test_a_file_written_through_a_link_into_the_folder_is_refused(case):
    case.start({WORKFLOW: "on: push\n", "ci": Path(".github/workflows")}, trust="service")
    _commit(case.repo, {"ci/more.yml": "on: push\n"})
    assert ".github/workflows/more.yml" in _refused(case)


@pytest.mark.parametrize("link", [".github", ".GitHub", ".github/workflows", ".github/actions/build", WORKFLOW])
def test_what_a_link_leads_to_is_not_compared_so_the_push_is_refused(case, link):
    target = Path("/".join([".."] * link.count("/")) or ".") / "ci/x"
    case.start({"ci/x/ci.yml": "on: push\n", link: target}, trust="service")
    _commit(case.repo, {"ci/x/ci.yml": "on: [push]\n"})
    assert f"{link} is a link or a submodule" in _refused(case)


@pytest.mark.parametrize("folder", [".github", ".github/workflows", ".github/actions/build", ".github/other"])
def test_a_submodule_in_the_folder_is_refused(case, folder):
    case.start(trust="service")
    _git(case.repo, "update-index", "--add", "--cacheinfo", f"160000,{'1' * 40},{folder}")
    _git(case.repo, "commit", "-q", "-m", "submodule")
    assert folder in _refused(case)


def test_an_older_commit_with_other_workflows_is_refused(case):
    case.start({WORKFLOW: "on: push\n"})
    _commit(case.repo, {WORKFLOW: "on: [push]\n"})
    case.job.repo_info["source_commit"] = _git(case.repo, "rev-parse", "HEAD")
    _git(case.repo, "reset", "-q", "--hard", "HEAD~1")
    with pytest.raises(ValueError, match=REFUSED):
        case.push()


def test_history_rewritten_in_the_workspace_does_not_hide_a_change(case):
    case.start()
    base = case.job.repo_info["source_commit"]
    _commit(case.repo, {WORKFLOW: "on: push\n"})
    head = _git(case.repo, "rev-parse", "HEAD")
    for ref in ("refs/remotes/origin/main", "refs/heads/main"):
        _git(case.repo, "update-ref", ref, head)
    _git(case.repo, "replace", head, base)
    with pytest.raises(ValueError, match=REFUSED):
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
    with pytest.raises(ValueError, match=REFUSED):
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
    "base, change",
    [
        ({}, {"app.py": "print(1)\n"}),
        ({WORKFLOW: "on: push\n", ACTION: "name: x\n", "action.yml": "name: y\n"}, {"app.py": "print(1)\n"}),
        ({}, {"docs/.github/workflows/ci.yml": "on: push\n"}),
        ({}, {".github-notes/ci.yml": "x\n", "transaction.yml": "x\n", "action.yml.txt": "x\n", "action/yml": "x\n"}),
        ({"AGENTS.md": "x\n", ".github/instructions.md": Path("../AGENTS.md")}, {"AGENTS.md": "y\n"}),
    ],
    ids=["no workflow", "unchanged workflow and actions", "folder further down", "similar names", "a link to a document"],
)
@EVERY_JOB
def test_other_pushes_go_through(case, start, base, change):
    case.start(base, **start)
    _commit(case.repo, change)
    case.push()
    assert set(change) <= case.pushed_files()


def test_an_unusual_file_name_does_not_stop_the_push(case):
    case.start()
    with open(os.path.join(os.fsencode(case.repo), b"caf\xe9.txt"), "w", encoding="utf-8") as handle:
        handle.write("x\n")
    _commit(case.repo, {"app.py": "print(1)\n"})
    case.push()
    assert len(case.pushes) == 1


def test_an_unusual_file_name_in_the_folder_is_refused(case):
    case.start(trust="service")
    _commit(case.repo, {".github/workflows/caf\u00e9.yml": "on: push\n"})
    _refused(case)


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
    _write(case.repo, {"app.py": "print(1)\n"})
    case.finalize()
    assert case.pushed_files() == {"README.md", "notes.md", "requirements.md", "app.py"}
    _write(case.repo, {WORKFLOW: "on: push\n"})
    with pytest.raises(ValueError, match=REFUSED):
        case.finalize()
    assert len(case.pushes) == 1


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


# -- the job's end: nothing is pushed, the files stay ----------------------


@pytest.mark.parametrize("trust", ["user", "service", "admin"])
@pytest.mark.parametrize("verify_builds", [True, False])
def test_the_job_stops_before_the_push(case, trust, verify_builds):
    case.start({WORKFLOW: "on: push\n"}, trust=trust)
    _write(case.repo, {WORKFLOW: "on: [push]\n", "app.py": "print(1)\n"})
    with pytest.raises(ValueError, match=REFUSED):
        case.manager._finalize_repo(case.job, verify_builds=verify_builds)
    assert case.pushes == []
    assert (case.repo / WORKFLOW).read_text() == "on: [push]\n"
    assert (case.repo / "app.py").read_text() == "print(1)\n"
    # A second try, for example the handover of unfinished work, ends the same.
    with pytest.raises(ValueError, match=REFUSED):
        case.manager._finalize_repo(case.job, verify_builds=False)
    assert case.pushes == []


def test_a_job_without_such_files_is_pushed(case):
    case.start({WORKFLOW: "on: push\n"}, trust="service")
    _write(case.repo, {"app.py": "print(1)\n"})
    case.finalize()
    assert case.pushed_files() == {"README.md", "app.py", WORKFLOW}
