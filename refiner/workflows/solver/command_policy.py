"""Command policy for the project solver.

The solver accepts shell commands from model-generated plans. Refiner already
limits *where* those commands run, but historically it still executed them via
``shell=True`` with only light sanitisation. This module adds a stricter,
deterministic gate:

- reject obviously dangerous or destructive commands,
- reject shell control operators that invite prompt-injection style chaining,
- keep dependency installs and verification commands usable, and
- prepare a ``subprocess.run(..., shell=False)`` invocation payload.

The design intentionally borrows the *intent* of a permission system without
copying any Claude Code implementation details. Refiner is non-interactive in
this path, so the safest behaviour is to block risky commands outright and log
why.
"""

from __future__ import annotations

from dataclasses import dataclass, field
import ipaddress
import os
import re
import shlex
import socket
import sys
from typing import Dict, Iterable, List, Optional, Sequence, Set, Union
from urllib.parse import urlsplit


_ENV_ASSIGNMENT_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=.*$")
_SHELL_META_RE = re.compile(r"(\|\||&&|[|;`<>]|\$\(|\n)")
_SUDO_RE = re.compile(r"\b(?:sudo|su|doas)\b", re.IGNORECASE)
_SHELL_BOOTSTRAP_RE = re.compile(
    r"\b(?:curl|wget)\b[^\n|]*\|\s*(?:bash|sh|zsh|fish)\b",
    re.IGNORECASE,
)
_DESTRUCTIVE_RE = re.compile(
    r"(\brm\b[^\n]*(?:-rf|-fr)\s+/($|\s))"
    r"|(\bgit\s+reset\s+--hard\b)"
    r"|(\bgit\s+clean\b[^\n]*\s-f)"
    r"|(\bgit\s+checkout\s+--\b)"
    r"|(\bgit\s+restore\b[^\n]*\s--source\b)"
    r"|(\b(?:mkfs|fdisk|parted|shutdown|reboot|halt|poweroff|mount|umount|dd)\b)"
    r"|(:\(\)\s*\{)",
    re.IGNORECASE,
)
_BLOCKED_EXECUTABLES = {
    "bash",
    "sh",
    "zsh",
    "fish",
    "sudo",
    "su",
    "doas",
    "powershell",
    "pwsh",
    "cmd.exe",
}
# ``ls-remote`` only reads refs from a remote.  It is required for the
# delivery gate to verify that a solver-pushed branch is visible on GitHub;
# treating it as a mutation leaves otherwise successful no-change jobs stuck
# in the unresolved-failure path.
_READ_ONLY_GIT_SUBCOMMANDS = {
    "status",
    "diff",
    "log",
    "show",
    "branch",
    "rev-parse",
    "ls-remote",
}
_PACKAGE_MANAGERS = {"pip", "pip3", "npm", "pnpm", "yarn", "cargo", "go", "uv"}
# Read-only workspace inspection is part of verification.  Solver commands
# are executed without a shell and from the bounded solver workspace, so these
# tools cannot introduce shell chaining or privilege escalation.  Keeping the
# list explicit preserves strict mode's prohibition on arbitrary commands.
_READ_ONLY_INSPECTION_COMMANDS = {
    "cat",
    "cut",
    "echo",
    "file",
    "grep",
    "head",
    "ls",
    "od",
    "pwd",
    "rg",
    "sed",
    "stat",
    "tail",
    "test",
    "tr",
    "wc",
}
_STRICT_ALLOWED_CATEGORIES = {"verification", "vcs_readonly"}


@dataclass(frozen=True)
class CommandPolicyDecision:
    """Policy verdict for one solver command."""

    allowed: bool
    reason: str
    category: str
    risk: str
    command: str
    argv: List[str] = field(default_factory=list)
    env: Dict[str, str] = field(default_factory=dict)


_ANSIBLE_INVENTORY_FLAGS = {"-i", "--inventory", "--inventory-file"}


def _is_ansible_syntax_check(argv: List[str]) -> bool:
    """``ansible-playbook --syntax-check`` with nothing but inventory and playbooks.

    A syntax check parses playbooks and roles and never connects to a host,
    so it is verification.  Every other ``ansible-playbook`` invocation stays
    "general" (blocked in strict mode), and so does a syntax check carrying
    any other option, such as a vault password script or extra variables.
    The inventory must be an inline host list (``-i localhost,``): an
    inventory file could be an executable script.
    """
    if "--syntax-check" not in argv[1:]:
        return False
    expect_value = False
    for token in argv[1:]:
        if expect_value:
            expect_value = False
            if not token.endswith(","):
                return False
            continue
        if token == "--syntax-check":
            continue
        if token in _ANSIBLE_INVENTORY_FLAGS:
            expect_value = True
            continue
        if token.startswith(("--inventory=", "--inventory-file=")):
            if not token.endswith(","):
                return False
            continue
        if token.startswith("-"):
            return False
    return not expect_value


def _is_offline_ansible_lint(argv: List[str]) -> bool:
    """``ansible-lint --offline`` only: no dependency installs and no file rewrites."""
    if "--offline" not in argv[1:]:
        return False
    return not any(token.startswith(("--fix", "--write")) for token in argv[1:])


def _categorize_command(executable: str, argv: List[str]) -> str:
    if executable == "git":
        if len(argv) > 1 and argv[1] in _READ_ONLY_GIT_SUBCOMMANDS:
            return "vcs_readonly"
        return "vcs_mutation"

    if executable in {"pytest", "ruff", "mypy"}:
        return "verification"

    if executable.startswith("python"):
        joined = " ".join(argv[1:]).lower()
        if "-m pytest" in joined or "-m py_compile" in joined:
            return "verification"
        if "-m pip" in joined:
            return "dependency_install"
        if "-m venv" in joined:
            return "environment_setup"
        return "python"

    if executable in {"npm", "pnpm", "yarn"}:
        # ``npm test`` is the repository's own test entry point; without this
        # it fell through to "node" and strict mode blocked every Node suite.
        if len(argv) > 1 and argv[1] == "test":
            return "verification"
        if len(argv) > 1 and argv[1] in {"test", "run"}:
            if len(argv) > 2 and argv[2] in {"test", "lint", "typecheck", "check", "build", "dev", "start", "preview"}:
                return "verification"
        if len(argv) > 1 and argv[1] in {"install", "ci", "add"}:
            return "dependency_install"
        return "node"

    if executable in {"node", "nodejs"} and len(argv) > 1 and argv[1] in {"--check", "-c"}:
        return "verification"

    if executable in _READ_ONLY_INSPECTION_COMMANDS:
        return "verification"

    if executable == "cargo":
        if len(argv) > 1 and argv[1] == "fmt" and "--check" in argv[2:]:
            return "verification"
        if len(argv) > 1 and argv[1] == "test":
            return "verification"
        if len(argv) > 1 and argv[1] in {"build", "check", "run"}:
            return "verification"
        return "rust"

    if executable == "go":
        if len(argv) > 1 and argv[1] == "test":
            return "verification"
        return "go"

    if executable in {
        "cc", "gcc", "clang", "c++", "g++", "clang++", "cmake", "make",
        "ninja", "kotlinc", "kotlin", "gradle", "gradlew", "mvn", "mvnw",
        "ctest",
    }:
        return "verification"

    if executable == "ansible-playbook" and _is_ansible_syntax_check(argv):
        return "verification"

    if executable == "ansible-lint" and _is_offline_ansible_lint(argv):
        return "verification"

    if executable in _PACKAGE_MANAGERS:
        return "dependency_install"

    return "general"


# --- Live systems, private networks and paths outside the job (REFINER-G05) ---
#
# A job works on repository files.  Clients that act on live systems
# (databases, configuration management, service managers, cluster and
# container runtimes, remote shells, raw sockets) are blocked in every mode,
# and so are network clients aimed at private, loopback, link-local, CGNAT or
# cluster addresses.  Loopback is allowed only for a port that nothing holds
# yet or that a process this job started is listening on (a dev server the
# solver launched).  Paths named on the command line must stay inside the
# job's directories or the read-only toolchain.
#
# These checks see only the command line.  Code a command runs (a test suite,
# a build script) is not inspected; only an OS sandbox and network policy
# contain that.

_LIVE_SYSTEM_CLIENTS = frozenset(
    {
        "psql", "pg_dump", "pg_dumpall", "mysql", "mariadb", "mongo", "mongosh", "redis-cli",
        "ansible", "ansible-playbook", "ansible-console", "ansible-pull", "ansible-inventory",
        "systemctl", "journalctl", "service", "loginctl",
        "kubectl", "k3s", "k9s", "helm", "crictl", "ctr", "nerdctl",
        "ssh", "scp", "sftp", "telnet", "nc", "ncat", "netcat", "socat", "nmap",
        "ipmitool", "virsh",
    }
)
_NETWORK_CLIENTS = frozenset({"curl", "wget", "http", "https", "xh", "aria2c"})
#: Options that choose a destination, resolver, proxy or socket themselves.
_DESTINATION_OPTIONS = frozenset(
    {
        "--resolve", "--connect-to", "--unix-socket", "--abstract-unix-socket",
        "-x", "--proxy", "--preproxy", "--socks4", "--socks4a", "--socks5", "--socks5-hostname",
        "-K", "--config", "--dns-servers", "--doh-url", "--interface",
        "-i", "--input-file", "-e", "--execute", "-B", "--base",
    }
)
#: curl/wget options whose value is not a destination.
_VALUE_OPTIONS = frozenset(
    {
        "-H", "--header", "-d", "--data", "--data-raw", "--data-binary", "--data-urlencode",
        "-o", "--output", "-u", "--user", "-X", "--request", "-A", "--user-agent",
        "--referer", "-b", "--cookie", "-c", "--cookie-jar", "-F", "--form",
        "-T", "--upload-file", "-w", "--write-out", "-m", "--max-time", "--connect-timeout",
        "--retry", "--retry-delay", "--retry-max-time", "-r", "--range", "-C", "--continue-at",
        "--cacert", "--capath", "--cert", "--key", "-E", "-O", "--output-document",
        "-t", "--tries", "--timeout", "-P", "--directory-prefix", "-U",
    }
)
_PROXY_ENV_NAMES = frozenset(
    name for base in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "FTP_PROXY", "NO_PROXY") for name in (base, base.lower())
)
_INLINE_CODE_FLAGS = {"python": ("-c",), "node": ("-e", "--eval", "-p", "--print")}
_URL_RE = re.compile(r"[A-Za-z][A-Za-z0-9+.-]*://[^\s'\"<>`)]+")
_HOSTISH_RE = re.compile(r"^(?:\[[0-9A-Fa-f:.]+\]|[A-Za-z0-9.-]+)(?::\d{1,5})?(?:/\S*)?$")
_CLUSTER_SUFFIXES = (".svc", ".cluster.local", ".local", ".internal", ".localdomain", ".lan", ".home.arpa")
_DEVICE_PATHS = frozenset({"/dev/null", "/dev/zero", "/dev/stdin", "/dev/stdout", "/dev/stderr", "/dev/random", "/dev/urandom"})

_confinement_roots: List[str] = []


def set_confinement_roots(paths: Iterable[Optional[str]]) -> None:
    """Directories a job's commands may name (the project and workspace).

    The solver sets these once per run; the job's ``REFINER_JOB_HOME`` and
    ``REFINER_JOB_TMPDIR`` and each command's own working directory are
    always included.
    """
    global _confinement_roots
    _confinement_roots = [os.path.realpath(str(path)) for path in paths if path]


def _toolchain_roots() -> List[str]:
    roots = {
        sys.prefix, sys.base_prefix, sys.exec_prefix, "/usr", "/bin", "/sbin", "/lib", "/lib32",
        "/lib64", "/libx32", "/opt", "/etc/ssl", "/etc/ca-certificates", "/etc/pki",
    }
    for name in ("RUSTUP_HOME", "CARGO_HOME", "JAVA_HOME", "GOROOT"):
        value = os.environ.get(name)
        if value:
            roots.add(value)
    return [os.path.realpath(root) for root in roots if root]


def _within(path: str, roots: Iterable[str]) -> bool:
    for root in roots:
        if path == root or path.startswith(root.rstrip(os.sep) + os.sep):
            return True
    return False


def _path_candidates(token: str) -> List[str]:
    """Path-shaped parts of one argument: ``/x``, ``~/x``, ``../x``, ``--opt=/x``, ``-I/x``."""
    if token.startswith("--") and "=" in token:
        return [token.split("=", 1)[1]]
    if re.match(r"^-[A-Za-z](?=[/~.])", token):
        return [token[2:]]
    if token.startswith("-"):
        return []
    return [token] if token else []


def _path_violation(argv: Sequence[str], workdir: Optional[str]) -> Optional[str]:
    job_roots = list(_confinement_roots)
    for name in ("REFINER_JOB_HOME", "REFINER_JOB_TMPDIR"):
        value = os.environ.get(name)
        if value:
            job_roots.append(os.path.realpath(value))
    base = os.path.realpath(workdir) if workdir else None
    if base:
        job_roots.append(base)
    if not job_roots:
        return None
    allowed = job_roots + _toolchain_roots()
    home = os.environ.get("REFINER_JOB_HOME") or ""
    for index, token in enumerate(argv):
        for value in _path_candidates(str(token)):
            if "://" in value:
                continue
            if value.startswith("~"):
                if not home:
                    return f"path '{value}' is outside the job"
                value = home + value[1:]
            absolute = value.startswith("/")
            if absolute:
                candidate = value
            else:
                if not base or index == 0:
                    continue
                candidate = os.path.join(base, value)
                # Relative names are checked when they climb out of the
                # working directory or exist (a symlink may point anywhere).
                if not (value.startswith("..") or "/../" in value or os.path.lexists(candidate)):
                    continue
            if candidate in _DEVICE_PATHS:
                continue
            if not _within(os.path.realpath(candidate), allowed):
                return f"path '{value}' is outside the job's directories"
    return None


def _ip_literal(host: str):
    cleaned = host.strip("[]")
    try:
        return ipaddress.ip_address(cleaned)
    except ValueError:
        pass
    # curl and the C library accept legacy IPv4 forms (127.1, 0x7f.1, 2130706433).
    if re.fullmatch(r"(?:0[xX][0-9A-Fa-f]+|\d+)(?:\.(?:0[xX][0-9A-Fa-f]+|\d+)){0,3}", cleaned):
        try:
            return ipaddress.ip_address(socket.inet_aton(cleaned))
        except OSError:
            return None
    return None


def _is_public(address) -> bool:
    mapped = getattr(address, "ipv4_mapped", None)
    if mapped is not None:
        address = mapped
    return bool(address.is_global) and not address.is_multicast


def _resolve(host: str) -> list:
    try:
        infos = socket.getaddrinfo(host, None)
    except (OSError, UnicodeError):
        return []
    addresses = []
    for info in infos:
        try:
            addresses.append(ipaddress.ip_address(str(info[4][0]).split("%", 1)[0]))
        except ValueError:
            continue
    return addresses


def _loopback_listeners() -> Dict[int, Set[str]]:
    """Listening TCP ports in this network namespace -> socket inodes."""
    listeners: Dict[int, Set[str]] = {}
    for table in ("/proc/net/tcp", "/proc/net/tcp6"):
        try:
            with open(table, "r", encoding="ascii") as handle:
                lines = handle.readlines()[1:]
        except OSError:
            continue
        for line in lines:
            fields = line.split()
            if len(fields) < 10 or fields[3] != "0A":
                continue
            port = int(fields[1].rsplit(":", 1)[1], 16)
            listeners.setdefault(port, set()).add(fields[9])
    return listeners


def _socket_owners(inodes: Set[str]) -> Dict[str, int]:
    wanted = {f"socket:[{inode}]" for inode in inodes}
    owners: Dict[str, int] = {}
    try:
        pids = [entry for entry in os.listdir("/proc") if entry.isdigit()]
    except OSError:
        return owners
    for pid in pids:
        fd_dir = f"/proc/{pid}/fd"
        try:
            names = os.listdir(fd_dir)
        except OSError:
            continue
        for name in names:
            try:
                target = os.readlink(os.path.join(fd_dir, name))
            except OSError:
                continue
            if target in wanted:
                owners[target[8:-1]] = int(pid)
    return owners


def _descends_from(pid: int, ancestor: int) -> bool:
    seen = set()
    while pid > 1 and pid not in seen:
        if pid == ancestor:
            return True
        seen.add(pid)
        try:
            with open(f"/proc/{pid}/stat", "r", encoding="ascii", errors="replace") as handle:
                stat = handle.read()
            pid = int(stat.rsplit(")", 1)[1].split()[1])
        except (OSError, ValueError, IndexError):
            return False
    return pid == ancestor


def _loopback_port_allowed(port: int) -> bool:
    """A loopback port no one holds yet, or one held by this job's own process."""
    inodes = _loopback_listeners().get(port)
    if not inodes:
        return True
    owners = _socket_owners(inodes)
    if set(owners) != set(inodes):
        # A socket whose owner cannot be read belongs to another user's or a
        # non-dumpable process (the web server): never this job's.
        return False
    runner = os.getpid()
    return all(_descends_from(pid, runner) for pid in owners.values())


def _destination_violation(url_or_host: str) -> Optional[str]:
    text = str(url_or_host or "").strip()
    try:
        parts = urlsplit(text if "://" in text else f"http://{text}")
        host = (parts.hostname or "").lower()
        port = parts.port
    except ValueError:
        return f"destination '{text}' could not be parsed"
    if not host:
        return None
    scheme = (parts.scheme or "http").lower()
    port = port or {"https": 443, "http": 80, "ftp": 21}.get(scheme, 0)
    address = _ip_literal(host)
    addresses = [address] if address is not None else []
    if address is None:
        if host == "localhost" or host.endswith(".localhost"):
            addresses = [ipaddress.ip_address("127.0.0.1")]
        elif host.endswith(_CLUSTER_SUFFIXES):
            return f"destination '{host}' is a cluster or local-network name"
        else:
            addresses = _resolve(host)
            if not addresses:
                # Unresolvable here, so the client cannot reach it either.  A
                # name without a dot goes through resolver search domains, so
                # it is refused rather than left to chance.
                return f"destination '{host}' is a local name" if "." not in host else None
    for item in addresses:
        mapped = getattr(item, "ipv4_mapped", None) or item
        if mapped.is_loopback:
            if not port or not _loopback_port_allowed(port):
                return f"loopback port {port or '?'} belongs to a process this job did not start"
            continue
        if not _is_public(item):
            return f"destination '{host}' is a private, link-local or cluster address"
    return None


def _network_violation(executable: str, argv: Sequence[str], env_overrides: Dict[str, str]) -> Optional[str]:
    for key in env_overrides:
        if key in _PROXY_ENV_NAMES:
            return f"setting {key} in a solver command is not allowed"
    candidates: List[str] = []
    if executable in _NETWORK_CLIENTS:
        skip_next = False
        url_next = False
        for token in argv[1:]:
            if url_next:
                url_next = False
                candidates.append(token)
                continue
            if skip_next:
                skip_next = False
                continue
            option = token.split("=", 1)[0]
            if option in _DESTINATION_OPTIONS:
                return f"option {option} chooses the destination itself and is not allowed"
            if token.startswith("-"):
                if option == "--url":
                    if "=" in token:
                        candidates.append(token.split("=", 1)[1])
                    else:
                        url_next = True
                elif option in _VALUE_OPTIONS and "=" not in token:
                    skip_next = True
                continue
            if "://" in token or _HOSTISH_RE.match(token):
                candidates.append(token)
    family = "python" if executable.startswith("python") else ("node" if executable in {"node", "nodejs"} else "")
    if family:
        flags = _INLINE_CODE_FLAGS[family]
        for index in range(1, len(argv) - 1):
            if argv[index] in flags:
                candidates.extend(_URL_RE.findall(argv[index + 1]))
    for candidate in candidates:
        violation = _destination_violation(candidate)
        if violation:
            return violation
    return None


def _risk_for_category(category: str) -> str:
    if category in {"verification", "environment_setup", "vcs_readonly"}:
        return "low"
    if category in {"dependency_install", "python", "node", "rust", "go"}:
        return "medium"
    if category == "vcs_mutation":
        return "high"
    return "medium"


def _policy_mode() -> str:
    cleaned = str(os.getenv("REFINER_SOLVER_COMMAND_POLICY_MODE") or "standard").strip().lower()
    if cleaned in {"standard", "strict"}:
        return cleaned
    return "standard"


def evaluate_command_policy(
    command: Union[str, Sequence[str]],
    *,
    workdir: Optional[str] = None,
) -> CommandPolicyDecision:
    """Validate a command and prepare a shell-free subprocess payload.

    Structured ``argv`` input bypasses shell parsing entirely. Legacy string
    input remains supported, but is parsed into the same shell-free payload.
    ``workdir`` is where the command will run: paths are confined to it, the
    roots from :func:`set_confinement_roots` and the toolchain.
    """

    structured = isinstance(command, (list, tuple))
    if structured:
        parts = [str(item) for item in command]
        cleaned = " ".join(shlex.quote(part) for part in parts)
    else:
        cleaned = (command or "").strip()
        parts = []
    if not cleaned:
        return CommandPolicyDecision(
            allowed=False,
            reason="empty command",
            category="invalid",
            risk="blocked",
            command=cleaned,
        )

    if not structured and _SUDO_RE.search(cleaned):
        return CommandPolicyDecision(
            allowed=False,
            reason="privilege-escalation commands are not allowed",
            category="privileged",
            risk="blocked",
            command=cleaned,
        )

    if not structured and _SHELL_BOOTSTRAP_RE.search(cleaned):
        return CommandPolicyDecision(
            allowed=False,
            reason="pipe-to-shell bootstrap commands are blocked",
            category="bootstrap",
            risk="blocked",
            command=cleaned,
        )

    if not structured and _DESTRUCTIVE_RE.search(cleaned):
        return CommandPolicyDecision(
            allowed=False,
            reason="destructive command pattern blocked by solver policy",
            category="destructive",
            risk="blocked",
            command=cleaned,
        )

    if not structured and _SHELL_META_RE.search(cleaned):
        return CommandPolicyDecision(
            allowed=False,
            reason="shell control operators are not allowed in solver commands",
            category="shell_syntax",
            risk="blocked",
            command=cleaned,
        )

    if not structured:
        try:
            parts = shlex.split(cleaned, posix=os.name != "nt")
        except ValueError as exc:
            return CommandPolicyDecision(
                allowed=False,
                reason=f"unable to parse command safely: {exc}",
                category="invalid",
                risk="blocked",
                command=cleaned,
            )

    if not parts:
        return CommandPolicyDecision(
            allowed=False,
            reason="empty command after parsing",
            category="invalid",
            risk="blocked",
            command=cleaned,
        )

    if not parts[0].strip():
        return CommandPolicyDecision(
            allowed=False,
            reason="command has no executable",
            category="invalid",
            risk="blocked",
            command=cleaned,
        )

    env_overrides: Dict[str, str] = {}
    argv = list(parts)
    while argv and _ENV_ASSIGNMENT_RE.match(argv[0]):
        key, value = argv.pop(0).split("=", 1)
        env_overrides[key] = value

    if not argv:
        return CommandPolicyDecision(
            allowed=False,
            reason="command only set environment variables and had no executable",
            category="invalid",
            risk="blocked",
            command=cleaned,
        )

    executable = os.path.basename(argv[0]).lower()
    if executable in _BLOCKED_EXECUTABLES:
        return CommandPolicyDecision(
            allowed=False,
            reason=f"direct shell executable '{executable}' is blocked",
            category="shell_entrypoint",
            risk="blocked",
            command=cleaned,
        )

    # Structured argv is intentionally exempt from shell-metacharacter
    # parsing, but destructive executables must still be blocked. Refiner
    # plans are not allowed to delete, re-partition, or power-cycle hosts.
    if structured and executable in {
        "rm", "mkfs", "fdisk", "parted", "shutdown", "reboot", "halt",
        "poweroff", "mount", "umount", "dd",
    }:
        return CommandPolicyDecision(
            allowed=False,
            reason=f"destructive executable '{executable}' is blocked by solver policy",
            category="destructive",
            risk="blocked",
            command=cleaned,
        )

    category = _categorize_command(executable, argv)
    if executable in _LIVE_SYSTEM_CLIENTS and category != "verification":
        return CommandPolicyDecision(
            allowed=False,
            reason=(
                f"live-system client '{executable}' is blocked: solver commands work on the "
                "repository, not on running systems"
            ),
            category="live_system",
            risk="blocked",
            command=cleaned,
        )
    network_violation = _network_violation(executable, argv, env_overrides)
    if network_violation:
        return CommandPolicyDecision(
            allowed=False,
            reason=f"network destination blocked by solver policy: {network_violation}",
            category="private_network",
            risk="blocked",
            command=cleaned,
        )
    path_violation = _path_violation(argv, workdir)
    if path_violation:
        return CommandPolicyDecision(
            allowed=False,
            reason=f"{path_violation}; solver commands may only use the job's files and the toolchain",
            category="path_outside_job",
            risk="blocked",
            command=cleaned,
        )
    if category == "vcs_mutation":
        return CommandPolicyDecision(
            allowed=False,
            reason="mutating git commands are blocked in solver execution",
            category=category,
            risk="blocked",
            command=cleaned,
        )

    policy_mode = _policy_mode()
    if policy_mode == "strict" and category not in _STRICT_ALLOWED_CATEGORIES:
        return CommandPolicyDecision(
            allowed=False,
            reason=f"{category} commands are disabled when REFINER_SOLVER_COMMAND_POLICY_MODE=strict",
            category=category,
            risk="blocked",
            command=cleaned,
        )

    risk = _risk_for_category(category)
    if category == "dependency_install":
        reason = "dependency installation allowed with medium risk"
    elif category == "verification":
        reason = "verification command allowed"
    elif category == "environment_setup":
        reason = "environment setup command allowed"
    elif category == "vcs_readonly":
        reason = "read-only git command allowed"
    else:
        reason = "simple command allowed"

    return CommandPolicyDecision(
        allowed=True,
        reason=reason,
        category=category,
        risk=risk,
        command=cleaned,
        argv=argv,
        env=env_overrides,
    )
