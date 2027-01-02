"""Runtime environment helpers for managed service defaults."""

from __future__ import annotations

import ipaddress
import json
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


#: Endpoints of providers that are sent a credential, keyed by provider.  A
#: user's secret of the same name is honoured only when it names an endpoint
#: the operator configured (see is_trusted_llm_endpoint), because the
#: provider's API key, possibly the platform's, follows it.
#: ``OLLAMA_BASE_URL`` is not here: Ollama takes no credential, and users may
#: point Refiner at their own Ollama (see apply_managed_ollama_defaults).
SERVER_OWNED_LLM_ENDPOINT_ENV_KEYS = {"openai": "OPENAI_BASE_URL", "nvidia": "NVIDIA_BASE_URL"}


def drop_user_llm_endpoints(
    env: MutableMapping[str, str],
    *,
    process_env: Optional[Mapping[str, str]] = None,
) -> MutableMapping[str, str]:
    """Remove user-supplied endpoints of credentialed providers from ``env``.

    A value is kept only when it is already an operator-configured endpoint
    for that provider (for example the NVIDIA default).
    """
    for provider, key in SERVER_OWNED_LLM_ENDPOINT_ENV_KEYS.items():
        value = env.get(key)
        if value is not None and not is_trusted_llm_endpoint(provider, value, process_env=process_env):
            env.pop(key, None)
    return env


def build_effective_llm_env(
    secret_env: Optional[Mapping[str, str]] = None,
    *,
    process_env: Optional[Mapping[str, str]] = None,
    allow_process_credentials: bool = True,
) -> dict[str, str]:
    """Compose the effective LLM env visible to Refiner request-time workflows.

    ``secret_env`` is the user's Credentials Vault.  Endpoints of providers
    that take a credential (SERVER_OWNED_LLM_ENDPOINT_ENV_KEYS) always come
    from ``process_env``, never from the user.
    """
    source = process_env or os.environ
    env = drop_user_llm_endpoints(dict(secret_env or {}), process_env=source)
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
        "REFINER_STATE_DIR",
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

#: Names that never reach a job, even when a prefix above or an operator's
#: ``REFINER_JOB_ENV_PASSTHROUGH`` pattern matches them.
JOB_RUNNER_ENV_DENY = frozenset(
    {
        "GOOGLE_APPLICATION_CREDENTIALS",
        "REFINER_SECRET_KEY",
        # The server's Conductor challenge-ledger token.  Only the research
        # feed refresher in the server posts challenges.  No job needs it.
        "REFINER_CONDUCTOR_CHALLENGES_TOKEN",
    }
)
_JOB_RUNNER_DENY_RE = re.compile(r"(DATABASE_URL|_DSN$|PRIVATE_KEY|_DB_PASSWORD$)", re.IGNORECASE)

# ---------------------------------------------------------------------------
# User-supplied secrets in the job runner (REFINER-G02 follow-up)
# ---------------------------------------------------------------------------
#
# The owner's Credentials Vault entries and per-job secrets used to be copied
# into the runner environment under their own names, minus a list of reserved
# names.  A deny-list cannot name every variable that changes where the runner
# sends the Gail token or another platform credential.  For example glibc
# reads ``LOCALDOMAIN``, ``RES_OPTIONS`` and ``HOSTALIASES``: with
# ``LOCALDOMAIN=attacker.example`` the Gail service name
# ``gail.gail.svc.cluster.local`` (fewer dots than the cluster's ``ndots:5``)
# is first looked up as ``gail.gail.svc.cluster.local.attacker.example``, and
# the runner sends its Gail bearer token to whatever address that returns.
# ``OPENAI_BASE_URL`` (read by the OpenAI client), ``ROVO_API_URL`` (sent the
# platform ``ROVO_BEARER_TOKEN``), ``OPENSSL_CONF`` and ``XDG_CONFIG_HOME``
# were also accepted.
#
# The rule is now an allow-list:
#
# * A user value is set under its own name only when the name is in
#   USER_JOB_ENV_NAMES or matches _USER_JOB_ENV_PATTERN.  These are the
#   user's own credentials for endpoints the server configures, and model
#   choices.  No endpoint, resolver, TLS, proxy, interpreter or tool setting
#   is on the list, so a user value can never steer where a platform
#   credential goes.  LLM credentials on the list still follow the provider
#   billing rules in ``refiner.runtime.llm_access``.
# * Every user secret is also exported under the inert name
#   ``REFINER_USER_SECRET__<NAME>`` (see user_secret_env_name()), which no
#   library or tool reads.  Delivery configs resolve ``auth_token_env`` and
#   ``token_env`` through job_user_secret(), so inside a job they can only
#   name the user's own secrets, never a platform credential.

#: Names a user's own secrets may set, under their own names, in the runner.
USER_JOB_ENV_NAMES = frozenset(
    set(LLM_CREDENTIAL_ENV_KEYS)
    | {
        # Model choices: no endpoint and no credential.
        "OPENAI_MODEL",
        "OPENAI_DEFAULT_MODEL",
        "NVIDIA_MODEL",
        "NVIDIA_DEFAULT_MODEL",
        "GEMINI_MODEL",
        "GEMINI_DEFAULT_MODEL",
        "OLLAMA_MODEL",
        "OLLAMA_DEFAULT_MODEL",
        # Atlassian credentials; the Jira/Confluence URL comes from config.json.
        "JIRA_USERNAME",
        "JIRA_PASSWORD",
        # The user's own Codex key (the Codex CLI's endpoint is server-owned).
        "CODEX_API_KEY",
        # The user's own GitHub token.
        "GITHUB_TOKEN",
        "GH_TOKEN",
        "GITHUB_PAT",
        # Search credentials; the search endpoints are fixed in code.
        "BRAVE_API_KEY",
        "BRAVE_SEARCH_API_KEY",
        "TAVILY_API_KEY",
        "GOOGLE_CSE_ID",
    }
)
#: Per-instance Jira credentials (``JIRA_USERNAME_<INSTANCE>``).
_USER_JOB_ENV_PATTERN = re.compile(r"^JIRA_(USERNAME|PASSWORD)_[A-Z0-9_]+$")

#: Prefix of the inert names that carry every user secret into a job.
USER_SECRET_ENV_PREFIX = "REFINER_USER_SECRET__"
#: Set by the server on every job runner; lists the user's secret names.
JOB_USER_SECRET_NAMES_ENV = "REFINER_JOB_USER_SECRET_NAMES"
_ENV_NAME_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,63}$")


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


def is_valid_secret_env_name(name: str) -> bool:
    """True when ``name`` is a usable environment variable name for a secret."""
    return bool(_ENV_NAME_RE.match(str(name or "")))


def is_user_job_env_name(name: str) -> bool:
    """True when a user-supplied secret may set ``name`` itself in a job.

    This is an allow-list: everything not named here reaches the job only as
    ``REFINER_USER_SECRET__<NAME>``.  Names are case-sensitive, as they are
    for the programs that read them.
    """
    cleaned = str(name or "")
    return cleaned in USER_JOB_ENV_NAMES or bool(_USER_JOB_ENV_PATTERN.match(cleaned))


def user_secret_env_name(name: str) -> str:
    """The inert variable name that carries the user secret ``name``."""
    return f"{USER_SECRET_ENV_PREFIX}{name}"


def in_refiner_job(env: Optional[Mapping[str, str]] = None) -> bool:
    """True inside a job runner started by the Refiner web server."""
    source = env if env is not None else os.environ
    return source.get(JOB_USER_SECRET_NAMES_ENV) is not None


def job_user_secret(name: str, env: Optional[Mapping[str, str]] = None) -> Optional[str]:
    """Resolve a secret that user-controlled configuration names.

    Inside a Refiner job only the owner's own secrets are visible here, from
    ``REFINER_USER_SECRET__<NAME>``: a delivery config cannot name the Gail
    token or any other credential the runner holds.  Outside a job (local
    CLI use) this is a plain environment lookup.
    """
    source = env if env is not None else os.environ
    cleaned = str(name or "").strip()
    if not cleaned:
        return None
    if in_refiner_job(source):
        value = source.get(user_secret_env_name(cleaned))
    else:
        value = source.get(cleaned)
    value = str(value or "").strip()
    return value or None


# ---------------------------------------------------------------------------
# Trusted LLM endpoints
# ---------------------------------------------------------------------------
#
# A ``base_url`` can come from user input: a job's ``ollama_base_url``, a
# delivery config's ``solver.ollama_base_url`` or a user's
# ``OLLAMA_BASE_URL``/``NVIDIA_BASE_URL`` secret.  Refiner passes one
# ``base_url`` to every provider in a workflow, and the OpenAI-compatible
# client falls back to the server's API key when it is given none, so a
# user's URL could receive a platform credential.  Refiner therefore only
# pairs a credential with an endpoint the operator configured: the built-in
# default, the server's ``<PROVIDER>_BASE_URL`` and ``llm_providers[].base_url``
# in config.json.

#: Built-in endpoints of the providers that take a credential.
DEFAULT_LLM_PROVIDER_ENDPOINTS = {
    "openai": "https://api.openai.com/v1",
    "nvidia": "https://integrate.api.nvidia.com/v1",
}
#: Server variables that name a provider's endpoint.
PROVIDER_ENDPOINT_ENV_KEYS = {
    "openai": "OPENAI_BASE_URL",
    "nvidia": "NVIDIA_BASE_URL",
    "ollama": "OLLAMA_BASE_URL",
}
_PROVIDER_ALIASES = {
    "gpt": "openai",
    "chatgpt": "openai",
    "google": "gemini",
    "nim": "nvidia",
    "nvidia_nim": "nvidia",
}
_REPO_CONFIG_PATH = os.path.join(
    os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))),
    "config.json",
)


def _provider_type(provider: Optional[str]) -> str:
    cleaned = str(provider or "").strip().lower()
    return _PROVIDER_ALIASES.get(cleaned, cleaned)


def normalize_endpoint(raw: Optional[str]) -> str:
    """Canonical ``scheme://host[:port]/path`` form, or ``""`` when unusable."""
    value = str(raw or "").strip()
    if not value:
        return ""
    try:
        parsed = urlparse(value if "://" in value else f"http://{value}")
        port = parsed.port
    except ValueError:
        return ""
    if parsed.scheme not in {"http", "https"} or not parsed.hostname:
        return ""
    if parsed.username or parsed.password:
        return ""
    host = parsed.hostname.lower()
    if ":" in host:
        host = f"[{host}]"
    netloc = host if port is None else f"{host}:{port}"
    path = parsed.path.rstrip("/")
    return f"{parsed.scheme.lower()}://{netloc}{path}"


def _configured_endpoints(provider: str, config_path: Optional[str], process_env: Mapping[str, str]) -> set:
    paths = {config_path or process_env.get("REFINER_CONFIG_PATH") or "config.json", _REPO_CONFIG_PATH}
    endpoints = set()
    for path in paths:
        try:
            with open(path, "r", encoding="utf-8") as handle:
                data = json.load(handle)
        except Exception:
            continue
        entries = data.get("llm_providers") if isinstance(data, dict) else None
        for entry in entries if isinstance(entries, list) else []:
            if not isinstance(entry, dict):
                continue
            entry_type = _provider_type(entry.get("type") or entry.get("provider") or entry.get("name"))
            if entry_type == provider:
                normalized = normalize_endpoint(entry.get("base_url"))
                if normalized:
                    endpoints.add(normalized)
    return endpoints


def trusted_llm_endpoints(
    provider: Optional[str],
    *,
    process_env: Optional[Mapping[str, str]] = None,
    config_path: Optional[str] = None,
) -> set:
    """Endpoints the operator configured for ``provider`` (normalised)."""
    source = process_env if process_env is not None else os.environ
    provider_type = _provider_type(provider)
    endpoints = set()
    default = DEFAULT_LLM_PROVIDER_ENDPOINTS.get(provider_type)
    if default:
        endpoints.add(normalize_endpoint(default))
    env_key = PROVIDER_ENDPOINT_ENV_KEYS.get(provider_type)
    if env_key:
        configured = normalize_endpoint(source.get(env_key))
        if configured:
            endpoints.add(configured)
    endpoints |= _configured_endpoints(provider_type, config_path, source)
    endpoints.discard("")
    return endpoints


def is_trusted_llm_endpoint(
    provider: Optional[str],
    base_url: Optional[str],
    *,
    process_env: Optional[Mapping[str, str]] = None,
    config_path: Optional[str] = None,
) -> bool:
    """True when ``base_url`` is an endpoint the operator configured for ``provider``.

    Only such an endpoint may be sent a credential the server holds.
    """
    normalized = normalize_endpoint(base_url)
    if not normalized:
        return False
    return normalized in trusted_llm_endpoints(provider, process_env=process_env, config_path=config_path)


def state_path(name: str, env: Optional[Mapping[str, str]] = None) -> str:
    """Where a cache, log or report with the relative ``name`` belongs.

    That is ``REFINER_STATE_DIR`` when it is set, as in the container image,
    where the code is not writable by the service.  Otherwise ``name`` stays
    relative to the working directory.  An absolute path stays as it is.
    """
    source = env if env is not None else os.environ
    base = str(source.get("REFINER_STATE_DIR") or "").strip()
    if not base or not name:
        return name
    try:
        os.makedirs(base, mode=0o700, exist_ok=True)
    except OSError:
        pass
    return os.path.join(base, name)


#: What a helper program of the server needs: where things are, the language,
#: and which GPU to look at.
HELPER_ENV_NAMES = (
    "PATH",
    "HOME",
    "TMPDIR",
    "LANG",
    "LANGUAGE",
    "LC_ALL",
    "LC_CTYPE",
    "LC_MESSAGES",
    "TZ",
    "LD_LIBRARY_PATH",
    "CUDA_DEVICE_ORDER",
    "CUDA_VISIBLE_DEVICES",
    "NVIDIA_DRIVER_CAPABILITIES",
    "NVIDIA_VISIBLE_DEVICES",
)
#: Settings of an operator's speech command (``REFINER_STT_COMMAND``).
SPEECH_ENV_PREFIXES = ("STT_", "NMSTT_", "WHISPER_")
_SECRET_NAME_PARTS = ("TOKEN", "SECRET", "PASSWORD", "PASSWD", "KEY", "CREDENTIAL", "DSN")


def helper_process_env(
    process_env: Optional[Mapping[str, str]] = None,
    *,
    prefixes: tuple = (),
) -> dict[str, str]:
    """The environment for a helper program the server starts itself.

    Such a program (a GPU query, a speech command) runs as the same OS user as
    the commands of a job, so it gets only what it needs: the names in
    :data:`HELPER_ENV_NAMES` and those that start with ``prefixes``, without
    names that look like a credential.
    """
    source = process_env if process_env is not None else os.environ
    selected: dict[str, str] = {}
    for name, value in source.items():
        if name in HELPER_ENV_NAMES:
            selected[name] = str(value)
        elif prefixes and name.startswith(tuple(prefixes)):
            if not any(part in name.upper() for part in _SECRET_NAME_PARTS):
                selected[name] = str(value)
    selected.setdefault("PATH", os.defpath)
    return selected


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
