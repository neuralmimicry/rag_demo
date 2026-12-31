"""Grounded outcome records for LLM candidate selection.

Refiner and Gail pick one LLM answer from several candidates with a quality
heuristic.  That heuristic has never been checked against what the answer
actually did.  This module records the three facts that check needs, as
structured events beside the existing ``llm_request`` events:

``llm_selection``
    Which candidate a selector picked, with every candidate's heuristic
    quality, score, latency and status.  Emitted for each successful
    ``LLMProvider.predict`` whose response carries selection metadata
    (Refiner's ``raw["refiner_ai"]`` or Gail's ``raw["trace"]``).

``llm_verdict``
    What the task itself said about one answer: the plan JSON parsed or not,
    the plan was usable or rejected, its change passed verification or not.
    A verdict names the ``call_id`` of the answer it judges and carries that
    answer's selection summary, so it stands on its own.

``job_outcome``
    How a Refiner job ended, with one failure-cause tag taken from the point
    where the job runner knew why it stopped.

The events join on ``call_id`` and ``job_id``.  ``refiner.ai.outcome_report``
reads them back.  Nothing here changes a selection: this is the record a
verifier-first or learned selector is later measured against.
"""

from __future__ import annotations

import json
import os
import re
import threading
import time
import uuid
from typing import Any, Dict, List, Mapping, Optional, Sequence

from refiner.security_utils import redact_text

EVENT_SELECTION = "llm_selection"
EVENT_VERDICT = "llm_verdict"
EVENT_JOB_OUTCOME = "job_outcome"

VERDICTS = ("pass", "fail", "inconclusive")

# Candidate fields worth keeping in an event.  Both selectors' candidate
# summaries share these names (Gail flattens CandidateSummary into each
# CandidateInvocationSummary; Refiner's orchestration mirrors it).
_CANDIDATE_FIELDS = (
    "candidate_id",
    "provider",
    "model",
    "resolved_model",
    "source",
    "host_id",
    "latency_ms",
    "quality",
    "score",
    "status",
    "error_class",
    "call_id",
)
_SELECTED_FIELDS = ("candidate_id", "provider", "model", "resolved_model", "source", "host_id")

_DETAIL_LIMIT = 240
_APPEND_LOCK = threading.Lock()


def new_call_id() -> str:
    """A fresh identifier for one ``predict`` call."""
    return uuid.uuid4().hex


def current_job_id() -> Optional[str]:
    """The Refiner job this process works for, if it is a job process."""
    value = str(os.getenv("REFINER_JOB_ID") or "").strip()
    return value or None


def _iso_now() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def event_text(value: Any) -> Optional[str]:
    """Free text for an event: secrets masked as in the logs, on one line, then cut."""
    text = " ".join(redact_text(str(value or "")).split())
    if not text:
        return None
    if len(text) > _DETAIL_LIMIT:
        return text[: _DETAIL_LIMIT - 3].rstrip() + "..."
    return text


def _pick(entry: Mapping[str, Any], fields: Sequence[str]) -> Dict[str, Any]:
    out: Dict[str, Any] = {}
    for key in fields:
        value = entry.get(key)
        if value is None or value == "":
            continue
        out[key] = value
    return out


def _layer(selector: str, meta: Mapping[str, Any]) -> Optional[Dict[str, Any]]:
    candidates = meta.get("candidates")
    if not isinstance(candidates, list) or not candidates:
        return None
    selected = meta.get("selected") if isinstance(meta.get("selected"), dict) else {}
    mode = meta.get("selection_mode")
    return {
        "selector": selector,
        "workflow": meta.get("workflow"),
        "role": meta.get("role"),
        "selection_mode": str(mode) if mode is not None else None,
        "returned_early": bool(meta.get("returned_early")),
        "selected": _pick(selected, _SELECTED_FIELDS),
        "candidates": [_pick(item, _CANDIDATE_FIELDS) for item in candidates if isinstance(item, dict)],
    }


def selection_from_raw(raw: Any) -> Optional[Dict[str, Any]]:
    """The outermost selection recorded in a response's ``raw`` payload.

    Refiner's orchestration wraps a child's raw payload and adds
    ``refiner_ai``; that outer layer is the selection the caller saw, and
    each of its candidates carries the child call's ``call_id``.  Without it,
    a Gail ``trace`` is the selection, keyed by Gail's ``request_id``.
    """
    if not isinstance(raw, dict):
        return None
    refiner_meta = raw.get("refiner_ai")
    if isinstance(refiner_meta, dict):
        layer = _layer("refiner", refiner_meta)
        if layer:
            return layer
    trace = raw.get("trace")
    if isinstance(trace, dict):
        layer = _layer("gail", trace)
        if layer:
            request_id = raw.get("request_id")
            if request_id:
                layer["gail_request_id"] = str(request_id)
            return layer
    return None


def selection_event(
    raw: Any,
    *,
    call_id: str,
    category: Optional[str] = None,
) -> Optional[Dict[str, Any]]:
    """An ``llm_selection`` event for a response, or None if nothing was selected."""
    selection = selection_from_raw(raw)
    if not selection:
        return None
    event: Dict[str, Any] = {
        "type": EVENT_SELECTION,
        "ts": time.time(),
        "at": _iso_now(),
        "call_id": call_id,
        "category": category,
        **selection,
    }
    job_id = current_job_id()
    if job_id:
        event["job_id"] = job_id
    return event


def _subject_call(subject: Any) -> tuple:
    if isinstance(subject, str):
        return subject.strip() or None, None
    call_id = getattr(subject, "call_id", None)
    raw = getattr(subject, "raw", None)
    return (str(call_id).strip() or None) if call_id else None, raw


def verdict_event(
    subject: Any,
    *,
    check: str,
    verdict: str,
    detail: Any = None,
    evidence: Optional[Mapping[str, Any]] = None,
) -> Optional[Dict[str, Any]]:
    """An ``llm_verdict`` event, or None when the subject has no call id.

    ``subject`` is the ``LLMResponse`` being judged, or its ``call_id``.
    ``verdict`` is ``pass``, ``fail`` or ``inconclusive``.
    """
    call_id, raw = _subject_call(subject)
    if not call_id:
        return None
    cleaned_verdict = str(verdict or "").strip().lower()
    if cleaned_verdict not in VERDICTS:
        raise ValueError(f"verdict must be one of {VERDICTS}, not {verdict!r}")
    event: Dict[str, Any] = {
        "type": EVENT_VERDICT,
        "ts": time.time(),
        "at": _iso_now(),
        "call_id": call_id,
        "check": str(check),
        "verdict": cleaned_verdict,
    }
    clipped = event_text(detail)
    if clipped:
        event["detail"] = clipped
    if evidence:
        event["evidence"] = {str(key): value for key, value in evidence.items() if value is not None}
    selection = selection_from_raw(raw)
    if selection:
        event["selection"] = selection
    provider = getattr(subject, "provider", None)
    model = getattr(subject, "model", None)
    if provider:
        event["provider"] = str(provider)
    if model:
        event["model"] = str(model)
    job_id = current_job_id()
    if job_id:
        event["job_id"] = job_id
    return event


def record_verdict(
    subject: Any,
    *,
    check: str,
    verdict: str,
    detail: Any = None,
    evidence: Optional[Mapping[str, Any]] = None,
) -> Optional[Dict[str, Any]]:
    """Emit an ``llm_verdict`` through the structured event channel.

    Never raises for a bad subject: a check that cannot name its answer is
    simply not recorded.  An unknown verdict word is a programming error and
    does raise.
    """
    event = verdict_event(subject, check=check, verdict=verdict, detail=detail, evidence=evidence)
    if event is None:
        return None
    from refiner.ai.llm_providers import _emit_structured_event

    _emit_structured_event(event)
    return event


# ---------------------------------------------------------------------------
# Job outcomes
# ---------------------------------------------------------------------------

_BLOCKED_CAUSES = (
    (re.compile(r"missing repository context", re.I), "blocked_no_repository"),
    (re.compile(r"Repo create failed", re.I), "blocked_starter_repo_create_failed"),
    (re.compile(r"already exists and was not created", re.I), "blocked_starter_repo_exists"),
    (re.compile(r"Invalid username or token|Authentication failed|could not read Username", re.I), "blocked_git_auth"),
    (re.compile(r"git clone failed", re.I), "blocked_git_clone"),
    (re.compile(r"refused|Guardrail|policy|not allowed|Work branch", re.I), "blocked_policy"),
)

_FINALIZE_CAUSES = (
    (re.compile(r"GitHub Actions build gate pending", re.I), "finalize_gate_pending"),
    (re.compile(r"GitHub Actions build gate failed", re.I), "finalize_gate_failed"),
    (re.compile(r"Invalid username or token|Authentication failed", re.I), "finalize_push_auth"),
)

_PLANNER_CAUSES = {
    "empty_plan": "planner_empty_plan",
    "repeated_plan": "planner_repeated_plan",
    "planner_timeout": "planner_timeout",
    "planner_llm_error": "planner_llm_error",
}


def _first_match(text: str, table: Sequence[tuple], default: str) -> str:
    for pattern, cause in table:
        if pattern.search(text):
            return cause
    return default


def _count(value: Any) -> int:
    if isinstance(value, (list, tuple, dict, set)):
        return len(value)
    try:
        return int(value or 0)
    except (TypeError, ValueError):
        return 0


def job_outcome_cause(
    *,
    status: str,
    exit_code: Optional[int] = None,
    solution: Optional[Mapping[str, Any]] = None,
    blocked_error: Optional[str] = None,
    finalize_error: Optional[str] = None,
    stage_error: Optional[str] = None,
) -> str:
    """One failure-cause tag for a finished job.

    ``solution`` is the solver's output document (``project_solution.json``)
    when there is one.  The order follows the job runner: a job blocked
    before it ran, a stage that failed to start, a stop, a clean completion,
    then a finalize failure, then what the solver's own report says.
    """
    cleaned_status = str(status or "").strip().lower()
    if blocked_error:
        return _first_match(blocked_error, _BLOCKED_CAUSES, "blocked_other")
    if stage_error:
        return stage_error
    if cleaned_status == "stopped":
        return "stopped"
    if cleaned_status == "completed":
        return "completed"
    if finalize_error:
        return _first_match(finalize_error, _FINALIZE_CAUSES, "finalize_failed")
    if not isinstance(solution, Mapping):
        return "crash" if exit_code not in (0, None) else "no_report"
    summary = solution.get("completion_summary") if isinstance(solution.get("completion_summary"), Mapping) else {}
    planner_failure = solution.get("planner_failure") if isinstance(solution.get("planner_failure"), Mapping) else {}
    steps = _count(summary.get("steps_applied_total") or summary.get("steps_applied"))
    if steps == 0:
        return _PLANNER_CAUSES.get(str(planner_failure.get("type") or ""), "no_steps")
    if _count(summary.get("unresolved_verification_failures")) > 0:
        return "verification_unresolved"
    if "live_evidence_required" in (summary.get("completion_blockers") or []) and not summary.get("needs_more_iterations"):
        return "needs_live_evidence"
    if summary.get("needs_more_iterations") or _count(summary.get("incomplete_sources")) > 0:
        return "incomplete"
    return "failed_other"


def job_outcome_event(
    *,
    job_id: str,
    status: str,
    exit_code: Optional[int],
    cause: str,
    workflow: Optional[str] = None,
    detail: Any = None,
    targets: Optional[Sequence[str]] = None,
    repo: Optional[str] = None,
    resume_count: Optional[int] = None,
) -> Dict[str, Any]:
    event: Dict[str, Any] = {
        "type": EVENT_JOB_OUTCOME,
        "ts": time.time(),
        "at": _iso_now(),
        "job_id": job_id,
        "status": str(status or ""),
        "exit_code": exit_code,
        "cause": cause,
    }
    if workflow:
        event["workflow"] = workflow
    clipped = event_text(detail)
    if clipped:
        event["detail"] = clipped
    if targets:
        event["targets"] = [str(item) for item in targets]
    if repo:
        event["repo"] = repo
    if resume_count:
        event["resume_count"] = int(resume_count)
    return event


def append_event(path: str, event: Mapping[str, Any]) -> bool:
    """Append one event to a JSONL file; False if it could not be written."""
    if not path:
        return False
    try:
        directory = os.path.dirname(path)
        if directory:
            os.makedirs(directory, exist_ok=True)
        line = json.dumps(dict(event), ensure_ascii=True, sort_keys=True)
        with _APPEND_LOCK:
            with open(path, "a", encoding="utf-8") as handle:
                handle.write(line + "\n")
        return True
    except Exception:
        return False


def read_events(path: str, types: Optional[Sequence[str]] = None) -> List[Dict[str, Any]]:
    """Events from a JSONL file, skipping lines that do not parse."""
    wanted = set(types) if types else None
    events: List[Dict[str, Any]] = []
    try:
        handle = open(path, "r", encoding="utf-8", errors="replace")
    except OSError:
        return events
    with handle:
        for line in handle:
            line = line.strip()
            if not line:
                continue
            try:
                event = json.loads(line)
            except json.JSONDecodeError:
                continue
            if not isinstance(event, dict):
                continue
            if wanted is not None and event.get("type") not in wanted:
                continue
            events.append(event)
    return events
