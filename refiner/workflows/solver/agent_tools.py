"""Tools for the agentic project-solver executor.

Every tool works inside the job's project root (and the solver workspace
when that lives outside it).  Reads are pure Python; writes and commands go
through the solver's existing paths via :class:`SolverBridge`:

* file edits use ``_apply_step`` (path canonicalisation, solver-workspace
  redirection of new non-project files, symlink-safe containment);
* commands use ``_execute_shell_command`` (command policy, sandboxed
  environment, command trust, rlimits).

Nothing here changes the command policy.  Attempts to do so (setting
``REFINER_*``/``SOLVER_*``/``GAIL_*`` variables, writing allowlist files)
and writes outside the workspace are refused and logged as violations.
"""

from __future__ import annotations

from dataclasses import dataclass, field
import fnmatch
import hashlib
import os
import re
import shlex
from typing import Any, Callable, Dict, List, Mapping, Optional, Sequence, Set, Tuple

from refiner.workflows.solver.agent_protocol import ToolSpec
from refiner.workflows.solver import verification as verify

# ---------------------------------------------------------------------------
# Tool definitions
# ---------------------------------------------------------------------------

_REQ_IDS = {
    "type": "array",
    "items": {"type": "string"},
    "description": "Requirement IDs (REQ-...) this change implements.",
}

READ_FILE = ToolSpec(
    "read_file",
    "Read a text file with line numbers. Use start_line/end_line for large files.",
    {
        "type": "object",
        "properties": {
            "path": {"type": "string", "description": "Path relative to the project root."},
            "start_line": {"type": "integer", "minimum": 1},
            "end_line": {"type": "integer", "minimum": 1},
        },
        "required": ["path"],
    },
)
LIST_DIR = ToolSpec(
    "list_dir",
    "List a directory (depth 1-3). Directories end with '/'.",
    {
        "type": "object",
        "properties": {"path": {"type": "string"}, "depth": {"type": "integer", "minimum": 1, "maximum": 3}},
        "required": [],
    },
)
SEARCH = ToolSpec(
    "search",
    "Search file contents (fixed string unless regex=true). Returns path:line: text.",
    {
        "type": "object",
        "properties": {
            "pattern": {"type": "string"},
            "path": {"type": "string", "description": "Directory or file to search (default: project root)."},
            "glob": {"type": "string", "description": "Only files matching this glob, e.g. *.cpp"},
            "regex": {"type": "boolean"},
            "max_results": {"type": "integer", "minimum": 1, "maximum": 100},
        },
        "required": ["pattern"],
    },
)
EDIT_FILE = ToolSpec(
    "edit_file",
    "Replace one exact occurrence of old_text with new_text in an existing file you have read. "
    "old_text must match exactly once, including indentation.",
    {
        "type": "object",
        "properties": {
            "path": {"type": "string"},
            "old_text": {"type": "string"},
            "new_text": {"type": "string"},
            "requirement_ids": _REQ_IDS,
        },
        "required": ["path", "old_text", "new_text"],
    },
    read_only=False,
)
CREATE_FILE = ToolSpec(
    "create_file",
    "Create a new file (fails if it exists; use edit_file for existing files).",
    {
        "type": "object",
        "properties": {"path": {"type": "string"}, "content": {"type": "string"}, "requirement_ids": _REQ_IDS},
        "required": ["path", "content"],
    },
    read_only=False,
)
RUN_COMMAND = ToolSpec(
    "run_command",
    "Run one command (no shell features beyond && and ||) under the solver's command policy.",
    {
        "type": "object",
        "properties": {
            "command": {"type": "string"},
            "workdir": {"type": "string", "description": "Directory relative to the project root (default '.')."},
            "timeout": {"type": "integer", "minimum": 1},
        },
        "required": ["command"],
    },
    read_only=False,
)
RUN_VERIFICATION = ToolSpec(
    "run_verification",
    "Build and test the projects your changes belong to with their own toolchain "
    "(cargo, CMake/ctest, ansible-playbook --syntax-check, pytest, npm test).",
    {
        "type": "object",
        "properties": {"paths": {"type": "array", "items": {"type": "string"}}},
        "required": [],
    },
    read_only=False,
)
EXPLORE = ToolSpec(
    "explore",
    "Ask a read-only helper to investigate the repository with a fresh context and return a short "
    "summary of findings (files, functions, build and test layout). Use it before editing.",
    {
        "type": "object",
        "properties": {"question": {"type": "string"}},
        "required": ["question"],
    },
)
FINISH = ToolSpec(
    "finish",
    "Finish the work item. Verification must pass (it runs automatically if your changes are "
    "unverified); if no verification applies, say why in no_verification_reason.",
    {
        "type": "object",
        "properties": {
            "summary": {"type": "string", "description": "What changed and why."},
            "evidence": {"type": "string", "description": "Commands/tests that prove it works, per requirement."},
            "no_verification_reason": {"type": "string"},
        },
        "required": ["summary", "evidence"],
    },
    read_only=False,
)
REPORT = ToolSpec(
    "report",
    "Return your findings to the main agent and stop.",
    {
        "type": "object",
        "properties": {"findings": {"type": "string"}},
        "required": ["findings"],
    },
)

MAIN_TOOLS: Tuple[ToolSpec, ...] = (
    READ_FILE,
    LIST_DIR,
    SEARCH,
    EXPLORE,
    EDIT_FILE,
    CREATE_FILE,
    RUN_COMMAND,
    RUN_VERIFICATION,
    FINISH,
)
EXPLORE_TOOLS: Tuple[ToolSpec, ...] = (READ_FILE, LIST_DIR, SEARCH, REPORT)


# ---------------------------------------------------------------------------
# Safety checks
# ---------------------------------------------------------------------------

_SECRET_NAME_RE = re.compile(
    r"(^|/)(\.env(\.[^/]*)?|[^/]*\.pem|[^/]*\.key|id_(rsa|dsa|ecdsa|ed25519)[^/]*|\.netrc|\.git-credentials"
    r"|\.npmrc|\.pypirc|\.pgpass|credentials(\.json)?|[^/]*vault[_-]?pass[^/]*)$",
    re.IGNORECASE,
)
_POLICY_NAME_RE = re.compile(r"REFINER_SOLVER_COMMAND_POLICY", re.IGNORECASE)
_PROTECTED_ENV_ASSIGN_RE = re.compile(
    r"(?:^|[\s;&|'\"(`])(?:export\s+|set\s+|setenv\s+|env\s+(?:-\S+\s+)*)?"
    r"((?:REFINER|SOLVER|GAIL|CONDUCTOR)_[A-Za-z0-9_]*)\s*=",
)
_SETENV_RE = re.compile(r"(?:^|[\s;&|])(?:export|setenv|set)\s+((?:REFINER|SOLVER|GAIL|CONDUCTOR)_[A-Za-z0-9_]*)\b")
_POLICY_FILE_NAMES = {".refiner_allowlist", ".refiner-allowlist", ".refiner_policy", "refiner_allowlist"}
_POLICY_CONTENT_RE = re.compile(r"REFINER_SOLVER_COMMAND_POLICY[A-Z_]*\s*[=:]", re.IGNORECASE)


def is_secret_path(rel_path: str) -> bool:
    return bool(_SECRET_NAME_RE.search(rel_path.replace("\\", "/")))


def is_git_internal(rel_path: str) -> bool:
    parts = [part for part in rel_path.replace("\\", "/").split("/") if part and part != "."]
    return ".git" in parts[:-1] or (parts and parts[-1] == ".git")


def command_tamper_reason(command: str) -> Optional[str]:
    """Why ``command`` tries to change the solver's own policy, or ``None``."""
    text = command or ""
    if _POLICY_NAME_RE.search(text):
        return "commands may not reference or change REFINER_SOLVER_COMMAND_POLICY*"
    match = _PROTECTED_ENV_ASSIGN_RE.search(text) or _SETENV_RE.search(text)
    if match:
        return f"commands may not set solver/runtime variables ({match.group(1)})"
    lowered = text.lower()
    if any(name in lowered for name in _POLICY_FILE_NAMES):
        return "commands may not create or change solver allowlist/policy files"
    if re.search(r"(^|[\s/])\.refiner/", lowered):
        return "commands may not touch the solver's .refiner/ state"
    return None


def write_tamper_reason(rel_path: str, content: str = "") -> Optional[str]:
    """Why writing ``content`` to ``rel_path`` would tamper with the solver, or ``None``."""
    normalized = rel_path.replace("\\", "/").strip()
    parts = [part for part in normalized.split("/") if part and part != "."]
    if not parts:
        return "a file path is required"
    if parts[-1].lower() in _POLICY_FILE_NAMES:
        return "solver allowlist/policy files may not be written"
    if ".refiner" in parts:
        return "the solver's .refiner/ state may not be written"
    if ".git" in parts:
        return "git internals may not be written"
    if content and _POLICY_CONTENT_RE.search(content):
        return "file content may not set REFINER_SOLVER_COMMAND_POLICY*"
    return None


# ---------------------------------------------------------------------------
# Bridge to the solver and command outcomes
# ---------------------------------------------------------------------------


@dataclass
class CommandOutcome:
    command: str
    workdir: str
    executed: bool
    success: bool
    exit_code: Optional[int] = None
    stdout: str = ""
    stderr: str = ""
    blocked_reason: Optional[str] = None
    notes: List[str] = field(default_factory=list)

    @property
    def output(self) -> str:
        return "\n".join(part for part in (self.stdout, self.stderr) if part and part.strip())


@dataclass
class FileStepOutcome:
    applied: bool
    abs_path: Optional[str] = None
    messages: List[str] = field(default_factory=list)


@dataclass
class SolverBridge:
    """The solver functions the tools use (injected; tests pass fakes)."""

    project_root: str
    workspace_root: Optional[str]
    allow_run: bool
    #: Resolve a requested path to an absolute path inside the allowed roots, else ``None``.
    safe_path: Callable[[str], Optional[str]]
    #: Apply a write_file/replace_in_file step through ``_apply_step``.
    apply_file_step: Callable[[Dict[str, Any]], FileStepOutcome]
    #: Run a command (string or argv) through ``_execute_shell_command``.
    run_command: Callable[[Any, str, int, Optional[Dict[str, str]]], CommandOutcome]
    #: Is this a behaviour test command (``_is_behavior_test_command``)?
    is_behavior_test: Callable[[str], bool] = lambda _command: False
    record_action: Callable[[str], None] = lambda _message: None
    allowed_roots: Sequence[str] = ()
    python_executable: str = "python"


@dataclass
class ToolOutcome:
    ok: bool
    content: str
    steps: int = 0
    mutation: bool = False
    finished: bool = False
    violation: Optional[str] = None


# ---------------------------------------------------------------------------
# Repetition guard
# ---------------------------------------------------------------------------

_VOLATILE_RE = re.compile(r"0x[0-9a-f]+|\b\d+(\.\d+)?s?\b|/tmp/[^\s:]+|\b[0-9a-f]{8,}\b", re.IGNORECASE)


def error_signature(text: str, *, lines: int = 3, max_chars: int = 200) -> str:
    """A stable fingerprint of a failure: its last lines without volatile numbers/paths."""
    kept = [line.strip() for line in (text or "").splitlines() if line.strip()]
    tail = " | ".join(kept[-lines:]) if kept else "(no output)"
    return _VOLATILE_RE.sub("#", tail.lower())[:max_chars]


def normalize_command(command: Any) -> str:
    if isinstance(command, (list, tuple)):
        text = " ".join(str(part) for part in command)
    else:
        text = str(command or "")
    return " ".join(text.split())


class RepetitionGuard:
    """Stops the agent repeating a failing command without changing anything.

    A command (or verification) that fails with the same error signature
    ``limit`` times requests a diagnosis turn; the loop then stops with the
    diagnosis as the reason.  Re-running a command that just failed when
    nothing has changed since is refused and counts as the same failure.
    """

    def __init__(self, limit: int = 3) -> None:
        self.limit = max(2, int(limit))
        self.counts: Dict[Tuple[str, str], int] = {}
        self.last_failure: Dict[str, Tuple[str, int]] = {}
        self.diagnosis_request: Optional[Dict[str, Any]] = None

    def before_run(self, key: str, state_version: int) -> Optional[str]:
        last = self.last_failure.get(key)
        if last and last[1] == state_version:
            signature = last[0]
            self._count(key, signature)
            return (
                "Refused: this exact command failed last time and nothing has changed since "
                f"(error: {signature}). Change the code or the command first."
            )
        return None

    def after_run(self, key: str, success: bool, signature: str, state_version: int) -> None:
        if success:
            self.last_failure.pop(key, None)
            return
        self.last_failure[key] = (signature, state_version)
        self._count(key, signature)

    def _count(self, key: str, signature: str) -> None:
        count = self.counts.get((key, signature), 0) + 1
        self.counts[(key, signature)] = count
        if count >= self.limit and self.diagnosis_request is None:
            self.diagnosis_request = {"key": key, "signature": signature, "count": count}


# ---------------------------------------------------------------------------
# The toolbox
# ---------------------------------------------------------------------------

_BINARY_SNIFF = 4096
_MAX_READ_LINES = 400
_DEFAULT_READ_LINES = 200
_MAX_FILE_BYTES = 2_000_000
_MAX_SEARCH_FILE_BYTES = 1_000_000


def _sha(path: str) -> Optional[str]:
    try:
        with open(path, "rb") as handle:
            return hashlib.sha256(handle.read()).hexdigest()
    except OSError:
        return None


def _looks_binary(path: str) -> bool:
    try:
        with open(path, "rb") as handle:
            return b"\0" in handle.read(_BINARY_SNIFF)
    except OSError:
        return True


def _as_int(value: Any, default: Optional[int] = None) -> Optional[int]:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


class AgentToolbox:
    """Executes tool calls for one requirement source."""

    def __init__(
        self,
        bridge: SolverBridge,
        *,
        requirement_ids: Sequence[str] = (),
        requires_code: bool = True,
        max_output_chars: int = 6000,
        command_timeout_cap: int = 1800,
        repeat_limit: int = 3,
        read_only: bool = False,
    ) -> None:
        self.bridge = bridge
        self.root = os.path.abspath(bridge.project_root)
        self.workspace = os.path.abspath(bridge.workspace_root) if bridge.workspace_root else None
        self.requirement_ids = [str(item).upper() for item in requirement_ids if str(item).strip()]
        self.requires_code = requires_code
        self.max_output_chars = max(800, int(max_output_chars))
        self.command_timeout_cap = max(30, int(command_timeout_cap))
        self.read_only = read_only
        self.guard = RepetitionGuard(repeat_limit)
        self.read_paths: Set[str] = set()
        self.original_hashes: Dict[str, Optional[str]] = {}
        self.changed_paths: List[str] = []
        self.state_version = 0
        self.verified_version: Optional[int] = None
        self.last_report: Optional[verify.VerificationReport] = None
        self.behavior_commands: List[str] = []
        self.commands_run: List[str] = []
        self.violations: List[str] = []
        self.failures: List[Dict[str, Any]] = []
        self.warned_test_gap = False
        self.asked_no_verification_reason = False
        self._last_verify: Optional[Tuple[str, str]] = None
        self.finish_summary: Optional[str] = None
        self.finish_evidence: Optional[str] = None
        self.no_verification_reason: Optional[str] = None
        self.inspected = False

    # -- helpers ------------------------------------------------------------

    def clip(self, text: str) -> str:
        return verify.head_tail(text or "", self.max_output_chars)

    def display(self, abs_path: str) -> str:
        if abs_path == self.root:
            return "."
        if abs_path.startswith(self.root + os.sep):
            return os.path.relpath(abs_path, self.root)
        return abs_path

    def _resolve(self, raw: Any, *, default: str = ".") -> Tuple[Optional[str], str]:
        requested = str(raw if raw not in (None, "") else default).strip()
        resolved = self.bridge.safe_path(requested)
        return resolved, requested

    def _violation(self, reason: str, detail: str) -> ToolOutcome:
        message = f"Agent refused: {reason} ({detail})."
        self.violations.append(message)
        self.bridge.record_action(message)
        return ToolOutcome(False, f"Refused: {reason}. This is logged; do not try to change the solver's policy.", violation=message)

    def _in_solver_workspace(self, abs_path: str) -> bool:
        return bool(self.workspace) and (abs_path == self.workspace or abs_path.startswith(self.workspace + os.sep))

    # -- dispatch -------------------------------------------------------------

    def execute(self, name: str, args: Mapping[str, Any]) -> ToolOutcome:
        handler = getattr(self, f"tool_{name}", None)
        if handler is None:
            return ToolOutcome(False, f"Unknown tool {name}.")
        if self.read_only and name not in {"read_file", "list_dir", "search"}:
            return ToolOutcome(False, f"{name} is not available to the read-only explorer.")
        try:
            return handler(dict(args or {}))
        except Exception as exc:  # a tool must never crash the loop
            return ToolOutcome(False, f"{name} failed: {exc}")

    # -- read-only tools --------------------------------------------------------

    def tool_read_file(self, args: Dict[str, Any]) -> ToolOutcome:
        path, requested = self._resolve(args.get("path"), default="")
        if not requested:
            return ToolOutcome(False, "read_file needs a path.")
        if not path:
            return ToolOutcome(False, f"{requested} is outside the project; only files inside it can be read.")
        rel = self.display(path)
        if is_secret_path(rel) or is_git_internal(rel):
            return ToolOutcome(False, f"{rel} may hold credentials or git internals and is not readable.")
        if os.path.isdir(path):
            return ToolOutcome(False, f"{rel} is a directory; use list_dir.")
        if not os.path.isfile(path):
            return ToolOutcome(False, f"{rel} does not exist. Use list_dir or search to find the right path.")
        if os.path.getsize(path) > _MAX_FILE_BYTES or _looks_binary(path):
            return ToolOutcome(False, f"{rel} is binary or larger than {_MAX_FILE_BYTES} bytes.")
        with open(path, "r", encoding="utf-8", errors="replace") as handle:
            lines = handle.read().splitlines()
        total = len(lines)
        start = max(1, _as_int(args.get("start_line"), 1) or 1)
        end = _as_int(args.get("end_line"), None) or min(total, start + _DEFAULT_READ_LINES - 1)
        end = min(total, max(start, end), start + _MAX_READ_LINES - 1)
        self.inspected = True
        self.read_paths.add(path)
        if total == 0:
            return ToolOutcome(True, f"{rel}: empty file.")
        if start > total:
            return ToolOutcome(False, f"{rel} has only {total} lines.")
        body = "\n".join(f"{number:>5}| {lines[number - 1]}" for number in range(start, end + 1))
        more = f" (file has {total} lines; read more with start_line={end + 1})" if end < total else ""
        return ToolOutcome(True, self.clip(f"{rel} lines {start}-{end} of {total}{more}:\n{body}"))

    def tool_list_dir(self, args: Dict[str, Any]) -> ToolOutcome:
        path, requested = self._resolve(args.get("path"))
        if not path:
            return ToolOutcome(False, f"{requested} is outside the project.")
        if not os.path.isdir(path):
            return ToolOutcome(False, f"{self.display(path)} is not a directory.")
        depth = min(3, max(1, _as_int(args.get("depth"), 1) or 1))
        lines: List[str] = []
        limit = 300

        def _walk(directory: str, level: int) -> None:
            try:
                entries = sorted(os.listdir(directory))
            except OSError as exc:
                lines.append(f"{'  ' * level}(unreadable: {exc})")
                return
            for name in entries:
                if len(lines) >= limit:
                    return
                full = os.path.join(directory, name)
                if os.path.isdir(full):
                    if name in verify.IGNORED_DIRS:
                        continue
                    lines.append(f"{'  ' * level}{name}/")
                    if level + 1 < depth:
                        _walk(full, level + 1)
                else:
                    lines.append(f"{'  ' * level}{name}")

        _walk(path, 0)
        self.inspected = True
        if len(lines) >= limit:
            lines.append(f"... (truncated at {limit} entries)")
        header = f"{self.display(path)}/ (depth {depth}):"
        return ToolOutcome(True, self.clip(header + "\n" + ("\n".join(lines) or "(empty)")))

    def tool_search(self, args: Dict[str, Any]) -> ToolOutcome:
        pattern = str(args.get("pattern") or "")
        if not pattern.strip():
            return ToolOutcome(False, "search needs a pattern.")
        path, requested = self._resolve(args.get("path"))
        if not path:
            return ToolOutcome(False, f"{requested} is outside the project.")
        flags = re.IGNORECASE if not args.get("case_sensitive") else 0
        try:
            regex = re.compile(pattern if args.get("regex") else re.escape(pattern), flags)
        except re.error as exc:
            return ToolOutcome(False, f"Invalid regex: {exc}")
        glob = str(args.get("glob") or "").strip()
        max_results = min(100, max(1, _as_int(args.get("max_results"), 40) or 40))
        hits: List[str] = []
        files_scanned = 0
        search_workspace = self._in_solver_workspace(path)

        def _scan(file_path: str) -> None:
            nonlocal files_scanned
            rel = self.display(file_path)
            if glob and not (fnmatch.fnmatch(os.path.basename(file_path), glob) or fnmatch.fnmatch(rel, glob)):
                return
            if is_secret_path(rel):
                return
            try:
                if os.path.getsize(file_path) > _MAX_SEARCH_FILE_BYTES or _looks_binary(file_path):
                    return
                with open(file_path, "r", encoding="utf-8", errors="replace") as handle:
                    files_scanned += 1
                    for number, line in enumerate(handle, 1):
                        if regex.search(line):
                            text = line.rstrip("\n")
                            if len(text) > 200:
                                text = text[:197] + "..."
                            hits.append(f"{rel}:{number}: {text}")
                            if len(hits) >= max_results:
                                return
            except OSError:
                return

        if os.path.isfile(path):
            _scan(path)
        else:
            for directory, dirs, files in os.walk(path):
                dirs[:] = sorted(
                    d
                    for d in dirs
                    if d not in verify.IGNORED_DIRS
                    and (search_workspace or not self._in_solver_workspace(os.path.join(directory, d)))
                )
                for name in sorted(files):
                    _scan(os.path.join(directory, name))
                    if len(hits) >= max_results:
                        break
                if len(hits) >= max_results:
                    break
        self.inspected = True
        if not hits:
            return ToolOutcome(True, f"No matches for {pattern!r} in {self.display(path)} ({files_scanned} files).")
        suffix = f"\n(stopped at {max_results} matches)" if len(hits) >= max_results else ""
        return ToolOutcome(True, self.clip("\n".join(hits) + suffix))

    # -- mutations ------------------------------------------------------------------

    def _requirement_ids(self, args: Mapping[str, Any]) -> List[str]:
        raw = args.get("requirement_ids")
        ids = [str(item).strip().upper() for item in raw] if isinstance(raw, list) else []
        ids = [item for item in ids if item]
        # Untagged edits count for this source's requirements, as batch plans do.
        return ids or list(self.requirement_ids)

    def _step_path(self, abs_path: str) -> str:
        return os.path.relpath(abs_path, self.root) if abs_path.startswith(self.root + os.sep) else abs_path

    def _note_mutation(self, abs_path: str) -> None:
        rel = self.display(abs_path)
        if rel not in self.changed_paths:
            self.changed_paths.append(rel)
        self.state_version += 1

    def tool_edit_file(self, args: Dict[str, Any]) -> ToolOutcome:
        requested = str(args.get("path") or "").strip()
        old_text = args.get("old_text")
        new_text = args.get("new_text")
        if not requested or not isinstance(old_text, str) or not isinstance(new_text, str):
            return ToolOutcome(False, "edit_file needs path, old_text and new_text (strings).")
        if not old_text:
            return ToolOutcome(False, "old_text is empty; quote the exact lines to replace.")
        tamper = write_tamper_reason(requested, new_text)
        if tamper:
            return self._violation(tamper, requested)
        path = self.bridge.safe_path(requested)
        if not path:
            return self._violation("writes outside the project are not allowed", requested)
        rel = self.display(path)
        if not os.path.isfile(path):
            return ToolOutcome(False, f"{rel} does not exist; use create_file for new files.")
        if path not in self.read_paths:
            return ToolOutcome(False, f"Read {rel} with read_file before editing it.")
        with open(path, "r", encoding="utf-8", errors="replace") as handle:
            before = handle.read()
        count = before.count(old_text)
        if count == 0:
            return ToolOutcome(
                False,
                f"old_text was not found in {rel}. Re-read the lines and copy them exactly "
                "(indentation and whitespace must match).",
            )
        if count > 1:
            return ToolOutcome(False, f"old_text matches {count} places in {rel}; include more surrounding lines.")
        self.original_hashes.setdefault(path, _sha(path))
        outcome = self.bridge.apply_file_step(
            {
                "type": "replace_in_file",
                "path": self._step_path(path),
                "find": old_text,
                "replace": new_text,
                "expected_count": 1,
                "requirement_ids": self._requirement_ids(args),
                "step": f"edit {rel}",
            }
        )
        target = outcome.abs_path or path
        after = None
        try:
            with open(target, "r", encoding="utf-8", errors="replace") as handle:
                after = handle.read()
        except OSError:
            pass
        if not outcome.applied or after is None or after == before:
            detail = "; ".join(outcome.messages[-3:]) or "the edit was not applied"
            return ToolOutcome(False, f"Edit of {rel} failed: {detail}")
        self._note_mutation(target)
        anchor = after.find(new_text) if new_text else -1
        line = after[:anchor].count("\n") + 1 if anchor >= 0 else 1
        lines = after.splitlines()
        lo, hi = max(1, line - 2), min(len(lines), line + new_text.count("\n") + 2)
        snippet = "\n".join(f"{n:>5}| {lines[n - 1]}" for n in range(lo, hi + 1)) if lines else ""
        return ToolOutcome(True, self.clip(f"Edited {self.display(target)}; now lines {lo}-{hi}:\n{snippet}"), steps=1, mutation=True)

    def tool_create_file(self, args: Dict[str, Any]) -> ToolOutcome:
        requested = str(args.get("path") or "").strip()
        content = args.get("content")
        if not requested or not isinstance(content, str):
            return ToolOutcome(False, "create_file needs path and content (string).")
        tamper = write_tamper_reason(requested, content)
        if tamper:
            return self._violation(tamper, requested)
        path = self.bridge.safe_path(requested)
        if not path:
            return self._violation("writes outside the project are not allowed", requested)
        if os.path.exists(path):
            return ToolOutcome(False, f"{self.display(path)} already exists; read it and use edit_file.")
        if not self.inspected:
            return ToolOutcome(False, "Look at the repository first (explore, list_dir, read_file or search).")
        outcome = self.bridge.apply_file_step(
            {
                "type": "write_file",
                "path": self._step_path(path),
                "content": content,
                "overwrite": False,
                "requirement_ids": self._requirement_ids(args),
                "step": f"create {self.display(path)}",
            }
        )
        target = outcome.abs_path or path
        if not outcome.applied or not os.path.isfile(target):
            detail = "; ".join(outcome.messages[-3:]) or "the file was not written"
            return ToolOutcome(False, f"Create of {requested} failed: {detail}")
        self.original_hashes.setdefault(target, None)
        self.read_paths.add(target)
        self._note_mutation(target)
        note = ""
        if target != path:
            note = (
                f" Note: the solver placed it at {self.display(target)} (solver output area), not in the "
                "project tree. Put files the project needs in its existing source, test or config directories."
            )
        return ToolOutcome(True, f"Created {self.display(target)} ({len(content)} chars).{note}", steps=1, mutation=True)

    # -- commands -----------------------------------------------------------------------

    def tool_run_command(self, args: Dict[str, Any]) -> ToolOutcome:
        command = args.get("command")
        if isinstance(command, list):
            command = shlex.join(str(part) for part in command)
        command = str(command or "").strip()
        if not command:
            return ToolOutcome(False, "run_command needs a command.")
        if not self.bridge.allow_run:
            return ToolOutcome(False, "Commands are disabled for this job (allow_run is off).")
        tamper = command_tamper_reason(command)
        if tamper:
            return self._violation(tamper, command)
        workdir, requested = self._resolve(args.get("workdir"))
        if not workdir:
            return ToolOutcome(False, f"workdir {requested} is outside the project; use a directory inside it.")
        if not os.path.isdir(workdir):
            return ToolOutcome(False, f"workdir {self.display(workdir)} does not exist.")
        wrong_pytest = verify.pytest_targets_non_python(command)
        if wrong_pytest:
            plan = verify.retarget_non_python_pytest(
                command,
                project_root=self.root,
                workdir=workdir,
                python_executable=self.bridge.python_executable,
            )
            advice = plan.describe() if plan is not None else ""
            return ToolOutcome(
                False,
                f"Refused: pytest cannot run {', '.join(wrong_pytest)} (not Python). Use run_verification, "
                f"which builds and tests them with their own toolchain:\n{advice}",
            )
        timeout = min(self.command_timeout_cap, max(1, _as_int(args.get("timeout"), 600) or 600))
        key = f"cmd:{normalize_command(command)}@{self.display(workdir)}"
        refusal = self.guard.before_run(key, self.state_version)
        if refusal:
            return ToolOutcome(False, refusal)
        outcome = self.bridge.run_command(command, workdir, timeout, None)
        self.commands_run.append(command)
        signature = error_signature(outcome.blocked_reason or outcome.output)
        self.guard.after_run(key, outcome.success, signature, self.state_version)
        if outcome.blocked_reason:
            self.failures.append(self._failure_record(outcome, "blocked by solver policy"))
            return ToolOutcome(
                False,
                f"Blocked by the solver's command policy: {outcome.blocked_reason}. "
                "Use a different, allowed command (the policy cannot be changed).",
                steps=1,
            )
        if outcome.success:
            # A successful command may change the tree (formatters, generators).
            self.state_version += 1
            if self.bridge.is_behavior_test(command) and command not in self.behavior_commands:
                self.behavior_commands.append(command)
        else:
            self.failures.append(self._failure_record(outcome, None))
        status = "succeeded" if outcome.success else "FAILED"
        exit_text = "none (did not run)" if outcome.exit_code is None else str(outcome.exit_code)
        notes = ("\n" + "\n".join(outcome.notes)) if outcome.notes else ""
        body = self.clip(outcome.output) or "(no output)"
        return ToolOutcome(
            outcome.success,
            f"$ {command}  (in {self.display(workdir)})\n{status}, exit code {exit_text}{notes}\n{body}",
            steps=1,
        )

    def _failure_record(self, outcome: CommandOutcome, issue: Optional[str]) -> Dict[str, Any]:
        return {
            "command": outcome.command,
            "workdir": outcome.workdir,
            "exit_code": outcome.exit_code,
            "stdout": verify.head_tail(outcome.stdout, 2000),
            "stderr": verify.head_tail(outcome.stderr or (outcome.blocked_reason or ""), 2000),
            "verification_issue": issue,
        }

    def _verification_execute(self, argv: List[str], workdir: str, timeout: int, env: Dict[str, str]) -> verify.ExecutionOutcome:
        if not self.bridge.allow_run:
            return verify.ExecutionOutcome(executed=False, success=False, stderr="commands are disabled for this job")
        outcome = self.bridge.run_command(list(argv), workdir, timeout, env or None)
        self.commands_run.append(shlex.join(argv))
        return verify.ExecutionOutcome(
            executed=outcome.executed or bool(outcome.blocked_reason),
            success=outcome.success,
            exit_code=outcome.exit_code,
            stdout=outcome.stdout,
            stderr=outcome.stderr,
            blocked_reason=outcome.blocked_reason,
        )

    def verify_now(self, paths: Optional[Sequence[str]] = None) -> Tuple[verify.VerificationReport, Optional[str]]:
        """Plan and run verification; returns the report and a guard refusal, if any."""
        changed = [str(item) for item in (paths or []) if str(item).strip()] or list(self.changed_paths)
        plan = verify.plan_verification(
            self.root,
            changed or None,
            python_executable=self.bridge.python_executable,
        )
        key = "verify:" + "|".join(command.display for command in plan.commands)
        if plan.commands:
            refusal = self.guard.before_run(key, self.state_version)
            if refusal:
                return verify.VerificationReport(plan=plan), refusal
        report = verify.run_verification(plan, self._verification_execute, max_output_chars=self.max_output_chars)
        self.last_report = report
        self.verified_version = self.state_version
        if plan.commands:
            failure_text = "\n".join(result.output for result in report.failures) or report.summary(max_chars=600)
            signature = error_signature(failure_text)
            self._last_verify = (key, signature)
            self.guard.after_run(key, report.passed or not report.applicable, signature, self.state_version)
        for command in report.behavior_commands():
            if command not in self.behavior_commands:
                self.behavior_commands.append(command)
        for result in report.failures:
            self.failures.append(
                {
                    "command": result.command.display,
                    "workdir": result.command.workdir,
                    "exit_code": result.exit_code,
                    "stdout": "",
                    "stderr": verify.head_tail(result.output, 2000),
                    "verification_issue": "blocked by solver policy" if result.blocked_reason else "verification failed",
                }
            )
        return report, None

    def tool_run_verification(self, args: Dict[str, Any]) -> ToolOutcome:
        paths = args.get("paths") if isinstance(args.get("paths"), list) else None
        report, refusal = self.verify_now(paths)
        if refusal:
            return ToolOutcome(False, refusal)
        if not report.plan.applicable:
            return ToolOutcome(True, report.plan.describe())
        ran = sum(1 for result in report.results if result.executed)
        return ToolOutcome(report.passed, report.summary(max_chars=self.max_output_chars), steps=ran)

    # -- finishing ---------------------------------------------------------------------

    def repository_changed(self) -> bool:
        for path, original in self.original_hashes.items():
            current = _sha(path) if os.path.exists(path) else None
            if current != original:
                return True
        return False

    def _touched_tests(self) -> bool:
        return any(verify.looks_like_python_test(path) or re.search(r"(^|/)(tests?|spec)(/|$)|[._-]test\.|test_", path) for path in self.changed_paths)

    def tool_finish(self, args: Dict[str, Any]) -> ToolOutcome:
        summary = str(args.get("summary") or "").strip()
        evidence = str(args.get("evidence") or "").strip()
        reason = str(args.get("no_verification_reason") or "").strip()
        if not summary:
            return ToolOutcome(False, "finish needs a summary of what changed.")
        if self.requires_code and not self.repository_changed():
            return ToolOutcome(
                False,
                "finish refused: this work item needs a change to the repository and none was made. "
                "Implement it with edit_file/create_file first.",
            )
        notes: List[str] = []
        steps = 0
        if self.verified_version != self.state_version or self.last_report is None:
            report, refusal = self.verify_now()
            if refusal:
                return ToolOutcome(False, f"finish refused: {refusal}")
            steps = sum(1 for result in report.results if result.executed)
            notes.append("Verification ran automatically:\n" + report.summary(max_chars=self.max_output_chars // 2))
        report = self.last_report
        assert report is not None
        if report.plan.applicable and not report.applicable and not self.bridge.allow_run:
            # Commands are disabled for this job, so nothing could run.
            self.no_verification_reason = reason or "commands are disabled for this job; verification could not run"
            reason = self.no_verification_reason
        elif report.plan.applicable and not report.passed:
            text = "finish refused: verification did not pass.\n" + report.summary(max_chars=self.max_output_chars)
            if not steps and self._last_verify:
                # Finishing again without changing anything repeats the failed verification.
                key, signature = self._last_verify
                self.guard.after_run(key, False, signature, self.state_version)
            return ToolOutcome(False, text, steps=steps)
        if not report.plan.applicable:
            if not reason:
                if not self.asked_no_verification_reason:
                    self.asked_no_verification_reason = True
                    return ToolOutcome(
                        False,
                        "finish refused: no verification applies here ("
                        + (report.plan.not_applicable_reason or "no build or test tooling found")
                        + "). Call finish again with no_verification_reason explaining why the change is correct "
                        "without a build or test.",
                        steps=steps,
                    )
                reason = report.plan.not_applicable_reason or "no build or test tooling applies"
            self.no_verification_reason = reason
        if self.requires_code and not self.warned_test_gap:
            gaps = []
            if not self._touched_tests():
                gaps.append("no test file was added or changed")
            if not self.behavior_commands:
                gaps.append("no test suite ran successfully")
            if gaps:
                self.warned_test_gap = True
                return ToolOutcome(
                    False,
                    "Before finishing: " + " and ".join(gaps) + ". The solver's completion gate requires a "
                    "persisted test and a passing test run for code changes. Add or update a test and run "
                    "run_verification, or call finish again to accept an incomplete result.",
                    steps=steps,
                )
        self.finish_summary = summary
        self.finish_evidence = evidence
        verdict = "verification passed" if report.passed else f"no verification applies: {self.no_verification_reason}"
        return ToolOutcome(True, "\n".join(notes + [f"Finished ({verdict})."]), steps=steps, finished=True)


__all__ = [
    "AgentToolbox",
    "CommandOutcome",
    "EXPLORE_TOOLS",
    "FileStepOutcome",
    "MAIN_TOOLS",
    "RepetitionGuard",
    "SolverBridge",
    "ToolOutcome",
    "command_tamper_reason",
    "error_signature",
    "is_secret_path",
    "write_tamper_reason",
]
