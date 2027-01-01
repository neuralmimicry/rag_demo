"""Regression tests for REFINER-G03: GitHub credentials, branches and force pushes.

Before the fix any user's job fell back to the deployment ``GITHUB_TOKEN``,
took repo, org and branch from the payload, and pushed with a lease on the
tip it had just read (an unconditional overwrite).  Every test that ends in
a refusal is a negative test of that attack.
"""

import subprocess
from types import SimpleNamespace

import flask
import pytest

from refiner.runtime import github_policy as gp

HAS_REAL_FLASK = hasattr(flask.Flask, "test_client")
if HAS_REAL_FLASK:
    from refiner import refiner_web  # noqa: E402
    from refiner.runtime.job_policy import stamp_job_trust  # noqa: E402

CONFIG = gp.GitHubPolicyConfig(starter_org="neuralmimicry")


# -- credential selection ---------------------------------------------------


def _select(**overrides):
    args = dict(
        job_token=None,
        owner_token=None,
        platform="deployment-token",
        privileged=False,
        purpose=gp.PURPOSE_DIRECT,
        repos=["neuralmimicry/private-repo"],
        config=CONFIG,
    )
    args.update(overrides)
    return gp.select_github_credential(**args)


def test_user_supplied_repo_never_gets_the_deployment_token():
    for purpose in (gp.PURPOSE_DIRECT, gp.PURPOSE_FORK):
        credential = _select(purpose=purpose, repos=["neuralmimicry/private-repo", "neuralmimicry/fork"])
        assert credential.token is None
        assert "your own GitHub token" in credential.reason


def test_users_own_token_is_preferred():
    assert _select(job_token="job-tok").source == gp.SOURCE_JOB_SECRET
    assert _select(owner_token="vault-tok").token == "vault-tok"
    assert _select(job_token="job-tok", owner_token="vault-tok").token == "job-tok"


def test_privileged_jobs_may_use_the_deployment_token_within_the_allowlist():
    assert _select(privileged=True).token == "deployment-token"
    limited = gp.GitHubPolicyConfig(platform_repos=("neuralmimicry/conductor", "neuralmimicry-sandbox/*"))
    assert _select(privileged=True, config=limited, repos=["neuralmimicry/conductor"]).token == "deployment-token"
    assert _select(privileged=True, config=limited, repos=["neuralmimicry-sandbox/x"]).token == "deployment-token"
    assert _select(privileged=True, config=limited, repos=["neuralmimicry/gail"]).token is None


def test_operator_can_allowlist_repos_for_user_jobs():
    config = gp.GitHubPolicyConfig(user_platform_repos=("sandbox-org/*",))
    assert _select(config=config, repos=["sandbox-org/demo"]).token == "deployment-token"
    assert _select(config=config, repos=["sandbox-org/demo", "neuralmimicry/x"]).token is None


def test_user_starter_repos_only_when_new_and_in_the_platform_org():
    starter = dict(purpose=gp.PURPOSE_STARTER, repos=["neuralmimicry/demo-alice"])
    assert _select(creates_new_repo=True, **starter).token == "deployment-token"
    assert _select(creates_new_repo=False, **starter).token is None
    assert _select(creates_new_repo=True, purpose=gp.PURPOSE_STARTER, repos=["victim-org/demo"]).token is None
    disabled = gp.GitHubPolicyConfig(allow_user_starter_repos=False)
    assert _select(creates_new_repo=True, config=disabled, **starter).token is None


def test_config_reads_environment():
    config = gp.GitHubPolicyConfig.from_env(
        {
            "REFINER_GITHUB_PLATFORM_REPOS": "a/b, c/*",
            "REFINER_GITHUB_PROTECTED_BRANCHES": "main,stable/*",
            "REFINER_GITHUB_ALLOW_DEFAULT_BRANCH_PUSH": "1",
            "REFINER_GITHUB_FORCE_PUSH_PREFIXES": "conductor/",
        },
        starter_org="org",
    )
    assert config.platform_repos == ("a/b", "c/*")
    assert config.protected_branches == ("main", "stable/*")
    assert config.allow_default_branch_push is True
    assert config.force_push_prefixes == ("conductor/",)
    assert config.starter_org == "org"


# -- branches ---------------------------------------------------------------


@pytest.mark.parametrize("branch", ["main", "master", "develop", "release/1.2", "gh-pages", "trunk"])
def test_protected_branches_are_refused(branch):
    with pytest.raises(gp.GitHubPolicyError):
        gp.check_push_branch(branch, privileged=True, credential_source=gp.SOURCE_PLATFORM, default_branch="main", config=CONFIG)


def test_repository_default_branch_and_remote_protection_are_refused():
    with pytest.raises(gp.GitHubPolicyError):
        gp.check_push_branch("refiner/x", privileged=False, credential_source=gp.SOURCE_JOB_SECRET, default_branch="refiner/x", config=CONFIG)
    with pytest.raises(gp.GitHubPolicyError):
        gp.check_push_branch(
            "refiner/x",
            privileged=False,
            credential_source=gp.SOURCE_JOB_SECRET,
            default_branch="main",
            config=CONFIG,
            remote_protected=True,
        )


def test_default_branch_push_needs_explicit_config_and_a_privileged_job():
    allowed = gp.GitHubPolicyConfig(allow_default_branch_push=True)
    assert gp.check_push_branch("main", privileged=True, credential_source=gp.SOURCE_PLATFORM, default_branch="main", config=allowed) == "main"
    with pytest.raises(gp.GitHubPolicyError):
        gp.check_push_branch("main", privileged=False, credential_source=gp.SOURCE_JOB_SECRET, default_branch="main", config=allowed)


@pytest.mark.parametrize("branch", ["", "../x", "-x", "a//b", "x.lock", "a@{1}", "refiner/.hidden", "with space"])
def test_invalid_branch_names_are_refused(branch):
    with pytest.raises(gp.GitHubPolicyError):
        gp.validate_branch_name(branch)


def test_deployment_token_branches_need_an_allowed_prefix():
    for branch in ("feature/x", "conductor/x"):
        with pytest.raises(gp.GitHubPolicyError):
            gp.check_push_branch(branch, privileged=False, credential_source=gp.SOURCE_PLATFORM, default_branch="main", config=CONFIG)
    assert gp.check_push_branch("refiner/x", privileged=False, credential_source=gp.SOURCE_PLATFORM, default_branch="main", config=CONFIG)
    assert gp.check_push_branch("conductor/x", privileged=True, credential_source=gp.SOURCE_PLATFORM, default_branch="main", config=CONFIG)
    # A user's own token may use any non-protected branch in their own repo.
    assert gp.check_push_branch("feature/x", privileged=False, credential_source=gp.SOURCE_OWNER_VAULT, default_branch="main", config=CONFIG)


def test_force_push_only_for_the_jobs_own_branch_or_configured_prefixes():
    job_id = "abcd1234" + "0" * 24
    assert gp.push_mode("refiner/abcd1234", job_id=job_id, privileged=False, config=CONFIG) == "force_with_lease"
    assert gp.push_mode("refiner/other", job_id=job_id, privileged=False, config=CONFIG) == "fast_forward"
    assert gp.push_mode("conductor/x", job_id=job_id, privileged=True, config=CONFIG) == "fast_forward"
    configured = gp.GitHubPolicyConfig(force_push_prefixes=("conductor/",))
    assert gp.push_mode("conductor/x", job_id=job_id, privileged=True, config=configured) == "force_with_lease"
    assert gp.push_mode("conductor/x", job_id=job_id, privileged=False, config=configured) == "fast_forward"


# -- job manager integration ---------------------------------------------------

requires_flask = pytest.mark.skipif(not HAS_REAL_FLASK, reason="Flask integration tests require a real Flask runtime")


class _Resp:
    def __init__(self, status, data=None):
        self.status_code = status
        self._data = data or {}
        self.text = ""

    def json(self):
        return self._data


def _job(trust, *, payload, job_id="feedface" + "1" * 24, owner="g03-user", repo_info=None):
    payload = dict(payload)
    stamp_job_trust(payload, job_id=job_id, owner=owner, trust=trust, secret=refiner_web.app.secret_key)
    logs = []
    job = SimpleNamespace(
        job_id=job_id,
        owner=owner,
        payload=payload,
        repo_info=repo_info or {},
        project_name="",
        log_path="",
        logs=logs,
    )
    job.append_log = logs.append
    return job


@pytest.fixture
def manager(monkeypatch, tmp_path):
    mgr = object.__new__(refiner_web.JobManager)
    calls = {"clone": [], "http": []}
    monkeypatch.setenv("GITHUB_TOKEN", "deployment-token")
    for name in ("GH_TOKEN", "GITHUB_PAT", "REFINER_GITHUB_PLATFORM_REPOS", "REFINER_GITHUB_PLATFORM_USER_REPOS"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(refiner_web, "WORKSPACE_ROOT", str(tmp_path / "ws"))
    monkeypatch.setattr(refiner_web, "_get_secret_store", lambda owner: SimpleNamespace(get_env=lambda: {}))

    def fake_http(method, url, **kwargs):
        calls["http"].append((method, url, (kwargs.get("headers") or {}).get("Authorization")))
        if url.endswith("/branches/" + "refiner%2Fabc") or "/branches/" in url:
            return _Resp(200, {"protected": False})
        if method == "GET":
            return _Resp(200, {"default_branch": "main", "name": url.rsplit("/", 1)[-1]})
        return _Resp(201, {"default_branch": "main"})

    def fake_clone(url, workspace, branch, token, job):
        calls["clone"].append((url, branch, token))
        (tmp_path / "ws").mkdir(exist_ok=True)
        import os

        os.makedirs(workspace, exist_ok=True)

    monkeypatch.setattr(refiner_web, "_http_request_with_retry", fake_http)
    monkeypatch.setattr(mgr, "_git_clone", fake_clone)
    monkeypatch.setattr(mgr, "_git_checkout", lambda *a: None)
    return mgr, calls


@requires_flask
def test_user_job_cannot_use_deployment_token_on_an_org_repo(manager):
    mgr, calls = manager
    job = _job("user", payload={"workflow": "project_solver", "repo": "neuralmimicry/private-repo", "skip_fork": True, "work_branch": "main"})
    with pytest.raises(ValueError, match="your own GitHub token"):
        mgr._prepare_repo(job)
    assert calls["clone"] == []
    assert all(auth != "token deployment-token" for _m, _u, auth in calls["http"])


@requires_flask
def test_user_job_cannot_fork_with_the_deployment_token(manager):
    mgr, calls = manager
    job = _job("user", payload={"workflow": "project_solver", "repo": "someone/public-repo"})
    with pytest.raises(ValueError, match="your own GitHub token"):
        mgr._prepare_repo(job)
    assert calls["clone"] == []


@requires_flask
def test_user_with_own_token_still_cannot_push_to_main(manager):
    mgr, calls = manager
    job = _job(
        "user",
        payload={
            "workflow": "project_solver",
            "repo": "alice/app",
            "skip_fork": True,
            "work_branch": "main",
            "job_secrets": [{"name": "GITHUB_TOKEN", "value": "alice-token"}],
        },
    )
    with pytest.raises(ValueError, match="protected or default branch"):
        mgr._prepare_repo(job)
    assert calls["clone"] == []


@requires_flask
def test_service_job_uses_deployment_token_on_a_conductor_branch(manager):
    mgr, calls = manager
    job = _job(
        "service",
        owner="svc_conductor",
        payload={"workflow": "project_solver", "repo": "neuralmimicry/gail", "skip_fork": True, "fork_org": "neuralmimicry", "work_branch": "conductor/fix-1"},
    )
    mgr._prepare_repo(job)
    assert calls["clone"] == [("https://github.com/neuralmimicry/gail.git", "main", "deployment-token")]
    assert job.repo_info["credential_source"] == gp.SOURCE_PLATFORM
    assert job.repo_info["default_branch"] == "main"
    assert mgr._get_github_token(job) == "deployment-token"


@requires_flask
def test_service_job_is_refused_on_main_and_outside_the_allowlist(manager, monkeypatch):
    mgr, calls = manager
    job = _job("service", owner="svc_conductor", payload={"workflow": "project_solver", "repo": "neuralmimicry/gail", "skip_fork": True, "work_branch": "main"})
    with pytest.raises(ValueError, match="protected or default branch"):
        mgr._prepare_repo(job)
    monkeypatch.setenv("REFINER_GITHUB_PLATFORM_REPOS", "neuralmimicry/conductor")
    job = _job("service", owner="svc_conductor", payload={"workflow": "project_solver", "repo": "neuralmimicry/gail", "skip_fork": True, "work_branch": "conductor/x"})
    with pytest.raises(ValueError, match="REFINER_GITHUB_PLATFORM_REPOS"):
        mgr._prepare_repo(job)
    assert calls["clone"] == []


@requires_flask
def test_forged_trust_stamp_does_not_unlock_the_deployment_token(manager):
    mgr, _calls = manager
    job = _job("service", owner="g03-user", payload={"workflow": "project_solver"})
    job.payload["_submitter_trust_sig"] = "0" * 64
    job.repo_info = {"source": "github", "owner": "neuralmimicry", "repo": "gail", "fork_org": "neuralmimicry", "fork_repo": "gail", "skip_fork": True}
    assert mgr._get_github_token(job) is None


@requires_flask
def test_starter_repo_with_deployment_token_must_be_new(manager, monkeypatch):
    mgr, calls = manager
    job = _job("user", payload={"workflow": "project_solver", "project_name": "gail", "requirements_text": "r"})
    with pytest.raises(ValueError, match="already exists"):
        mgr._maybe_create_starter_repo(job)
    assert calls["clone"] == []


def _delivery_payload(**overrides):
    """A job payload shaped like the ones Conductor sends for a work item."""

    payload = {
        "workflow": "project_solver",
        "source": "execution",
        "project_name": "Conductor Task :: Restore observability coverage for Tracey",
        "requirements_text": "REQ-001: restore observability coverage for Tracey.",
        "work_branch": "conductor/restore-tracey-coverage",
        "delivery_stage": "development",
        "protected_rollout": {"required": False, "targets": ["tracey"], "delivery_stage": "development"},
    }
    payload.update(overrides)
    return payload


@requires_flask
def test_delivery_job_without_a_repository_never_gets_a_starter_repo(manager):
    mgr, calls = manager
    job = _job("service", owner="refiner", payload=_delivery_payload())
    with pytest.raises(ValueError, match="missing repository context.*tracey"):
        mgr._prepare_repo(job)
    # Refused before any repository was created or cloned.
    assert calls["clone"] == []
    assert [call for call in calls["http"] if call[0] != "GET"] == []
    assert job.repo_info == {}


@requires_flask
def test_delivery_contract_without_targets_is_still_refused(manager):
    mgr, calls = manager
    payload = _delivery_payload()
    payload.pop("protected_rollout")
    job = _job("service", owner="refiner", payload=payload)
    with pytest.raises(ValueError, match="an existing service"):
        mgr._maybe_create_starter_repo(job)
    assert calls["clone"] == []


@requires_flask
def test_delivery_job_may_still_ask_for_a_new_project(manager, monkeypatch):
    mgr, calls = manager
    fake_http = refiner_web._http_request_with_retry

    def new_repo_http(method, url, **kwargs):
        if method == "GET" and url.endswith("/repos/neuralmimicry/fresh-service-refiner"):
            calls["http"].append((method, url, None))
            return _Resp(404)
        return fake_http(method, url, **kwargs)

    monkeypatch.setattr(refiner_web, "_http_request_with_retry", new_repo_http)
    job = _job("service", owner="refiner", payload=_delivery_payload(create_project=True, project_name="fresh-service"))
    assert mgr._maybe_create_starter_repo(job) is True
    assert job.repo_info["source"] == "starter"
    assert calls["clone"][0][0] == "https://github.com/neuralmimicry/fresh-service-refiner.git"


def test_delivery_contract_targets_reads_only_controller_keys():
    targets = refiner_web._delivery_contract_targets if HAS_REAL_FLASK else None
    if targets is None:
        pytest.skip("Flask integration tests require a real Flask runtime")
    assert targets({"workflow": "project_solver", "project_name": "demo"}) is None
    assert targets({"protected_rollout": {"targets": ["gail", " ", "repository:x"]}}) == ["gail", "repository:x"]
    assert targets({"delivery_stage": "uat"}) == []
    assert targets({"deployment_automation": {"kind": "ansible"}}) == []
    assert targets({"delivery_stage": "", "protected_rollout": {}}) is None


@requires_flask
def test_starter_repo_created_by_this_job_can_be_reused(manager):
    mgr, calls = manager
    job = _job("user", payload={"workflow": "project_solver", "project_name": "demo", "requirements_text": "r"})
    full_name = "neuralmimicry/demo-g03-user"
    job.repo_info = {
        "source": "starter",
        "owner": "neuralmimicry",
        "repo": "demo-g03-user",
        "fork_org": "neuralmimicry",
        "fork_repo": "demo-g03-user",
        "starter_sig": refiner_web._job_value_signature(job, "starter-repo", full_name),
    }
    assert mgr._maybe_create_starter_repo(job) is True
    assert calls["clone"][0][2] == "deployment-token"
    assert job.repo_info["branch"] == "refiner/feedface"
    # A hand-written record without a valid signature does not count.
    job.repo_info["starter_sig"] = "f" * 64
    job.payload.pop("project_root", None)
    with pytest.raises(ValueError, match="already exists"):
        mgr._maybe_create_starter_repo(job)


def _push_fixture(monkeypatch, mgr, remote_sha="remote-sha"):
    commands = []

    def fake_git_run(command, cwd, git_job=None, token=None, job=None):
        commands.append(command)
        if command[1:3] == ["ls-remote", "origin"]:
            out = f"{remote_sha}\trefs/heads/{command[3].split('refs/heads/', 1)[1]}\n" if remote_sha else ""
            return subprocess.CompletedProcess(command, 0, stdout=out, stderr="")
        if command[1:3] == ["rev-parse", "HEAD"]:
            return subprocess.CompletedProcess(command, 0, stdout="local-sha\n", stderr="")
        if command[1] == "push" and not any(part.startswith("--force") for part in command):
            return subprocess.CompletedProcess(command, 1, stdout="", stderr="! [rejected] (non-fast-forward)")
        return subprocess.CompletedProcess(command, 0, stdout="", stderr="")

    monkeypatch.setattr(mgr, "_git_run", fake_git_run)
    monkeypatch.setattr(mgr, "_require_unchanged_workflows", lambda *args: None)
    return commands


@requires_flask
def test_push_to_a_branch_the_job_did_not_create_is_never_forced(manager, monkeypatch):
    mgr, _calls = manager
    job = _job("user", payload={}, repo_info={"fork_org": "alice", "default_branch": "main", "credential_source": gp.SOURCE_JOB_SECRET})
    commands = _push_fixture(monkeypatch, mgr)
    with pytest.raises(ValueError, match="force pushes are refused"):
        mgr._git_push("/tmp/x", "refiner/someone-elses", "alice-token", job)
    pushes = [c for c in commands if c[1] == "push"]
    assert pushes == [["git", "push", "origin", "local-sha:refs/heads/refiner/someone-elses"]]


@requires_flask
def test_push_to_main_is_refused_before_git_runs(manager, monkeypatch):
    mgr, _calls = manager
    job = _job("service", owner="svc_conductor", payload={}, repo_info={"default_branch": "main", "credential_source": gp.SOURCE_PLATFORM})
    commands = _push_fixture(monkeypatch, mgr)
    with pytest.raises(ValueError, match="git push refused"):
        mgr._git_push("/tmp/x", "main", "deployment-token", job)
    assert commands == []
