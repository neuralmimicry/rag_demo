"""Environment, timeout and resource limits for commands run in a user's project.

The project solver and the delivery pipeline run commands chosen by a model
or by a repository's own configuration: ``pytest``, ``npm install``, ``node
server.js``, pipeline stage scripts.  Those commands execute the repository's
code (``conftest.py``, npm lifecycle scripts, test fixtures), so they must be
treated as untrusted.  Before REFINER-G02 they ran with ``os.environ.copy()``:
the full server environment, including the session secret, database
credentials and the deployment GitHub token.

:func:`build_command_env` returns an explicit allowlist instead:

``PATH``
    ``REFINER_JOB_PATH`` when the job runner set it (a minimal list chosen by
    the web server), otherwise the runner's own ``PATH``.
``HOME``, ``TMPDIR``
    ``REFINER_JOB_HOME`` / ``REFINER_JOB_TMPDIR`` (per-job directories) when
    set, so caches and dotfiles never leak between tenants.
Locale and terminal
    ``LANG``, ``LANGUAGE``, ``LC_ALL``, ``LC_CTYPE``, ``LC_MESSAGES``, ``TZ``,
    ``TERM``.
TLS trust and toolchains
    ``SSL_CERT_FILE``, ``SSL_CERT_DIR``, ``REQUESTS_CA_BUNDLE``,
    ``CURL_CA_BUNDLE``, ``NODE_EXTRA_CA_CERTS``, ``RUSTUP_HOME``,
    ``RUSTUP_TOOLCHAIN``, ``JAVA_HOME``, ``GOROOT``.
Egress and package indexes
    ``HTTP(S)_PROXY``, ``NO_PROXY`` (both cases), ``PIP_INDEX_URL``,
    ``PIP_EXTRA_INDEX_URL``, ``PIP_NO_INDEX``, ``PIP_TRUSTED_HOST``,
    ``NPM_CONFIG_REGISTRY``.  A URL value that embeds credentials
    (``user:pass@host``) is dropped.
Always set
    ``CI=1`` and ``PYTHONDONTWRITEBYTECODE=1``.
Operator extension
    ``REFINER_COMMAND_ENV_PASSTHROUGH``: comma-separated extra names (or
    ``PREFIX_*``).  Use it only for non-secret toolchain settings.

Then the step's own ``env`` (from the plan, the command policy or the
pipeline stage) is applied on top.  Nothing else from the runner reaches the
command: no LLM keys, no Gail token, no Atlassian credentials.

:func:`run_bounded` and :func:`popen_bounded` add the limits:

* a wall-clock timeout capped by ``SOLVER_COMMAND_MAX_TIMEOUT_SEC`` (default
  1800 s), enforced on the whole process group, so ``npm`` or ``pytest -n``
  children cannot outlive it;
* POSIX resource limits applied by a tiny launcher just before ``exec``:
  CPU seconds (``SOLVER_COMMAND_RLIMIT_CPU_SEC``, default 1800), largest
  file written (``SOLVER_COMMAND_RLIMIT_FSIZE_MB``, default 2048), open files
  (``SOLVER_COMMAND_RLIMIT_NOFILE``, default 4096), no core dumps, and
  optionally address space (``SOLVER_COMMAND_RLIMIT_AS_MB``, default off
  because V8 and Go reserve large virtual ranges).  ``0`` disables a limit;
  ``SOLVER_COMMAND_RLIMITS=0`` disables the launcher;
* ``stdin`` from ``/dev/null``, so nothing can block on a prompt.

This module has no Refiner imports so it can be used and tested on its own.
It is a defence in depth, not a sandbox: the command still runs as the same
OS user, in the same container, and can read whatever that user can read.
Isolating it fully needs a per-job pod or a namespace sandbox (bubblewrap,
nsjail); see ``docs/job-isolation.md``.
"""

from __future__ import annotations

import os
import signal
import subprocess
import sys
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence
from urllib.parse import urlsplit

COMMAND_ENV_NAMES = (
    "LANG",
    "LANGUAGE",
    "LC_ALL",
    "LC_CTYPE",
    "LC_MESSAGES",
    "TZ",
    "TERM",
    "SSL_CERT_FILE",
    "SSL_CERT_DIR",
    "REQUESTS_CA_BUNDLE",
    "CURL_CA_BUNDLE",
    "NODE_EXTRA_CA_CERTS",
    "RUSTUP_HOME",
    "RUSTUP_TOOLCHAIN",
    "JAVA_HOME",
    "GOROOT",
)
#: URL-valued names passed only when the URL carries no credentials.
COMMAND_URL_ENV_NAMES = (
    "HTTP_PROXY",
    "HTTPS_PROXY",
    "http_proxy",
    "https_proxy",
    "PIP_INDEX_URL",
    "PIP_EXTRA_INDEX_URL",
    "NPM_CONFIG_REGISTRY",
)
COMMAND_FLAG_ENV_NAMES = ("NO_PROXY", "no_proxy", "PIP_NO_INDEX", "PIP_TRUSTED_HOST")

DEFAULT_MAX_TIMEOUT_SEC = 1800
_HERE = os.path.dirname(os.path.abspath(__file__))


def _launcher_path() -> Optional[str]:
    """The launcher script; release images ship it as legacy ``.pyc`` only."""
    for name in ("_rlimit_exec.py", "_rlimit_exec.pyc"):
        candidate = os.path.join(_HERE, name)
        if os.path.isfile(candidate):
            return candidate
    return None


def _url_has_credentials(value: str) -> bool:
    for item in str(value or "").split():
        try:
            parts = urlsplit(item if "://" in item else f"http://{item}")
        except ValueError:
            return True
        if parts.username or parts.password:
            return True
    return False


def _passthrough(source: Mapping[str, str]) -> Dict[str, str]:
    raw = str(source.get("REFINER_COMMAND_ENV_PASSTHROUGH") or "")
    names: List[str] = []
    prefixes: List[str] = []
    for item in raw.split(","):
        cleaned = item.strip()
        if not cleaned:
            continue
        (prefixes if cleaned.endswith("*") else names).append(cleaned.rstrip("*"))
    selected: Dict[str, str] = {}
    for key, value in source.items():
        if key in names or (prefixes and key.startswith(tuple(prefixes))):
            selected[key] = str(value)
    return selected


def build_command_env(
    overrides: Optional[Mapping[str, Any]] = None,
    *,
    source: Optional[Mapping[str, str]] = None,
    extra: Optional[Iterable[Mapping[str, Any]]] = None,
) -> Dict[str, str]:
    """Return the allowlisted environment for one untrusted project command.

    ``source`` defaults to the current process environment (the job runner).
    ``overrides`` and each mapping in ``extra`` are applied last, in order:
    they carry the step's own settings (plan ``env``, command-policy
    assignments, pipeline stage variables).
    """
    src = dict(source if source is not None else os.environ)
    env: Dict[str, str] = {}
    path = str(src.get("REFINER_JOB_PATH") or src.get("PATH") or os.defpath)
    env["PATH"] = path
    home = str(src.get("REFINER_JOB_HOME") or src.get("HOME") or "").strip()
    if home:
        env["HOME"] = home
    tmpdir = str(src.get("REFINER_JOB_TMPDIR") or src.get("TMPDIR") or "").strip()
    if tmpdir:
        env["TMPDIR"] = tmpdir
    for name in COMMAND_ENV_NAMES + COMMAND_FLAG_ENV_NAMES:
        value = src.get(name)
        if value:
            env[name] = str(value)
    for name in COMMAND_URL_ENV_NAMES:
        value = src.get(name)
        if value and not _url_has_credentials(str(value)):
            env[name] = str(value)
    env.update(_passthrough(src))
    env["CI"] = "1"
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    for mapping in [overrides or {}] + list(extra or []):
        for key, value in dict(mapping or {}).items():
            cleaned = str(key or "").strip()
            if cleaned and value is not None:
                env[cleaned] = str(value)
    return env


#: Platform service credentials a coding-agent CLI never needs.
CODING_AGENT_STRIP_PREFIXES = (
    "REFINER_",
    "GAIL_",
    "JIRA_",
    "CONFLUENCE_",
    "ATLASSIAN_",
    "ROVO_",
    "BRAVE_",
    "TAVILY_",
)
CODING_AGENT_STRIP_NAMES = frozenset(
    {
        "OPENCODE_SERVER_PASSWORD",
        "OPENCODE_SERVER_USERNAME",
        # The server pushes a job's branch, after its own checks.
        "GITHUB_TOKEN",
        "GH_TOKEN",
        "GITHUB_PAT",
    }
)


def coding_agent_env(source: Optional[Mapping[str, str]] = None) -> Dict[str, str]:
    """Environment for a coding-agent CLI (Codex, OpenCode) the solver starts.

    A coding agent needs its own configuration, ``HOME`` (for its login
    state) and the one LLM credential the caller adds back, but it also runs
    shell commands chosen by a model inside the user's repository.  Start
    from the already allowlisted runner environment and drop the platform
    service credentials (Gail, Atlassian, search, Refiner settings) that only
    the runner itself uses (REFINER-G02), and the GitHub token: pushing is not
    the agent's task.
    """
    src = dict(source if source is not None else os.environ)
    return {
        key: str(value)
        for key, value in src.items()
        if key not in CODING_AGENT_STRIP_NAMES and not key.startswith(CODING_AGENT_STRIP_PREFIXES)
    }


def _env_int(source: Mapping[str, str], name: str, default: int) -> int:
    try:
        return int(str(source.get(name, default)).strip())
    except (TypeError, ValueError):
        return default


def bounded_timeout(requested: Optional[float], *, source: Optional[Mapping[str, str]] = None) -> int:
    """Clamp a requested timeout to ``SOLVER_COMMAND_MAX_TIMEOUT_SEC``."""
    src = source if source is not None else os.environ
    cap = max(1, _env_int(src, "SOLVER_COMMAND_MAX_TIMEOUT_SEC", DEFAULT_MAX_TIMEOUT_SEC))
    try:
        value = int(requested) if requested is not None else cap
    except (TypeError, ValueError):
        value = cap
    return max(1, min(value, cap))


def resource_limit_args(source: Optional[Mapping[str, str]] = None) -> List[str]:
    """Launcher arguments for the configured resource limits ([] when off)."""
    src = source if source is not None else os.environ
    if os.name != "posix" or str(src.get("SOLVER_COMMAND_RLIMITS", "1")).strip().lower() in {"0", "false", "no", "off"}:
        return []
    return [
        "--cpu",
        str(max(0, _env_int(src, "SOLVER_COMMAND_RLIMIT_CPU_SEC", 1800))),
        "--fsize-mb",
        str(max(0, _env_int(src, "SOLVER_COMMAND_RLIMIT_FSIZE_MB", 2048))),
        "--nofile",
        str(max(0, _env_int(src, "SOLVER_COMMAND_RLIMIT_NOFILE", 4096))),
        "--as-mb",
        str(max(0, _env_int(src, "SOLVER_COMMAND_RLIMIT_AS_MB", 0))),
    ]


def wrap_with_limits(argv: Sequence[str], *, source: Optional[Mapping[str, str]] = None) -> List[str]:
    """Prefix ``argv`` with the resource-limit launcher when limits are on.

    The launcher is a separate interpreter started with ``-I -S`` that sets
    the limits and then ``exec``s the command, so the limits are in place
    before any project code runs, without a thread-unsafe ``preexec_fn``.
    """
    args = resource_limit_args(source)
    launcher = _launcher_path() if args else None
    if not launcher:
        return list(argv)
    return [sys.executable, "-I", "-S", launcher, *args, "--", *list(argv)]


def _kill_group(process: subprocess.Popen, grace_seconds: float = 3.0) -> None:
    if process.poll() is not None:
        return
    try:
        if os.name == "posix":
            os.killpg(process.pid, signal.SIGTERM)
        else:
            process.terminate()
        process.wait(timeout=grace_seconds)
        return
    except (OSError, subprocess.TimeoutExpired):
        pass
    try:
        if os.name == "posix":
            os.killpg(process.pid, signal.SIGKILL)
        else:
            process.kill()
        process.wait(timeout=grace_seconds)
    except (OSError, subprocess.TimeoutExpired):
        pass


def popen_bounded(
    argv: Sequence[str],
    *,
    cwd: Optional[str],
    env: Mapping[str, str],
    shell: bool = False,
    **kwargs: Any,
) -> subprocess.Popen:
    """Start a long-lived project command (a dev server) with limits.

    The caller owns the lifetime and must stop it with the solver's
    ``terminate_process_tree``.  The process starts in its own session so the
    whole group can be stopped.
    """
    command = ["/bin/sh", "-c", str(argv)] if shell and isinstance(argv, str) else list(argv)
    kwargs.setdefault("stdin", subprocess.DEVNULL)
    return subprocess.Popen(
        wrap_with_limits(command),
        cwd=cwd,
        env=dict(env),
        shell=False,
        start_new_session=(os.name == "posix"),
        **kwargs,
    )


def run_bounded(
    argv: Any,
    *,
    cwd: Optional[str],
    env: Mapping[str, str],
    timeout: Optional[float],
    input: Optional[str] = None,
    shell: bool = False,
) -> subprocess.CompletedProcess:
    """Run a project command to completion with timeout and limits.

    Behaves like ``subprocess.run(..., capture_output=True, text=True)``,
    including raising :class:`subprocess.TimeoutExpired`, but on timeout the
    whole process group is terminated first.
    """
    if shell:
        command = ["/bin/sh", "-c", argv if isinstance(argv, str) else " ".join(argv)]
    else:
        command = list(argv)
    limit = bounded_timeout(timeout)
    process = subprocess.Popen(
        wrap_with_limits(command),
        cwd=cwd,
        env=dict(env),
        stdin=subprocess.PIPE if input is not None else subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        start_new_session=(os.name == "posix"),
    )
    try:
        stdout, stderr = process.communicate(input=input, timeout=limit)
    except subprocess.TimeoutExpired:
        _kill_group(process)
        try:
            stdout, stderr = process.communicate(timeout=5)
        except (subprocess.TimeoutExpired, ValueError):
            stdout, stderr = "", ""
        raise subprocess.TimeoutExpired(command, limit, output=stdout, stderr=stderr) from None
    except BaseException:
        _kill_group(process)
        raise
    return subprocess.CompletedProcess(command, process.returncode, stdout, stderr)


__all__ = [
    "coding_agent_env",
    "COMMAND_ENV_NAMES",
    "COMMAND_URL_ENV_NAMES",
    "build_command_env",
    "bounded_timeout",
    "resource_limit_args",
    "wrap_with_limits",
    "popen_bounded",
    "run_bounded",
]
