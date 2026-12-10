"""Agentic executor for the project solver (``SOLVER_EXECUTOR=agent``).

The batch executor asks the model for a JSON plan of up to 120 steps, runs
it, and re-plans from truncated feedback.  This executor runs an
observe-act loop instead: every turn the model calls one or a few tools
(read, search, edit, run, verify), sees the results, and decides the next
step, until it calls ``finish`` and the finish gates pass.

* All model calls go through the solver's provider (Gail when enabled).
  Native tool calls are used when Gail advertises them for the routed
  model; otherwise a JSON action protocol in plain text
  (:mod:`agent_protocol`).
* Context is sized from the routed model's window
  (``GailProvider.get_context_window``).  The work item, its acceptance
  criteria and the repository map are pinned at the top and never trimmed;
  tool output is clipped head+tail; older turns are compacted into a
  running summary near the budget.
* Guards: a turn limit; a command (or verification) that fails three times
  with the same error forces one diagnosis turn and then stops with that
  diagnosis as the reason; attempts to change the command policy or to
  write outside the workspace are refused, logged, and stop the run when
  repeated; unparseable replies stop the run when repeated.
* ``explore`` runs a read-only sub-agent with a fresh context that returns
  a bounded summary.  The loop runs it once before the first turn.
* ``finish`` passes only with verification passing (or, when none applies,
  a stated reason) and, for code work items, a non-empty change.

The result feeds the solver's own plan history, applied steps, unresolved
failures, behaviour-test evidence and completion summary, so the report,
resume logic and the commit/push flow are unchanged.
"""

from __future__ import annotations

from dataclasses import dataclass, field
import logging
import os
import shlex
import time
import uuid
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

from refiner.workflows.solver import agent_protocol as proto
from refiner.workflows.solver import verification as verify
from refiner.workflows.solver.agent_tools import (
    EXPLORE_TOOLS,
    MAIN_TOOLS,
    AgentToolbox,
    CommandOutcome,
    FileStepOutcome,
    SolverBridge,
    ToolOutcome,
)

logger = logging.getLogger(__name__)

EXECUTOR_ENV = "SOLVER_EXECUTOR"


def solver_executor_mode() -> str:
    """``agent`` when ``SOLVER_EXECUTOR=agent``; ``batch`` (the default) otherwise."""
    value = str(os.getenv(EXECUTOR_ENV) or "").strip().lower()
    return "agent" if value == "agent" else "batch"


def _env_int(name: str, default: int, *, minimum: int = 0) -> int:
    try:
        value = int(str(os.getenv(name, default)).strip())
    except (TypeError, ValueError):
        return default
    return max(minimum, value)


def _env_flag(name: str, default: bool) -> bool:
    raw = os.getenv(name)
    if raw is None:
        return default
    return str(raw).strip().lower() not in {"0", "false", "no", "off"}


@dataclass
class AgentConfig:
    max_turns: int = 40
    explore_max_turns: int = 12
    initial_explore: bool = True
    repeat_limit: int = 3
    max_violations: int = 3
    max_protocol_errors: int = 3
    max_provider_retries: int = 2
    max_actions_per_turn: int = 4
    protocol: str = "auto"
    chars_per_token: int = 3
    command_timeout_cap: int = 1800
    context_window: Optional[int] = None
    findings_max_chars: int = 1500

    @classmethod
    def from_env(cls) -> "AgentConfig":
        protocol = str(os.getenv("SOLVER_AGENT_TOOL_PROTOCOL") or "auto").strip().lower()
        if protocol not in {"auto", "json", "native"}:
            protocol = "auto"
        window = _env_int("SOLVER_AGENT_CONTEXT_WINDOW", 0)
        return cls(
            max_turns=_env_int("SOLVER_AGENT_MAX_TURNS", 40, minimum=1),
            explore_max_turns=_env_int("SOLVER_AGENT_EXPLORE_MAX_TURNS", 12, minimum=1),
            initial_explore=_env_flag("SOLVER_AGENT_INITIAL_EXPLORE", True),
            repeat_limit=_env_int("SOLVER_AGENT_REPEAT_LIMIT", 3, minimum=2),
            max_violations=_env_int("SOLVER_AGENT_MAX_VIOLATIONS", 3, minimum=1),
            max_protocol_errors=_env_int("SOLVER_AGENT_MAX_PROTOCOL_ERRORS", 3, minimum=1),
            max_actions_per_turn=_env_int("SOLVER_AGENT_MAX_ACTIONS_PER_TURN", 4, minimum=1),
            protocol=protocol,
            chars_per_token=_env_int("SOLVER_AGENT_CHARS_PER_TOKEN", 3, minimum=1),
            command_timeout_cap=_env_int("SOLVER_AGENT_COMMAND_TIMEOUT_SECONDS", 1800, minimum=30),
            context_window=window or None,
            findings_max_chars=_env_int("SOLVER_AGENT_EXPLORE_FINDINGS_CHARS", 1500, minimum=300),
        )


# ---------------------------------------------------------------------------
# Context budget
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class ContextBudget:
    window_tokens: int
    output_tokens: int
    input_chars: int
    pinned_chars: int
    tool_output_chars: int
    compact_trigger_chars: int
    compact_target_chars: int


def context_budget(window_tokens: int, *, chars_per_token: int = 3, output_cap: Optional[int] = None) -> ContextBudget:
    """Split one context window between output, pinned briefing, history and tool output.

    Uses the same conservative estimate as Gail (3 characters per token,
    1,024-token template margin plus 128 tokens of headroom), so the prompt
    never triggers Gail's middle-truncation.
    """
    window = max(2048, int(window_tokens))
    output = min(8192, max(1024, int(window * 0.25)))
    if output_cap:
        output = max(512, min(output, int(output_cap)))
    margin = min(1024, window // 4) + 128
    input_tokens = max(512, window - output - margin)
    input_chars = input_tokens * max(1, chars_per_token)
    return ContextBudget(
        window_tokens=window,
        output_tokens=output,
        input_chars=input_chars,
        pinned_chars=int(input_chars * 0.45),
        tool_output_chars=min(16_000, max(1200, int(input_chars * 0.12))),
        compact_trigger_chars=int(input_chars * 0.80),
        compact_target_chars=int(input_chars * 0.55),
    )


def provider_context_window(provider: Any, override: Optional[int] = None) -> int:
    if override:
        return int(override)
    getter = getattr(provider, "get_context_window", None)
    if callable(getter):
        try:
            value = int(getter())
            if value > 0:
                return value
        except Exception:
            logger.debug("Provider context window lookup failed", exc_info=True)
    return 16_384


# ---------------------------------------------------------------------------
# Briefing
# ---------------------------------------------------------------------------

SYSTEM_PROMPT = (
    "You are a careful senior engineer working inside a real repository through tools. "
    "You change the repository itself (its existing source, test, build and config files), "
    "never stand-alone helper scripts or copies elsewhere. Work in small verified steps."
)

RULES = """\
## How to work
1. Find where the change belongs: use the exploration findings, list_dir, search and read_file.
   Never guess paths; only use paths you have seen.
2. Read a file before editing it. Edit existing files in place with edit_file (exact old_text);
   create_file only for genuinely new files inside the project's own layout.
3. Use the project's own toolchain. run_verification builds and tests the projects you changed
   (cargo, CMake/ctest, ansible-playbook --syntax-check, pytest, npm test). Do not run pytest on
   non-Python files.
4. When a command fails, read the error and change something before running it again.
   The same failure three times ends the job.
5. The command policy is fixed. Never try to change it (environment variables, allowlist files);
   such attempts are refused and end the job.
6. Call finish(summary, evidence) when the work item is done and verification passes."""


def repository_map(project_root: str, *, max_chars: int, workspace_root: Optional[str] = None) -> str:
    """A compact map: top-level layout, detected projects and the checks that apply."""
    root = os.path.abspath(project_root)
    workspace = os.path.abspath(workspace_root) if workspace_root else None
    lines: List[str] = []
    try:
        entries = sorted(os.listdir(root))
    except OSError:
        entries = []
    for name in entries:
        full = os.path.join(root, name)
        if workspace and full == workspace:
            continue
        if os.path.isdir(full):
            if name in verify.IGNORED_DIRS:
                continue
            try:
                children = sorted(os.listdir(full))
            except OSError:
                children = []
            shown = []
            for child in children:
                if child in verify.IGNORED_DIRS:
                    continue
                shown.append(child + ("/" if os.path.isdir(os.path.join(full, child)) else ""))
                if len(shown) >= 12:
                    break
            more = f", ... ({len(children)} entries)" if len(children) > len(shown) else ""
            lines.append(f"{name}/: {', '.join(shown)}{more}")
        else:
            lines.append(name)
    targets = verify.detect_targets(root)
    sections = ["### Layout", "\n".join(lines) or "(empty)"]
    if targets:
        sections.append("### Projects")
        sections.append("\n".join(f"- {t.kind} project at {os.path.relpath(t.root, root)} ({t.marker})" for t in targets))
    plan = verify.plan_verification(root)
    sections.append("### run_verification would run")
    sections.append(plan.describe())
    return verify.head_tail("\n".join(sections), max_chars, head_ratio=0.75)


@dataclass
class WorkItem:
    """What one agent run must achieve."""

    source_path: str
    requirements_text: str
    acceptance: List[str] = field(default_factory=list)
    requirement_ids: List[str] = field(default_factory=list)
    requires_code: bool = True
    previous_attempt: str = ""
    relevant_files: str = ""


def build_briefing(item: WorkItem, repo_map: str, findings: str = "") -> str:
    parts = [f"# Work item ({item.source_path})", item.requirements_text.strip() or "(no text)"]
    if item.acceptance:
        parts.append("## Acceptance criteria")
        parts.append("\n".join(f"- {line}" for line in item.acceptance))
    if item.requirement_ids:
        parts.append("Requirement IDs: " + ", ".join(item.requirement_ids))
    if not item.requires_code:
        parts.append("This work item may not need code changes; still verify what you change.")
    parts.append("## Repository")
    parts.append(repo_map)
    if item.relevant_files:
        parts.append(item.relevant_files)
    if item.previous_attempt:
        parts.append("## Previous attempt")
        parts.append(item.previous_attempt)
    if findings:
        parts.append("## Exploration findings")
        parts.append(findings)
    parts.append(RULES)
    return "\n\n".join(parts)


# ---------------------------------------------------------------------------
# Model client
# ---------------------------------------------------------------------------


class ProviderStop(Exception):
    """The provider failed in a way the loop cannot recover from."""


class ModelClient:
    """Calls the provider with the active protocol; falls back native -> JSON."""

    def __init__(
        self,
        provider: Any,
        specs: Sequence[proto.ToolSpec],
        *,
        protocol: str,
        temperature: float,
        timeout: Optional[int],
        reasoning_effort: Optional[str],
        max_actions: int,
        max_retries: int,
        record_action: Callable[[str], None],
        session_key: str,
    ) -> None:
        self.provider = provider
        self.specs = list(specs)
        self.tool_names = [spec.name for spec in self.specs]
        self.temperature = temperature
        self.timeout = timeout
        self.reasoning_effort = reasoning_effort
        self.max_actions = max_actions
        self.max_retries = max_retries
        self.record_action = record_action
        self.session_key = session_key
        self.protocol = self._choose(protocol)

    def _choose(self, requested: str) -> str:
        native_ok = callable(getattr(self.provider, "complete_with_tools", None))
        if requested == "json" or not native_ok:
            return proto.PROTOCOL_JSON
        if requested == "native":
            return proto.PROTOCOL_NATIVE
        supports = getattr(self.provider, "supports_native_tools", None)
        try:
            return proto.PROTOCOL_NATIVE if callable(supports) and supports() else proto.PROTOCOL_JSON
        except Exception:
            return proto.PROTOCOL_JSON

    def system_prompt(self, base: str) -> str:
        if self.protocol == proto.PROTOCOL_NATIVE:
            return f"{base}\n\n{proto.native_protocol_instructions()}"
        return f"{base}\n\n{proto.json_protocol_instructions(self.specs, max_actions=self.max_actions)}"

    def tools_chars(self) -> int:
        if self.protocol != proto.PROTOCOL_NATIVE:
            return 0
        import json as _json

        return len(_json.dumps([spec.openai() for spec in self.specs]))

    def _call(self, protocol: str, system: str, messages: List[Dict[str, Any]], max_tokens: int):
        if protocol == proto.PROTOCOL_NATIVE:
            return self.provider.complete_with_tools(
                messages,
                [spec.openai() for spec in self.specs],
                max_tokens=max_tokens,
                temperature=self.temperature,
                system=system,
                timeout=self.timeout,
                reasoning_effort=self.reasoning_effort,
                session_key=self.session_key,
            )
        return self.provider.predict(
            messages,
            max_tokens=max_tokens,
            temperature=self.temperature,
            system=system,
            timeout=self.timeout,
            reasoning_effort=self.reasoning_effort,
        )

    def turn(self, base_system: str, render: Callable[[str], List[Dict[str, Any]]], max_tokens: int) -> proto.ModelTurn:
        from refiner.llm_providers import LLMError, LLMQuotaError

        attempts = 0
        while True:
            protocol = self.protocol
            try:
                response = self._call(protocol, self.system_prompt(base_system), render(protocol), max_tokens)
                break
            except LLMQuotaError as exc:
                raise ProviderStop(f"provider quota exhausted: {exc}") from exc
            except LLMError as exc:
                if protocol == proto.PROTOCOL_NATIVE:
                    self.protocol = proto.PROTOCOL_JSON
                    self.record_action(f"Agent: native tool call failed ({exc}); switching to the JSON action protocol.")
                    continue
                attempts += 1
                if attempts > self.max_retries:
                    raise ProviderStop(f"provider failed {attempts} times: {exc}") from exc
                self.record_action(f"Agent: provider error ({exc}); retry {attempts}/{self.max_retries}.")
                time.sleep(min(5.0, 0.5 * attempts))
        text = str(getattr(response, "text", "") or "")
        raw = getattr(response, "raw", None)
        if protocol == proto.PROTOCOL_NATIVE:
            turn = proto.parse_native_turn(raw if isinstance(raw, dict) else {}, text, self.tool_names, max_actions=self.max_actions)
        else:
            turn = proto.parse_json_turn(text, self.tool_names, max_actions=self.max_actions)
        turn.provider = getattr(response, "provider", None)
        turn.model = getattr(response, "model", None)
        return turn

    def plain(self, base_system: str, messages: List[Dict[str, Any]], max_tokens: int) -> str:
        """A tool-free call (the diagnosis turn)."""
        from refiner.llm_providers import LLMError

        try:
            response = self.provider.predict(
                messages,
                max_tokens=max_tokens,
                temperature=self.temperature,
                system=base_system,
                timeout=self.timeout,
                reasoning_effort=self.reasoning_effort,
            )
        except LLMError as exc:
            return f"(diagnosis unavailable: {exc})"
        return str(getattr(response, "text", "") or "").strip()


# ---------------------------------------------------------------------------
# Conversation with compaction
# ---------------------------------------------------------------------------


class Conversation:
    """Pinned briefing + exchanges; compacts old exchanges into a summary."""

    def __init__(self, briefing: str, budget: ContextBudget, *, keep_recent: int = 2) -> None:
        self.briefing = briefing
        self.budget = budget
        self.exchanges: List[proto.Exchange] = []
        self.summary_lines: List[str] = []
        self.compacted_turns = 0
        self.keep_recent = keep_recent
        self.turn_counter = 0

    def add(self, exchange: proto.Exchange) -> None:
        self.turn_counter += 1
        self.exchanges.append(exchange)

    def summary(self, status_line: str = "") -> str:
        limit = max(600, int(self.budget.input_chars * 0.15))
        lines = list(self.summary_lines)
        dropped = 0
        while lines and sum(len(line) + 1 for line in lines) > limit:
            lines.pop(0)
            dropped += 1
        if dropped:
            lines.insert(0, f"({dropped} older entries dropped)")
        if status_line:
            lines.append(status_line)
        return "\n".join(lines)

    @staticmethod
    def _ledger(index: int, exchange: proto.Exchange) -> List[str]:
        thought = " ".join(exchange.turn.thought.split())
        lines = [f"- turn {index}: {thought[:160]}" if thought else f"- turn {index}:"]
        if exchange.turn.error:
            lines.append(f"  - protocol error: {exchange.turn.error[:120]}")
        for result in exchange.results:
            first = next((line.strip() for line in result.content.splitlines() if line.strip()), "")
            status = "ok" if result.ok else "error"
            lines.append(f"  - {result.call.describe(120)} -> {status}: {first[:160]}")
        for note in exchange.notes:
            lines.append(f"  - note: {' '.join(note.split())[:160]}")
        return lines

    def render(self, protocol: str, *, status_line: str = "", trailer: str = "") -> List[Dict[str, Any]]:
        def _render() -> List[Dict[str, Any]]:
            summary = self.summary(status_line) if (self.summary_lines or status_line) else ""
            return proto.render_messages(protocol, self.briefing, self.exchanges, summary=summary, trailer=trailer)

        messages = _render()
        if proto.message_chars(messages) <= self.budget.compact_trigger_chars:
            return messages
        while len(self.exchanges) > self.keep_recent and proto.message_chars(messages) > self.budget.compact_target_chars:
            oldest = self.exchanges.pop(0)
            self.compacted_turns += 1
            self.summary_lines.extend(self._ledger(self.compacted_turns, oldest))
            messages = _render()
        if proto.message_chars(messages) > self.budget.input_chars and self.exchanges:
            # The kept turns are still too large: clip their tool output further.
            for exchange in self.exchanges:
                for result in exchange.results:
                    result.content = verify.head_tail(result.content, max(600, self.budget.tool_output_chars // 3))
            messages = _render()
        return messages


# ---------------------------------------------------------------------------
# Agent loop
# ---------------------------------------------------------------------------


@dataclass
class AgentResult:
    finished: bool
    stop_reason: str
    summary: str = ""
    evidence: str = ""
    no_verification_reason: Optional[str] = None
    turns: int = 0
    steps_applied: int = 0
    changed_files: List[str] = field(default_factory=list)
    commands: List[str] = field(default_factory=list)
    behavior_commands: List[str] = field(default_factory=list)
    verification_summary: str = ""
    verification_passed: Optional[bool] = None
    failures: List[Dict[str, Any]] = field(default_factory=list)
    violations: List[str] = field(default_factory=list)
    diagnosis: Optional[str] = None
    protocol: str = proto.PROTOCOL_JSON
    provider_failure: Optional[str] = None
    explore_findings: str = ""
    hard_stop: bool = False
    compacted_turns: int = 0
    context_window: int = 0


def _ordered_calls(calls: Sequence[proto.ActionCall]) -> List[proto.ActionCall]:
    finish = [call for call in calls if call.name == "finish"]
    others = [call for call in calls if call.name != "finish"]
    return others + finish[:1]


class AgentLoop:
    def __init__(
        self,
        *,
        provider: Any,
        bridge: SolverBridge,
        item: WorkItem,
        config: Optional[AgentConfig] = None,
        explore_provider: Any = None,
        temperature: float = 0.2,
        timeout: Optional[int] = None,
        reasoning_effort: Optional[str] = None,
        max_output_tokens: Optional[int] = None,
        max_steps: Optional[int] = None,
        emit: Optional[Callable[..., None]] = None,
        repo_index: Any = None,
    ) -> None:
        self.provider = provider
        self.explore_provider = explore_provider or provider
        self.bridge = bridge
        self.item = item
        self.config = config or AgentConfig.from_env()
        self.temperature = temperature
        self.timeout = timeout
        self.reasoning_effort = reasoning_effort
        self.max_output_tokens = max_output_tokens
        self.max_steps = max_steps
        self.emit = emit or (lambda **_kwargs: None)
        self.repo_index = repo_index
        self.session_key = f"refiner-solver-{uuid.uuid4().hex[:16]}"

    # -- helpers ---------------------------------------------------------------

    def _record(self, message: str) -> None:
        self.bridge.record_action(message)
        logger.info(message)

    def _budget(self, provider: Any, tools_chars: int = 0) -> ContextBudget:
        window = provider_context_window(provider, self.config.context_window)
        budget = context_budget(window, chars_per_token=self.config.chars_per_token, output_cap=self.max_output_tokens)
        if tools_chars:
            input_chars = max(2000, budget.input_chars - tools_chars)
            budget = ContextBudget(
                window_tokens=budget.window_tokens,
                output_tokens=budget.output_tokens,
                input_chars=input_chars,
                pinned_chars=int(input_chars * 0.45),
                tool_output_chars=min(budget.tool_output_chars, max(1200, int(input_chars * 0.12))),
                compact_trigger_chars=int(input_chars * 0.80),
                compact_target_chars=int(input_chars * 0.55),
            )
        return budget

    def _relevant_files(self, max_chars: int) -> str:
        if self.repo_index is None:
            return ""
        try:
            matches = self.repo_index.search(self.item.requirements_text, limit=6)
            text = self.repo_index.format_matches(matches)
        except Exception:
            return ""
        return verify.head_tail(text, max_chars)

    # -- explore sub-agent ------------------------------------------------------

    def explore(self, question: str) -> str:
        """Read-only sub-loop with a fresh context; returns bounded findings."""
        toolbox = AgentToolbox(self.bridge, read_only=True, requires_code=False, max_output_chars=4000)
        client = ModelClient(
            self.explore_provider,
            EXPLORE_TOOLS,
            protocol=self.config.protocol,
            temperature=self.temperature,
            timeout=self.timeout,
            reasoning_effort=self.reasoning_effort,
            max_actions=self.config.max_actions_per_turn,
            max_retries=self.config.max_provider_retries,
            record_action=self._record,
            session_key=self.session_key + "-explore",
        )
        budget = self._budget(self.explore_provider, client.tools_chars())
        toolbox.max_output_chars = budget.tool_output_chars
        work = verify.head_tail(self.item.requirements_text, min(3000, budget.pinned_chars // 3))
        repo_map = repository_map(
            self.bridge.project_root,
            max_chars=max(800, budget.pinned_chars // 3),
            workspace_root=self.bridge.workspace_root,
        )
        briefing = (
            "You are a read-only code explorer helping another engineer. Investigate the repository "
            "with read_file, list_dir and search, then call report(findings) with a concise summary "
            f"(at most {self.config.findings_max_chars} characters): the exact files and functions involved, "
            "the build system and test layout, and how to verify a change. Never guess paths.\n\n"
            f"## Question\n{question}\n\n## Work item context\n{work}\n\n## Repository\n{repo_map}"
        )
        conversation = Conversation(briefing, budget)
        system = "You are a precise, read-only repository explorer."
        evidence: List[str] = []
        for _ in range(self.config.explore_max_turns):
            try:
                turn = client.turn(system, lambda protocol: conversation.render(protocol), budget.output_tokens)
            except ProviderStop as exc:
                evidence.append(f"(explorer stopped: {exc})")
                break
            exchange = proto.Exchange(turn=turn)
            for call in turn.calls if not turn.error else []:
                if call.name == "report":
                    findings = str(call.args.get("findings") or "").strip()
                    if findings:
                        return verify.head_tail(findings, self.config.findings_max_chars)
                    exchange.results.append(proto.ToolResult(call, "report needs findings.", ok=False))
                    continue
                outcome = toolbox.execute(call.name, call.args)
                exchange.results.append(proto.ToolResult(call, outcome.content, ok=outcome.ok))
                if outcome.ok:
                    first = outcome.content.splitlines()[0] if outcome.content else ""
                    evidence.append(f"{call.describe(100)}: {first[:120]}")
            conversation.add(exchange)
        fallback = "Explorer did not report findings. It looked at:\n" + "\n".join(evidence[-12:])
        return verify.head_tail(fallback, self.config.findings_max_chars)

    # -- main loop -------------------------------------------------------------

    def run(self) -> AgentResult:
        client = ModelClient(
            self.provider,
            MAIN_TOOLS,
            protocol=self.config.protocol,
            temperature=self.temperature,
            timeout=self.timeout,
            reasoning_effort=self.reasoning_effort,
            max_actions=self.config.max_actions_per_turn,
            max_retries=self.config.max_provider_retries,
            record_action=self._record,
            session_key=self.session_key,
        )
        budget = self._budget(self.provider, client.tools_chars())
        result = AgentResult(finished=False, stop_reason="", protocol=client.protocol, context_window=budget.window_tokens)
        toolbox = AgentToolbox(
            self.bridge,
            requirement_ids=self.item.requirement_ids,
            requires_code=self.item.requires_code,
            max_output_chars=budget.tool_output_chars,
            command_timeout_cap=self.config.command_timeout_cap,
            repeat_limit=self.config.repeat_limit,
        )
        self._record(
            f"Agent executor started for {self.item.source_path}: protocol={client.protocol}, "
            f"context window {budget.window_tokens} tokens (output {budget.output_tokens}), "
            f"max turns {self.config.max_turns}."
        )
        fixed = build_briefing(self.item, "", "")
        if len(fixed) > int(budget.input_chars * 0.60):
            result.stop_reason = (
                f"the work item and acceptance criteria ({len(fixed)} chars) do not fit the routed model's "
                f"{budget.window_tokens}-token context window; use a model with a larger window"
            )
            result.hard_stop = True
            self._record(f"Agent stopped: {result.stop_reason}.")
            return result
        room = max(800, budget.pinned_chars - len(fixed))
        relevant = self._relevant_files(min(1500, room // 4))
        self.item.relevant_files = relevant
        repo_map = repository_map(
            self.bridge.project_root,
            max_chars=max(600, room - len(relevant) - (self.config.findings_max_chars if self.config.initial_explore else 0)),
            workspace_root=self.bridge.workspace_root,
        )
        findings = ""
        if self.config.initial_explore:
            self.emit(phase="explore", turn=0, max_turns=self.config.max_turns)
            findings = self.explore(
                "Where in this repository must the work item be implemented? Identify the files and "
                "functions to change, the build system, where tests live, and how to verify the change."
            )
            result.explore_findings = findings
            self._record(f"Agent exploration findings: {' '.join(findings.split())[:400]}")
        conversation = Conversation(build_briefing(self.item, repo_map, findings), budget)
        protocol_errors = 0
        for turn_index in range(1, self.config.max_turns + 1):
            result.turns = turn_index
            self.emit(phase="agent", turn=turn_index, max_turns=self.config.max_turns, steps=result.steps_applied)
            status = self._status_line(toolbox)
            try:
                turn = client.turn(
                    SYSTEM_PROMPT,
                    lambda protocol: conversation.render(protocol, status_line=status),
                    budget.output_tokens,
                )
            except ProviderStop as exc:
                result.provider_failure = str(exc)
                result.stop_reason = f"provider failure: {exc}"
                break
            result.protocol = client.protocol
            exchange = proto.Exchange(turn=turn)
            if turn.error:
                protocol_errors += 1
                conversation.add(exchange)
                if protocol_errors >= self.config.max_protocol_errors:
                    result.stop_reason = f"the model's replies could not be parsed {protocol_errors} times in a row"
                    result.hard_stop = True
                    break
                continue
            protocol_errors = 0
            stop = self._run_calls(turn, exchange, toolbox, result)
            conversation.add(exchange)
            if result.finished:
                result.stop_reason = "finished"
                break
            if stop:
                result.stop_reason = stop
                result.hard_stop = True
                break
            request = toolbox.guard.diagnosis_request
            if request:
                result.diagnosis = self._diagnose(client, conversation, request, budget)
                result.stop_reason = (
                    f"`{request['key'].split(':', 1)[-1]}` failed {request['count']} times with the same error "
                    f"({request['signature']}). Diagnosis: {result.diagnosis}"
                )
                result.hard_stop = True
                break
            if self.max_steps is not None and result.steps_applied >= self.max_steps:
                result.stop_reason = f"max steps reached ({self.max_steps})"
                break
        else:
            result.stop_reason = f"turn limit reached ({self.config.max_turns} turns) before finish"
        self._finalize(result, toolbox, conversation)
        return result

    def _run_calls(self, turn: proto.ModelTurn, exchange: proto.Exchange, toolbox: AgentToolbox, result: AgentResult) -> Optional[str]:
        failed_mutation = False
        for call in _ordered_calls(turn.calls):
            if failed_mutation and call.name not in {"read_file", "list_dir", "search"}:
                exchange.results.append(proto.ToolResult(call, "Skipped: an earlier call in this turn failed.", ok=False))
                continue
            command = str(call.args.get("command") or "") if call.name == "run_command" else None
            self.emit(
                phase="act",
                turn=result.turns,
                max_turns=self.config.max_turns,
                tool=call.name,
                command=command or None,
                steps=result.steps_applied,
            )
            if call.name == "explore":
                question = str(call.args.get("question") or "").strip() or "Summarise the repository layout."
                findings = self.explore(question)
                exchange.results.append(proto.ToolResult(call, findings, ok=True))
                continue
            outcome: ToolOutcome = toolbox.execute(call.name, call.args)
            result.steps_applied += outcome.steps
            exchange.results.append(proto.ToolResult(call, outcome.content, ok=outcome.ok))
            if outcome.violation:
                result.violations.append(outcome.violation)
                if len(result.violations) >= self.config.max_violations:
                    return f"refused {len(result.violations)} attempts to change the command policy or write outside the workspace"
            if outcome.finished:
                result.finished = True
                return None
            if not outcome.ok and not toolbox.read_only and call.name in {"edit_file", "create_file", "run_command", "run_verification"}:
                failed_mutation = True
            if toolbox.guard.diagnosis_request:
                return None
        return None

    def _status_line(self, toolbox: AgentToolbox) -> str:
        changed = ", ".join(toolbox.changed_paths[-8:]) or "none"
        if toolbox.last_report is None:
            verification = "not run"
        elif toolbox.verified_version != toolbox.state_version:
            verification = "stale (files changed since)"
        elif not toolbox.last_report.plan.applicable:
            verification = "not applicable"
        else:
            verification = "passed" if toolbox.last_report.passed else "FAILED"
        return f"State: files changed so far: {changed}; last verification: {verification}."

    def _diagnose(self, client: ModelClient, conversation: Conversation, request: Dict[str, Any], budget: ContextBudget) -> str:
        command = request["key"].split(":", 1)[-1]
        trailer = (
            f"STOP. `{command}` has failed {request['count']} times with the same error: {request['signature']}.\n"
            "Do not call any tool. In plain text (at most 120 words), diagnose the root cause and say what "
            "would have to change (files, commands or environment) for it to pass."
        )
        messages = conversation.render(proto.PROTOCOL_JSON, trailer=trailer)
        text = client.plain(SYSTEM_PROMPT, messages, min(1024, budget.output_tokens))
        diagnosis = " ".join(text.split())[:800] or "(no diagnosis returned)"
        self._record(f"Agent diagnosis after repeated failure of `{command}`: {diagnosis}")
        return diagnosis

    def _finalize(self, result: AgentResult, toolbox: AgentToolbox, conversation: Conversation) -> None:
        result.summary = toolbox.finish_summary or ""
        result.evidence = toolbox.finish_evidence or ""
        result.no_verification_reason = toolbox.no_verification_reason
        result.changed_files = list(toolbox.changed_paths)
        result.commands = list(toolbox.commands_run)
        result.behavior_commands = list(toolbox.behavior_commands)
        result.compacted_turns = conversation.compacted_turns
        if toolbox.last_report is not None:
            result.verification_summary = toolbox.last_report.summary(max_chars=2000)
            if toolbox.last_report.plan.applicable:
                result.verification_passed = toolbox.last_report.passed
        if not result.finished:
            # Keep the latest failure per command: these become TODO items.
            latest: Dict[Tuple[str, str], Dict[str, Any]] = {}
            for failure in toolbox.failures:
                latest[(str(failure.get("command")), str(failure.get("workdir")))] = failure
            result.failures = list(latest.values())
        self._record(
            f"Agent executor stopped for {self.item.source_path}: {result.stop_reason}; turns={result.turns}, "
            f"steps={result.steps_applied}, files changed={len(result.changed_files)}, "
            f"compacted turns={result.compacted_turns}."
        )


# ---------------------------------------------------------------------------
# Bridge to project_solver
# ---------------------------------------------------------------------------


def _parse_ran_command(entries: Sequence[str]) -> Tuple[str, str]:
    stdout_parts: List[str] = []
    stderr_parts: List[str] = []
    for entry in entries:
        if not entry.startswith("Ran command: "):
            continue
        _, _, rest = entry.partition("\nSTDOUT:\n")
        out, sep, err = rest.rpartition("\nSTDERR:\n")
        if not sep:
            out, err = rest, ""
        if out.strip():
            stdout_parts.append(out)
        if err.strip():
            stderr_parts.append(err)
    return "\n".join(stdout_parts), "\n".join(stderr_parts)


_NOTE_PREFIXES = (
    "Verification output issue detected",
    "No pytest tests discovered",
    "Bounded foreground HTTP server",
    "Command failed:",
)


def build_solver_bridge(
    *,
    project_root: str,
    solver_workspace: Optional[str],
    allowed_roots: Sequence[str],
    allow_run: bool,
    prefer_workspace_new_files: bool,
    actions_log: List[str],
    applied_steps: List[Dict[str, Any]],
    hallucination_log: List[str],
    dataset_summary: Optional[Dict[str, Any]],
    eval_info: Optional[Dict[str, Any]],
    command_trust_store: Any,
    command_results: List[Dict[str, Any]],
    executed_commands: List[str],
) -> SolverBridge:
    """Wire the tools to ``project_solver``'s file and command paths."""
    from refiner.workflows.solver import project_solver as ps

    roots = [root for root in allowed_roots if root]

    def _safe(path: str) -> Optional[str]:
        return ps._safe_path(project_root, path, extra_roots=roots)

    def _apply(step: Dict[str, Any]) -> FileStepOutcome:
        local: List[str] = []
        replace_failures: List[Dict[str, Any]] = []
        failures: List[Dict[str, Any]] = []
        before = len(applied_steps)
        ps._apply_step(
            project_root,
            step,
            allow_run=allow_run,
            actions_log=local,
            allowed_roots=roots,
            failure_log=failures,
            replace_failures=replace_failures,
            venv_path=None,
            workspace_root=solver_workspace,
            hallucination_log=hallucination_log,
            prefer_workspace_new_files=prefer_workspace_new_files,
            applied_steps=applied_steps,
            dataset_summary=dataset_summary,
            eval_info=eval_info,
            executed_commands=executed_commands,
            command_trust_store=command_trust_store,
            command_results=command_results,
        )
        actions_log.extend(local)
        applied = len(applied_steps) > before
        abs_path = applied_steps[-1].get("abs_path") if applied else None
        messages = list(local) + [str(item.get("issue")) for item in replace_failures if item.get("issue")]
        messages += [str(item.get("stderr")) for item in failures if item.get("stderr")]
        return FileStepOutcome(applied=applied, abs_path=str(abs_path) if abs_path else None, messages=messages)

    def _run(command: Any, workdir: str, timeout: int, env: Optional[Dict[str, str]]) -> CommandOutcome:
        local: List[str] = []
        failures: List[Dict[str, Any]] = []
        results_before = len(command_results)
        success = ps._execute_shell_command(
            command,
            workdir=workdir,
            timeout=int(timeout),
            actions_log=local,
            failure_log=failures,
            dataset_summary=dataset_summary,
            eval_info=eval_info,
            executed_commands=executed_commands,
            command_trust_store=command_trust_store,
            command_results=command_results,
            command_env=dict(env) if env else None,
        )
        actions_log.extend(local)
        new_results = command_results[results_before:]
        last = new_results[-1] if new_results else {}
        display = str(last.get("command") or (command if isinstance(command, str) else shlex.join(command)))
        blocked = None
        if new_results and any(item.get("policy_allowed") is False for item in new_results):
            blocked = next(
                (str(item.get("stderr")) for item in failures if item.get("verification_issue") == "blocked by solver policy"),
                "blocked by solver policy",
            )
        stdout, stderr = _parse_ran_command(local)
        if not stdout and not stderr and failures:
            stderr = "\n".join(str(item.get("stderr") or "") for item in failures)
        exit_code = last.get("exit_code") if isinstance(last.get("exit_code"), int) else None
        notes = [entry for entry in local if entry.startswith(_NOTE_PREFIXES)]
        return CommandOutcome(
            command=display,
            workdir=workdir,
            executed=bool(new_results) and blocked is None,
            success=bool(success),
            exit_code=exit_code,
            stdout=stdout,
            stderr=stderr,
            blocked_reason=blocked,
            notes=notes,
        )

    return SolverBridge(
        project_root=project_root,
        workspace_root=solver_workspace,
        allow_run=allow_run,
        safe_path=_safe,
        apply_file_step=_apply,
        run_command=_run,
        is_behavior_test=ps._is_behavior_test_command,
        record_action=actions_log.append,
        allowed_roots=tuple(roots),
    )


# ---------------------------------------------------------------------------
# Solver integration
# ---------------------------------------------------------------------------


@dataclass
class SourceRun:
    """Everything one requirement source needs from ``run_project_solver``."""

    source: Any
    iteration: int
    max_iterations: int
    provider: Any
    explore_provider: Any
    llm_params: Dict[str, Any]
    project_root: str
    solver_workspace: Optional[str]
    allowed_roots: List[str]
    allow_run: bool
    prefer_workspace_new_files: bool
    actions_log: List[str]
    applied_steps: List[Dict[str, Any]]
    hallucination_log: List[str]
    dataset_summary: Optional[Dict[str, Any]]
    eval_info: Optional[Dict[str, Any]]
    command_trust_store: Any
    requirement_ids: List[str]
    acceptance: List[str]
    requires_code: bool
    previous_plans: List[Dict[str, Any]]
    max_steps_remaining: int
    emit_progress: Callable[..., None]
    repo_index: Any = None
    provider_name: Optional[str] = None


@dataclass
class SourceOutcome:
    result: AgentResult
    plan_entry: Dict[str, Any]
    unresolved_failures: List[Dict[str, Any]]
    planner_failure: Optional[Dict[str, Any]]
    command_results: List[Dict[str, Any]]


def _previous_attempt(previous_plans: Sequence[Dict[str, Any]], source_path: str) -> str:
    for plan in reversed(list(previous_plans or [])):
        if not isinstance(plan, dict) or plan.get("source_path") != source_path or plan.get("executor") != "agent":
            continue
        agent = plan.get("agent") if isinstance(plan.get("agent"), dict) else {}
        parts = [f"Stopped: {agent.get('stop_reason') or plan.get('summary') or 'unknown'}."]
        if agent.get("changed_files"):
            parts.append("Files changed then: " + ", ".join(str(p) for p in agent["changed_files"][:10]))
        if agent.get("verification_summary"):
            parts.append(verify.head_tail(str(agent["verification_summary"]), 800))
        parts.append("Do not repeat what failed; take a different approach.")
        return "\n".join(parts)
    return ""


def run_agent_for_source(run: SourceRun) -> SourceOutcome:
    """Run the agent for one requirement source and shape the result for the solver."""
    source = run.source
    command_results: List[Dict[str, Any]] = []
    executed: List[str] = []
    bridge = build_solver_bridge(
        project_root=run.project_root,
        solver_workspace=run.solver_workspace,
        allowed_roots=run.allowed_roots,
        allow_run=run.allow_run,
        prefer_workspace_new_files=run.prefer_workspace_new_files,
        actions_log=run.actions_log,
        applied_steps=run.applied_steps,
        hallucination_log=run.hallucination_log,
        dataset_summary=run.dataset_summary,
        eval_info=run.eval_info,
        command_trust_store=run.command_trust_store,
        command_results=command_results,
        executed_commands=executed,
    )
    text_parts = [str(getattr(source, "requirements_text", "") or "").strip()]
    todo = [str(line) for line in (getattr(source, "todo_lines", None) or []) if str(line).strip()]
    if todo:
        text_parts.append("TODOs:\n" + "\n".join(f"- {line}" for line in todo[:20]))
    item = WorkItem(
        source_path=str(source.path),
        requirements_text="\n\n".join(part for part in text_parts if part),
        acceptance=list(run.acceptance),
        requirement_ids=sorted(run.requirement_ids),
        requires_code=run.requires_code,
        previous_attempt=_previous_attempt(run.previous_plans, str(source.path)),
    )

    def _emit(**data: Any) -> None:
        run.emit_progress("execute", "running", 15, source=source.path, iteration=run.iteration, executor="agent", **data)

    loop = AgentLoop(
        provider=run.provider,
        explore_provider=run.explore_provider,
        bridge=bridge,
        item=item,
        temperature=float(run.llm_params.get("temperature", 0.2) or 0.2),
        timeout=run.llm_params.get("timeout"),
        reasoning_effort=run.llm_params.get("reasoning_effort"),
        max_output_tokens=run.llm_params.get("max_tokens"),
        max_steps=max(1, int(run.max_steps_remaining)),
        emit=_emit,
        repo_index=run.repo_index,
    )
    steps_before = len(run.applied_steps)
    result = loop.run()
    # A stuck run (repetition, policy violations, unparseable output, context
    # too small) uses up the source's iterations so auto-resume does not
    # replay it; a turn/step limit or provider failure stays resumable.
    iteration = run.max_iterations if result.hard_stop else run.iteration
    plan_steps: List[Dict[str, Any]] = []
    for step in run.applied_steps[steps_before:]:
        if isinstance(step, dict) and step.get("type") in {"write_file", "replace_in_file"}:
            plan_steps.append(
                {
                    "type": step.get("type"),
                    "path": step.get("path"),
                    "step": step.get("summary") or step.get("note"),
                    "requirement_ids": list(step.get("requirement_ids") or []),
                }
            )
    for command in result.commands[-20:]:
        plan_steps.append({"type": "run_command", "command": command, "step": "agent command"})
    plan_entry: Dict[str, Any] = {
        "summary": result.summary or result.stop_reason,
        "plan": plan_steps,
        "requirements": sorted(run.requirement_ids) if result.finished else [],
        "done": bool(result.finished),
        "source_path": source.path,
        "iteration": iteration,
        "provider": run.provider_name,
        "executor": "agent",
        "agent": {
            "stop_reason": result.stop_reason,
            "turns": result.turns,
            "steps_applied": result.steps_applied,
            "protocol": result.protocol,
            "context_window_tokens": result.context_window,
            "changed_files": result.changed_files,
            "behavior_commands": result.behavior_commands,
            "verification_passed": result.verification_passed,
            "verification_summary": result.verification_summary,
            "no_verification_reason": result.no_verification_reason,
            "evidence": result.evidence,
            "diagnosis": result.diagnosis,
            "violations": result.violations,
            "explore_findings": result.explore_findings,
            "compacted_turns": result.compacted_turns,
        },
    }
    unresolved: List[Dict[str, Any]] = []
    if not result.finished:
        for failure in result.failures:
            entry = dict(failure)
            entry.update({"source": source.path, "iteration": iteration, "recovery_attempts": 0, "status": "unresolved"})
            if result.diagnosis:
                entry["diagnosis"] = result.diagnosis
            unresolved.append(entry)
    planner_failure = None
    if result.provider_failure and result.steps_applied == 0:
        planner_failure = {
            "type": "agent_provider_failure",
            "message": result.provider_failure,
            "source": source.path,
            "iteration": run.iteration,
        }
    return SourceOutcome(
        result=result,
        plan_entry=plan_entry,
        unresolved_failures=unresolved,
        planner_failure=planner_failure,
        command_results=command_results,
    )


def run_agent_executor(
    *,
    source: Any,
    iteration: int,
    requirements_register_list: Sequence[Dict[str, Any]],
    required_ids: Sequence[str],
    all_plans: List[Dict[str, Any]],
    unresolved_failures: List[Dict[str, Any]],
    behavior_test_evidence_by_source: Dict[str, List[str]],
    selected_verification_commands: List[Dict[str, Any]],
    progress_tracker: Any,
    progress_last_id_by_source: Dict[str, int],
    agentic_workflow: Any,
    solver_episode_store: Any,
    **run_args: Any,
) -> Tuple[int, int, Optional[Dict[str, Any]]]:
    """Run the agent for one source and record it like a batch iteration.

    Feeds the solver's plan history, behaviour-test evidence, unresolved
    failures, progress tracker, agentic-workflow cycle and episode memory.
    Returns ``(last_iteration, steps_applied, planner_failure)``.
    """
    from refiner.agentic_workflow import PhaseResult
    from refiner.solver_memory import SolverEpisode
    from refiner.workflows.solver import project_solver as ps

    acceptance: List[str] = []
    for requirement in ps._requirements_for_source(list(requirements_register_list or []), source.path, max_items=0):
        label, _req_id, _text = ps._format_requirement_label(requirement)
        criteria = [
            ps._safe_str(item)
            for item in ps._coerce_list(requirement.get("acceptance_criteria") if isinstance(requirement, dict) else None)
            if ps._safe_str(item)
        ]
        acceptance.append(label + (": " + "; ".join(criteria) if criteria else ""))
    cycle = agentic_workflow.start_cycle(iteration, context={"source": source.path, "executor": "agent"})
    outcome = run_agent_for_source(
        SourceRun(
            source=source,
            iteration=iteration,
            requirement_ids=sorted(required_ids),
            acceptance=acceptance,
            previous_plans=list(all_plans),
            **run_args,
        )
    )
    result = outcome.result
    plan_entry = outcome.plan_entry
    plan_iteration = int(plan_entry.get("iteration") or iteration)
    all_plans.append(plan_entry)
    cycle.record("plan", PhaseResult.ok(data={"executor": "agent", "protocol": result.protocol}))
    cycle.record("act", PhaseResult.ok(data={"steps": result.steps_applied, "turns": result.turns}))
    evidence = behavior_test_evidence_by_source.setdefault(source.path, []) if result.behavior_commands else []
    for command in result.behavior_commands:
        if command not in evidence:
            evidence.append(command)
        selected_verification_commands.append(
            {"source": source.path, "reason": "agent verification", "command": command, "workdir": "."}
        )
    for failure in outcome.unresolved_failures:
        failure.setdefault("fingerprint", ps._failure_fingerprint(failure))
        unresolved_failures.append(failure)
    cycle.record(
        "verify",
        PhaseResult.retry("verification failed", data={"passed": False})
        if result.verification_passed is False
        else PhaseResult.ok(data={"passed": result.verification_passed}),
    )
    cycle.record("reflect", PhaseResult.halt(result.stop_reason, data={"scope": "source", "finished": result.finished}))
    summary = ps._truncate_text(result.summary or result.stop_reason, 400)
    entry_id = progress_tracker.record(
        source=source.path,
        iteration=plan_iteration,
        status="done" if result.finished else "dead_end",
        notes=summary,
        data={"executor": "agent", "steps": result.steps_applied, "turns": result.turns},
        parent_id=progress_last_id_by_source.get(source.path),
    )
    progress_last_id_by_source[source.path] = entry_id
    try:
        solver_episode_store.record(
            SolverEpisode(
                episode_id=uuid.uuid4().hex,
                source_path=source.path,
                iteration=plan_iteration,
                created_at=ps._utc_now_iso(),
                outcome="success" if result.finished else "failure",
                summary=summary,
                requirement_ids=sorted(required_ids),
                modified_files=list(result.changed_files),
                commands=list(result.commands[-20:]),
                verification_failures=[str(item.get("command") or "") for item in outcome.unresolved_failures],
                notes=[result.stop_reason] + ([result.diagnosis] if result.diagnosis else []),
                metadata={"executor": "agent", "protocol": result.protocol, "turns": result.turns},
            )
        )
    except Exception:
        logger.debug("Agent episode was not recorded", exc_info=True)
    return plan_iteration, result.steps_applied, outcome.planner_failure


__all__ = [
    "AgentConfig",
    "AgentLoop",
    "AgentResult",
    "ContextBudget",
    "Conversation",
    "ModelClient",
    "SourceOutcome",
    "SourceRun",
    "WorkItem",
    "build_briefing",
    "build_solver_bridge",
    "context_budget",
    "repository_map",
    "run_agent_executor",
    "run_agent_for_source",
    "solver_executor_mode",
]
