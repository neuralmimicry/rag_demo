"""Wire protocols for the agentic project-solver executor.

The agent loop talks to the model through Gail in one of two ways:

``native``
    OpenAI-style ``tools``: the request carries tool definitions, the
    assistant answers with ``tool_calls`` and each result goes back as a
    ``role: "tool"`` message.  Used only when Gail advertises native tool
    calls for every model it may route the request to
    (:meth:`GailProvider.supports_native_tools`).

``json``
    A plain-text action protocol that works with every model and every Gail
    version: the assistant answers with one JSON object naming the tool and
    its arguments, and the results go back as a user message.  Until Gail's
    native passthrough is deployed, Gail turns ``tools`` into a prompt hint,
    synthesises a single call and drops ``tool`` messages, so this protocol
    is the default whenever native tools are not advertised.

The loop keeps a protocol-neutral history (:class:`Exchange`) and renders it
for the active protocol on every turn, so it can fall back from native to
JSON mid-run without losing context.
"""

from __future__ import annotations

from dataclasses import dataclass, field
import json
import re
import uuid
from typing import Any, Dict, List, Optional, Sequence

PROTOCOL_NATIVE = "native"
PROTOCOL_JSON = "json"


@dataclass(frozen=True)
class ToolSpec:
    """One tool the model may call."""

    name: str
    description: str
    parameters: Dict[str, Any]
    read_only: bool = True

    def openai(self) -> Dict[str, Any]:
        return {
            "type": "function",
            "function": {
                "name": self.name,
                "description": self.description,
                "parameters": self.parameters,
            },
        }

    def signature(self) -> str:
        props = self.parameters.get("properties") or {}
        required = set(self.parameters.get("required") or [])
        names = [name if name in required else f"{name}?" for name in props]
        return f"{self.name}({', '.join(names)})"


@dataclass
class ActionCall:
    name: str
    args: Dict[str, Any] = field(default_factory=dict)
    call_id: Optional[str] = None

    def describe(self, max_chars: int = 160) -> str:
        parts = []
        for key, value in self.args.items():
            text = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)
            text = " ".join(str(text).split())
            if len(text) > 60:
                text = text[:57] + "..."
            parts.append(f"{key}={text}")
        out = f"{self.name}({', '.join(parts)})"
        return out if len(out) <= max_chars else out[: max_chars - 3] + "..."


@dataclass
class ModelTurn:
    """What the model said in one turn."""

    thought: str = ""
    calls: List[ActionCall] = field(default_factory=list)
    text: str = ""
    protocol: str = PROTOCOL_JSON
    error: Optional[str] = None
    provider: Optional[str] = None
    model: Optional[str] = None


@dataclass
class ToolResult:
    call: ActionCall
    content: str
    ok: bool = True


@dataclass
class Exchange:
    """One model turn, the results of its calls and any guard directives."""

    turn: ModelTurn
    results: List[ToolResult] = field(default_factory=list)
    notes: List[str] = field(default_factory=list)


# ---------------------------------------------------------------------------
# Parsing
# ---------------------------------------------------------------------------

_THINK_RE = re.compile(r"<think>.*?</think>", re.DOTALL | re.IGNORECASE)
_FENCE_RE = re.compile(r"```(?:json|JSON)?\s*(.*?)```", re.DOTALL)
_NAME_KEYS = ("action", "tool", "name", "function", "tool_name")
_ARG_KEYS = ("args", "arguments", "parameters", "input", "params")


def _balanced_objects(text: str) -> List[str]:
    """Top-level ``{...}`` substrings, respecting strings and escapes."""
    found: List[str] = []
    depth = 0
    start = -1
    in_string = False
    escaped = False
    for index, char in enumerate(text):
        if in_string:
            if escaped:
                escaped = False
            elif char == "\\":
                escaped = True
            elif char == '"':
                in_string = False
            continue
        if char == '"':
            in_string = True
        elif char == "{":
            if depth == 0:
                start = index
            depth += 1
        elif char == "}" and depth:
            depth -= 1
            if depth == 0 and start >= 0:
                found.append(text[start : index + 1])
                start = -1
    return found


def _loads(candidate: str) -> Optional[Any]:
    try:
        return json.loads(candidate)
    except (TypeError, ValueError):
        pass
    # Common small-model slips: trailing commas.
    repaired = re.sub(r",\s*([}\]])", r"\1", candidate)
    try:
        return json.loads(repaired)
    except (TypeError, ValueError):
        return None


def _coerce_args(value: Any) -> Dict[str, Any]:
    if isinstance(value, dict):
        return dict(value)
    if isinstance(value, str) and value.strip():
        parsed = _loads(value.strip())
        if isinstance(parsed, dict):
            return parsed
    return {}


def _call_from_mapping(item: Dict[str, Any]) -> Optional[ActionCall]:
    name = None
    for key in _NAME_KEYS:
        value = item.get(key)
        if isinstance(value, str) and value.strip():
            name = value.strip()
            break
        if isinstance(value, dict) and isinstance(value.get("name"), str):
            # {"function": {"name": ..., "arguments": ...}}
            return ActionCall(name=value["name"].strip(), args=_coerce_args(value.get("arguments")))
    if not name:
        return None
    args: Dict[str, Any] = {}
    for key in _ARG_KEYS:
        if key in item:
            args = _coerce_args(item.get(key))
            break
    return ActionCall(name=name, args=args)


def parse_json_turn(text: str, tool_names: Sequence[str], *, max_actions: int = 4) -> ModelTurn:
    """Parse a JSON-protocol reply; ``error`` explains what was wrong."""
    turn = ModelTurn(text=text or "", protocol=PROTOCOL_JSON)
    cleaned = _THINK_RE.sub("", text or "").strip()
    candidates: List[str] = []
    for match in _FENCE_RE.finditer(cleaned):
        candidates.extend(_balanced_objects(match.group(1)))
    candidates.extend(_balanced_objects(cleaned))
    payload: Optional[Dict[str, Any]] = None
    for candidate in candidates:
        parsed = _loads(candidate)
        if isinstance(parsed, dict) and (
            any(key in parsed for key in _NAME_KEYS) or isinstance(parsed.get("actions"), list)
        ):
            payload = parsed
            break
    if payload is None:
        turn.error = (
            "Your reply did not contain a JSON object with an \"action\". Reply with exactly one JSON "
            'object such as {"thought": "...", "action": "read_file", "args": {"path": "README.md"}}.'
        )
        return turn
    turn.thought = str(payload.get("thought") or payload.get("reasoning") or "").strip()
    raw_calls: List[Dict[str, Any]] = []
    if isinstance(payload.get("actions"), list):
        raw_calls = [item for item in payload["actions"] if isinstance(item, dict)]
    else:
        raw_calls = [payload]
    calls = [call for call in (_call_from_mapping(item) for item in raw_calls) if call]
    if not calls:
        turn.error = 'No action found. Name a tool in "action" and put its arguments in "args".'
        return turn
    known = set(tool_names)
    unknown = sorted({call.name for call in calls if call.name not in known})
    if unknown:
        turn.error = f"Unknown tool(s): {', '.join(unknown)}. Available tools: {', '.join(tool_names)}."
        return turn
    if len(calls) > max_actions:
        calls = calls[:max_actions]
    turn.calls = calls
    return turn


def parse_native_turn(raw: Dict[str, Any], text: str, tool_names: Sequence[str], *, max_actions: int = 4) -> ModelTurn:
    """Parse a reply that may carry native ``tool_calls`` (Gail ``raw``)."""
    tool_calls = raw.get("tool_calls") if isinstance(raw, dict) else None
    if not isinstance(tool_calls, list) or not tool_calls:
        # Some models ignore the tools and answer in JSON text anyway.
        turn = parse_json_turn(text, tool_names, max_actions=max_actions)
        turn.protocol = PROTOCOL_NATIVE
        if turn.error:
            turn.error = (
                "Your reply contained no tool call. Call one of the tools; call finish when the work "
                "is complete."
            )
        return turn
    turn = ModelTurn(text=text or "", protocol=PROTOCOL_NATIVE)
    turn.thought = _THINK_RE.sub("", text or "").strip()
    known = set(tool_names)
    for item in tool_calls[:max_actions]:
        if not isinstance(item, dict):
            continue
        function = item.get("function") if isinstance(item.get("function"), dict) else item
        name = str(function.get("name") or "").strip()
        if not name:
            continue
        call_id = str(item.get("id") or "") or f"call_{uuid.uuid4().hex[:12]}"
        turn.calls.append(ActionCall(name=name, args=_coerce_args(function.get("arguments")), call_id=call_id))
    if not turn.calls:
        turn.error = "The tool calls in your reply had no function name."
        return turn
    unknown = sorted({call.name for call in turn.calls if call.name not in known})
    if unknown:
        turn.error = f"Unknown tool(s): {', '.join(unknown)}. Available tools: {', '.join(tool_names)}."
    return turn


# ---------------------------------------------------------------------------
# Rendering
# ---------------------------------------------------------------------------


def json_protocol_instructions(specs: Sequence[ToolSpec], *, max_actions: int) -> str:
    lines = [
        "Act by calling tools. Reply with exactly ONE JSON object and nothing else:",
        '{"thought": "<one or two sentences of reasoning>", "action": "<tool>", "args": {<arguments>}}',
        f"To run up to {max_actions} independent read-only tools in one turn use",
        '{"thought": "...", "actions": [{"action": "<tool>", "args": {...}}, ...]}.',
        "Tool results come back in the next user message.",
        "",
        "Tools:",
    ]
    for spec in specs:
        lines.append(f"- {spec.signature()}: {spec.description}")
    return "\n".join(lines)


def native_protocol_instructions() -> str:
    return (
        "Act by calling the provided tools. Keep any text before a tool call to one or two sentences "
        "of reasoning. Call finish when the work is complete."
    )


def _assistant_json(turn: ModelTurn) -> str:
    if not turn.calls:
        text = turn.text.strip()
        return text[:2000] if text else "(no reply)"
    if len(turn.calls) == 1:
        body: Dict[str, Any] = {"thought": turn.thought, "action": turn.calls[0].name, "args": turn.calls[0].args}
    else:
        body = {
            "thought": turn.thought,
            "actions": [{"action": call.name, "args": call.args} for call in turn.calls],
        }
    return json.dumps(body, ensure_ascii=False)


def _results_text(exchange: Exchange) -> str:
    parts: List[str] = []
    if exchange.turn.error:
        parts.append(f"Protocol error: {exchange.turn.error}")
    for result in exchange.results:
        status = "ok" if result.ok else "error"
        parts.append(f"### {result.call.describe()} -> {status}\n{result.content}")
    if exchange.notes:
        parts.append("\n".join(exchange.notes))
    return "\n\n".join(parts) if parts else "(no results)"


def render_messages(
    protocol: str,
    briefing: str,
    exchanges: Sequence[Exchange],
    *,
    summary: str = "",
    trailer: str = "",
) -> List[Dict[str, Any]]:
    """Messages for one model call: briefing (+summary), then the exchanges."""
    first = briefing if not summary else f"{briefing}\n\n## Progress so far (older turns, compacted)\n{summary}"
    messages: List[Dict[str, Any]] = [{"role": "user", "content": first}]
    for exchange in exchanges:
        turn = exchange.turn
        native_calls = protocol == PROTOCOL_NATIVE and turn.protocol == PROTOCOL_NATIVE and turn.calls and not turn.error
        if native_calls and all(call.call_id for call in turn.calls):
            messages.append(
                {
                    "role": "assistant",
                    "content": turn.thought or "",
                    "tool_calls": [
                        {
                            "id": call.call_id,
                            "type": "function",
                            "function": {"name": call.name, "arguments": json.dumps(call.args, ensure_ascii=False)},
                        }
                        for call in turn.calls
                    ],
                }
            )
            answered = set()
            for result in exchange.results:
                answered.add(result.call.call_id)
                messages.append({"role": "tool", "tool_call_id": result.call.call_id, "content": result.content})
            for call in turn.calls:
                if call.call_id not in answered:
                    messages.append({"role": "tool", "tool_call_id": call.call_id, "content": "(not run)"})
            if exchange.notes:
                messages.append({"role": "user", "content": "\n".join(exchange.notes)})
            continue
        messages.append({"role": "assistant", "content": _assistant_json(turn)})
        messages.append({"role": "user", "content": _results_text(exchange)})
    if trailer:
        if messages[-1]["role"] == "user":
            messages[-1] = dict(messages[-1], content=f"{messages[-1]['content']}\n\n{trailer}")
        else:
            messages.append({"role": "user", "content": trailer})
    return messages


def message_chars(messages: Sequence[Dict[str, Any]]) -> int:
    total = 0
    for message in messages:
        content = message.get("content")
        if isinstance(content, str):
            total += len(content)
        if message.get("tool_calls"):
            total += len(json.dumps(message["tool_calls"], ensure_ascii=False))
        total += 16  # role and template overhead
    return total


__all__ = [
    "ActionCall",
    "Exchange",
    "ModelTurn",
    "PROTOCOL_JSON",
    "PROTOCOL_NATIVE",
    "ToolResult",
    "ToolSpec",
    "json_protocol_instructions",
    "message_chars",
    "native_protocol_instructions",
    "parse_json_turn",
    "parse_native_turn",
    "render_messages",
]
