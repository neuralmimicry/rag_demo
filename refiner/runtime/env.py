"""Runtime environment helpers for managed service defaults."""

from __future__ import annotations

import ipaddress
import os
import re
import sys
from typing import Mapping, MutableMapping, Optional
from urllib.parse import urlparse


OLLAMA_ENV_KEYS = (
    "OLLAMA_BASE_URL",
    "OLLAMA_DEFAULT_MODEL",
    "OLLAMA_MODEL",
    "SOLVER_OLLAMA_MODEL",
)

LLM_CREDENTIAL_ENV_KEYS = (
    "OPENAI_API_KEY",
    "NVIDIA_API_KEY",
    "GEMINI_API_KEY",
    "GEMINI_ACCESS_TOKEN",
    "GOOGLE_API_KEY",
    "GOOGLE_GENERATIVE_AI_API_KEY",
    "GOOGLE_ACCESS_TOKEN",
)

LLM_PROCESS_DEFAULT_ENV_KEYS = (
    "NVIDIA_BASE_URL",
    "NVIDIA_MODEL",
    "NVIDIA_DEFAULT_MODEL",
) + OLLAMA_ENV_KEYS

LLM_ENV_KEYS = LLM_CREDENTIAL_ENV_KEYS + LLM_PROCESS_DEFAULT_ENV_KEYS


def _normalized_hostname(raw: Optional[str]) -> str:
    host = str(raw or "").strip().lower().strip("[]")
    if not host:
        return ""
    return host


def is_loopback_url(raw: Optional[str]) -> bool:
    """Return True when a URL or host points at a local-only endpoint."""
    value = str(raw or "").strip()
    if not value:
        return False
    parsed = urlparse(value if "://" in value else f"http://{value}")
    host = _normalized_hostname(parsed.hostname or parsed.path)
    if not host:
        return False
    if host in {"localhost", "127.0.0.1", "0.0.0.0", "::1"}:
        return True
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        return False
    return bool(ip.is_loopback or ip.is_unspecified)


def is_cluster_local_url(raw: Optional[str]) -> bool:
    """Return True when a URL or host targets a Kubernetes-internal service name."""
    value = str(raw or "").strip()
    if not value:
        return False
    parsed = urlparse(value if "://" in value else f"http://{value}")
    host = _normalized_hostname(parsed.hostname or parsed.path)
    if not host:
        return False
    return bool(
        host.endswith(".cluster.local")
        or ".svc." in host
        or host.endswith(".svc")
    )


def apply_managed_ollama_defaults(
    env: MutableMapping[str, str],
    *,
    process_env: Optional[Mapping[str, str]] = None,
) -> MutableMapping[str, str]:
    """Prefer deployment-managed Ollama service settings over stale loopback overrides."""
    source = process_env or os.environ
    managed_base_url = str(source.get("OLLAMA_BASE_URL") or "").strip()
    current_base_url = str(env.get("OLLAMA_BASE_URL") or "").strip()
    if managed_base_url and (
        not current_base_url
        or is_loopback_url(current_base_url)
        or is_cluster_local_url(current_base_url)
    ):
        env["OLLAMA_BASE_URL"] = managed_base_url
    for key in ("OLLAMA_DEFAULT_MODEL", "OLLAMA_MODEL", "SOLVER_OLLAMA_MODEL"):
        managed_value = str(source.get(key) or "").strip()
        if managed_value and not str(env.get(key) or "").strip():
            env[key] = managed_value
    return env


def strip_llm_credential_env(
    env: MutableMapping[str, str],
) -> MutableMapping[str, str]:
    """Remove shared LLM credential values from a process environment copy."""
    for key in LLM_CREDENTIAL_ENV_KEYS:
        env.pop(key, None)
    return env


def build_effective_llm_env(
    secret_env: Optional[Mapping[str, str]] = None,
    *,
    process_env: Optional[Mapping[str, str]] = None,
    allow_process_credentials: bool = True,
) -> dict[str, str]:
    """Compose the effective LLM env visible to Refiner request-time workflows."""
    source = process_env or os.environ
    env = dict(secret_env or {})
    apply_managed_ollama_defaults(env, process_env=source)
    for key in ("NVIDIA_BASE_URL", "NVIDIA_MODEL", "NVIDIA_DEFAULT_MODEL"):
        if not str(env.get(key) or "").strip():
            fallback = str(source.get(key) or "").strip()
            if fallback:
                env[key] = fallback
    if allow_process_credentials:
        for key in LLM_CREDENTIAL_ENV_KEYS:
            if not str(env.get(key) or "").strip():
                fallback = str(source.get(key) or "").strip()
                if fallback:
                    env[key] = fallback
    return env


# ---------------------------------------------------------------------------
# Job runner environment allowlist (REFINER-G02)
# ---------------------------------------------------------------------------
#
# The job runner (``python -m refiner.run_refiner``) used to start from
# ``dict(os.environ)`` with only seven LLM keys removed, so the session
# secret, database passwords, the deployment GitHub token and every
# service-to-service token reached each job, and from there every command the
# solver ran in a user's repository.  The runner now inherits only the names
# below.  Everything else is dropped.  Operators can extend the list with
# ``REFINER_JOB_ENV_PASSTHROUGH`` (comma-separated names, or ``PREFIX_*``).
#
# Commands the solver or a delivery pipeline runs inside the user's project
# get a second, much smaller environment: see
# ``refiner.workflows.solver.sandbox.build_command_env``.

#: Exact names the job runner may inherit from the server process.
JOB_RUNNER_ENV_NAMES = frozenset(
    {
        # Process basics.  HOME and TMPDIR are replaced per job.
        "PATH",
        "LANG",
        "LANGUAGE",
        "LC_ALL",
        "LC_CTYPE",
        "LC_MESSAGES",
        "TZ",
        "TERM",
        "PYTHONPATH",
        "PYTHONUNBUFFERED",
        "PYTHONDONTWRITEBYTECODE",
        "PYTHONIOENCODING",
        "VIRTUAL_ENV",
        "RUSTUP_HOME",
        "RUSTUP_TOOLCHAIN",
        "JAVA_HOME",
        "GOROOT",
        # TLS trust and egress.
        "SSL_CERT_FILE",
        "SSL_CERT_DIR",
        "REQUESTS_CA_BUNDLE",
        "CURL_CA_BUNDLE",
        "NODE_EXTRA_CA_CERTS",
        "HTTP_PROXY",
        "HTTPS_PROXY",
        "NO_PROXY",
        "http_proxy",
        "https_proxy",
        "no_proxy",
        # Package indexes used by the solver's dependency lookup.
        "PIP_INDEX_URL",
        "PIP_EXTRA_INDEX_URL",
        "PIP_NO_INDEX",
        "PIP_TRUSTED_HOST",
        "PIP_NO_CACHE_DIR",
        "PIP_DISABLE_PIP_VERSION_CHECK",
        "NPM_CONFIG_REGISTRY",
        # Runner configuration outside the prefixes below.
        "REFINER_CONFIG_PATH",
        "REFINER_ALLOW_PRIVATE_URLS",
        "REFINER_MCP_PRIVATE_URLS",
        "REFINER_BUILD_NUMBER",
        "REFINER_GIT_COMMIT",
        "REFINER_CAPABILITIES_REPORT_PATH",
        "NM_AARNN_REPO_ROOT",
        "CODINGAGENT_MODE",
        # Jira statistics workflow knobs (no credentials).
        "ALLOW_ALT_SHAPES",
        "ALLOW_EXTREME_BROAD",
        "AVOID_RANK_ORDER",
        "CACHE_MAX_AGE_DAYS",
        "DEBUG_SEARCH",
        "DEBUG_TRANSITIONS",
        "DISABLE_CONFLUENCE",
        "DISABLE_JIRA",
        "DISABLE_PYPI_LOOKUP",
        "ENABLE_CACHE",
        "ENABLE_USER_SCOPED_FALLBACK",
        "FAIL_FAST_HTTP",
        "FORCE_ULTRA_BROAD",
        "ITERATE_PER_PROJECT",
        "JQL_QUERY",
        "MIN_RESULTS",
        "PREFER_CACHE_FOR_FALLBACKS",
        "PREFER_CLIENT_SEARCH",
        "PROBE_ACCESSIBLE_PROJECTS",
        "PYPI_LOOKUP_TIMEOUT",
        "RANK_FALLBACK",
        "RECENT_DAYS",
        "TRY_CREATED_WINDOW",
    }
)

#: Prefixes of runner configuration and of the credentials the runner itself
#: needs to call Gail, the LLM providers, Atlassian and web search.
JOB_RUNNER_ENV_PREFIXES = (
    "REFINER_AI_",
    "REFINER_GAIL_",
    "REFINER_SKILLS_",
    "REFINER_SOLVER_",
    "REFINER_LLM_",
    "REFINER_URL_",
    "REFINER_REDACT_",
    "REFINER_AARNN_",
    "REFINER_NEUROMORPHIC_",
    "REFINER_SPECIALIST_",
    "REFINER_VERSION_",
    "SOLVER_",
    "LLM_",
    "PROMPT_CACHE_",
    "GAIL_",
    "OPENAI_",
    "GEMINI_",
    "GOOGLE_",
    "NVIDIA_",
    "OLLAMA_",
    "CODEX_",
    "OPENCODE_",
    "JIRA_",
    "CONFLUENCE_",
    "ATLASSIAN_",
    "ROVO_",
    "BRAVE_",
    "TAVILY_",
    "WEB_SEARCH_",
    "DISCOVERY_",
)

#: Names that never reach a job even when a prefix above matches them.
JOB_RUNNER_ENV_DENY = frozenset(
    {
        "GOOGLE_APPLICATION_CREDENTIALS",
        "REFINER_SECRET_KEY",
    }
)
_JOB_RUNNER_DENY_RE = re.compile(r"(DATABASE_URL|_DSN$|PRIVATE_KEY|_DB_PASSWORD$)", re.IGNORECASE)

#: Names a user's own secrets (Credentials Vault or per-job secrets) must not
#: set in the runner, because they change what code the runner executes,
#: where it sends its credentials, or how its usage is billed.
RESERVED_JOB_SECRET_NAMES = frozenset(
    {
        "PATH",
        "HOME",
        "TMPDIR",
        "TMP",
        "TEMP",
        "SHELL",
        "ENV",
        "BASH_ENV",
        "IFS",
        "NODE_OPTIONS",
        "PERL5OPT",
        "PERL5LIB",
        "RUBYOPT",
        "JAVA_TOOL_OPTIONS",
        "_JAVA_OPTIONS",
        "HTTP_PROXY",
        "HTTPS_PROXY",
        "ALL_PROXY",
        "NO_PROXY",
        "SSL_CERT_FILE",
        "SSL_CERT_DIR",
        "REQUESTS_CA_BUNDLE",
        "CURL_CA_BUNDLE",
        "NODE_EXTRA_CA_CERTS",
        "CODEX_BIN",
        "CODEX_INSTALL_COMMAND",
        "CODEX_AUTO_INSTALL",
        "CODEX_HOME",
        "OPENCODE_BIN",
        "OPENCODE_INSTALL_COMMAND",
        "OPENCODE_AUTO_INSTALL",
        "OPENCODE_COMMAND_TEMPLATE",
        "OPENCODE_SERVER_URL",
        "OPENCODE_SERVER_USERNAME",
        "OPENCODE_SERVER_PASSWORD",
        "OLLAMA_BASE_URL",
        "NVIDIA_BASE_URL",
    }
)
RESERVED_JOB_SECRET_PREFIXES = ("REFINER_", "GAIL_", "PYTHON", "LD_", "DYLD_", "GIT_", "SOLVER_")


def _passthrough_patterns(process_env: Mapping[str, str]) -> tuple:
    raw = str(process_env.get("REFINER_JOB_ENV_PASSTHROUGH") or "")
    names = []
    prefixes = []
    for item in raw.split(","):
        cleaned = item.strip()
        if not cleaned:
            continue
        if cleaned.endswith("*"):
            prefixes.append(cleaned[:-1])
        else:
            names.append(cleaned)
    return frozenset(names), tuple(prefixes)


def is_job_runner_env_name_allowed(name: str, process_env: Optional[Mapping[str, str]] = None) -> bool:
    """True when the job runner may inherit ``name`` from the server."""
    if not name or name in JOB_RUNNER_ENV_DENY or _JOB_RUNNER_DENY_RE.search(name):
        return False
    extra_names, extra_prefixes = _passthrough_patterns(process_env or {})
    if name in JOB_RUNNER_ENV_NAMES or name in extra_names:
        return True
    return name.startswith(JOB_RUNNER_ENV_PREFIXES) or bool(extra_prefixes and name.startswith(extra_prefixes))


def filter_job_runner_env(process_env: Optional[Mapping[str, str]] = None) -> dict[str, str]:
    """Return the allowlisted subset of the server environment for a job."""
    source = process_env if process_env is not None else os.environ
    return {
        str(key): str(value)
        for key, value in source.items()
        if value is not None and is_job_runner_env_name_allowed(str(key), source)
    }


def is_reserved_job_secret_name(name: str) -> bool:
    """True when a user-supplied secret may not set ``name`` in a job."""
    cleaned = str(name or "").strip()
    if not cleaned:
        return True
    upper = cleaned.upper()
    if upper in RESERVED_JOB_SECRET_NAMES or cleaned in RESERVED_JOB_SECRET_NAMES:
        return True
    return upper.startswith(RESERVED_JOB_SECRET_PREFIXES)


_PR_SET_DUMPABLE = 4


def set_process_non_dumpable(env: Optional[Mapping[str, str]] = None, *, default: bool = True) -> bool:
    """Mark this process non-dumpable on Linux (REFINER-G02 defence in depth).

    Job commands run as the same OS user as the web server and the job
    runner.  Without this, any of them could read the server's secrets from
    ``/proc/<pid>/environ`` (or its memory) even though its own environment
    is allowlisted.  A non-dumpable process's ``/proc`` entries belong to
    root, so other processes of the same user cannot open them; it also
    disables core dumps and same-user ``ptrace``.

    Controlled by ``REFINER_PROCESS_NON_DUMPABLE`` (``1``/``0``); ``default``
    applies when it is unset.  Returns True when the flag was set.
    """
    source = env if env is not None else os.environ
    raw = str(source.get("REFINER_PROCESS_NON_DUMPABLE", "")).strip().lower()
    enabled = default if not raw else raw in {"1", "true", "yes", "on"}
    if not enabled or not sys.platform.startswith("linux"):
        return False
    try:
        import ctypes

        libc = ctypes.CDLL(None, use_errno=True)
        return libc.prctl(_PR_SET_DUMPABLE, 0, 0, 0, 0) == 0
    except Exception:
        return False
