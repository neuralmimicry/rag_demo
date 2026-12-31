"""Verifier-first answer selection (R1b).

With several candidates and a caller-scoped verifier, the first answer that
passes wins and ends the wait. If none passes, the score decides as before.
Every verified answer gets a ``select:<check>`` verdict. With one candidate,
or with no verifier, nothing changes.
"""

import json
import threading
import time

import pytest

from refiner.ai import outcome_events as oe
from refiner.ai.orchestration import ConcurrentLLMProvider, ProviderCandidate, ProviderMetricsStore
from refiner.ai.verification import (
    Verification,
    current_verifier,
    json_object_verifier,
    run_verifier,
    verifier_scope,
)
from refiner.llm_providers import LLMProvider, LLMResponse, register_event_callback, unregister_event_callback
from refiner.workflows.solver import project_solver


class _Timed(LLMProvider):
    """Answers ``text`` after ``delay`` seconds, or after ``release`` is set."""

    def __init__(self, name, text, *, delay=0.0, release=None):
        super().__init__()
        self.name = name
        self.model = name
        self.text = text
        self.delay = delay
        self.release = release
        self.finished = threading.Event()

    def _predict_impl(self, messages, max_tokens=None, temperature=0.2, system=None, timeout=None, reasoning_effort=None):
        if self.release is not None:
            self.release.wait(5)
        elif self.delay:
            time.sleep(self.delay)
        self.finished.set()
        return LLMResponse(text=self.text, raw={}, provider="ollama", model=self.name)

    def cleanup(self):
        return None


def _orchestrator(tmp_path, providers, **over):
    candidates = [
        ProviderCandidate(provider=p, provider_type="ollama", model=p.name, source="test", weight=float(len(providers) - i))
        for i, p in enumerate(providers)
    ]
    settings = dict(
        candidates=candidates,
        workflow="project_solver",
        role="planner",
        metrics_store=ProviderMetricsStore(str(tmp_path / "metrics.json")),
        selection_mode="best_quality",
        max_candidates=len(candidates),
        health_ttl_sec=0.0,
        early_success_enabled=False,
        early_success_settle_sec=0.0,
        early_success_min_quality=0.0,
        candidate_timeout_cap_sec=None,
    )
    settings.update(over)
    return ConcurrentLLMProvider(**settings)


@pytest.fixture
def events(monkeypatch):
    monkeypatch.delenv("REFINER_EVENTS_FILE", raising=False)
    monkeypatch.delenv("REFINER_JOB_ID", raising=False)
    seen = []
    register_event_callback(seen.append)
    try:
        yield seen
    finally:
        unregister_event_callback(seen.append)


def _selection_verdicts(seen, check):
    return [e for e in seen if e.get("type") == oe.EVENT_VERDICT and e.get("check") == f"select:{check}"]


def _has_key(key):
    return json_object_verifier(required_keys=(key,))


# -- the scope -----------------------------------------------------------------


def test_scope_is_set_inside_the_block_and_restored_after():
    outer = _has_key("a")
    inner = _has_key("b")
    assert current_verifier() is None
    with verifier_scope("outer", outer):
        assert current_verifier() == ("outer", outer)
        with verifier_scope("inner", inner):
            assert current_verifier() == ("inner", inner)
        assert current_verifier() == ("outer", outer)
    assert current_verifier() is None


def test_a_broken_verifier_is_inconclusive_never_a_pass():
    def boom(text):
        raise RuntimeError("bad check")

    assert run_verifier(boom, "{}").verdict == "inconclusive"
    assert run_verifier(lambda text: "yes", "{}").verdict == "inconclusive"


def test_json_object_verifier():
    verify = _has_key("plan")
    assert verify('{"plan": []}').passed
    assert verify('```json\n{"plan": []}\n```').passed
    assert verify("not json").verdict == "fail"
    assert verify("[1, 2]").detail == "the answer held no JSON object"
    assert verify('{"steps": []}').evidence == {"missing": ["plan"]}


# -- selection -------------------------------------------------------------------


def test_first_verified_pass_wins_and_ends_the_wait(events, tmp_path):
    release_slow = threading.Event()
    fast_bad = _Timed("fast-bad", '{"nope": 1}')
    good = _Timed("good", '{"plan": [1]}', delay=0.2)
    slow = _Timed("slow", '{"plan": [2]}', release=release_slow)
    orchestrator = _orchestrator(tmp_path, [fast_bad, good, slow])
    try:
        with verifier_scope("structured_plan_json", _has_key("plan")):
            response = orchestrator.predict([{"role": "user", "content": "plan"}])
        # Returned while the slow candidate was still blocked: no settle wait.
        slow_finished_before_return = slow.finished.is_set()
    finally:
        release_slow.set()

    assert json.loads(response.text) == {"plan": [1]}
    assert not slow_finished_before_return
    meta = response.raw["refiner_ai"]
    assert meta["returned_early"] is True
    assert meta["verification"] == {
        "check": "structured_plan_json", "verified": 2, "passed": 1, "failed": 1, "inconclusive": 0,
        "chosen_by": "verifier",
    }
    verdicts = {e["evidence"]["candidate_id"]: e for e in _selection_verdicts(events, "structured_plan_json")}
    assert len(verdicts) == 2
    chosen = [e for e in verdicts.values() if e["evidence"]["chosen"]]
    assert len(chosen) == 1 and chosen[0]["verdict"] == "pass"
    assert sorted(e["verdict"] for e in verdicts.values()) == ["fail", "pass"]
    # Each verdict names the child answer it judged, not the outer one.
    assert all(e["call_id"] != response.call_id for e in verdicts.values())


def test_without_a_pass_the_score_decides_and_every_answer_is_judged(events, tmp_path):
    a = _Timed("a", '{"x": 1}')
    b = _Timed("b", "plain words", delay=0.05)
    orchestrator = _orchestrator(tmp_path, [a, b])
    with verifier_scope("structured_plan_json", _has_key("plan")):
        response = orchestrator.predict([{"role": "user", "content": "plan"}])

    meta = response.raw["refiner_ai"]
    assert meta["verification"]["chosen_by"] == "score"
    assert meta["verification"]["verified"] == 2 and meta["verification"]["passed"] == 0
    assert [c["verdict"] for c in meta["candidates"]] == ["fail", "fail"]
    assert len(_selection_verdicts(events, "structured_plan_json")) == 2


def test_a_broken_verifier_does_not_pick_an_answer(events, tmp_path):
    def boom(text):
        raise RuntimeError("bad check")

    orchestrator = _orchestrator(tmp_path, [_Timed("a", "{}"), _Timed("b", "{}", delay=0.05)])
    with verifier_scope("c", boom):
        response = orchestrator.predict([{"role": "user", "content": "x"}])
    meta = response.raw["refiner_ai"]["verification"]
    assert meta["chosen_by"] == "score" and meta["inconclusive"] == 2


def test_one_candidate_is_not_verified(events, tmp_path):
    orchestrator = _orchestrator(tmp_path, [_Timed("only", '{"nope": 1}')])
    with verifier_scope("structured_plan_json", _has_key("plan")):
        response = orchestrator.predict([{"role": "user", "content": "plan"}])
    assert response.raw["refiner_ai"]["verification"] is None
    assert _selection_verdicts(events, "structured_plan_json") == []


def test_without_a_verifier_selection_is_unchanged(events, tmp_path):
    a = _Timed("a", '{"x": 1}')
    b = _Timed("b", '{"plan": [1]}', delay=0.05)
    response = _orchestrator(tmp_path, [a, b]).predict([{"role": "user", "content": "plan"}])
    meta = response.raw["refiner_ai"]
    assert meta["verification"] is None
    assert [c["verdict"] for c in meta["candidates"]] == [None, None]
    assert not [e for e in events if str(e.get("check", "")).startswith("select:")]


def test_worker_threads_do_not_inherit_the_scope(tmp_path):
    seen = []

    class _Probe(_Timed):
        def _predict_impl(self, *args, **kwargs):
            seen.append(current_verifier())
            return super()._predict_impl(*args, **kwargs)

    orchestrator = _orchestrator(tmp_path, [_Probe("a", "{}"), _Probe("b", "{}")])
    with verifier_scope("c", _has_key("plan")):
        orchestrator.predict([{"role": "user", "content": "x"}])
    assert seen == [None, None]


# -- the solver's planner verifier -------------------------------------------------


def _plan(*steps, verification_steps=None):
    payload = {"plan": list(steps)}
    if verification_steps is not None:
        payload["verification_steps"] = verification_steps
    return json.dumps(payload)


WRITE = {"type": "write_file", "path": "README.md", "content": "hello"}


def test_planner_verifier_mirrors_the_solver_checks():
    verify = project_solver._plan_answer_verifier(requires_code=True, allow_run=False)
    assert verify(_plan(WRITE)).passed
    assert verify("not json").verdict == "fail"
    assert verify('{"answer": 1}').detail == "missing plan list"
    assert verify(_plan()).detail == "empty plan"
    assert verify(_plan({"type": "note", "description": "think"})).detail == "no actionable steps"
    assert verify(_plan({"type": "run_command", "command": "make"})).detail == "no file changes when run_command disabled"
    assert project_solver._plan_answer_verifier(requires_code=False, allow_run=False)(
        _plan({"type": "note", "description": "explain"})
    ).passed


def test_planner_verifier_refuses_a_plan_already_returned():
    from refiner.workflows.solver.reliability import plan_fingerprint

    check = {"type": "run_command", "command": "pytest -q"}
    seen = {plan_fingerprint([WRITE, check]): 1}
    verify = project_solver._plan_answer_verifier(requires_code=True, allow_run=True, seen_fingerprints=seen)
    repeated = verify(_plan(WRITE, verification_steps=[check]))
    assert repeated.verdict == "fail" and repeated.evidence == {"repeat_count": 2}
    assert verify(_plan(WRITE)).passed


def test_solver_scopes_its_planner_and_audit_calls():
    import inspect

    source = inspect.getsource(project_solver)
    assert source.count('verifier_scope("solver_plan_usable"') == 2
    assert source.count('verifier_scope("audit_json"') == 1


def test_structured_plans_are_verified_at_selection():
    import inspect

    from assistant_pipeline import service

    assert 'verifier_scope("structured_plan_json"' in inspect.getsource(service)
