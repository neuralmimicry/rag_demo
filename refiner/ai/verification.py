"""Verifier-first answer selection (R1b).

A caller that can check an answer says so around its LLM call:

    with verifier_scope("structured_plan_json", verifier):
        response = provider.predict(...)

When the provider races several candidates (``ConcurrentLLMProvider``), it
runs the verifier on each answer as it arrives. The first answer that
passes wins and ends the wait, so no settle time is needed. If none passes,
the usual score decides, as before. Every candidate's verdict is recorded
as an ``llm_verdict`` event with check ``select:<check>``, which gives the
selection learner (R1c) labels for the answers that were not chosen too.

With a single candidate nothing changes. The caller's own downstream
verdict, as recorded since R1a, is the label.

The scope is a context variable, so it reaches only the caller's own thread.
Providers that the orchestrator runs on worker threads do not see it, and an
answer is never verified twice.
"""

from __future__ import annotations

import json
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, Iterator, Mapping, Optional, Tuple

SELECTION_CHECK_PREFIX = "select:"


@dataclass(frozen=True)
class Verification:
    verdict: str  # "pass", "fail" or "inconclusive"
    detail: str = ""
    evidence: Mapping[str, Any] = field(default_factory=dict)

    @property
    def passed(self) -> bool:
        return self.verdict == "pass"


Verifier = Callable[[str], Verification]

_SCOPE: ContextVar[Optional[Tuple[str, Verifier]]] = ContextVar("refiner_answer_verifier", default=None)


@contextmanager
def verifier_scope(check: str, verifier: Verifier) -> Iterator[None]:
    """Make ``verifier`` judge the answers of LLM calls made inside the block."""
    token = _SCOPE.set((str(check), verifier))
    try:
        yield
    finally:
        _SCOPE.reset(token)


def current_verifier() -> Optional[Tuple[str, Verifier]]:
    return _SCOPE.get()


def run_verifier(verifier: Verifier, text: str) -> Verification:
    """Run a verifier; a verifier that breaks is inconclusive, never a pass."""
    try:
        result = verifier(text)
    except Exception as exc:  # a broken check must not pick or drop an answer
        return Verification("inconclusive", f"verifier error: {type(exc).__name__}: {exc}")
    if not isinstance(result, Verification) or result.verdict not in ("pass", "fail", "inconclusive"):
        return Verification("inconclusive", "verifier returned no verdict")
    return result


def selection_check(check: str) -> str:
    return f"{SELECTION_CHECK_PREFIX}{check}"


# ---------------------------------------------------------------------------
# Verifiers shared by several call sites
# ---------------------------------------------------------------------------


def _default_json_extract(text: str) -> Any:
    cleaned = str(text or "").strip()
    if cleaned.startswith("```"):
        cleaned = cleaned.strip("`")
        if "\n" in cleaned:
            cleaned = cleaned.split("\n", 1)[1]
    return json.loads(cleaned)


def json_object_verifier(
    extract: Optional[Callable[[str], Any]] = None,
    *,
    required_keys: Tuple[str, ...] = (),
) -> Verifier:
    """Pass when the answer holds a JSON object with ``required_keys``."""
    parse = extract or _default_json_extract

    def verify(text: str) -> Verification:
        try:
            payload = parse(text)
        except (ValueError, TypeError) as exc:
            return Verification("fail", f"JSON parse failed: {exc}", {"answer_chars": len(text or "")})
        if not isinstance(payload, dict):
            return Verification("fail", "the answer held no JSON object", {"answer_chars": len(text or "")})
        missing = [key for key in required_keys if key not in payload]
        if missing:
            return Verification("fail", "missing keys: " + ", ".join(missing), {"missing": missing})
        return Verification("pass")

    return verify


def verification_summary(results: Mapping[str, Verification]) -> Dict[str, Any]:
    """Counts for the selection record: how many answers were verified and passed."""
    verdicts = [v.verdict for v in results.values()]
    return {
        "verified": len(verdicts),
        "passed": verdicts.count("pass"),
        "failed": verdicts.count("fail"),
        "inconclusive": verdicts.count("inconclusive"),
    }
