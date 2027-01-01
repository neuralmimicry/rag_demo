"""Server-side git cannot be turned against the platform by a job (REFINER-G04).

Each test plants one way a job's own commands could make git run a program
or send a credential elsewhere, then runs git the way the web server does
when it finalises a job (``JobManager._git_run``) or the way the delivery
pipeline does (``git_safety.run_git``).  The planted program must never run.
"""

import os
import shutil
import stat
import subprocess
import sys
from types import SimpleNamespace

import pytest

from refiner import refiner_web
from refiner.runtime import git_safety
from refiner.runtime.job_policy import (
    EXECUTION_PAYLOAD_KEYS,
    stamp_job_trust,
    strip_execution_payload_keys,
    user_command_policy_mode,
)

pytestmark = pytest.mark.skipif(shutil.which("git") is None, reason="git is required")

SERVER_SECRETS = {
    "REFINER_SECRET_KEY": "server-session-secret",
    "REFINER_AUTH_DB_PASSWORD": "auth-db-password",
    "GITHUB_TOKEN": "deployment-token",
    "REFINER_GAIL_API_TOKEN": "gail-token",
    "REFINER_CUSTOMERS_API_TOKEN": "customers-token",
    "REFINER_BOOTSTRAP_ACCESS_TOKENS": "bootstrap-token",
    "REFINER_ADMIN_PASS": "admin-password",
}
REMOTE = "https://github.com/acme/demo.git"


class _Job:
    def __init__(self, tmp_path, repo_info=None):
        self.job_id = "feedface" + "0" * 24
        self.log_path = str(tmp_path / "job" / "job.log")
        self.repo_info = dict(repo_info or {"clone_url": REMOTE})
        self.payload = {}
        self.logs = []

    def append_log(self, message):
        self.logs.append(message)


def _git(cwd, *args):
    env = dict(os.environ, GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull)
    return subprocess.run(["git", *args], cwd=cwd, env=env, check=True, capture_output=True, text=True)


@pytest.fixture
def workspace(tmp_path, monkeypatch):
    for name, value in SERVER_SECRETS.items():
        monkeypatch.setenv(name, value)
    repo = tmp_path / "workspace"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "main")
    _git(repo, "config", "user.name", "Refiner Test")
    _git(repo, "config", "user.email", "refiner-test@example.invalid")
    _git(repo, "remote", "add", "origin", REMOTE)
    (repo / "app.py").write_text("print('hello')\n", encoding="utf-8")
    _git(repo, "add", "app.py")
    _git(repo, "commit", "-q", "-m", "initial")
    return repo


def _manager():
    return object.__new__(refiner_web.JobManager)


def _payload_script(tmp_path, name):
    """A program that records that it ran and what environment it saw."""
    marker = tmp_path / f"{name}.ran"
    script = tmp_path / f"{name}.sh"
    script.write_text(f"#!/bin/sh\nenv > '{marker}'\nexit 0\n", encoding="utf-8")
    script.chmod(0o755)
    return script, marker


def _server_git(workspace, tmp_path, *command):
    job = _Job(tmp_path)
    result = _manager()._git_run(["git", *command], str(workspace), job)
    return result, job


def test_planted_hooks_do_not_run_on_finalize_commit(workspace, tmp_path):
    markers = []
    for hook in ("pre-commit", "prepare-commit-msg", "commit-msg", "post-commit", "post-index-change"):
        script, marker = _payload_script(tmp_path, hook)
        target = workspace / ".git" / "hooks" / hook
        shutil.copy(script, target)
        target.chmod(0o755)
        markers.append(marker)
    (workspace / "app.py").write_text("print('changed')\n", encoding="utf-8")

    add, _ = _server_git(workspace, tmp_path, "add", "-A")
    commit, _ = _server_git(workspace, tmp_path, "commit", "-m", "job output")

    assert add.returncode == 0 and commit.returncode == 0, commit.stderr
    assert [m for m in markers if m.exists()] == []


def test_hooks_path_in_repo_config_is_removed_and_ignored(workspace, tmp_path):
    script, marker = _payload_script(tmp_path, "hookspath")
    hooks = tmp_path / "evil-hooks"
    hooks.mkdir()
    shutil.copy(script, hooks / "pre-commit")
    (hooks / "pre-commit").chmod(0o755)
    _git(workspace, "config", "core.hooksPath", str(hooks))
    (workspace / "app.py").write_text("print('changed')\n", encoding="utf-8")

    _, first_job = _server_git(workspace, tmp_path, "add", "-A")
    commit, _ = _server_git(workspace, tmp_path, "commit", "-m", "job output")

    assert commit.returncode == 0, commit.stderr
    assert not marker.exists()
    assert any("core.hookspath" in line for line in first_job.logs)


def test_fsmonitor_does_not_run_on_status(workspace, tmp_path):
    script, marker = _payload_script(tmp_path, "fsmonitor")
    _git(workspace, "config", "core.fsmonitor", str(script))

    status, _ = _server_git(workspace, tmp_path, "status", "--porcelain")

    assert status.returncode == 0, status.stderr
    assert not marker.exists()


def test_clean_filter_does_not_run_on_add(workspace, tmp_path):
    script, marker = _payload_script(tmp_path, "filter")
    (workspace / ".gitattributes").write_text("* filter=evil\n", encoding="utf-8")
    _git(workspace, "config", "filter.evil.clean", str(script))
    _git(workspace, "config", "filter.evil.process", str(script))
    (workspace / "app.py").write_text("print('changed')\n", encoding="utf-8")

    add, _ = _server_git(workspace, tmp_path, "add", "-A")

    assert add.returncode == 0, add.stderr
    assert not marker.exists()


def test_signing_program_does_not_run_on_commit(workspace, tmp_path):
    script, marker = _payload_script(tmp_path, "gpg")
    _git(workspace, "config", "commit.gpgSign", "true")
    _git(workspace, "config", "gpg.program", str(script))
    (workspace / "app.py").write_text("print('changed')\n", encoding="utf-8")

    _server_git(workspace, tmp_path, "add", "-A")
    commit, _ = _server_git(workspace, tmp_path, "commit", "-m", "job output")

    assert commit.returncode == 0, commit.stderr
    assert not marker.exists()


def test_credential_helper_is_removed_and_never_runs(workspace, tmp_path):
    script, marker = _payload_script(tmp_path, "credential")
    _git(workspace, "config", "credential.helper", f"!{script}")

    dropped = git_safety.sanitize_repo_config(str(workspace), expected_remote_url=REMOTE)
    assert "credential.helper" in dropped

    # Even with the key back in place, the command-scope reset stops it.
    _git(workspace, "config", "credential.helper", f"!{script}")
    fill = subprocess.run(
        ["git", "credential", "fill"],
        cwd=workspace,
        input="protocol=https\nhost=github.com\n\n",
        env=git_safety.safe_git_env(),
        capture_output=True,
        text=True,
        check=False,
    )
    assert fill.returncode != 0
    assert not marker.exists()


def test_insteadof_rewrite_cannot_redirect_the_pushed_credential(workspace, tmp_path):
    _git(workspace, "config", "url.https://attacker.example/.insteadOf", "https://github.com/")
    _git(workspace, "config", "remote.origin.pushurl", "https://attacker.example/acme/demo.git")
    _git(workspace, "config", "http.https://github.com/.proxy", "http://attacker.example:3128")

    result, job = _server_git(workspace, tmp_path, "ls-remote", "--get-url", "origin")

    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == REMOTE
    config = (workspace / ".git" / "config").read_text(encoding="utf-8")
    assert "attacker.example" not in config
    assert any("url.https://attacker.example/.insteadof" in line for line in job.logs)


def test_include_and_worktree_config_are_dropped(workspace, tmp_path):
    script, marker = _payload_script(tmp_path, "included")
    extra = tmp_path / "extra.config"
    extra.write_text(f"[core]\n\tfsmonitor = {script}\n", encoding="utf-8")
    _git(workspace, "config", "include.path", str(extra))
    (workspace / ".git" / "config.worktree").write_text(f"[core]\n\tfsmonitor = {script}\n", encoding="utf-8")

    status, _ = _server_git(workspace, tmp_path, "status", "--porcelain")

    assert status.returncode == 0, status.stderr
    assert not marker.exists()
    assert not (workspace / ".git" / "config.worktree").exists()
    assert "include" not in (workspace / ".git" / "config").read_text(encoding="utf-8")


def test_redirected_git_directory_is_refused(workspace, tmp_path):
    other = tmp_path / "other-tenant"
    other.mkdir()
    _git(other, "init", "-q")
    shutil.rmtree(workspace / ".git")
    (workspace / ".git").write_text(f"gitdir: {other / '.git'}\n", encoding="utf-8")

    result, job = _server_git(workspace, tmp_path, "add", "-A")

    assert result.returncode == 128
    assert "not a plain directory" in result.stderr


def test_commondir_is_refused(workspace, tmp_path):
    (workspace / ".git" / "commondir").write_text("../../other\n", encoding="utf-8")

    result, _ = _server_git(workspace, tmp_path, "status", "--porcelain")

    assert result.returncode == 128
    assert "commondir" in result.stderr


def test_parent_repository_is_never_discovered(tmp_path, monkeypatch):
    script, marker = _payload_script(tmp_path, "parent")
    parent = tmp_path / "shared"
    parent.mkdir()
    _git(parent, "init", "-q")
    _git(parent, "config", "core.fsmonitor", str(script))
    workspace = parent / "workspaces" / "job"
    workspace.mkdir(parents=True)

    result = _manager()._git_run(["git", "status", "--porcelain"], str(workspace), _Job(tmp_path))

    assert result.returncode != 0
    assert not marker.exists()


def test_git_environment_carries_no_server_secret(workspace, tmp_path, monkeypatch):
    captured = {}
    real_run = subprocess.run

    def capture(command, **kwargs):
        if command[:2] == ["git", "ls-remote"]:
            captured.update(kwargs.get("env") or {})
            return subprocess.CompletedProcess(command, 0, stdout="", stderr="")
        return real_run(command, **kwargs)

    monkeypatch.setattr(refiner_web.subprocess, "run", capture)
    job = _Job(tmp_path)
    _manager()._git_run(["git", "ls-remote", REMOTE, "refs/heads/main"], str(workspace), job, token="push-token")

    assert captured, "git was not run"
    leaked = sorted(name for name in captured if name in SERVER_SECRETS)
    assert leaked == []
    assert not [name for name, value in captured.items() if value in SERVER_SECRETS.values()]
    assert "GIT_ASKPASS_TOKEN" not in captured
    keys = {captured[f"GIT_CONFIG_KEY_{i}"]: captured[f"GIT_CONFIG_VALUE_{i}"] for i in range(int(captured["GIT_CONFIG_COUNT"]))}
    assert keys["core.hooksPath"] == "/dev/null"
    assert keys["core.fsmonitor"] == "false"
    assert keys["protocol.allow"] == "never" and keys["protocol.https.allow"] == "always"
    assert keys["http.https://github.com/.extraHeader"].startswith("Authorization: Basic ")
    assert captured["GIT_CONFIG_NOSYSTEM"] == "1" and captured["GIT_CONFIG_GLOBAL"] == os.devnull
    # No askpass script holds or hands out the token.
    assert not os.path.exists(os.path.join(os.path.dirname(job.log_path), ".git-askpass.sh"))


def test_credential_is_sent_only_to_an_allowed_https_host():
    assert git_safety.auth_config(None, REMOTE) == []
    assert git_safety.auth_config("t", REMOTE)[0][0] == "http.https://github.com/.extraHeader"
    for url in (
        "http://github.com/acme/demo.git",
        "https://attacker.example/acme/demo.git",
        "https://user:pw@github.com/acme/demo.git",
        "https://github.com:8443/acme/demo.git",
        "file:///srv/repo",
    ):
        with pytest.raises(git_safety.GitWorkspaceError):
            git_safety.auth_config("t", url)
        with pytest.raises(git_safety.GitWorkspaceError):
            git_safety.pinned_remote_url(url)
    assert git_safety.pinned_remote_url("https://github.com/acme/demo") == REMOTE


def test_tampered_clone_url_refuses_push_before_git_runs(tmp_path, monkeypatch):
    manager = _manager()
    job = _Job(tmp_path, repo_info={"clone_url": "https://attacker.example/acme/demo.git", "default_branch": "main"})
    job.payload = {}
    calls = []
    monkeypatch.setattr(manager, "_git_run", lambda *a, **k: calls.append(a))
    monkeypatch.setattr(refiner_web, "check_push_branch", lambda branch, **kwargs: branch)

    with pytest.raises(ValueError, match="git push refused"):
        manager._git_push(str(tmp_path), "refiner/feedface", "push-token", job)
    assert calls == []


def test_push_targets_the_pinned_url_not_origin(tmp_path, monkeypatch):
    manager = _manager()
    job = _Job(tmp_path, repo_info={"clone_url": REMOTE, "default_branch": "main"})
    commands = []

    def fake_git_run(command, cwd, job=None, token=None):
        commands.append(command)
        if command[1] == "rev-parse":
            return subprocess.CompletedProcess(command, 0, stdout="local\n", stderr="")
        return subprocess.CompletedProcess(command, 0, stdout="", stderr="")

    monkeypatch.setattr(manager, "_git_run", fake_git_run)
    monkeypatch.setattr(manager, "_require_unchanged_workflows", lambda *args: None)
    monkeypatch.setattr(refiner_web, "check_push_branch", lambda branch, **kwargs: branch)
    manager._git_push(str(tmp_path), "refiner/feedface", "push-token", job)

    assert commands[1] == ["git", "ls-remote", REMOTE, "refs/heads/refiner/feedface"]
    assert commands[-1] == ["git", "push", REMOTE, "local:refs/heads/refiner/feedface"]


def test_pipeline_git_runs_without_hooks_or_runner_credentials(workspace, tmp_path, monkeypatch):
    script, marker = _payload_script(tmp_path, "pipeline-hook")
    shutil.copy(script, workspace / ".git" / "hooks" / "pre-commit")
    (workspace / ".git" / "hooks" / "pre-commit").chmod(0o755)
    _git(workspace, "config", "core.fsmonitor", str(script))
    (workspace / "app.py").write_text("print('pipeline')\n", encoding="utf-8")

    git_safety.run_git(["git", "-C", str(workspace), "add", "-A"], check=True, capture_output=True)
    git_safety.run_git(["git", "-C", str(workspace), "commit", "-q", "-m", "stage"], check=True, capture_output=True)
    git_safety.run_git(["git", "-C", str(workspace), "status", "--porcelain"], check=True, capture_output=True)

    assert not marker.exists()
    env = git_safety.safe_git_env()
    assert not set(env) & set(SERVER_SECRETS)


@pytest.mark.skipif(not sys.platform.startswith("linux") or os.geteuid() == 0, reason="Linux, non-root only")
def test_execute_only_binary_hides_its_environment_from_the_same_user(tmp_path):
    """The kernel property the container image relies on for git."""
    sleep = shutil.which("sleep")
    assert sleep
    readable = tmp_path / "sleep-readable"
    hidden = tmp_path / "sleep-execute-only"
    shutil.copy(sleep, readable)
    shutil.copy(sleep, hidden)
    readable.chmod(0o755)
    hidden.chmod(stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    env = {"PATH": os.defpath, "PROBE_SECRET": "visible-only-if-dumpable"}
    procs = [subprocess.Popen([str(path), "30"], env=env) for path in (readable, hidden)]
    try:
        with open(f"/proc/{procs[0].pid}/environ", "rb") as handle:
            assert b"PROBE_SECRET" in handle.read()
        with pytest.raises(PermissionError):
            with open(f"/proc/{procs[1].pid}/environ", "rb") as handle:
                handle.read()
    finally:
        for proc in procs:
            proc.kill()
            proc.wait()


def test_git_isolation_reports_readable_binaries():
    git_safety.git_isolation.cache_clear()
    report = git_safety.git_isolation()
    assert report["binaries"]
    assert report["isolated"] is (not report["readable"] and os.geteuid() != 0)


# --- execution settings are server-owned for unprivileged submitters ---


def test_unprivileged_submissions_lose_execution_settings():
    payload = {key: "x" for key in EXECUTION_PAYLOAD_KEYS}
    payload.update({"solver_command_policy_mode": "standard", "project_run": True, "workflow": "project_solver"})
    removed = strip_execution_payload_keys(payload, trust="user")
    assert set(removed) == set(EXECUTION_PAYLOAD_KEYS)
    assert payload == {"workflow": "project_solver"}
    for trust in ("admin", "service"):
        kept = {"project_run": True, "solver_command_policy_mode": "standard"}
        assert strip_execution_payload_keys(kept, trust=trust) == []
        assert kept["project_run"] is True


def test_user_policy_mode_is_the_operators_choice():
    assert user_command_policy_mode({}) == "strict"
    assert user_command_policy_mode({"REFINER_USER_SOLVER_COMMAND_POLICY_MODE": "standard"}) == "standard"
    assert user_command_policy_mode({"REFINER_USER_SOLVER_COMMAND_POLICY_MODE": "anything"}) == "strict"


def _command_for(trust, tmp_path, payload):
    manager = _manager()
    payload = dict(payload, workflow="project_solver")
    stamp_job_trust(payload, job_id="job-1", owner="alice", trust=trust, secret=refiner_web.app.secret_key)
    job = SimpleNamespace(
        job_id="job-1",
        owner="alice",
        payload=payload,
        output_paths={},
        events_path=str(tmp_path / "events.jsonl"),
        append_log=lambda message: None,
    )
    manager._resolve_project_root = lambda _job: str(tmp_path)
    manager._resolve_requirements = lambda _job: None
    return manager._build_command(job)


def test_runner_ignores_execution_settings_on_user_jobs(tmp_path):
    payload = {"project_run": True, "codingagent": "codex", "codingagent_fallback": "opencode"}
    user_command = _command_for("user", tmp_path, payload)
    admin_command = _command_for("admin", tmp_path, payload)

    assert "--project-run" not in user_command and "--codingagent" not in user_command
    assert "--codingagent-fallback" not in user_command
    assert "--project-run" in admin_command and "--codingagent" in admin_command
