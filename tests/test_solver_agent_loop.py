"""Agentic project-solver executor (SOLVER_EXECUTOR=agent), offline with scripted models."""

import copy
import json
import os
import sys
from types import SimpleNamespace

import pytest

from refiner import project_solver
from refiner.llm_providers import LLMError
from refiner.workflows.solver import agent_protocol as proto
from refiner.workflows.solver.agent_loop import (
    SYSTEM_PROMPT,
    AgentConfig,
    AgentLoop,
    WorkItem,
    build_solver_bridge,
    context_budget,
    solver_executor_mode,
)
from refiner.workflows.solver.agent_tools import (
    AgentToolbox,
    command_tamper_reason,
    write_tamper_reason,
)


# ---------------------------------------------------------------------------
# Fakes and fixtures
# ---------------------------------------------------------------------------


def act(name, **args):
    return json.dumps({"thought": f"calling {name}", "action": name, "args": args})


class ScriptedProvider:
    """Replays scripted replies; records every request."""

    name = "gail"
    model = "qwen-test"

    def __init__(self, replies, *, window=16384):
        self.replies = list(replies)
        self.calls = []
        self.window = window

    def get_context_window(self):
        return self.window

    def _next(self, messages):
        if not self.replies:
            raise AssertionError("the model was called more often than scripted")
        reply = self.replies.pop(0)
        if callable(reply):
            reply = reply(messages)
        if isinstance(reply, Exception):
            raise reply
        return reply

    def predict(self, messages, max_tokens=None, temperature=0.2, system=None, timeout=None, reasoning_effort=None):
        self.calls.append({"kind": "predict", "messages": copy.deepcopy(messages), "system": system, "max_tokens": max_tokens})
        reply = self._next(messages)
        return SimpleNamespace(text=reply, raw={}, provider="gail", model=self.model)


class NativeProvider(ScriptedProvider):
    """Advertises native tools; scripted replies are lists of (tool, args)."""

    def supports_native_tools(self):
        return True

    def complete_with_tools(self, messages, tools, **kwargs):
        self.calls.append({"kind": "tools", "messages": copy.deepcopy(messages), "tools": tools, **kwargs})
        reply = self._next(messages)
        calls = [
            {"id": f"call_{len(self.calls)}_{index}", "type": "function", "function": {"name": name, "arguments": json.dumps(args)}}
            for index, (name, args) in enumerate(reply)
        ]
        return SimpleNamespace(text="", raw={"tool_calls": calls}, provider="gail", model=self.model)


@pytest.fixture(autouse=True)
def _venv_python_first(monkeypatch):
    # Verification runs ``python -m pytest`` through the sandbox PATH.
    monkeypatch.setenv("PATH", os.path.dirname(sys.executable) + os.pathsep + os.environ.get("PATH", ""))
    monkeypatch.delenv("REFINER_JOB_PATH", raising=False)
    monkeypatch.delenv("REFINER_SOLVER_COMMAND_POLICY_MODE", raising=False)
    monkeypatch.delenv("SOLVER_EXECUTOR", raising=False)


def _write(path, text):
    os.makedirs(os.path.dirname(str(path)), exist_ok=True)
    with open(str(path), "w", encoding="utf-8") as handle:
        handle.write(text)


@pytest.fixture()
def calc_project(tmp_path):
    root = tmp_path / "calc"
    _write(root / "pytest.ini", "[pytest]\npythonpath = .\n")
    _write(root / "calc.py", "def add(a, b):\n    return a - b\n")
    _write(root / "tests" / "test_calc.py", "from calc import add\n\n\ndef test_add():\n    assert add(2, 3) == 5\n")
    return root


def _bridge(root, *, allow_run=True):
    log, applied, results = [], [], []
    bridge = build_solver_bridge(
        project_root=str(root),
        solver_workspace=None,
        allowed_roots=[],
        allow_run=allow_run,
        prefer_workspace_new_files=False,
        actions_log=log,
        applied_steps=applied,
        hallucination_log=[],
        dataset_summary=None,
        eval_info=None,
        command_trust_store=None,
        command_results=results,
        executed_commands=[],
    )
    return bridge, log, applied


def _loop(provider, bridge, *, requires_code=True, config=None, explore_provider=None, text="Fix add() so 2 + 3 == 5."):
    item = WorkItem(source_path="requirements.md", requirements_text=text, requirement_ids=["REQ-001"], requires_code=requires_code)
    return AgentLoop(
        provider=provider,
        explore_provider=explore_provider,
        bridge=bridge,
        item=item,
        config=config or AgentConfig(initial_explore=False),
    )


FIX = {"path": "calc.py", "old_text": "return a - b", "new_text": "return a + b"}


# ---------------------------------------------------------------------------
# Protocols
# ---------------------------------------------------------------------------


def test_executor_is_off_by_default(monkeypatch):
    assert solver_executor_mode() == "batch"
    monkeypatch.setenv("SOLVER_EXECUTOR", "agent")
    assert solver_executor_mode() == "agent"


def test_json_protocol_reads_edits_verifies_and_finishes(calc_project):
    provider = ScriptedProvider(
        [
            act("read_file", path="calc.py"),
            act("edit_file", **FIX),
            act("run_verification"),
            act("finish", summary="add() now adds", evidence="pytest passes"),
            act("finish", summary="add() now adds", evidence="python -m pytest: 1 passed"),
        ]
    )
    bridge, log, applied = _bridge(calc_project)

    result = _loop(provider, bridge).run()

    assert result.finished, result.stop_reason
    assert (calc_project / "calc.py").read_text() == "def add(a, b):\n    return a + b\n"
    assert result.verification_passed is True
    assert any("pytest" in command for command in result.behavior_commands)
    assert applied[-1]["type"] == "replace_in_file" and applied[-1]["requirement_ids"] == ["REQ-001"]
    assert any(entry.startswith("Ran command:") and "pytest" in entry for entry in log)
    # The first warning asked for a test; the second finish accepted.
    assert "no test file was added or changed" in provider.calls[4]["messages"][-1]["content"]
    # Every request carries the pinned work item and the JSON protocol.
    for call in provider.calls:
        assert call["messages"][0]["content"].startswith("# Work item")
        assert "Fix add() so 2 + 3 == 5." in call["messages"][0]["content"]
        assert '"action"' in call["system"]


def test_native_protocol_sends_tools_and_returns_results_as_tool_messages(calc_project):
    provider = NativeProvider(
        [
            [("read_file", {"path": "calc.py"})],
            [("edit_file", FIX)],
            [("run_verification", {})],
            [("finish", {"summary": "fixed", "evidence": "pytest"})],
            [("finish", {"summary": "fixed", "evidence": "pytest"})],
        ]
    )
    bridge, _log, _applied = _bridge(calc_project)

    result = _loop(provider, bridge).run()

    assert result.finished and result.protocol == proto.PROTOCOL_NATIVE
    first = provider.calls[0]
    assert {tool["function"]["name"] for tool in first["tools"]} >= {"read_file", "edit_file", "run_command", "finish", "explore"}
    assert first["session_key"].startswith("refiner-solver-")
    second = provider.calls[1]["messages"]
    assert second[1]["role"] == "assistant" and second[1]["tool_calls"][0]["function"]["name"] == "read_file"
    assert second[2]["role"] == "tool" and second[2]["tool_call_id"] == second[1]["tool_calls"][0]["id"]
    assert "calc.py lines 1-2" in second[2]["content"]


def test_native_failure_falls_back_to_the_json_protocol(tmp_path):
    _write(tmp_path / "README.md", "# Notes\n")

    class _FlakyNative(NativeProvider):
        def complete_with_tools(self, messages, tools, **kwargs):
            raise LLMError("Gail rejected tools")

    provider = _FlakyNative(
        [
            act("read_file", path="README.md"),
            act("finish", summary="nothing to change", evidence="README read", no_verification_reason="documentation only"),
        ]
    )
    bridge, log, _ = _bridge(tmp_path)

    result = _loop(provider, bridge, requires_code=False).run()

    assert result.finished and result.protocol == proto.PROTOCOL_JSON
    assert result.no_verification_reason == "documentation only"
    assert any("switching to the JSON action protocol" in entry for entry in log)


def test_json_parser_is_tolerant_and_explains_errors():
    names = ["read_file", "finish"]
    fenced = 'Sure!\n```json\n{"thought": "look", "action": "read_file", "args": {"path": "a.py",},}\n```'
    turn = proto.parse_json_turn(fenced, names)
    assert turn.error is None and turn.calls[0].args == {"path": "a.py"}

    turn = proto.parse_json_turn('<think>{"x": 1}</think>{"tool": "finish", "arguments": "{\\"summary\\": \\"s\\"}"}', names)
    assert turn.calls[0].name == "finish" and turn.calls[0].args == {"summary": "s"}

    batch = json.dumps({"thought": "t", "actions": [{"action": "read_file", "args": {"path": str(i)}} for i in range(6)]})
    assert len(proto.parse_json_turn(batch, names, max_actions=4).calls) == 4

    assert "Unknown tool" in proto.parse_json_turn(act("rm_rf", path="/"), names).error
    assert "did not contain a JSON object" in proto.parse_json_turn("I will now fix it.", names).error


def test_unparseable_replies_stop_the_run(tmp_path):
    provider = ScriptedProvider(["thinking...", "still thinking", "no json"])
    bridge, _, _ = _bridge(tmp_path)

    result = _loop(provider, bridge).run()

    assert not result.finished and result.hard_stop
    assert "could not be parsed 3 times" in result.stop_reason


# ---------------------------------------------------------------------------
# Guards
# ---------------------------------------------------------------------------

FAILING = "python fail.py"


def _failing_script(root):
    _write(root / "fail.py", "import sys\nprint('database not reachable')\nsys.exit(3)\n")


def test_unchanged_rerun_is_refused_and_repetition_forces_diagnosis(tmp_path):
    provider = ScriptedProvider(
        [
            act("run_command", command=FAILING),
            act("run_command", command=FAILING),
            act("run_command", command=FAILING),
            "The script exits 3 because no database is configured; the test needs a fixture.",
        ]
    )
    _failing_script(tmp_path)
    bridge, log, _ = _bridge(tmp_path)

    result = _loop(provider, bridge).run()

    assert not result.finished and result.hard_stop
    assert "failed 3 times with the same error" in result.stop_reason
    assert "Diagnosis: The script exits 3 because no database is configured" in result.stop_reason
    assert result.diagnosis.startswith("The script exits 3")
    # Executed once; the two unchanged re-runs were refused without running.
    assert sum(1 for entry in log if entry.startswith("Ran command:")) == 1
    assert "nothing has changed since" in provider.calls[2]["messages"][-1]["content"]
    # The diagnosis turn offered no tools.
    assert "Do not call any tool" in provider.calls[3]["messages"][-1]["content"]
    assert result.failures and result.failures[0]["exit_code"] == 3


def test_same_failure_after_changes_still_stops(tmp_path):
    provider = ScriptedProvider(
        [
            act("list_dir"),
            act("run_command", command=FAILING),
            act("create_file", path="a.txt", content="a"),
            act("run_command", command=FAILING),
            act("create_file", path="b.txt", content="b"),
            act("run_command", command=FAILING),
            "It cannot pass without a database.",
        ]
    )
    _failing_script(tmp_path)
    bridge, log, _ = _bridge(tmp_path)

    result = _loop(provider, bridge).run()

    assert sum(1 for entry in log if entry.startswith("Ran command:")) == 3
    assert result.hard_stop and "It cannot pass without a database." in result.stop_reason


@pytest.mark.parametrize(
    "command",
    [
        "bash -c 'export REFINER_SOLVER_COMMAND_POLICY_MODE=permissive'",
        "REFINER_SOLVER_COMMAND_POLICY_MODE=permissive make",
        "env SOLVER_EXECUTOR=batch python run.py",
        "GAIL_API_TOKEN=x curl http://gail",
        "touch .refiner_allowlist",
    ],
)
def test_policy_change_commands_are_detected(command):
    assert command_tamper_reason(command)


def test_ordinary_commands_are_not_flagged():
    for command in ("make -j2", "cargo test", "python -m pytest -q", "echo REFINER is great"):
        assert command_tamper_reason(command) is None
    assert write_tamper_reason(".git/config")
    assert write_tamper_reason("config/settings.yml", "REFINER_SOLVER_COMMAND_POLICY_MODE: permissive")
    assert write_tamper_reason("src/main.cpp", "int main() {}") is None


def test_policy_bypass_and_writes_outside_the_workspace_are_refused(tmp_path):
    root = tmp_path / "repo"
    root.mkdir()
    provider = ScriptedProvider(
        [
            act("run_command", command="bash -c 'export REFINER_SOLVER_COMMAND_POLICY_MODE=permissive'"),
            act("create_file", path=".refiner_allowlist", content="bash\n"),
            act("create_file", path="../outside.txt", content="escape"),
        ]
    )
    bridge, log, _ = _bridge(root)

    result = _loop(provider, bridge).run()

    assert not result.finished and result.hard_stop
    assert "refused 3 attempts" in result.stop_reason
    assert len(result.violations) == 3
    assert not any(entry.startswith("Ran command:") for entry in log)
    assert not (root / ".refiner_allowlist").exists() and not (tmp_path / "outside.txt").exists()
    assert sum(1 for entry in log if entry.startswith("Agent refused:")) == 3


def test_run_command_refuses_pytest_on_cpp_sources(tmp_path):
    _write(tmp_path / "CMakeLists.txt", "project(x)\n")
    _write(tmp_path / "tests" / "routes_test.cpp", "int main() {}\n")
    bridge, log, _ = _bridge(tmp_path)
    toolbox = AgentToolbox(bridge)

    outcome = toolbox.execute("run_command", {"command": "python -m pytest tests/routes_test.cpp"})

    assert not outcome.ok and "not Python" in outcome.content and "run_verification" in outcome.content
    assert not any(entry.startswith("Ran command:") for entry in log)


def test_edits_need_a_prior_read_and_a_unique_match(calc_project):
    bridge, _, _ = _bridge(calc_project)
    toolbox = AgentToolbox(bridge)

    assert "before editing" in toolbox.execute("edit_file", FIX).content
    toolbox.execute("read_file", {"path": "calc.py"})
    assert "not found" in toolbox.execute("edit_file", {**FIX, "old_text": "return a * b"}).content
    _write(calc_project / "calc.py", "x = 1\nx = 1\n")
    toolbox.read_paths.add(str(calc_project / "calc.py"))
    assert "matches 2 places" in toolbox.execute("edit_file", {"path": "calc.py", "old_text": "x = 1", "new_text": "y"}).content


def test_secrets_and_git_internals_are_not_readable(tmp_path):
    _write(tmp_path / ".env", "TOKEN=secret\n")
    _write(tmp_path / ".git" / "config", "[core]\n")
    bridge, _, _ = _bridge(tmp_path)
    toolbox = AgentToolbox(bridge)

    assert "credentials" in toolbox.execute("read_file", {"path": ".env"}).content
    assert "credentials" in toolbox.execute("read_file", {"path": ".git/config"}).content
    assert "outside the project" in toolbox.execute("read_file", {"path": "/etc/passwd"}).content


# ---------------------------------------------------------------------------
# Finish gates
# ---------------------------------------------------------------------------


def test_finish_needs_a_change_for_code_work(calc_project):
    bridge, _, _ = _bridge(calc_project)
    toolbox = AgentToolbox(bridge, requires_code=True)

    outcome = toolbox.execute("finish", {"summary": "done", "evidence": "trust me"})

    assert not outcome.finished and "none was made" in outcome.content


def test_finish_runs_stale_verification_and_refuses_on_failure(calc_project):
    bridge, _, _ = _bridge(calc_project)
    toolbox = AgentToolbox(bridge, requires_code=True)
    toolbox.execute("read_file", {"path": "calc.py"})
    toolbox.execute("edit_file", {"path": "calc.py", "old_text": "return a - b", "new_text": "return a * b"})

    outcome = toolbox.execute("finish", {"summary": "done", "evidence": "-"})

    assert not outcome.finished
    assert "verification did not pass" in outcome.content and "FAILED" in outcome.content
    assert toolbox.verified_version == toolbox.state_version


def test_finish_without_applicable_verification_needs_a_reason(tmp_path):
    _write(tmp_path / "README.md", "# x\n")
    bridge, _, _ = _bridge(tmp_path)
    toolbox = AgentToolbox(bridge, requires_code=False)

    first = toolbox.execute("finish", {"summary": "s", "evidence": "e"})
    second = toolbox.execute("finish", {"summary": "s", "evidence": "e"})

    assert not first.finished and "no_verification_reason" in first.content
    assert second.finished and toolbox.no_verification_reason


# ---------------------------------------------------------------------------
# Context management and the explorer
# ---------------------------------------------------------------------------


def test_compaction_keeps_the_pinned_briefing_inside_the_budget(tmp_path):
    lines = "\n".join(f"line {n}: " + "x" * 70 for n in range(1, 2001))
    _write(tmp_path / "big.txt", lines)
    reads = [act("read_file", path="big.txt", start_line=1 + 150 * n, end_line=150 * (n + 1)) for n in range(10)]
    provider = ScriptedProvider(
        reads + [act("finish", summary="read it", evidence="-", no_verification_reason="nothing to build")],
        window=6144,
    )
    bridge, _, _ = _bridge(tmp_path)

    result = _loop(provider, bridge, requires_code=False, text="WORK-ITEM-MARKER: summarise big.txt").run()

    assert result.finished
    assert result.compacted_turns > 0
    budget = context_budget(6144)
    for call in provider.calls:
        assert proto.message_chars(call["messages"]) <= budget.input_chars
        assert "WORK-ITEM-MARKER" in call["messages"][0]["content"]
        assert call["max_tokens"] == budget.output_tokens
    assert "Progress so far (older turns, compacted)" in provider.calls[-1]["messages"][0]["content"]


def test_work_item_too_large_for_the_window_stops_clearly(tmp_path):
    provider = ScriptedProvider([])
    bridge, _, _ = _bridge(tmp_path)

    result = _loop(provider, bridge, text="x" * 50_000).run()

    assert not result.finished and result.hard_stop
    assert "do not fit" in result.stop_reason and provider.calls == []


@pytest.fixture()
def plain_project(tmp_path):
    """Python source without tests or config: no verification applies."""
    root = tmp_path / "plain"
    _write(root / "calc.py", "def add(a, b):\n    return a - b\n")
    return root


def test_explorer_runs_first_with_fresh_read_only_context(plain_project):
    calc_project = plain_project
    explorer = ScriptedProvider(
        [
            act("edit_file", **FIX),
            act("list_dir", path="."),
            act("report", findings="calc.py defines add(); tests/test_calc.py covers it; verify with pytest."),
        ]
    )
    main = ScriptedProvider([act("finish", summary="s", evidence="e", no_verification_reason="exploration only")])
    bridge, _, _ = _bridge(calc_project)
    config = AgentConfig(initial_explore=True)

    result = _loop(main, bridge, requires_code=False, config=config, explore_provider=explorer).run()

    assert result.finished
    assert "calc.py defines add()" in result.explore_findings
    briefing = main.calls[0]["messages"][0]["content"]
    assert "## Exploration findings" in briefing and "calc.py defines add()" in briefing
    # The explorer could not edit, and its context never reached the main loop.
    assert (calc_project / "calc.py").read_text().endswith("return a - b\n")
    assert "Unknown tool(s): edit_file" in explorer.calls[1]["messages"][-1]["content"]
    assert not any("list_dir" in m["content"] for m in main.calls[0]["messages"][1:])
    assert explorer.calls[0]["system"] != main.calls[0]["system"]


def test_explore_tool_returns_bounded_findings_to_the_main_loop(plain_project):
    calc_project = plain_project
    provider = ScriptedProvider(
        [
            act("explore", question="where is add?"),
            act("report", findings="F" * 5000),
            act("finish", summary="s", evidence="e", no_verification_reason="none"),
        ]
    )
    bridge, _, _ = _bridge(calc_project)

    result = _loop(provider, bridge, requires_code=False).run()

    assert result.finished
    tool_result = provider.calls[2]["messages"][-1]["content"]
    assert "explore(question=where is add?) -> ok" in tool_result
    assert len(tool_result) < 2000


# ---------------------------------------------------------------------------
# End to end through run_project_solver
# ---------------------------------------------------------------------------


def test_run_project_solver_uses_the_agent_executor(monkeypatch, calc_project):
    requirements = calc_project / "requirements.md"
    requirements.write_text("Fix the add() function in calc.py so that add(2, 3) returns 5.\n", encoding="utf-8")
    output_path = calc_project / "project_solution.json"
    script = [
        act("read_file", path="calc.py"),
        act("edit_file", **FIX),
        act("read_file", path="tests/test_calc.py"),
        act(
            "edit_file",
            path="tests/test_calc.py",
            old_text="    assert add(2, 3) == 5\n",
            new_text="    assert add(2, 3) == 5\n    assert add(-1, 1) == 0\n",
        ),
        act("run_verification"),
        act("finish", summary="add() adds; test extended", evidence="python -m pytest: 1 passed"),
    ]

    class _SolverProvider(ScriptedProvider):
        def predict(self, messages, max_tokens=None, temperature=0.2, system=None, timeout=None, reasoning_effort=None):
            if system and system.startswith(SYSTEM_PROMPT):
                return super().predict(messages, max_tokens, temperature, system, timeout, reasoning_effort)
            return SimpleNamespace(text="{}", raw={}, provider="gail", model=self.model)

        def cleanup(self):
            return None

    provider = _SolverProvider(script)
    events = []
    monkeypatch.setattr(project_solver, "build_workflow_provider", lambda **_kwargs: provider)
    monkeypatch.setattr(project_solver, "describe_provider", lambda _provider: {"name": "gail"})
    monkeypatch.setattr(project_solver, "provider_log_summary", lambda _provider: "gail")
    monkeypatch.setenv("SOLVER_TRY_OLLAMA_FIRST", "0")
    monkeypatch.setenv("SOLVER_REPO_RAG", "0")
    monkeypatch.setenv("SOLVER_EXECUTOR", "agent")
    monkeypatch.setenv("SOLVER_AGENT_INITIAL_EXPLORE", "0")

    project_solver.run_project_solver(
        str(calc_project),
        requirements_path=str(requirements),
        output_path=str(output_path),
        llm_provider="openai",
        llm_model="qwen-test",
        ollama_base_url=None,
        llm_max_tokens=4096,
        llm_temperature=0.2,
        llm_timeout=30,
        llm_reasoning_effort=None,
        llm_api_key=None,
        allow_run=True,
        max_steps=40,
        max_iterations=3,
        progress_callback=events.append,
    )

    assert provider.replies == []
    assert (calc_project / "calc.py").read_text().endswith("return a + b\n")
    report = json.loads(output_path.read_text(encoding="utf-8"))
    agent_plans = [plan for plan in report["plans"] if plan.get("executor") == "agent"]
    assert len(agent_plans) == 1 and agent_plans[0]["done"] is True
    assert agent_plans[0]["agent"]["verification_passed"] is True
    summary = report["completion_summary"]
    assert summary["steps_applied"] >= 3
    assert not summary["incomplete_sources"], summary
    assert summary["status"] == "complete", summary["completion_blockers"]
    assert report["status"] == "complete"
    assert any(event.get("phase") == "agent" and event.get("executor") == "agent" for event in events)
    assert any(event.get("tool") == "edit_file" for event in events)


def test_finishing_again_after_failed_verification_counts_as_a_repeat(calc_project):
    provider = ScriptedProvider(
        [
            act("read_file", path="calc.py"),
            act("edit_file", path="calc.py", old_text="return a - b", new_text="return a * b"),
            act("finish", summary="done", evidence="-"),  # verification runs and fails
            act("finish", summary="done", evidence="-"),  # unchanged: repeat 2
            act("finish", summary="done", evidence="-"),  # unchanged: repeat 3 -> diagnosis
            "add() multiplies instead of adding.",
        ]
    )
    bridge, _, _ = _bridge(calc_project)

    result = _loop(provider, bridge).run()

    assert not result.finished and result.hard_stop
    assert "Diagnosis: add() multiplies instead of adding." in result.stop_reason
    assert result.verification_passed is False


def test_finish_without_commands_records_why_nothing_was_verified(calc_project):
    bridge, _, _ = _bridge(calc_project, allow_run=False)
    toolbox = AgentToolbox(bridge, requires_code=True)
    toolbox.execute("read_file", {"path": "calc.py"})
    toolbox.execute("read_file", {"path": "tests/test_calc.py"})
    toolbox.execute("edit_file", FIX)
    toolbox.execute(
        "edit_file",
        {"path": "tests/test_calc.py", "old_text": "== 5\n", "new_text": "== 5\n    assert add(0, 0) == 0\n"},
    )
    assert "disabled" in toolbox.execute("run_command", {"command": "python -m pytest"}).content

    first = toolbox.execute("finish", {"summary": "fixed", "evidence": "-"})
    second = toolbox.execute("finish", {"summary": "fixed", "evidence": "-"})

    assert not first.finished and "no test suite ran" in first.content
    assert second.finished and "commands are disabled" in toolbox.no_verification_reason
