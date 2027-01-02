"""Server-side policy for job payloads: submitter trust and path confinement.

Refiner is a multi-tenant public gateway.  Any signed-in user can submit a
job, and the job worker later reads, writes and executes inside the
directories named by that job's payload.  Before REFINER-G01 the worker used
``project_root``, ``requirements_path``, output overrides and ``extra_args``
exactly as submitted, so a user could point a job (and then the job editor)
at another tenant's data or at any file the server process could open.

This module holds the deterministic rules that close that gap:

* :func:`stamp_job_trust` / :func:`job_trust` record how far the submitter
  was trusted (``user``, ``admin`` or ``service``) in a tamper-evident way.
  The worker thread has no request context, so the decision taken at submit
  time must travel with the job.  The stamp is an HMAC over the job id, the
  owner and the trust level, keyed with the server secret; an edited job file
  or a copied stamp therefore falls back to ``user``.
* :func:`normalize_submitted_job_paths` runs once, at submission.  Ordinary
  users may name only relative paths, which resolve inside their own
  workspace root (``<projects>/by-owner/<owner key>``).  Admins and service
  accounts may also use absolute paths, but only inside the configured
  privileged roots.  Every path is resolved with ``realpath`` so symlinks
  cannot escape.
* :class:`JobRuntimeRoots` re-checks paths whenever the worker or the job
  editor is about to touch them, because the filesystem can change after
  submission (for example a symlink written by the job itself).
* :func:`validate_user_extra_args` limits the raw CLI arguments an ordinary
  user may pass to the runner to a small set of flags that take no paths.

Nothing here imports Flask or the web runtime, so the rules can be unit
tested directly.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import re
import shlex
from dataclasses import dataclass, field
from typing import Any, Dict, List, Mapping, MutableMapping, Optional, Sequence, Tuple, Union

from refiner.runtime.git_safety import in_git_folder

TRUST_USER = "user"
TRUST_ADMIN = "admin"
TRUST_SERVICE = "service"
TRUST_LEVELS = (TRUST_USER, TRUST_ADMIN, TRUST_SERVICE)
PRIVILEGED_TRUST = frozenset({TRUST_ADMIN, TRUST_SERVICE})

TRUST_PAYLOAD_KEY = "_submitter_trust"
TRUST_SIGNATURE_KEY = "_submitter_trust_sig"
RESERVED_PAYLOAD_KEYS = (TRUST_PAYLOAD_KEY, TRUST_SIGNATURE_KEY)

# Payload fields whose value names a server directory or file that the job
# reads, writes or executes from.
SERVER_PATH_FIELDS = (
    "project_root",
    "delivery_project_root",
    "requirements_path",
    "delivery_config",
    "delivery_project_solution",
    "project_output_dir",
)
# Output overrides.  Relative values resolve inside the job's own directory.
OUTPUT_PATH_FIELDS = (
    "output_path",
    "output",
    "topic_output",
    "jira_output",
    "confluence_output",
    "pipeline_output",
    "references_output",
)
# Paths inside the cloned repository workspace.
REPO_RELATIVE_FIELDS = ("repo_subdir", "requirements_relpath")
# Lists whose items are either URLs or server paths.
PATH_LIST_FIELDS = ("context_sources",)

# ``--delivery-config default`` selects the bundled configuration; it is a
# keyword, not a path.
_PATH_KEYWORDS = {"delivery_config": {"default"}}

_URL_RE = re.compile(r"^https?://", re.IGNORECASE)
_WINDOWS_DRIVE_RE = re.compile(r"^[A-Za-z]:")
_MAX_EXTRA_ARGS_CHARS = 1000

# Runner flags an ordinary user may pass through ``extra_args``.  None of them
# takes a path, a URL or a credential, and none stands for one of the
# :data:`EXECUTION_PAYLOAD_KEYS`.  ``None`` marks a boolean flag; a type
# or a tuple of choices marks a flag that takes exactly one value.  Exact
# matches only: argparse would otherwise accept abbreviations such as
# ``--log`` for ``--log-file``.
USER_EXTRA_ARG_FLAGS: Mapping[str, Any] = {
    "--llm-timeout": int,
    "--llm-inter-request-gap": float,
    "--llm-chunk-size": int,
    "--llm-temperature": float,
    "--llm-max-tokens": int,
    "--max-iterations": int,
    "--research-cache-ttl": int,
    "--tree-depth": int,
    "--starting-depth": int,
    "--project-max-steps": int,
    "--project-iterations": int,
    "--post-target": ("jira", "confluence", "both"),
    "--post-comments": None,
    "--post-exec-summary": None,
    "--post-page-insights": None,
    "--dry-run-post": None,
    "--dry-run": None,
    "--action-plan": None,
    "--use-rovo": None,
    "--requirements-only": None,
    "--verbose": None,
    "-v": None,
    "--disable-jira": None,
    "--disable-confluence": None,
    "--delivery-allow-unfinished": None,
    "--delivery-enable-interim": None,
    "--delivery-solver-fallback": None,
    "--delivery-no-solver-fallback": None,
}


class JobPolicyError(ValueError):
    """A job payload asked for something its submitter may not do."""

    def __init__(self, field_name: str, message: str):
        super().__init__(f"{field_name}: {message}")
        self.field = field_name
        self.message = message

    def to_response(self) -> Dict[str, str]:
        return {"error": "job_policy_violation", "field": self.field, "details": self.message}


# --------------------------------------------------------------------------
# Submitter trust
# --------------------------------------------------------------------------


def normalize_trust(value: Any) -> str:
    cleaned = str(value or "").strip().lower()
    return cleaned if cleaned in TRUST_LEVELS else TRUST_USER


def is_privileged_trust(trust: Any) -> bool:
    return normalize_trust(trust) in PRIVILEGED_TRUST


def _secret_bytes(secret: Union[str, bytes, None]) -> bytes:
    if isinstance(secret, bytes):
        return secret
    return str(secret or "").encode("utf-8")


def _trust_digest(secret: Union[str, bytes, None], job_id: str, owner: str, trust: str) -> str:
    message = f"refiner-job-trust:v1\n{job_id}\n{owner}\n{trust}".encode("utf-8")
    return hmac.new(_secret_bytes(secret), message, hashlib.sha256).hexdigest()


def sign_job_value(
    secret: Union[str, bytes, None],
    *,
    job_id: str,
    owner: str,
    purpose: str,
    value: str,
) -> str:
    """HMAC for a server-recorded job fact (for example "this job created
    that repository") so a later read can tell it was not edited on disk."""
    message = f"refiner-job-value:v1\n{purpose}\n{job_id}\n{owner}\n{value}".encode("utf-8")
    return hmac.new(_secret_bytes(secret), message, hashlib.sha256).hexdigest()


def sign_record(secret: Union[str, bytes, None], purpose: str, record: Mapping[str, Any]) -> str:
    """HMAC over a whole JSON record, in the form it reads back from its file."""
    plain = json.loads(json.dumps(record))
    text = json.dumps(plain, sort_keys=True, separators=(",", ":"))
    message = f"refiner-record:v1\n{purpose}\n{text}".encode("utf-8")
    return hmac.new(_secret_bytes(secret), message, hashlib.sha256).hexdigest()


def record_is_signed(
    secret: Union[str, bytes, None], purpose: str, record: Mapping[str, Any], signature: Any
) -> bool:
    """Whether the server itself wrote this record. Never true without a secret."""
    if not secret:
        return False
    try:
        return hmac.compare_digest(signature, sign_record(secret, purpose, record))
    except (ValueError, TypeError, RecursionError):  # not a signature, or not a record
        return False


def strip_reserved_payload_keys(payload: MutableMapping[str, Any]) -> None:
    """Drop server-owned keys a client tried to supply."""
    for key in RESERVED_PAYLOAD_KEYS:
        payload.pop(key, None)


#: Payload keys that decide how much a job may execute: the solver's command
#: policy, running the project's commands, running a delivery pipeline's
#: stage commands, and coding-agent CLIs (which run shell commands outside
#: the solver's policy).  Only privileged submitters may set
#: them (REFINER-G04); for everyone else the server decides.
EXECUTION_PAYLOAD_KEYS = (
    "solver_command_policy_mode",
    "project_run",
    "delivery_run",
    "codingagent",
    "codingagent_fallback",
    "codingagent_model",
    "codingagent_reasoning_effort",
)


def strip_execution_payload_keys(payload: MutableMapping[str, Any], *, trust: Any) -> List[str]:
    """Remove :data:`EXECUTION_PAYLOAD_KEYS` from an unprivileged payload.

    Returns the keys removed.  Privileged payloads are left alone.
    """
    if is_privileged_trust(trust):
        return []
    removed = [key for key in EXECUTION_PAYLOAD_KEYS if key in payload]
    for key in removed:
        payload.pop(key, None)
    return removed


def user_command_policy_mode(env: Optional[Mapping[str, str]] = None) -> str:
    """The solver command policy for unprivileged jobs.

    ``REFINER_USER_SOLVER_COMMAND_POLICY_MODE`` (``strict`` or ``standard``)
    is the operator's choice; it defaults to ``strict``.  A user's payload or
    profile setting never changes it.
    """
    source = env if env is not None else os.environ
    value = str(source.get("REFINER_USER_SOLVER_COMMAND_POLICY_MODE") or "").strip().lower()
    return value if value in {"standard", "strict"} else "strict"


def stamp_job_trust(
    payload: MutableMapping[str, Any],
    *,
    job_id: str,
    owner: str,
    trust: str,
    secret: Union[str, bytes, None],
) -> None:
    """Record the submitter's trust level in the payload, signed."""
    level = normalize_trust(trust)
    payload[TRUST_PAYLOAD_KEY] = level
    payload[TRUST_SIGNATURE_KEY] = _trust_digest(secret, str(job_id), str(owner or ""), level)


def job_trust(
    payload: Optional[Mapping[str, Any]],
    *,
    job_id: str,
    owner: str,
    secret: Union[str, bytes, None],
) -> str:
    """Return the verified trust level of a job, or ``user``.

    Jobs created before this policy existed carry no stamp and are treated as
    ``user``: the least-privileged choice.  A stamp that does not verify (an
    edited job file, a changed owner, or a rotated secret) is also ``user``.
    """
    if not isinstance(payload, Mapping) or not secret:
        return TRUST_USER
    level = normalize_trust(payload.get(TRUST_PAYLOAD_KEY))
    if level == TRUST_USER:
        return TRUST_USER
    signature = str(payload.get(TRUST_SIGNATURE_KEY) or "")
    expected = _trust_digest(secret, str(job_id), str(owner or ""), level)
    if signature and hmac.compare_digest(signature, expected):
        return level
    return TRUST_USER


# --------------------------------------------------------------------------
# Paths
# --------------------------------------------------------------------------


def owner_storage_key(owner: Optional[str]) -> str:
    """Filesystem-safe, collision-resistant directory name for an owner."""
    cleaned = str(owner or "").strip()
    slug = re.sub(r"[^A-Za-z0-9_-]+", "-", cleaned).strip("-")[:40] or "anonymous"
    digest = hashlib.sha256(cleaned.encode("utf-8")).hexdigest()[:12]
    return f"{slug}-{digest}"


def owner_workspace_root(projects_root: str, owner: Optional[str]) -> str:
    """The caller's own workspace root: ``<projects>/by-owner/<owner key>``."""
    return os.path.join(projects_root, "by-owner", owner_storage_key(owner))


def is_within(path: Optional[str], root: Optional[str]) -> bool:
    """True when ``path`` resolves (following symlinks) inside ``root``."""
    if not path or not root:
        return False
    try:
        path_real = os.path.realpath(path)
        root_real = os.path.realpath(root)
        return os.path.commonpath([path_real, root_real]) == root_real
    except (OSError, TypeError, ValueError):
        return False


def safe_relative_path(value: Any, field_name: str) -> str:
    """Normalise a relative path, rejecting absolute or escaping values."""
    if not isinstance(value, str):
        raise JobPolicyError(field_name, "must be a string path")
    raw = value.strip().replace("\\", "/")
    if not raw:
        return ""
    if "\x00" in raw:
        raise JobPolicyError(field_name, "must not contain NUL bytes")
    if raw.startswith("/") or raw.startswith("~") or _WINDOWS_DRIVE_RE.match(raw):
        raise JobPolicyError(
            field_name,
            "absolute paths are not allowed; use a path relative to your workspace",
        )
    normal = os.path.normpath(raw).replace("\\", "/")
    if normal in {"", "."}:
        return ""
    if normal == ".." or normal.startswith("../"):
        raise JobPolicyError(field_name, "must stay inside your workspace")
    return normal


@dataclass(frozen=True)
class JobPathRoots:
    """Roots used to resolve the paths in a newly submitted payload.

    ``owner_root`` is the caller's own workspace root: relative paths resolve
    here, for every caller.  ``privileged_roots`` are the extra roots that an
    admin or service account may name with an absolute path.
    """

    owner_root: str
    privileged_roots: Tuple[str, ...] = ()


def _resolve_server_path(value: Any, field_name: str, *, trust: str, roots: JobPathRoots) -> str:
    if not isinstance(value, str):
        raise JobPolicyError(field_name, "must be a string path")
    raw = value.strip()
    if os.path.isabs(raw):
        if not is_privileged_trust(trust):
            raise JobPolicyError(
                field_name,
                "absolute paths are not allowed; use a path relative to your workspace",
            )
        allowed = (roots.owner_root,) + tuple(roots.privileged_roots)
        if not any(is_within(raw, root) for root in allowed):
            raise JobPolicyError(field_name, "path is outside the allowed job roots")
        return os.path.realpath(raw)
    rel = safe_relative_path(raw, field_name)
    candidate = os.path.join(roots.owner_root, rel) if rel else roots.owner_root
    if not is_within(candidate, roots.owner_root):
        raise JobPolicyError(field_name, "path resolves outside your workspace")
    return os.path.realpath(candidate)


def normalize_submitted_job_paths(
    payload: MutableMapping[str, Any],
    *,
    trust: str,
    roots: JobPathRoots,
) -> MutableMapping[str, Any]:
    """Confine every path in a new job payload; raise :class:`JobPolicyError`.

    The payload is updated in place: server paths become absolute, resolved
    paths, output overrides stay relative to the job directory (or absolute
    inside an allowed root for privileged callers), and repository paths are
    normalised.  Empty values are dropped so later code never sees ``""``.
    """
    level = normalize_trust(trust)
    for name in SERVER_PATH_FIELDS:
        value = payload.get(name)
        if value is None or (isinstance(value, str) and not value.strip()):
            payload.pop(name, None)
            continue
        if isinstance(value, str) and value.strip() in _PATH_KEYWORDS.get(name, set()):
            payload[name] = value.strip()
            continue
        payload[name] = _resolve_server_path(value, name, trust=level, roots=roots)

    for name in OUTPUT_PATH_FIELDS:
        value = payload.get(name)
        if value is None or (isinstance(value, str) and not value.strip()):
            payload.pop(name, None)
            continue
        if isinstance(value, str) and os.path.isabs(value.strip()):
            payload[name] = _resolve_server_path(value, name, trust=level, roots=roots)
            continue
        rel = safe_relative_path(value, name)
        if rel:
            payload[name] = rel
        else:
            payload.pop(name, None)

    for name in REPO_RELATIVE_FIELDS:
        value = payload.get(name)
        if value is None or (isinstance(value, str) and not value.strip()):
            payload.pop(name, None)
            continue
        rel = safe_relative_path(value, name)
        if rel:
            payload[name] = rel
        else:
            payload.pop(name, None)

    for name in PATH_LIST_FIELDS:
        value = payload.get(name)
        if value in (None, "", []):
            payload.pop(name, None)
            continue
        if not isinstance(value, list):
            raise JobPolicyError(name, "must be a list of URLs or workspace paths")
        cleaned: List[str] = []
        for item in value:
            if not isinstance(item, str) or not item.strip():
                continue
            text = item.strip()
            if _URL_RE.match(text):
                cleaned.append(text)
            else:
                cleaned.append(_resolve_server_path(text, name, trust=level, roots=roots))
        payload[name] = cleaned

    extra_args = payload.get("extra_args")
    if extra_args is not None and not is_privileged_trust(level):
        payload["extra_args"] = validate_user_extra_args(extra_args)
        if not payload["extra_args"]:
            payload.pop("extra_args", None)
    return payload


def resolve_job_output_path(
    value: Any,
    *,
    field_name: str,
    job_dir: str,
    runtime_roots: "JobRuntimeRoots",
) -> str:
    """Resolve an output override for a job that already has a directory.

    Relative values land inside the job directory.  Absolute values (only
    accepted at submission for privileged callers) must still be allowed by
    the job's runtime roots.
    """
    if not isinstance(value, str) or not value.strip():
        raise JobPolicyError(field_name, "must be a non-empty path")
    raw = value.strip()
    if os.path.isabs(raw):
        if not runtime_roots.allows(raw):
            raise JobPolicyError(field_name, "path is outside the allowed job roots")
        return os.path.realpath(raw)
    rel = safe_relative_path(raw, field_name)
    candidate = os.path.join(job_dir, rel) if rel else job_dir
    if not is_within(candidate, job_dir):
        raise JobPolicyError(field_name, "path resolves outside the job directory")
    return os.path.realpath(candidate)


@dataclass(frozen=True)
class JobRuntimeRoots:
    """The directories one existing job may touch.

    Every job may use its owner's workspace root, its own job directory and
    its own repository workspace.  Jobs created before per-owner roots
    existed kept their project under ``<projects>/<slug>-<job id prefix>``;
    that one directory is still allowed for that one job.  Privileged jobs
    (admin or service submitters) may also use the configured privileged
    roots.
    """

    trust: str
    owner_root: str
    job_dir: str
    job_workspace: str
    projects_root: str
    job_id: str
    privileged_roots: Tuple[str, ...] = field(default_factory=tuple)

    def _is_legacy_project_dir(self, path: str) -> bool:
        if not self.job_id or not is_within(path, self.projects_root):
            return False
        try:
            rel = os.path.relpath(os.path.realpath(path), os.path.realpath(self.projects_root))
        except ValueError:
            return False
        first = rel.split(os.sep, 1)[0]
        suffix = f"-{self.job_id[:8]}"
        return bool(first) and first not in {".", ".."} and first.endswith(suffix) and len(first) > len(suffix)

    def allows(self, path: Optional[str]) -> bool:
        if not path or not isinstance(path, str):
            return False
        for root in (self.owner_root, self.job_dir, self.job_workspace):
            if is_within(path, root):
                return True
        if self._is_legacy_project_dir(path):
            return True
        if is_privileged_trust(self.trust):
            return any(is_within(path, root) for root in self.privileged_roots)
        return False

    def require(self, path: Optional[str], field_name: str) -> str:
        """Return the resolved path or raise :class:`JobPolicyError`."""
        if not self.allows(path):
            raise JobPolicyError(field_name, "path is outside the directories this job may use")
        return os.path.realpath(str(path))


def require_within(path: str, root: str, field_name: str) -> str:
    """Resolve ``path`` and require it to stay inside ``root`` and out of git's own folder."""
    if not is_within(path, root):
        raise JobPolicyError(field_name, "path resolves outside the job workspace")
    if in_git_folder(path):
        raise JobPolicyError(field_name, "path is in git's own folder")
    return os.path.realpath(path)


# --------------------------------------------------------------------------
# extra_args
# --------------------------------------------------------------------------


def _check_flag_value(flag: str, kind: Any, value: str) -> None:
    if isinstance(kind, tuple):
        if value not in kind:
            raise JobPolicyError("extra_args", f"{flag} must be one of {', '.join(kind)}")
        return
    try:
        kind(value)
    except (TypeError, ValueError):
        raise JobPolicyError("extra_args", f"{flag} needs a {kind.__name__} value") from None


def validate_user_extra_args(value: Any, *, allowed: Mapping[str, Any] = USER_EXTRA_ARG_FLAGS) -> str:
    """Return a safe, re-quoted ``extra_args`` string or raise.

    Only flags listed in ``allowed`` are accepted, spelt in full.  Positional
    arguments and any flag that takes a path (``--log-file``, ``--project``,
    ``--output``, ``--config`` and so on) are refused.
    """
    if value is None:
        return ""
    if not isinstance(value, str):
        raise JobPolicyError("extra_args", "must be a string")
    text = value.strip()
    if not text:
        return ""
    if len(text) > _MAX_EXTRA_ARGS_CHARS:
        raise JobPolicyError("extra_args", f"must be at most {_MAX_EXTRA_ARGS_CHARS} characters")
    try:
        tokens = shlex.split(text)
    except ValueError as exc:
        raise JobPolicyError("extra_args", f"could not be parsed: {exc}") from None
    accepted: List[str] = []
    index = 0
    while index < len(tokens):
        token = tokens[index]
        index += 1
        if not token.startswith("-"):
            raise JobPolicyError("extra_args", f"unexpected argument {token!r}")
        flag, has_inline, inline_value = token.partition("=")
        if flag not in allowed:
            raise JobPolicyError("extra_args", f"{flag} is not allowed for this account")
        kind = allowed[flag]
        if kind is None:
            if has_inline:
                raise JobPolicyError("extra_args", f"{flag} does not take a value")
            accepted.append(flag)
            continue
        if has_inline:
            flag_value = inline_value
        else:
            if index >= len(tokens):
                raise JobPolicyError("extra_args", f"{flag} needs a value")
            flag_value = tokens[index]
            index += 1
        _check_flag_value(flag, kind, flag_value)
        accepted.extend([flag, flag_value])
    return shlex.join(accepted)


def split_paths_env(value: Optional[str]) -> Tuple[str, ...]:
    """Parse a ``os.pathsep`` or comma separated list of absolute roots."""
    if not value:
        return ()
    items: List[str] = []
    for chunk in re.split(r"[,%s]" % re.escape(os.pathsep), value):
        cleaned = chunk.strip()
        if cleaned and os.path.isabs(cleaned):
            items.append(os.path.realpath(cleaned))
    return tuple(dict.fromkeys(items))


__all__: Sequence[str] = (
    "TRUST_USER",
    "TRUST_ADMIN",
    "TRUST_SERVICE",
    "PRIVILEGED_TRUST",
    "TRUST_PAYLOAD_KEY",
    "TRUST_SIGNATURE_KEY",
    "SERVER_PATH_FIELDS",
    "OUTPUT_PATH_FIELDS",
    "REPO_RELATIVE_FIELDS",
    "PATH_LIST_FIELDS",
    "USER_EXTRA_ARG_FLAGS",
    "JobPolicyError",
    "JobPathRoots",
    "JobRuntimeRoots",
    "normalize_trust",
    "is_privileged_trust",
    "strip_reserved_payload_keys",
    "EXECUTION_PAYLOAD_KEYS",
    "strip_execution_payload_keys",
    "user_command_policy_mode",
    "stamp_job_trust",
    "job_trust",
    "sign_job_value",
    "owner_storage_key",
    "owner_workspace_root",
    "is_within",
    "safe_relative_path",
    "normalize_submitted_job_paths",
    "resolve_job_output_path",
    "require_within",
    "validate_user_extra_args",
    "split_paths_env",
)
