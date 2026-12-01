"""Which GitHub credential a job may use, and where it may push (REFINER-G03).

Before this policy a job fell back to the deployment's ``GITHUB_TOKEN`` for
any owner, took ``repo``, ``fork_org``, ``skip_fork`` and ``work_branch``
from the payload, and pushed with ``--force-with-lease`` against the tip it
had just read, which overwrites unconditionally.  Any signed-in user could
therefore clone private organisation repositories, or rewrite ``main`` on
any repository the deployment token could write.

The rules:

Credentials (:func:`select_github_credential`)
    1. A token the user supplied for this job (``job_secrets``) or stored in
       their Credentials Vault is always preferred.  It acts with the user's
       own GitHub permissions.
    2. The deployment token (``GITHUB_TOKEN``/``GH_TOKEN``/``GITHUB_PAT`` in
       the server environment) is used only when:

       * the job was submitted by an admin or a service account (for
         example Conductor) and every repository it touches matches
         ``REFINER_GITHUB_PLATFORM_REPOS`` (when that list is set); or
       * an ordinary user's job touches only repositories listed in
         ``REFINER_GITHUB_PLATFORM_USER_REPOS`` (empty by default); or
       * an ordinary user's job creates a *new* starter repository inside
         the platform fork organisation (``REFINER_FORK_ORG``), unless
         ``REFINER_GITHUB_PLATFORM_STARTER_REPOS=0``.

       A repository a user names in the payload never qualifies on its own.

Branches (:func:`check_push_branch`)
    * The name must be a valid, plain branch name.
    * The repository's default branch and any branch matching
      ``REFINER_GITHUB_PROTECTED_BRANCHES`` (default ``main, master, trunk,
      develop, production, release/*, gh-pages``) are refused, unless the job
      is privileged and ``REFINER_GITHUB_ALLOW_DEFAULT_BRANCH_PUSH=1``.
      GitHub's own ``protected`` flag is honoured too (see the caller).
    * With the deployment token the branch must start with an allowed
      prefix: ``REFINER_GITHUB_USER_BRANCH_PREFIXES`` (default ``refiner/``)
      for users, ``REFINER_GITHUB_SERVICE_BRANCH_PREFIXES`` (default
      ``refiner/, conductor/``) for privileged jobs.

Force pushes (:func:`push_mode`)
    A push is fast-forward only.  The single exception is the job's own
    deterministic branch ``refiner/<first 8 chars of the job id>``, which a
    restarted job legitimately re-creates; it is updated with
    ``--force-with-lease``.  Privileged jobs may also force-push branches
    under ``REFINER_GITHUB_FORCE_PUSH_PREFIXES`` (empty by default).

The module is pure: no Flask, no network.
"""

from __future__ import annotations

import fnmatch
import os
import re
from dataclasses import dataclass
from typing import Iterable, Mapping, Optional, Sequence, Tuple

PLATFORM_TOKEN_ENV_KEYS = ("GITHUB_TOKEN", "GH_TOKEN", "GITHUB_PAT")

SOURCE_JOB_SECRET = "job_secret"
SOURCE_OWNER_VAULT = "owner_vault"
SOURCE_PLATFORM = "platform"
SOURCE_NONE = "none"

PURPOSE_FORK = "fork"  # read the source repo, push to a fork
PURPOSE_DIRECT = "direct"  # read and push the named repo (skip_fork)
PURPOSE_STARTER = "starter"  # create a new repo in the fork org

DEFAULT_PROTECTED_BRANCHES = ("main", "master", "trunk", "develop", "production", "release/*", "gh-pages")
_BRANCH_RE = re.compile(r"^[A-Za-z0-9._/-]{1,200}$")


class GitHubPolicyError(ValueError):
    """A job asked for a GitHub operation it may not perform."""


def _split(value: Optional[str]) -> Tuple[str, ...]:
    return tuple(item.strip() for item in str(value or "").split(",") if item.strip())


def _flag(value: Optional[str], default: bool) -> bool:
    raw = str(value or "").strip().lower()
    if not raw:
        return default
    return raw in {"1", "true", "yes", "on"}


@dataclass(frozen=True)
class GitHubPolicyConfig:
    """Operator settings; see the module docstring for each knob."""

    starter_org: str = "neuralmimicry"
    platform_repos: Tuple[str, ...] = ()
    user_platform_repos: Tuple[str, ...] = ()
    allow_user_starter_repos: bool = True
    user_branch_prefixes: Tuple[str, ...] = ("refiner/",)
    service_branch_prefixes: Tuple[str, ...] = ("refiner/", "conductor/")
    protected_branches: Tuple[str, ...] = DEFAULT_PROTECTED_BRANCHES
    allow_default_branch_push: bool = False
    force_push_prefixes: Tuple[str, ...] = ()

    @classmethod
    def from_env(cls, env: Optional[Mapping[str, str]] = None, *, starter_org: Optional[str] = None) -> "GitHubPolicyConfig":
        source = env if env is not None else os.environ
        protected = _split(source.get("REFINER_GITHUB_PROTECTED_BRANCHES"))
        return cls(
            starter_org=str(starter_org or source.get("REFINER_FORK_ORG") or "neuralmimicry").strip(),
            platform_repos=_split(source.get("REFINER_GITHUB_PLATFORM_REPOS")),
            user_platform_repos=_split(source.get("REFINER_GITHUB_PLATFORM_USER_REPOS")),
            allow_user_starter_repos=_flag(source.get("REFINER_GITHUB_PLATFORM_STARTER_REPOS"), True),
            user_branch_prefixes=_split(source.get("REFINER_GITHUB_USER_BRANCH_PREFIXES")) or ("refiner/",),
            service_branch_prefixes=_split(source.get("REFINER_GITHUB_SERVICE_BRANCH_PREFIXES"))
            or ("refiner/", "conductor/"),
            protected_branches=protected or DEFAULT_PROTECTED_BRANCHES,
            allow_default_branch_push=_flag(source.get("REFINER_GITHUB_ALLOW_DEFAULT_BRANCH_PUSH"), False),
            force_push_prefixes=_split(source.get("REFINER_GITHUB_FORCE_PUSH_PREFIXES")),
        )


@dataclass(frozen=True)
class GitHubCredential:
    token: Optional[str]
    source: str
    reason: str = ""


def repo_matches(full_name: Optional[str], patterns: Iterable[str]) -> bool:
    """Case-insensitive ``owner/repo`` match; ``owner/*`` matches an org."""
    name = str(full_name or "").strip().lower()
    if not name or "/" not in name:
        return False
    for pattern in patterns:
        cleaned = str(pattern or "").strip().lower()
        if cleaned and fnmatch.fnmatchcase(name, cleaned):
            return True
    return False


def platform_token(env: Optional[Mapping[str, str]] = None) -> Optional[str]:
    source = env if env is not None else os.environ
    for key in PLATFORM_TOKEN_ENV_KEYS:
        value = str(source.get(key) or "").strip()
        if value:
            return value
    return None


def select_github_credential(
    *,
    job_token: Optional[str],
    owner_token: Optional[str],
    platform: Optional[str],
    privileged: bool,
    purpose: str,
    repos: Sequence[str],
    config: GitHubPolicyConfig,
    creates_new_repo: bool = False,
) -> GitHubCredential:
    """Pick the credential for a job's GitHub operation.

    ``repos`` lists every ``owner/repo`` the operation reads or writes.
    Returns a credential with ``token=None`` (and a ``reason``) when no
    credential may be used; the caller decides whether that is fatal.
    """
    if job_token:
        return GitHubCredential(job_token, SOURCE_JOB_SECRET)
    if owner_token:
        return GitHubCredential(owner_token, SOURCE_OWNER_VAULT)
    if not platform:
        return GitHubCredential(None, SOURCE_NONE, "no GitHub token is configured")
    targets = [str(repo or "").strip() for repo in repos if str(repo or "").strip()]
    if privileged:
        if not config.platform_repos or (targets and all(repo_matches(r, config.platform_repos) for r in targets)):
            return GitHubCredential(platform, SOURCE_PLATFORM)
        return GitHubCredential(
            None,
            SOURCE_NONE,
            "the deployment GitHub token is not allowed for this repository (REFINER_GITHUB_PLATFORM_REPOS)",
        )
    if targets and config.user_platform_repos and all(repo_matches(r, config.user_platform_repos) for r in targets):
        return GitHubCredential(platform, SOURCE_PLATFORM)
    if (
        purpose == PURPOSE_STARTER
        and creates_new_repo
        and config.allow_user_starter_repos
        and targets
        and all(r.split("/", 1)[0].lower() == config.starter_org.lower() for r in targets)
    ):
        return GitHubCredential(platform, SOURCE_PLATFORM)
    return GitHubCredential(
        None,
        SOURCE_NONE,
        "this repository needs your own GitHub token: add GITHUB_TOKEN to your Credentials Vault or the job's secrets",
    )


def own_job_branch(job_id: str) -> str:
    """The deterministic branch a job creates for itself."""
    return f"refiner/{str(job_id or '')[:8]}"


def validate_branch_name(branch: Optional[str]) -> str:
    name = str(branch or "").strip()
    if (
        not name
        or not _BRANCH_RE.match(name)
        or name.startswith(("/", "-", "."))
        or name.endswith(("/", ".", ".lock"))
        or ".." in name
        or "//" in name
        or "@{" in name
        or "/." in name
    ):
        raise GitHubPolicyError(f"invalid branch name {branch!r}")
    return name


def is_protected_branch(branch: str, *, default_branch: Optional[str], config: GitHubPolicyConfig) -> bool:
    name = str(branch or "").strip()
    if default_branch and name == str(default_branch).strip():
        return True
    return any(fnmatch.fnmatchcase(name, pattern) for pattern in config.protected_branches)


def check_push_branch(
    branch: Optional[str],
    *,
    privileged: bool,
    credential_source: str,
    default_branch: Optional[str],
    config: GitHubPolicyConfig,
    remote_protected: bool = False,
) -> str:
    """Validate the branch a job is about to create or push; raise if refused."""
    name = validate_branch_name(branch)
    if remote_protected or is_protected_branch(name, default_branch=default_branch, config=config):
        if not (privileged and config.allow_default_branch_push):
            raise GitHubPolicyError(
                f"refusing to push to protected or default branch {name!r}; "
                "use a work branch such as refiner/<name> and open a pull request"
            )
        # Explicitly configured: the operator allowed this default branch.
        return name
    if credential_source == SOURCE_PLATFORM:
        prefixes = config.service_branch_prefixes if privileged else config.user_branch_prefixes
        if not name.startswith(tuple(prefixes)):
            raise GitHubPolicyError(
                f"branch {name!r} must start with one of {', '.join(prefixes)} when using the deployment token"
            )
    return name


def push_mode(branch: str, *, job_id: str, privileged: bool, config: GitHubPolicyConfig) -> str:
    """``force_with_lease`` for the job's own branch, else ``fast_forward``."""
    if branch == own_job_branch(job_id):
        return "force_with_lease"
    if privileged and config.force_push_prefixes and branch.startswith(tuple(config.force_push_prefixes)):
        return "force_with_lease"
    return "fast_forward"


__all__ = [
    "GitHubCredential",
    "GitHubPolicyConfig",
    "GitHubPolicyError",
    "PLATFORM_TOKEN_ENV_KEYS",
    "PURPOSE_DIRECT",
    "PURPOSE_FORK",
    "PURPOSE_STARTER",
    "SOURCE_JOB_SECRET",
    "SOURCE_NONE",
    "SOURCE_OWNER_VAULT",
    "SOURCE_PLATFORM",
    "check_push_branch",
    "is_protected_branch",
    "own_job_branch",
    "platform_token",
    "push_mode",
    "repo_matches",
    "select_github_credential",
    "validate_branch_name",
]
