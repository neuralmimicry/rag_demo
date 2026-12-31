"""Hardened git for operations that run with platform credentials (REFINER-G04).

Refiner runs git in directories that a job's own commands could modify: the
web server commits and pushes a job's workspace after the job runner exits,
and the delivery pipeline commits in a user's project.  A command the job ran
(a test's ``conftest.py``, an npm script) can write ``.git/hooks/*`` or
``.git/config``, and git then runs whatever those name: hooks,
``core.fsmonitor``, ``filter.<driver>.clean``, ``credential.helper``,
``gpg.program``, merge drivers.  It can also redirect a push with
``url.<base>.insteadOf`` so the credential goes to another host.

Before this module the server ran git with ``os.environ.copy()``, so any of
those programs received every server secret.  This module provides:

:func:`safe_git_env`
    An explicit allowlist: ``PATH``, locale, CA bundle, proxy settings
    without credentials, the git identity, and settings that turn off the
    system and global config, terminal prompts and askpass.  No server
    secret is ever copied.
:func:`hardening_config`
    Command-scope settings (passed as ``GIT_CONFIG_COUNT`` entries, which
    rank like ``-c`` and reach every git subprocess) that switch off hooks,
    ``core.fsmonitor``, credential helpers, signing and submodule
    recursion, and allow only the network protocols the caller names.
:func:`sanitize_repo_config`
    Rewrites ``.git/config`` to an allowlist of inert keys and refuses a
    ``.git`` that is not a plain directory.  This removes the drivers,
    ``insteadOf`` rewrites, includes and per-URL HTTP settings that ``-c``
    cannot reset by name.
:func:`auth_config`
    The credential for one HTTPS origin, as an ``http.<origin>.extraHeader``
    setting.  It is given only to the git process that needs it (clone,
    ``ls-remote``, push) and never written to disk, an askpass script or the
    command line.
:func:`git_isolation`
    Whether the git binaries are execute-only for this user.  The kernel
    marks a process started from a file it cannot read as non-dumpable, so
    other processes of the same user (job commands) cannot read its
    ``/proc/<pid>/environ``, file descriptors or memory.  The container
    image installs git that way; elsewhere this reports that the
    credential is readable by same-user processes while git runs.

This module has no Refiner imports so it can be used and tested on its own.
"""

from __future__ import annotations

import base64
import os
import re
import shutil
import stat
import subprocess
import tempfile
from functools import lru_cache
from typing import Dict, Iterable, List, Mapping, Optional, Sequence, Tuple
from urllib.parse import urlsplit

#: Hosts a server-held git credential may be sent to.
DEFAULT_GIT_HOSTS: Tuple[str, ...] = ("github.com",)

_PASS_NAMES = (
    "PATH",
    "LANG",
    "LANGUAGE",
    "LC_ALL",
    "LC_CTYPE",
    "LC_MESSAGES",
    "TZ",
    "SSL_CERT_FILE",
    "SSL_CERT_DIR",
    "GIT_SSL_CAINFO",
    "GIT_SSL_CAPATH",
    "CURL_CA_BUNDLE",
    "GIT_AUTHOR_NAME",
    "GIT_AUTHOR_EMAIL",
    "GIT_COMMITTER_NAME",
    "GIT_COMMITTER_EMAIL",
    "NO_PROXY",
    "no_proxy",
)
_PROXY_NAMES = ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "http_proxy", "https_proxy", "all_proxy")

#: Settings that stop git running programs named by configuration or by
#: files in the repository.  Command-scope settings win over repository
#: config for these single-valued keys; an empty ``credential.helper`` clears
#: the helper list.  They travel in the environment, so every git subprocess
#: (remote helpers, submodules) inherits them.
_HARDENING = (
    "core.hooksPath=/dev/null",
    "core.fsmonitor=false",
    "core.untrackedCache=false",
    "credential.helper=",
    "core.askPass=",
    "commit.gpgSign=false",
    "tag.gpgSign=false",
    "push.gpgSign=false",
    "submodule.recurse=false",
    "diff.ignoreSubmodules=all",
    "status.submoduleSummary=false",
    "http.sslVerify=true",
    "protocol.allow=never",
)

#: Repository config keys that never name a program, a host rewrite, an
#: include or a transport setting.  Everything else is dropped.
_ALLOWED_KEY_RES = tuple(
    re.compile(pattern)
    for pattern in (
        r"core\.(?:repositoryformatversion|filemode|bare|logallrefupdates|ignorecase|precomposeunicode|symlinks|autocrlf|eol|safecrlf)",
        r"remote\.origin\.(?:url|fetch)",
        r"branch\.[^\n]+\.(?:remote|merge)",
        r"user\.(?:name|email)",
        r"extensions\.objectformat",
    )
)
_OWNER_REPO_RE = re.compile(r"^/(?P<owner>[A-Za-z0-9_.-]+)/(?P<repo>[A-Za-z0-9_.-]+?)(?:\.git)?/?$")


class GitWorkspaceError(ValueError):
    """The repository's metadata is not safe to operate on."""


def in_git_folder(path: str) -> bool:
    """Whether ``path`` names git's own folder or something in it.

    Any spelling of ``.git`` counts, in the path as given and in the place it
    leads to through links.  Only git writes there.
    """
    named = f"{path}/{os.path.realpath(path)}".replace("\\", "/")
    return any(part.lower() == ".git" for part in named.split("/"))


def _url_has_credentials(value: str) -> bool:
    try:
        parts = urlsplit(value if "://" in value else f"http://{value}")
    except ValueError:
        return True
    return bool(parts.username or parts.password)


def hardening_config(protocols: Iterable[str] = ("https",)) -> List[Tuple[str, str]]:
    """The command-scope settings every Refiner-run git process gets."""
    items: List[Tuple[str, str]] = []
    for entry in _HARDENING:
        key, _, value = entry.partition("=")
        items.append((key, value))
    for protocol in protocols:
        cleaned = str(protocol or "").strip().lower()
        if re.fullmatch(r"[a-z][a-z0-9+.-]*", cleaned):
            items.append((f"protocol.{cleaned}.allow", "always"))
    return items


def safe_git_env(
    source: Optional[Mapping[str, str]] = None,
    *,
    protocols: Iterable[str] = ("https",),
    config: Optional[Sequence[Tuple[str, str]]] = None,
) -> Dict[str, str]:
    """The only environment a Refiner-run git process receives.

    ``config`` adds command-scope settings after the hardening ones (for
    example :func:`auth_config`).  Nothing else from ``source`` (default: this
    process's environment) is copied.
    """
    src = source if source is not None else os.environ
    env: Dict[str, str] = {}
    for name in _PASS_NAMES:
        value = src.get(name)
        if value:
            env[name] = str(value)
    for name in _PROXY_NAMES:
        value = src.get(name)
        if value and not _url_has_credentials(str(value)):
            env[name] = str(value)
    env.setdefault("PATH", os.defpath)
    env.update(
        {
            # No system or user configuration, and no per-user attributes or
            # ignore files: the only config is the repository's own file plus
            # the command-scope settings below.
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_CONFIG_GLOBAL": os.devnull,
            "HOME": "/nonexistent",
            "XDG_CONFIG_HOME": "/nonexistent",
            "GIT_TERMINAL_PROMPT": "0",
            # An empty value disables askpass without falling back to
            # core.askPass or SSH_ASKPASS.
            "GIT_ASKPASS": "",
            "SSH_ASKPASS": "",
            "GIT_EDITOR": "true",
            "GIT_PAGER": "cat",
        }
    )
    entries = hardening_config(protocols) + list(config or [])
    env["GIT_CONFIG_COUNT"] = str(len(entries))
    for index, (key, value) in enumerate(entries):
        env[f"GIT_CONFIG_KEY_{index}"] = key
        env[f"GIT_CONFIG_VALUE_{index}"] = value
    return env


#: Protocols for git that runs without a server credential (the job runner's
#: own git, the delivery pipeline): local and SSH remotes keep working.
RUNNER_PROTOCOLS: Tuple[str, ...] = ("file", "git", "http", "https", "ssh")


def run_git(command: Sequence[str], *, protocols: Iterable[str] = RUNNER_PROTOCOLS, **kwargs):
    """``subprocess.run`` for a git command with :func:`safe_git_env`.

    For git that the job runner or the delivery pipeline starts in a
    project directory: the command line is unchanged, hooks and other
    configured programs are off, and the runner's credentials stay out of
    the environment.
    """
    kwargs.pop("env", None)
    return subprocess.run(list(command), env=safe_git_env(protocols=protocols), **kwargs)


def git_origin(url: str, *, hosts: Sequence[str] = DEFAULT_GIT_HOSTS) -> Optional[str]:
    """``https://<host>/`` for an allowed credential-free HTTPS URL, else None."""
    try:
        parts = urlsplit(str(url or "").strip())
    except ValueError:
        return None
    if parts.scheme != "https" or parts.username or parts.password or parts.port not in (None, 443):
        return None
    host = (parts.hostname or "").lower()
    if host not in {h.lower() for h in hosts}:
        return None
    return f"https://{host}/"


def pinned_remote_url(url: str, *, hosts: Sequence[str] = DEFAULT_GIT_HOSTS) -> str:
    """Validate a push or clone URL: HTTPS, an allowed host, ``/<owner>/<repo>``.

    Raises :class:`GitWorkspaceError` for anything else, so a credential is
    never sent to a URL read back from an editable record.
    """
    cleaned = str(url or "").strip()
    origin = git_origin(cleaned, hosts=hosts)
    path = urlsplit(cleaned).path if origin else ""
    match = _OWNER_REPO_RE.match(path or "")
    if not origin or not match or urlsplit(cleaned).query or urlsplit(cleaned).fragment:
        raise GitWorkspaceError("git remote must be https://<allowed host>/<owner>/<repo>")
    return f"{origin}{match.group('owner')}/{match.group('repo')}.git"


def auth_config(
    token: Optional[str],
    url: str,
    *,
    hosts: Sequence[str] = DEFAULT_GIT_HOSTS,
    username: str = "x-access-token",
) -> List[Tuple[str, str]]:
    """A command-scope setting carrying ``token`` for ``url``'s origin only.

    Returns ``[]`` when there is no token.  Raises :class:`GitWorkspaceError`
    when ``url`` is not an allowed HTTPS origin.
    """
    if not token:
        return []
    origin = git_origin(url, hosts=hosts)
    if not origin:
        raise GitWorkspaceError("a git credential may only be sent to an allowed HTTPS host")
    basic = base64.b64encode(f"{username}:{token}".encode("utf-8")).decode("ascii")
    return [(f"http.{origin}.extraHeader", f"Authorization: Basic {basic}")]


def _key_allowed(key: str, value: str, *, hosts: Sequence[str]) -> bool:
    if not any(pattern.fullmatch(key) for pattern in _ALLOWED_KEY_RES):
        return False
    if key == "core.bare":
        return value.strip().lower() in {"false", "no", "off", "0"}
    if key == "remote.origin.url":
        try:
            pinned_remote_url(value, hosts=hosts)
        except GitWorkspaceError:
            return False
    return True


def _read_config_entries(path: str) -> List[Tuple[str, str]]:
    completed = subprocess.run(
        ["git", "config", "--file", path, "--no-includes", "--null", "--list"],
        capture_output=True,
        env=safe_git_env(),
        timeout=30,
        check=False,
    )
    if completed.returncode != 0:
        raise GitWorkspaceError("repository config could not be parsed")
    entries: List[Tuple[str, str]] = []
    for record in completed.stdout.decode("utf-8", "replace").split("\0"):
        if not record:
            continue
        key, _, value = record.partition("\n")
        entries.append((key, value))
    return entries


def sanitize_repo_config(
    repo_root: str,
    *,
    expected_remote_url: Optional[str] = None,
    hosts: Sequence[str] = DEFAULT_GIT_HOSTS,
) -> List[str]:
    """Reduce ``<repo_root>/.git/config`` to inert keys; return the dropped keys.

    Raises :class:`GitWorkspaceError` when ``.git`` is a symlink or a
    ``gitdir:`` file, or when the repository borrows another directory's
    metadata (``commondir``): server git must only ever touch this job's own
    repository.  ``expected_remote_url``, when given, replaces whatever
    ``remote.origin.url`` says.
    """
    git_dir = os.path.join(repo_root, ".git")
    try:
        info = os.lstat(git_dir)
    except FileNotFoundError:
        raise GitWorkspaceError("workspace has no .git directory") from None
    if not stat.S_ISDIR(info.st_mode):
        raise GitWorkspaceError(".git is not a plain directory")
    if os.path.lexists(os.path.join(git_dir, "commondir")):
        raise GitWorkspaceError(".git borrows another repository's metadata (commondir)")
    dropped: List[str] = []
    worktree_config = os.path.join(git_dir, "config.worktree")
    if os.path.lexists(worktree_config):
        os.remove(worktree_config)
        dropped.append("config.worktree")
    config_path = os.path.join(git_dir, "config")
    entries: List[Tuple[str, str]] = []
    regular = False
    if os.path.lexists(config_path):
        regular = stat.S_ISREG(os.lstat(config_path).st_mode)
        if regular:
            entries = _read_config_entries(config_path)
        else:
            dropped.append("config (not a regular file)")
    expected = pinned_remote_url(expected_remote_url, hosts=hosts) if expected_remote_url else None
    kept: List[Tuple[str, str]] = []
    for key, value in entries:
        if expected and key == "remote.origin.url":
            if value != expected:
                dropped.append(key)
            continue
        if _key_allowed(key, value, hosts=hosts):
            kept.append((key, value))
        else:
            dropped.append(key)
    if expected:
        kept.append(("remote.origin.url", expected))
    unchanged = regular and not dropped and (
        not expected or [v for k, v in entries if k == "remote.origin.url"] == [expected]
    )
    if unchanged:
        return []
    fd, tmp_path = tempfile.mkstemp(prefix=".config.", dir=git_dir)
    os.close(fd)
    try:
        if not any(key == "core.repositoryformatversion" for key, _ in kept):
            kept.insert(0, ("core.repositoryformatversion", "0"))
        for key, value in kept:
            completed = subprocess.run(
                ["git", "config", "--file", tmp_path, "--add", key, value],
                capture_output=True,
                env=safe_git_env(),
                timeout=30,
                check=False,
            )
            if completed.returncode != 0:
                raise GitWorkspaceError(f"repository config could not be rewritten ({key})")
        os.replace(tmp_path, config_path)
    finally:
        if os.path.exists(tmp_path):
            os.remove(tmp_path)
    return dropped


def _git_binaries() -> List[str]:
    git = shutil.which("git")
    if not git:
        return []
    paths = [os.path.realpath(git)]
    try:
        exec_path = subprocess.run(
            [git, "--exec-path"], capture_output=True, text=True, env=safe_git_env(), timeout=10, check=False
        ).stdout.strip()
    except (OSError, subprocess.SubprocessError):
        exec_path = ""
    for name in ("git-remote-https", "git-remote-http"):
        candidate = os.path.join(exec_path, name) if exec_path else ""
        if candidate and os.path.exists(candidate):
            paths.append(os.path.realpath(candidate))
    return paths


@lru_cache(maxsize=1)
def git_isolation() -> Dict[str, object]:
    """Whether git runs non-dumpable for this user (execute-only binaries).

    ``isolated`` is True when every git binary that handles a credential
    (``git`` and its HTTPS remote helper) exists and is not readable by this
    process.  Root can read anything, so it never counts as isolated.
    """
    binaries = _git_binaries()
    readable = [path for path in binaries if os.access(path, os.R_OK)]
    isolated = bool(binaries) and not readable and os.geteuid() != 0
    return {"isolated": isolated, "binaries": binaries, "readable": readable}
