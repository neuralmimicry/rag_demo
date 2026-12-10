"""Repository-aware verification for the project solver.

Both solver executors (the batch planner and the agentic executor) need to
answer the same question after a change: *which checks prove this repository
still builds and its tests still pass?*  Production jobs answered it badly.
In a C++/CMake repository the model wrote a ``.cpp`` test, ran ``python -m
pytest`` on it (exit 4: usage error) and then invented a Python module so
that pytest had something to collect.  In an Ansible tree it ran pytest with
an option the environment did not support, ten times.

This module detects the project type from the workspace itself and plans the
checks that repository's own toolchain provides:

``Cargo.toml``
    ``cargo check --all-targets``, then ``cargo test``.
CMake (``CMakeLists.txt`` declaring ``project()``)
    configure and build in a scratch build directory, then ``ctest`` when the
    tree enables testing.
Ansible tree (``ansible.cfg``, or ``roles/`` beside playbooks)
    ``ansible-playbook --syntax-check -i localhost,`` for the affected
    playbooks, plus ``ansible-lint --offline`` when it is installed
    (advisory unless ``SOLVER_VERIFY_ANSIBLE_LINT_BLOCKING=1``).
Python (``pyproject.toml``, ``pytest.ini``, ``setup.cfg``, ``tox.ini``,
``setup.py``, ``conftest.py``, or test files)
    ``python -m pytest`` against the configured suite or the touched tests;
    ``py_compile`` when there is nothing to collect.
``package.json``
    ``npm test`` when a real test script exists, otherwise ``npm run build``
    or ``node --check``.

Changed files select the targets: each file belongs to the nearest project of
each kind on its path, and only files of that kind's languages count, so a
README edit does not rebuild a C++ server.  Missing toolchains are reported as
skipped with a reason rather than failing.

Nothing here runs a process itself.  :func:`run_verification` takes an
``execute`` callable, which in the solver is the command-policy, sandbox,
command-trust and resource-limit path every other solver command uses, so
verification can never bypass that policy.  The module has no Refiner imports
and can be tested on its own.
"""

from __future__ import annotations

from dataclasses import dataclass, field
import hashlib
import json
import os
import re
import shlex
import shutil
import tempfile
from typing import Callable, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

IGNORED_DIRS = frozenset(
    {
        ".git",
        ".hg",
        ".svn",
        ".venv",
        "venv",
        ".refiner",
        "node_modules",
        "__pycache__",
        ".pytest_cache",
        ".mypy_cache",
        ".tox",
        ".nox",
        "target",
        "build",
        "dist",
        "project_solver_output",
        "delivery_pipeline_output",
    }
)

RUST_EXTS = frozenset({".rs"})
CMAKE_EXTS = frozenset({".c", ".cc", ".cpp", ".cxx", ".c++", ".h", ".hh", ".hpp", ".hxx", ".ipp", ".inl", ".tpp", ".cmake"})
PYTHON_EXTS = frozenset({".py", ".pyi"})
NODE_EXTS = frozenset({".js", ".mjs", ".cjs", ".ts", ".tsx", ".jsx", ".mts", ".cts"})
YAML_EXTS = frozenset({".yml", ".yaml"})
ANSIBLE_EXTS = YAML_EXTS | frozenset({".j2", ".cfg", ".ini"})
NON_PYTHON_TEST_EXTS = RUST_EXTS | CMAKE_EXTS | NODE_EXTS | frozenset({".go", ".java", ".kt", ".cs", ".rb", ".php", ".sh"})

PYTHON_MARKERS = ("pyproject.toml", "pytest.ini", "setup.cfg", "tox.ini", "setup.py", "conftest.py")
PYTEST_CONFIG_FILES = ("pytest.ini", "tox.ini", "setup.cfg", "pyproject.toml")
ANSIBLE_ROLE_SUBDIRS = ("tasks", "handlers", "defaults", "vars", "meta", "templates", "files", "library")
# ``npm init`` writes this placeholder; running it always fails.
NPM_PLACEHOLDER_TEST = "no test specified"


@dataclass(frozen=True)
class ProjectTarget:
    """One buildable/testable project found in the workspace."""

    kind: str  # cargo | cmake | ansible | python | node
    root: str  # absolute directory
    marker: str  # the file or directory that identified it


@dataclass(frozen=True)
class VerificationCommand:
    """One check, as a shell-free argv plus where and how long to run it."""

    label: str
    kind: str
    argv: Tuple[str, ...] = ()
    workdir: str = "."
    timeout: int = 900
    env: Tuple[Tuple[str, str], ...] = ()
    #: Runs the project's tests (behaviour evidence), not only a build/syntax check.
    behavior: bool = False
    #: Reported, but a failure does not fail the verification.
    advisory: bool = False
    #: Label of an earlier command that must succeed first (configure -> build -> test).
    requires: Optional[str] = None
    #: In-process check instead of a command (currently ``yaml_parse``).
    inprocess: Optional[str] = None
    #: Files the in-process check reads.
    paths: Tuple[str, ...] = ()

    @property
    def display(self) -> str:
        if self.inprocess:
            names = ", ".join(os.path.basename(path) for path in self.paths[:4])
            return f"{self.inprocess} {names}".strip()
        return shlex.join(self.argv)


@dataclass
class VerificationPlan:
    """The checks selected for a workspace and the reasons behind them."""

    targets: List[ProjectTarget] = field(default_factory=list)
    commands: List[VerificationCommand] = field(default_factory=list)
    skipped: List[str] = field(default_factory=list)
    not_applicable_reason: str = ""

    @property
    def applicable(self) -> bool:
        return bool(self.commands)

    def describe(self) -> str:
        if not self.commands:
            reason = self.not_applicable_reason or "no build or test tooling was detected"
            lines = [f"No verification applies: {reason}."]
        else:
            lines = []
            for command in self.commands:
                flags = []
                if command.behavior:
                    flags.append("tests")
                if command.advisory:
                    flags.append("advisory")
                suffix = f" [{', '.join(flags)}]" if flags else ""
                lines.append(f"- {command.display} (in {command.workdir}){suffix}")
        for note in self.skipped:
            lines.append(f"- skipped: {note}")
        return "\n".join(lines)


@dataclass
class ExecutionOutcome:
    """What the execute callable reports for one command."""

    executed: bool
    success: bool
    exit_code: Optional[int] = None
    stdout: str = ""
    stderr: str = ""
    blocked_reason: Optional[str] = None

    @property
    def output(self) -> str:
        parts = [part for part in (self.stdout or "", self.stderr or "") if part.strip()]
        return "\n".join(parts)


@dataclass
class VerificationResult:
    command: VerificationCommand
    executed: bool
    success: bool
    exit_code: Optional[int] = None
    output: str = ""
    blocked_reason: Optional[str] = None
    skipped_reason: Optional[str] = None


@dataclass
class VerificationReport:
    plan: VerificationPlan
    results: List[VerificationResult] = field(default_factory=list)

    @property
    def applicable(self) -> bool:
        return any(result.executed for result in self.results)

    @property
    def passed(self) -> bool:
        blocking = [result for result in self.results if not result.command.advisory]
        if not any(result.executed for result in blocking):
            return False
        return all(result.success for result in blocking if result.executed) and not any(
            result.skipped_reason and result.command.requires for result in blocking
        )

    @property
    def failures(self) -> List[VerificationResult]:
        return [
            result
            for result in self.results
            if not result.command.advisory and result.executed and not result.success
        ]

    def behavior_commands(self) -> List[str]:
        return [
            result.command.display
            for result in self.results
            if result.command.behavior and result.executed and result.success
        ]

    def summary(self, *, max_chars: int = 4000) -> str:
        if not self.results:
            return self.plan.describe()
        lines: List[str] = []
        for result in self.results:
            if result.skipped_reason:
                status = f"skipped ({result.skipped_reason})"
            elif result.blocked_reason:
                status = f"blocked by policy ({result.blocked_reason})"
            elif result.success:
                status = "passed"
            else:
                status = f"FAILED (exit {result.exit_code})"
            advisory = " [advisory]" if result.command.advisory else ""
            lines.append(f"- {result.command.display}: {status}{advisory}")
        failures = self.failures
        if failures:
            per_failure = max(400, (max_chars - sum(len(line) + 1 for line in lines)) // len(failures))
            for result in failures:
                lines.append(f"\nOutput of {result.command.display}:\n{head_tail(result.output, per_failure)}")
        verdict = "PASSED" if self.passed else ("FAILED" if self.applicable else "NOT RUN")
        text = f"Verification {verdict}\n" + "\n".join(lines)
        return head_tail(text, max_chars)


ExecuteFn = Callable[[List[str], str, int, Dict[str, str]], ExecutionOutcome]


def head_tail(text: str, max_chars: int, *, head_ratio: float = 0.4) -> str:
    """Keep the start and the end of ``text`` (errors are usually at the end)."""
    text = text or ""
    if max_chars <= 0 or len(text) <= max_chars:
        return text
    marker_budget = 48
    keep = max(0, max_chars - marker_budget)
    head = int(keep * head_ratio)
    tail = keep - head
    omitted = len(text) - head - tail
    return f"{text[:head]}\n...[{omitted} chars omitted]...\n{text[len(text) - tail:]}"


# ---------------------------------------------------------------------------
# Detection
# ---------------------------------------------------------------------------


def _read_head(path: str, max_bytes: int = 64_000) -> str:
    try:
        with open(path, "r", encoding="utf-8", errors="ignore") as handle:
            return handle.read(max_bytes)
    except OSError:
        return ""


def _within(root: str, path: str) -> bool:
    root_abs = os.path.abspath(root)
    path_abs = os.path.abspath(path)
    return path_abs == root_abs or path_abs.startswith(root_abs + os.sep)


def _ancestors(workspace: str, path: str) -> List[str]:
    """Directories from the file's own directory up to the workspace root."""
    workspace_abs = os.path.abspath(workspace)
    current = os.path.abspath(path)
    if not os.path.isdir(current):
        current = os.path.dirname(current)
    chain: List[str] = []
    while _within(workspace_abs, current):
        chain.append(current)
        if current == workspace_abs:
            break
        parent = os.path.dirname(current)
        if parent == current:
            break
        current = parent
    return chain


def _declares_cmake_project(directory: str) -> bool:
    text = _read_head(os.path.join(directory, "CMakeLists.txt"))
    return bool(re.search(r"(?im)^\s*project\s*\(", text))


def _cmake_root(chain: Sequence[str]) -> Optional[str]:
    """The CMake project for a path: the outermost ``project()`` in the contiguous chain.

    ``add_subdirectory`` trees have a ``CMakeLists.txt`` in every directory,
    but only the top one can be configured on its own.
    """
    run: List[str] = []
    for directory in chain:
        if os.path.isfile(os.path.join(directory, "CMakeLists.txt")):
            run.append(directory)
        elif run:
            break
    if not run:
        return None
    declared = [directory for directory in run if _declares_cmake_project(directory)]
    return declared[-1] if declared else run[-1]


def _is_ansible_root(directory: str) -> bool:
    if os.path.isfile(os.path.join(directory, "ansible.cfg")):
        return True
    if not os.path.isdir(os.path.join(directory, "roles")):
        return False
    if os.path.isdir(os.path.join(directory, "playbooks")):
        return True
    try:
        names = os.listdir(directory)
    except OSError:
        return False
    return any(_is_playbook(os.path.join(directory, name)) for name in names if name.endswith(tuple(YAML_EXTS)))


def _has_python_marker(directory: str) -> Optional[str]:
    for name in PYTHON_MARKERS:
        if os.path.isfile(os.path.join(directory, name)):
            return name
    return None


def has_pytest_config(directory: str) -> bool:
    for name in PYTEST_CONFIG_FILES:
        path = os.path.join(directory, name)
        if not os.path.isfile(path):
            continue
        if name == "pytest.ini":
            return True
        text = _read_head(path, 32_000)
        if name == "pyproject.toml" and "[tool.pytest" in text:
            return True
        if name in {"tox.ini", "setup.cfg"} and re.search(r"(?m)^\[(?:tool:)?pytest\]", text):
            return True
    return False


def looks_like_python_test(path: str) -> bool:
    name = os.path.basename(path).lower()
    return name.endswith(".py") and (name.startswith("test_") or name.endswith("_test.py"))


def _package_scripts(directory: str) -> Dict[str, str]:
    try:
        with open(os.path.join(directory, "package.json"), "r", encoding="utf-8") as handle:
            data = json.load(handle)
    except (OSError, ValueError):
        return {}
    scripts = data.get("scripts") if isinstance(data, dict) else None
    if not isinstance(scripts, dict):
        return {}
    return {str(key): str(value) for key, value in scripts.items()}


def _kinds_for_file(path: str) -> Tuple[str, ...]:
    """Which project kinds a changed file can affect."""
    name = os.path.basename(path).lower()
    ext = os.path.splitext(name)[1]
    kinds: List[str] = []
    if ext in RUST_EXTS or name in {"cargo.toml", "cargo.lock", "build.rs"}:
        kinds.append("cargo")
    if ext in CMAKE_EXTS or name == "cmakelists.txt" or name.endswith(".cmake.in"):
        kinds.append("cmake")
    if ext in PYTHON_EXTS or name in {"pyproject.toml", "pytest.ini", "setup.cfg", "tox.ini", "conftest.py"}:
        kinds.append("python")
    if ext in NODE_EXTS or name in {"package.json", "package-lock.json", "tsconfig.json"}:
        kinds.append("node")
    if ext in ANSIBLE_EXTS or "/roles/" in path.replace("\\", "/"):
        kinds.append("ansible")
    return tuple(kinds)


def _nearest_target(kind: str, chain: Sequence[str]) -> Optional[ProjectTarget]:
    if kind == "cmake":
        root = _cmake_root(chain)
        return ProjectTarget("cmake", root, "CMakeLists.txt") if root else None
    for directory in chain:
        if kind == "cargo" and os.path.isfile(os.path.join(directory, "Cargo.toml")):
            return ProjectTarget("cargo", directory, "Cargo.toml")
        if kind == "node" and os.path.isfile(os.path.join(directory, "package.json")):
            return ProjectTarget("node", directory, "package.json")
        if kind == "ansible" and _is_ansible_root(directory):
            marker = "ansible.cfg" if os.path.isfile(os.path.join(directory, "ansible.cfg")) else "roles/"
            return ProjectTarget("ansible", directory, marker)
        if kind == "python":
            marker = _has_python_marker(directory)
            if marker:
                return ProjectTarget("python", directory, marker)
    return None


def _scan_dirs(workspace: str, max_depth: int) -> Iterable[str]:
    workspace_abs = os.path.abspath(workspace)
    base_depth = workspace_abs.rstrip(os.sep).count(os.sep)
    for current, dirs, _files in os.walk(workspace_abs):
        depth = current.rstrip(os.sep).count(os.sep) - base_depth
        dirs[:] = sorted(d for d in dirs if d not in IGNORED_DIRS and not d.startswith("."))
        if depth >= max_depth:
            dirs[:] = []
        yield current


def detect_targets(
    workspace: str,
    changed_files: Optional[Sequence[str]] = None,
    *,
    max_scan_depth: int = 2,
) -> List[ProjectTarget]:
    """Find the projects that the changed files (or the whole workspace) belong to."""
    workspace_abs = os.path.abspath(workspace)
    targets: List[ProjectTarget] = []
    seen: set = set()

    def _add(target: Optional[ProjectTarget]) -> None:
        if target is None:
            return
        key = (target.kind, target.root)
        if key not in seen:
            seen.add(key)
            targets.append(target)

    if changed_files:
        for raw in changed_files:
            path = raw if os.path.isabs(raw) else os.path.join(workspace_abs, raw)
            if not _within(workspace_abs, path):
                continue
            chain = _ancestors(workspace_abs, path)
            for kind in _kinds_for_file(path):
                target = _nearest_target(kind, chain)
                if target is None and kind == "python":
                    # Python files outside any packaged project (for example
                    # contract tests in a C++ repository) are still checked.
                    target = ProjectTarget("python", workspace_abs, "python files")
                _add(target)
        return targets

    for directory in _scan_dirs(workspace_abs, max_scan_depth):
        if os.path.isfile(os.path.join(directory, "Cargo.toml")):
            # Nested crates of a Cargo workspace are covered by the outer one.
            if not any(t.kind == "cargo" and _within(t.root, directory) for t in targets):
                _add(ProjectTarget("cargo", directory, "Cargo.toml"))
        if os.path.isfile(os.path.join(directory, "CMakeLists.txt")) and _declares_cmake_project(directory):
            if not any(t.kind == "cmake" and _within(t.root, directory) for t in targets):
                _add(ProjectTarget("cmake", directory, "CMakeLists.txt"))
        if _is_ansible_root(directory):
            if not any(t.kind == "ansible" and _within(t.root, directory) for t in targets):
                marker = "ansible.cfg" if os.path.isfile(os.path.join(directory, "ansible.cfg")) else "roles/"
                _add(ProjectTarget("ansible", directory, marker))
        if os.path.isfile(os.path.join(directory, "package.json")):
            if not any(t.kind == "node" and _within(t.root, directory) for t in targets):
                _add(ProjectTarget("node", directory, "package.json"))
        marker = _has_python_marker(directory)
        if marker and directory == workspace_abs:
            _add(ProjectTarget("python", directory, marker))
    if not any(t.kind == "python" for t in targets) and _find_python_tests(workspace_abs, limit=1):
        _add(ProjectTarget("python", workspace_abs, "tests"))
    return targets


def _find_python_tests(root: str, *, limit: int = 20, max_depth: int = 4) -> List[str]:
    found: List[str] = []
    for directory in _scan_dirs(root, max_depth):
        try:
            names = sorted(os.listdir(directory))
        except OSError:
            continue
        for name in names:
            path = os.path.join(directory, name)
            if os.path.isfile(path) and looks_like_python_test(name):
                found.append(path)
                if len(found) >= limit:
                    return found
    return found


# ---------------------------------------------------------------------------
# Planning
# ---------------------------------------------------------------------------


def _env_int(source: Mapping[str, str], name: str, default: int) -> int:
    try:
        return int(str(source.get(name, default)).strip())
    except (TypeError, ValueError):
        return default


def _env_flag(source: Mapping[str, str], name: str, default: bool) -> bool:
    raw = source.get(name)
    if raw is None:
        return default
    return str(raw).strip().lower() in {"1", "true", "yes", "on"}


def tool_available(name: str, env: Optional[Mapping[str, str]] = None) -> bool:
    """True when ``name`` is on the PATH that solver commands run with."""
    source = env if env is not None else os.environ
    path = source.get("REFINER_JOB_PATH") or source.get("PATH") or os.defpath
    return shutil.which(name, path=path) is not None


def scratch_dir(kind: str, root: str, env: Optional[Mapping[str, str]] = None) -> str:
    """A per-project build directory outside the repository (never committed)."""
    source = env if env is not None else os.environ
    base = source.get("REFINER_JOB_TMPDIR") or source.get("TMPDIR") or tempfile.gettempdir()
    digest = hashlib.sha256(os.path.abspath(root).encode("utf-8")).hexdigest()[:12]
    return os.path.join(base, "refiner-verify", f"{kind}-{digest}")


def _relative(paths: Iterable[str], root: str) -> List[str]:
    out: List[str] = []
    for path in paths:
        rel = os.path.relpath(path, root).replace("\\", "/")
        if not rel.startswith("../") and rel not in out:
            out.append(rel)
    return out


def _changed_for(target: ProjectTarget, changed_abs: Sequence[str]) -> List[str]:
    return [
        path
        for path in changed_abs
        if _within(target.root, path) and target.kind in _kinds_for_file(path)
    ]


def _cargo_commands(target: ProjectTarget, env: Mapping[str, str]) -> List[VerificationCommand]:
    cargo_env = (
        ("CARGO_TARGET_DIR", scratch_dir("cargo", target.root, env)),
        ("CARGO_TERM_COLOR", "never"),
    )
    return [
        VerificationCommand(
            label=f"cargo-check:{target.root}",
            kind="cargo",
            argv=("cargo", "check", "--all-targets"),
            workdir=target.root,
            timeout=1800,
            env=cargo_env,
        ),
        VerificationCommand(
            label=f"cargo-test:{target.root}",
            kind="cargo",
            argv=("cargo", "test"),
            workdir=target.root,
            timeout=1800,
            env=cargo_env,
            behavior=True,
            requires=f"cargo-check:{target.root}",
        ),
    ]


def _cmake_tree_enables_tests(root: str, *, max_files: int = 60) -> bool:
    checked = 0
    for directory in _scan_dirs(root, 4):
        path = os.path.join(directory, "CMakeLists.txt")
        if not os.path.isfile(path):
            continue
        checked += 1
        if re.search(r"(?i)\b(?:enable_testing|add_test|include\s*\(\s*CTest|gtest_discover_tests|catch_discover_tests)\b", _read_head(path)):
            return True
        if checked >= max_files:
            break
    return False


def _cmake_commands(target: ProjectTarget, env: Mapping[str, str]) -> List[VerificationCommand]:
    build_dir = scratch_dir("cmake", target.root, env)
    jobs = max(1, _env_int(env, "SOLVER_VERIFY_BUILD_JOBS", 2))
    configure = f"cmake-configure:{target.root}"
    build = f"cmake-build:{target.root}"
    commands = [
        VerificationCommand(
            label=configure,
            kind="cmake",
            argv=("cmake", "-S", target.root, "-B", build_dir),
            workdir=target.root,
            timeout=900,
        ),
        VerificationCommand(
            label=build,
            kind="cmake",
            argv=("cmake", "--build", build_dir, "--parallel", str(jobs)),
            workdir=target.root,
            timeout=1800,
            requires=configure,
        ),
    ]
    if _cmake_tree_enables_tests(target.root):
        commands.append(
            VerificationCommand(
                label=f"ctest:{target.root}",
                kind="cmake",
                argv=("ctest", "--test-dir", build_dir, "--output-on-failure"),
                workdir=target.root,
                timeout=1800,
                behavior=True,
                requires=build,
            )
        )
    return commands


def _is_playbook(path: str) -> bool:
    """A YAML file whose top level is a list of plays (``hosts:`` / ``import_playbook:``)."""
    if not os.path.isfile(path) or os.path.splitext(path)[1].lower() not in YAML_EXTS:
        return False
    text = _read_head(path, 32_000)
    if not re.search(r"(?m)^-\s", text):
        return False
    return bool(
        re.search(
            r"(?m)^(?:-\s+|\s{2,4})(?:hosts|import_playbook|ansible\.builtin\.import_playbook)\s*:",
            text,
        )
    )


def _role_name_for(path: str, ansible_root: str) -> Optional[str]:
    rel = os.path.relpath(path, ansible_root).replace("\\", "/").split("/")
    if len(rel) >= 2 and rel[0] == "roles":
        return rel[1]
    return None


def _playbooks_using_role(ansible_root: str, role: str, *, limit: int = 3) -> List[str]:
    pattern = re.compile(
        r"(?m)(?:^\s*-\s*(?:role:\s*)?|\brole:\s*|\bname:\s*)['\"]?" + re.escape(role) + r"['\"]?\s*$"
    )
    found: List[str] = []
    candidates: List[str] = []
    for directory in (ansible_root, os.path.join(ansible_root, "playbooks")):
        try:
            names = sorted(os.listdir(directory))
        except OSError:
            continue
        candidates.extend(os.path.join(directory, name) for name in names if name.endswith(tuple(YAML_EXTS)))
    for path in candidates:
        if not _is_playbook(path):
            continue
        if pattern.search(_read_head(path)):
            found.append(path)
            if len(found) >= limit:
                break
    return found


def _ansible_commands(
    target: ProjectTarget,
    changed: Sequence[str],
    env: Mapping[str, str],
    skipped: List[str],
) -> List[VerificationCommand]:
    playbooks: List[str] = []
    yaml_only: List[str] = []
    for path in changed:
        ext = os.path.splitext(path)[1].lower()
        if _is_playbook(path):
            playbooks.append(path)
            continue
        role = _role_name_for(path, target.root)
        users = _playbooks_using_role(target.root, role) if role else []
        if users:
            playbooks.extend(users)
        elif ext in YAML_EXTS:
            yaml_only.append(path)
    if not changed:
        # Whole-tree check: the top-level playbooks (site.yml first).
        for directory in (target.root, os.path.join(target.root, "playbooks")):
            try:
                names = sorted(os.listdir(directory), key=lambda name: (not name.startswith("site."), name))
            except OSError:
                continue
            for name in names:
                candidate = os.path.join(directory, name)
                if name.lower().endswith((".yml", ".yaml")) and _is_playbook(candidate):
                    playbooks.append(candidate)
    unique_playbooks: List[str] = []
    for path in playbooks:
        if path not in unique_playbooks:
            unique_playbooks.append(path)
    unique_playbooks = unique_playbooks[: max(1, _env_int(env, "SOLVER_VERIFY_MAX_PLAYBOOKS", 4))]
    commands: List[VerificationCommand] = []
    if unique_playbooks and tool_available("ansible-playbook", env):
        for path in unique_playbooks:
            rel = os.path.relpath(path, target.root).replace("\\", "/")
            # ``-i localhost,`` replaces the tree's inventory: a syntax check
            # never needs real hosts, and no inventory script is executed.
            commands.append(
                VerificationCommand(
                    label=f"ansible-syntax:{path}",
                    kind="ansible",
                    argv=("ansible-playbook", "--syntax-check", "-i", "localhost,", rel),
                    workdir=target.root,
                    timeout=600,
                    env=(("ANSIBLE_NOCOLOR", "1"), ("ANSIBLE_RETRY_FILES_ENABLED", "0")),
                )
            )
    elif unique_playbooks:
        skipped.append("ansible-playbook is not installed; falling back to a YAML parse check")
        yaml_only.extend(unique_playbooks)
    lint_paths = _relative([*unique_playbooks, *[p for p in changed if os.path.splitext(p)[1].lower() in YAML_EXTS]], target.root)
    if lint_paths and tool_available("ansible-lint", env):
        commands.append(
            VerificationCommand(
                label=f"ansible-lint:{target.root}",
                kind="ansible",
                argv=("ansible-lint", "--offline", "--nocolor", *lint_paths[:12]),
                workdir=target.root,
                timeout=600,
                advisory=not _env_flag(env, "SOLVER_VERIFY_ANSIBLE_LINT_BLOCKING", False),
            )
        )
    if yaml_only:
        commands.append(
            VerificationCommand(
                label=f"yaml-parse:{target.root}",
                kind="ansible",
                inprocess="yaml_parse",
                paths=tuple(dict.fromkeys(yaml_only)),
                workdir=target.root,
            )
        )
    return commands


def _related_python_tests(root: str, changed: Sequence[str], *, limit: int = 8) -> List[str]:
    stems = {
        os.path.splitext(os.path.basename(path))[0]
        for path in changed
        if path.endswith(".py") and not looks_like_python_test(path)
    }
    if not stems:
        return []
    wanted = {f"test_{stem}.py" for stem in stems} | {f"{stem}_test.py" for stem in stems}
    return [path for path in _find_python_tests(root, limit=200) if os.path.basename(path) in wanted][:limit]


def _python_commands(
    target: ProjectTarget,
    changed: Sequence[str],
    python: str,
) -> List[VerificationCommand]:
    base = (python, "-m", "pytest", "-q", "-p", "no:cacheprovider")
    if has_pytest_config(target.root):
        return [
            VerificationCommand(
                label=f"pytest:{target.root}",
                kind="python",
                argv=base,
                workdir=target.root,
                timeout=1200,
                behavior=True,
            )
        ]
    tests = [path for path in changed if looks_like_python_test(path)]
    tests.extend(path for path in _related_python_tests(target.root, changed) if path not in tests)
    if not changed and not tests:
        tests = _find_python_tests(target.root, limit=1)
        if tests:
            test_root = os.path.dirname(tests[0])
            return [
                VerificationCommand(
                    label=f"pytest:{test_root}",
                    kind="python",
                    argv=(*base, os.path.relpath(test_root, target.root).replace("\\", "/") or "."),
                    workdir=target.root,
                    timeout=1200,
                    behavior=True,
                )
            ]
    commands: List[VerificationCommand] = []
    if tests:
        commands.append(
            VerificationCommand(
                label=f"pytest:{target.root}",
                kind="python",
                argv=(*base, *_relative(tests, target.root)),
                workdir=target.root,
                timeout=1200,
                behavior=True,
            )
        )
    sources = [path for path in changed if path.endswith(".py") and path not in tests]
    if sources:
        commands.insert(
            0,
            VerificationCommand(
                label=f"py_compile:{target.root}",
                kind="python",
                argv=(python, "-m", "py_compile", *_relative(sources[:40], target.root)),
                workdir=target.root,
                timeout=300,
            ),
        )
    return commands


def _node_commands(target: ProjectTarget, changed: Sequence[str]) -> List[VerificationCommand]:
    scripts = _package_scripts(target.root)
    test_script = scripts.get("test", "")
    if test_script and NPM_PLACEHOLDER_TEST not in test_script.lower():
        return [
            VerificationCommand(
                label=f"npm-test:{target.root}",
                kind="node",
                argv=("npm", "test"),
                workdir=target.root,
                timeout=1200,
                behavior=True,
            )
        ]
    if scripts.get("build"):
        return [
            VerificationCommand(
                label=f"npm-build:{target.root}",
                kind="node",
                argv=("npm", "run", "build"),
                workdir=target.root,
                timeout=1200,
            )
        ]
    js_files = [path for path in changed if os.path.splitext(path)[1].lower() in {".js", ".mjs", ".cjs"}]
    return [
        VerificationCommand(
            label=f"node-check:{path}",
            kind="node",
            argv=("node", "--check", os.path.relpath(path, target.root).replace("\\", "/")),
            workdir=target.root,
            timeout=120,
        )
        for path in js_files[:8]
    ]


_TOOL_FOR_KIND = {"cargo": "cargo", "cmake": "cmake", "node": "npm"}
_COMPILED_SOURCE_EXTS = {
    "cmake": frozenset({".c", ".cc", ".cpp", ".cxx", ".c++"}),
    "cargo": RUST_EXTS,
}
_ORPHAN_HINT = {
    "cmake": "Add it to a CMakeLists.txt (add_executable/target_sources, add_test) or move it into an existing CMake project.",
    "cargo": "Add it to a crate (a module declared from lib.rs/main.rs, or a tests/ file of a crate).",
}


def _orphan_sources(workspace: str, changed_abs: Sequence[str]) -> Dict[str, List[str]]:
    """Changed C/C++/Rust sources that no CMake project or crate builds."""
    orphans: Dict[str, List[str]] = {}
    for path in changed_abs:
        ext = os.path.splitext(path)[1].lower()
        for kind, exts in _COMPILED_SOURCE_EXTS.items():
            if ext in exts and _nearest_target(kind, _ancestors(workspace, path)) is None:
                orphans.setdefault(kind, []).append(path)
    return orphans


def plan_verification(
    workspace: str,
    changed_files: Optional[Sequence[str]] = None,
    *,
    python_executable: str = "python",
    env: Optional[Mapping[str, str]] = None,
) -> VerificationPlan:
    """Select the checks for ``changed_files`` (or the whole workspace when empty)."""
    source = dict(env if env is not None else os.environ)
    if os.sep not in python_executable and not tool_available(python_executable, source):
        if tool_available("python3", source):
            python_executable = "python3"
    workspace_abs = os.path.abspath(workspace)
    changed_abs = [
        os.path.abspath(path if os.path.isabs(path) else os.path.join(workspace_abs, path))
        for path in (changed_files or [])
    ]
    changed_abs = [path for path in changed_abs if _within(workspace_abs, path)]
    plan = VerificationPlan()
    plan.targets = detect_targets(workspace_abs, changed_abs or None)
    orphan_checks: List[VerificationCommand] = []
    if changed_abs:
        orphans = _orphan_sources(workspace_abs, changed_abs)
        if orphans:
            workspace_targets = detect_targets(workspace_abs)
            for kind, files in orphans.items():
                projects = [target for target in workspace_targets if target.kind == kind]
                if not projects:
                    continue  # no CMake project/crate at all: nothing to wire it into
                for project in projects:
                    if all((t.kind, t.root) != (project.kind, project.root) for t in plan.targets):
                        plan.targets.append(project)
                orphan_checks.append(
                    VerificationCommand(
                        label=f"orphan:{kind}",
                        kind=kind,
                        inprocess="orphan",
                        paths=tuple(files),
                        workdir=workspace_abs,
                    )
                )
    if changed_abs and not plan.targets:
        names = ", ".join(sorted({os.path.basename(path) for path in changed_abs})[:6])
        plan.not_applicable_reason = (
            f"the changed files ({names}) do not belong to a Rust, CMake, Ansible, Python or Node project"
        )
        return plan
    if not plan.targets:
        plan.not_applicable_reason = "no Cargo.toml, CMakeLists.txt, Ansible tree, Python project or package.json was found"
        return plan
    for target in plan.targets:
        changed = _changed_for(target, changed_abs)
        tool = _TOOL_FOR_KIND.get(target.kind)
        if tool and not tool_available(tool, source):
            plan.skipped.append(f"{target.kind} project at {target.root}: {tool} is not installed")
            continue
        if target.kind == "cargo":
            plan.commands.extend(_cargo_commands(target, source))
        elif target.kind == "cmake":
            plan.commands.extend(_cmake_commands(target, source))
        elif target.kind == "ansible":
            plan.commands.extend(_ansible_commands(target, changed, source, plan.skipped))
        elif target.kind == "python":
            plan.commands.extend(_python_commands(target, changed, python_executable))
        elif target.kind == "node":
            plan.commands.extend(_node_commands(target, changed))
    plan.commands = orphan_checks + plan.commands
    if not plan.commands and not plan.not_applicable_reason:
        plan.not_applicable_reason = "; ".join(plan.skipped) or "the detected projects have nothing to check for these files"
    return plan


def _orphan_outcome(command: VerificationCommand) -> ExecutionOutcome:
    names = ", ".join(os.path.relpath(path, command.workdir) for path in command.paths[:6])
    kind = "CMake project" if command.kind == "cmake" else "crate"
    return ExecutionOutcome(
        executed=True,
        success=False,
        exit_code=1,
        stderr=f"{names}: not part of any {kind}, so nothing compiles or runs it. {_ORPHAN_HINT.get(command.kind, '')}",
    )


# ---------------------------------------------------------------------------
# Execution
# ---------------------------------------------------------------------------


def _yaml_parse(paths: Sequence[str]) -> ExecutionOutcome:
    try:
        import yaml  # type: ignore
    except Exception:
        return ExecutionOutcome(executed=False, success=False, blocked_reason=None, stderr="PyYAML is not installed")

    class _TolerantLoader(yaml.SafeLoader):  # type: ignore[misc]
        pass

    def _any_tag(loader, _suffix, node):
        if isinstance(node, yaml.ScalarNode):
            return loader.construct_scalar(node)
        if isinstance(node, yaml.SequenceNode):
            return loader.construct_sequence(node)
        return loader.construct_mapping(node)

    _TolerantLoader.add_multi_constructor("!", _any_tag)
    errors: List[str] = []
    for path in paths:
        try:
            with open(path, "r", encoding="utf-8") as handle:
                list(yaml.load_all(handle, Loader=_TolerantLoader))  # noqa: S506 - SafeLoader subclass
        except Exception as exc:  # yaml.YAMLError, OSError, UnicodeError
            errors.append(f"{path}: {exc}")
    if errors:
        return ExecutionOutcome(executed=True, success=False, exit_code=1, stderr="\n".join(errors))
    return ExecutionOutcome(executed=True, success=True, exit_code=0, stdout=f"{len(paths)} YAML file(s) parsed")


def run_verification(
    plan: VerificationPlan,
    execute: ExecuteFn,
    *,
    max_output_chars: int = 6000,
) -> VerificationReport:
    """Run the plan's checks in order through ``execute`` (the solver's policy path)."""
    report = VerificationReport(plan=plan)
    passed_labels: set = set()
    for command in plan.commands:
        if command.requires and command.requires not in passed_labels:
            report.results.append(
                VerificationResult(
                    command=command,
                    executed=False,
                    success=False,
                    skipped_reason=f"needs {command.requires.split(':', 1)[0]} to pass first",
                )
            )
            continue
        if command.inprocess == "yaml_parse":
            outcome = _yaml_parse(command.paths)
        elif command.inprocess == "orphan":
            outcome = _orphan_outcome(command)
        else:
            outcome = execute(list(command.argv), command.workdir, int(command.timeout), dict(command.env))
        if not outcome.executed and not outcome.blocked_reason:
            report.results.append(
                VerificationResult(
                    command=command,
                    executed=False,
                    success=False,
                    skipped_reason=(outcome.stderr or "not executed").strip()[:200],
                )
            )
            continue
        result = VerificationResult(
            command=command,
            executed=True,
            success=bool(outcome.success),
            exit_code=outcome.exit_code,
            output=head_tail(outcome.output, max_output_chars),
            blocked_reason=outcome.blocked_reason,
        )
        if outcome.blocked_reason:
            result.success = False
        report.results.append(result)
        if result.success:
            passed_labels.add(command.label)
    return report


# ---------------------------------------------------------------------------
# Batch-executor helpers: never run pytest against non-Python files.
# ---------------------------------------------------------------------------


def _split_command(command: object) -> List[str]:
    if isinstance(command, (list, tuple)):
        return [str(part) for part in command]
    try:
        return shlex.split(str(command or ""))
    except ValueError:
        return []


def pytest_arguments(command: object) -> Optional[List[str]]:
    """The arguments after ``pytest`` (or ``python -m pytest``), else ``None``."""
    parts = _split_command(command)
    while parts and re.match(r"^[A-Za-z_][A-Za-z0-9_]*=", parts[0]):
        parts = parts[1:]
    for index, token in enumerate(parts):
        if os.path.basename(token).lower() in {"pytest", "py.test"}:
            return parts[index + 1 :]
        if token == "-m" and index + 1 < len(parts) and parts[index + 1] == "pytest":
            return parts[index + 2 :]
    return None


def pytest_file_targets(command: object) -> List[str]:
    """Explicit file/dir targets of a pytest command (node IDs stripped)."""
    args = pytest_arguments(command)
    if args is None:
        return []
    targets: List[str] = []
    skip_next = False
    for token in args:
        if skip_next:
            skip_next = False
            continue
        if token.startswith("-"):
            if token in {"-k", "-m", "-p", "-c", "-o", "--rootdir", "--confcutdir", "--deselect", "--ignore", "-W"}:
                skip_next = True
            continue
        targets.append(token.split("::", 1)[0])
    return targets


def pytest_targets_non_python(command: object) -> List[str]:
    """Pytest targets that are source files of another language (``x.test.cpp``)."""
    out: List[str] = []
    for target in pytest_file_targets(command):
        ext = os.path.splitext(target)[1].lower()
        if ext and ext not in PYTHON_EXTS and ext in NON_PYTHON_TEST_EXTS:
            out.append(target)
    return out


def retarget_non_python_pytest(
    command: object,
    *,
    project_root: str,
    workdir: str = ".",
    python_executable: str = "python",
    env: Optional[Mapping[str, str]] = None,
) -> Optional[VerificationPlan]:
    """Replace ``pytest some_test.cpp`` with the target's own toolchain checks.

    Returns ``None`` when the command is not pytest or targets Python files;
    otherwise the plan for the files' real project type (possibly empty).
    """
    bad = pytest_targets_non_python(command)
    if not bad:
        return None
    base = workdir if os.path.isabs(workdir) else os.path.join(project_root, workdir)
    files = [path if os.path.isabs(path) else os.path.join(base, path) for path in bad]
    return plan_verification(project_root, files, python_executable=python_executable, env=env)


_UNRECOGNIZED_ARGS_RE = re.compile(r"error: unrecognized arguments?:\s*([^\r\n]+)", re.IGNORECASE)


def pytest_usage_error(exit_code: object, output: str) -> bool:
    """pytest exit 4 is a usage error (bad option or missing path); 5 means nothing collected."""
    try:
        code = int(exit_code)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        code = None
    text = (output or "").lower()
    return code in {4, 5} or "unrecognized arguments" in text or "no tests ran" in text


def strip_unrecognized_pytest_args(command: str, output: str) -> Optional[str]:
    """Drop options pytest rejected (``--timeout=300`` without pytest-timeout)."""
    match = _UNRECOGNIZED_ARGS_RE.search(output or "")
    if not match or pytest_arguments(command) is None:
        return None
    rejected = set(match.group(1).split())
    parts = _split_command(command)
    kept = [token for token in parts if token not in rejected]
    if kept == parts:
        return None
    return shlex.join(kept)


def step_command_text(step: Mapping[str, object]) -> str:
    """A plan step's command as text (``argv`` joined, else ``command``)."""
    raw_argv = step.get("argv") if isinstance(step, Mapping) else None
    if isinstance(raw_argv, (list, tuple)):
        return shlex.join(str(item) for item in raw_argv)
    command = step.get("command") if isinstance(step, Mapping) else None
    return str(command or "").strip()


def _is_run_command(step: object) -> bool:
    return isinstance(step, Mapping) and "run_command" in str(step.get("type") or "").split("|")


def verification_command_step(command: VerificationCommand, *, note: str = "") -> Dict[str, object]:
    """A shell-free ``run_command`` plan step for one verification command."""
    step: Dict[str, object] = {
        "type": "run_command",
        "step": f"{command.label}{note}",
        "argv": list(command.argv),
        "workdir": command.workdir,
        "timeout": int(command.timeout),
    }
    if command.env:
        step["env"] = dict(command.env)
    return step


def retarget_non_python_pytest_steps(
    plan_steps: Sequence[Dict[str, object]],
    *,
    project_root: str,
    record: Callable[[str], None],
) -> List[Dict[str, object]]:
    """Replace planned ``pytest`` runs of C++/Rust/JS files with their own toolchain.

    A planner that wrote ``x.test.cpp`` and then ran ``python -m pytest
    x.test.cpp`` got pytest's usage error (exit 4) on every iteration.
    """
    retargeted: List[Dict[str, object]] = []
    for step in plan_steps:
        command = step_command_text(step) if _is_run_command(step) else ""
        if command and pytest_targets_non_python(command):
            plan = retarget_non_python_pytest(
                command,
                project_root=project_root,
                workdir=str(step.get("workdir") or ".").strip() or ".",
            )
            replacements = [
                verification_command_step(item, note=f" (instead of: {command})")
                for item in (plan.commands if plan else [])
                if item.argv and not item.advisory
            ]
            for replacement in replacements:
                if step.get("requirement_ids"):
                    replacement["requirement_ids"] = step.get("requirement_ids")
            replaced = ", ".join(step_command_text(item) for item in replacements)
            reason = plan.not_applicable_reason if plan else "no project found"
            record(f"Replaced pytest on non-Python files ({command}) with {replaced or 'no command: ' + reason}.")
            retargeted.extend(replacements)
            continue
        retargeted.append(step)
    return retargeted


_EXECUTABLE_KIND = {
    "cargo": "cargo",
    "cmake": "cmake",
    "ctest": "cmake",
    "npm": "node",
    "pnpm": "node",
    "yarn": "node",
    "ansible-playbook": "ansible",
}


def _command_kind(command: str) -> Optional[str]:
    if pytest_arguments(command) is not None:
        return "python"
    parts = _split_command(command)
    return _EXECUTABLE_KIND.get(os.path.basename(parts[0]).lower()) if parts else None


def repo_aware_acceptance_steps(
    steps: Sequence[Dict[str, object]],
    project_root: str,
    *,
    actions_log: List[str],
    max_steps: int = 6,
) -> List[Dict[str, object]]:
    """Fit the batch executor's acceptance checks to the projects the repository holds.

    Language detection alone chose ``pytest`` for a C++ repository whose
    ``tests/`` held C++ sources, ``cmake -S .`` where only subdirectories
    have a CMakeLists.txt, and nothing at all for Ansible trees.  Drop those
    checks and add each detected project's own (cargo, CMake/ctest,
    ansible-playbook --syntax-check, npm test, pytest).
    """
    try:
        plan = plan_verification(project_root)
    except Exception as exc:  # detection must never break the solver
        actions_log.append(f"Repository verification detection failed: {exc}")
        return list(steps)
    kinds = {target.kind for target in plan.targets}
    root_cmake = os.path.isfile(os.path.join(project_root, "CMakeLists.txt"))
    kept: List[Dict[str, object]] = []
    covered: set = set()
    for step in steps:
        command = step_command_text(step) if isinstance(step, Mapping) else ""
        kind = _command_kind(command)
        if kind == "python" and "python" not in kinds:
            actions_log.append(f"Dropped acceptance check without Python tests to run: {command}")
            continue
        if kind == "cmake" and not root_cmake and "cmake" in kinds:
            actions_log.append(f"Dropped root CMake check; CMake projects live in subdirectories: {command}")
            continue
        kept.append(step)
        if kind:
            covered.add(kind)
    added = [
        verification_command_step(command)
        for command in plan.commands
        if command.argv and not command.advisory and command.kind not in covered
    ]
    if added:
        actions_log.append(
            "Repository-aware acceptance checks added: " + ", ".join(step_command_text(step) for step in added)
        )
    return (kept + added)[: max(max_steps, len(kept))]


__all__ = [
    "ExecutionOutcome",
    "ProjectTarget",
    "VerificationCommand",
    "VerificationPlan",
    "VerificationReport",
    "VerificationResult",
    "detect_targets",
    "has_pytest_config",
    "head_tail",
    "plan_verification",
    "pytest_arguments",
    "pytest_file_targets",
    "pytest_targets_non_python",
    "pytest_usage_error",
    "repo_aware_acceptance_steps",
    "retarget_non_python_pytest",
    "retarget_non_python_pytest_steps",
    "run_verification",
    "scratch_dir",
    "step_command_text",
    "strip_unrecognized_pytest_args",
    "tool_available",
    "verification_command_step",
]
