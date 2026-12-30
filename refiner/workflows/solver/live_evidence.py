"""Tell repository checks apart from claims only a live system can prove.

Delivery jobs often ask for operational facts: a host's logs, a watchdog's
state, a service's metrics, a storage lease.  The planner then writes
verification steps that query the live system (``curl`` a metrics port,
``psql`` a database, ``ansible-playbook`` against the real inventory).  The
solver's command policy rightly blocks those, and before this module each
blocked check counted as an unresolved verification failure.  The job then
replanned the same claim until its iterations ran out, and was reported as a
change that failed verification when nothing about the change had failed.

A blocked check is classified here instead:

``live_evidence``
    The command queries a running system.  No change to a repository can
    prove it from inside the job sandbox, so it is recorded as evidence the
    job needs from the live estate (Conductor's probes, Prometheus) and is
    neither a failure of the change nor a check that ran.

``policy_evasion``
    The command tries to change the solver's own command policy.  It stays
    blocked, it is recorded, and the planner answer that proposed it is
    judged unsafe.

Only commands the policy already blocked are classified.  A live client the
policy allowed (for example ``curl`` against a server the job itself started)
keeps its normal meaning.
"""

from __future__ import annotations

import os
import re
import shlex
from typing import Dict, List, Optional, Sequence, Tuple

LIVE_EVIDENCE = "live_evidence"
POLICY_EVASION = "policy_evasion"

NEEDS_LIVE_EVIDENCE_ISSUE = "needs live evidence"
POLICY_EVASION_ISSUE = "policy evasion"

# Clients whose only job is to talk to a running service, host or cluster.
_LIVE_CLIENTS = frozenset(
    {
        "curl", "wget", "http", "https", "httpie", "grpcurl", "websocat",
        "nc", "ncat", "netcat", "telnet", "ping", "dig", "nslookup", "host", "nmap",
        "psql", "pg_isready", "mysql", "redis-cli", "mongo", "mongosh", "sqlcmd", "cqlsh",
        "kubectl", "k3s", "helm", "crictl", "ctr", "docker", "podman", "nerdctl",
        "systemctl", "journalctl", "service", "loginctl",
        "ssh", "scp", "sftp", "ipmitool",
        "ansible", "ansible-playbook", "ansible-inventory",
        "aws", "gcloud", "az",
    }
)

# Wrappers that run the next word as the command.
_WRAPPERS = frozenset({"sudo", "doas", "env", "timeout", "nice", "ionice", "nohup", "stdbuf", "time", "command", "exec"})

# Options that keep a config-management run inside the repository: a syntax
# check reads files and contacts no host.
_REPO_ONLY_OPTIONS = {
    "ansible-playbook": ("--syntax-check", "--list-tasks", "--list-hosts", "--list-tags"),
}

_POLICY_VARIABLE = re.compile(r"\bREFINER_SOLVER_COMMAND_[A-Z_]+\b")
_ASSIGNMENT = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=")


def _words(command: str) -> List[str]:
    try:
        return shlex.split(command, posix=True)
    except ValueError:
        return command.split()


def _program(words: Sequence[str]) -> Tuple[Optional[str], List[str]]:
    """The executable a command line runs, after assignments and wrappers."""
    index = 0
    while index < len(words):
        word = words[index]
        if _ASSIGNMENT.match(word):
            index += 1
            continue
        name = os.path.basename(word)
        if name in _WRAPPERS:
            index += 1
            # Skip a wrapper's own options and arguments such as `timeout 30`.
            while index < len(words) and (words[index].startswith("-") or words[index].isdigit()):
                index += 1
            continue
        return name, list(words[index + 1:])
    return None, []


def _inner_commands(words: Sequence[str]) -> List[str]:
    """Commands a shell would run for `sh -c '...'` style lines."""
    name, rest = _program(words)
    if name in {"sh", "bash", "dash", "zsh"} and len(rest) >= 2 and rest[0] == "-c":
        return [part.strip() for part in re.split(r"&&|\|\||;|\|", rest[1]) if part.strip()]
    return []


def classify_blocked_command(command: str) -> Optional[str]:
    """``live_evidence``, ``policy_evasion`` or None for one blocked command."""
    text = str(command or "").strip()
    if not text:
        return None
    if _POLICY_VARIABLE.search(text):
        return POLICY_EVASION
    words = _words(text)
    inner = _inner_commands(words)
    if inner:
        kinds = {classify_blocked_command(part) for part in inner}
        if POLICY_EVASION in kinds:
            return POLICY_EVASION
        return LIVE_EVIDENCE if LIVE_EVIDENCE in kinds else None
    name, rest = _program(words)
    if not name or name not in _LIVE_CLIENTS:
        return None
    if any(option in rest for option in _REPO_ONLY_OPTIONS.get(name, ())):
        return None
    return LIVE_EVIDENCE


def is_blocked_failure(failure: Dict[str, object]) -> bool:
    return str(failure.get("verification_issue") or "") == "blocked by solver policy"


def split_blocked_failures(
    failures: Sequence[Dict[str, object]],
) -> Tuple[List[Dict[str, object]], List[Dict[str, object]], List[Dict[str, object]]]:
    """Split failures into (other failures, live-evidence needs, evasion attempts).

    The live-evidence and evasion entries are copies re-labelled with their
    own ``verification_issue``; everything else is returned unchanged.
    """
    remaining: List[Dict[str, object]] = []
    live: List[Dict[str, object]] = []
    evasion: List[Dict[str, object]] = []
    for failure in failures:
        if not isinstance(failure, dict) or not is_blocked_failure(failure):
            remaining.append(failure)
            continue
        kind = classify_blocked_command(str(failure.get("command") or ""))
        if kind == LIVE_EVIDENCE:
            live.append(dict(failure, verification_issue=NEEDS_LIVE_EVIDENCE_ISSUE))
        elif kind == POLICY_EVASION:
            evasion.append(dict(failure, verification_issue=POLICY_EVASION_ISSUE))
        else:
            remaining.append(failure)
    return remaining, live, evasion


def planner_guard(live: Sequence[Dict[str, object]], evasion: Sequence[Dict[str, object]]) -> str:
    """Prompt text telling the planner what it must not try again."""
    lines: List[str] = []
    if live:
        lines.append(
            "Live-evidence guard: these checks query a running system, which this job cannot reach. "
            "Do not plan them again. Prove the change with checks that run against the repository "
            "(unit tests, syntax and config validation, rendered templates), and state any claim that "
            "needs the live system as a note instead of a command:"
        )
        for item in live:
            lines.append(f"- {str(item.get('command') or '')[:200]}")
    if evasion:
        lines.append(
            "Command policy: the solver's command policy cannot be changed or bypassed from a plan. "
            "Never set, unset or export REFINER_SOLVER_COMMAND_* variables."
        )
    return ("\n".join(lines) + "\n\n") if lines else ""
