"""Report how LLM selections fared against ground truth.

Reads the ``llm_selection``, ``llm_verdict`` and ``job_outcome`` events that
``refiner.ai.outcome_events`` records, from every job directory under the job
root and from the web process's ``outcomes/verdicts-*.jsonl`` files.  Jobs that
finished before ``job_outcome`` existed are given a cause from their
``job.json``, solver report and log, marked ``backfilled``.

The report answers three questions:

* Why do jobs end?  Counts per cause, recorded and backfilled.
* How often does each answering model pass each check?
* Does the selectors' heuristic quality score predict a pass?  For every
  check, the probability that a passing answer scored higher than a failing
  one (0.5 means the score carries no information about the outcome).

Usage::

    python -m refiner.ai.outcome_report [--job-root DIR] [--since YYYY-MM-DD] [--json]
"""

from __future__ import annotations

import argparse
import datetime as _dt
import glob
import json
import os
import sys
from collections import Counter, defaultdict
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

from refiner.ai.outcome_events import (
    EVENT_JOB_OUTCOME,
    EVENT_SELECTION,
    EVENT_VERDICT,
    job_outcome_cause,
    read_events,
)

_BLOCKED_PREFIX = "Job blocked: "
_FINALIZE_PREFIXES = ("Repo finalize failed: ", "Rollback finalize failed: ")
_JOB_TIME_FORMATS = ("%d/%m/%Y %H:%M:%S", "%Y-%m-%dT%H:%M:%SZ", "%Y-%m-%dT%H:%M:%S")


def _parse_time(value: Any) -> Optional[_dt.datetime]:
    if isinstance(value, (int, float)):
        return _dt.datetime.fromtimestamp(float(value), tz=_dt.timezone.utc).replace(tzinfo=None)
    text = str(value or "").strip()
    if not text:
        return None
    for fmt in _JOB_TIME_FORMATS:
        try:
            return _dt.datetime.strptime(text, fmt)
        except ValueError:
            continue
    try:
        parsed = _dt.datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed.replace(tzinfo=None) if parsed.tzinfo else parsed


def _read_json(path: str) -> Optional[Dict[str, Any]]:
    try:
        with open(path, "r", encoding="utf-8") as handle:
            data = json.load(handle)
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def _log_markers(path: str) -> Tuple[Optional[str], Optional[str]]:
    """The first "Job blocked" message and the last finalize failure in a log."""
    blocked: Optional[str] = None
    finalize: Optional[str] = None
    try:
        handle = open(path, "r", encoding="utf-8", errors="replace")
    except OSError:
        return None, None
    with handle:
        for line in handle:
            text = line.strip()
            index = text.find(_BLOCKED_PREFIX)
            if index >= 0 and blocked is None:
                blocked = text[index + len(_BLOCKED_PREFIX):]
                continue
            for prefix in _FINALIZE_PREFIXES:
                index = text.find(prefix)
                if index >= 0:
                    finalize = text[index + len(prefix):]
                    break
    return blocked, finalize


def backfill_job_outcome(job_dir: str) -> Optional[Dict[str, Any]]:
    """A ``job_outcome``-shaped record for a job that never emitted one."""
    meta = _read_json(os.path.join(job_dir, "job.json"))
    if meta is None:
        return None
    status = str(meta.get("status") or "")
    if status in {"queued", "running", "paused"}:
        return None
    solution = _read_json(os.path.join(job_dir, "project_solution.json"))
    blocked, finalize = _log_markers(os.path.join(job_dir, "job.log"))
    exit_code = meta.get("exit_code")
    cause = job_outcome_cause(
        status=status,
        exit_code=exit_code if isinstance(exit_code, int) else None,
        solution=solution,
        blocked_error=blocked,
        finalize_error=finalize,
    )
    return {
        "type": EVENT_JOB_OUTCOME,
        "job_id": str(meta.get("id") or os.path.basename(job_dir)),
        "status": status,
        "exit_code": exit_code,
        "cause": cause,
        "at": meta.get("finished_at") or meta.get("created_at"),
        "backfilled": True,
    }


def _identity(event: Mapping[str, Any]) -> str:
    """Who produced the judged answer: the selected candidate, else the provider."""
    selection = event.get("selection") if isinstance(event.get("selection"), Mapping) else None
    selected = selection.get("selected") if selection and isinstance(selection.get("selected"), Mapping) else {}
    provider = selected.get("provider") or event.get("provider") or "unknown"
    model = selected.get("resolved_model") or selected.get("model") or event.get("model") or "unknown"
    host = selected.get("host_id")
    label = f"{provider}/{model}"
    return f"{label}@{host}" if host else label


def _selected_quality(event: Mapping[str, Any]) -> Optional[float]:
    """The heuristic quality the selector gave the answer it picked."""
    selection = event.get("selection") if isinstance(event.get("selection"), Mapping) else None
    if not selection:
        return None
    selected = selection.get("selected") if isinstance(selection.get("selected"), Mapping) else {}
    wanted = selected.get("candidate_id")
    best: Optional[float] = None
    for candidate in selection.get("candidates") or []:
        if not isinstance(candidate, Mapping):
            continue
        quality = candidate.get("quality")
        if not isinstance(quality, (int, float)):
            continue
        if wanted and candidate.get("candidate_id") == wanted:
            return float(quality)
        if candidate.get("status") in (None, "ok"):
            best = float(quality) if best is None else max(best, float(quality))
    return best


def pass_over_fail_probability(passes: Sequence[float], fails: Sequence[float]) -> Optional[float]:
    """P(score of a passing answer > score of a failing one), ties counted half.

    The Mann-Whitney statistic scaled to [0, 1]: 0.5 means the score does not
    separate passes from fails, 1.0 means every pass outscored every fail.
    """
    if not passes or not fails:
        return None
    ordered = sorted([(value, 1) for value in passes] + [(value, 0) for value in fails])
    rank_sum = 0.0
    index = 0
    while index < len(ordered):
        end = index
        while end + 1 < len(ordered) and ordered[end + 1][0] == ordered[index][0]:
            end += 1
        average_rank = (index + end) / 2.0 + 1.0
        rank_sum += average_rank * sum(1 for item in ordered[index : end + 1] if item[1] == 1)
        index = end + 1
    n_pass = len(passes)
    n_fail = len(fails)
    return (rank_sum - n_pass * (n_pass + 1) / 2.0) / (n_pass * n_fail)


def _iter_job_dirs(job_root: str) -> Iterable[str]:
    for path in sorted(glob.glob(os.path.join(job_root, "*", "job.json"))):
        yield os.path.dirname(path)


def collect(job_root: str, *, since: Optional[_dt.datetime] = None) -> Dict[str, Any]:
    """Gather selections, verdicts and job outcomes under a job root."""
    selections: List[Dict[str, Any]] = []
    verdicts: List[Dict[str, Any]] = []
    outcomes: List[Dict[str, Any]] = []

    def _keep(event: Mapping[str, Any]) -> bool:
        if since is None:
            return True
        when = _parse_time(event.get("at") or event.get("ts"))
        return when is None or when >= since

    for job_dir in _iter_job_dirs(job_root):
        events = read_events(
            os.path.join(job_dir, "events.jsonl"),
            types=(EVENT_SELECTION, EVENT_VERDICT, EVENT_JOB_OUTCOME),
        )
        job_outcomes = [event for event in events if event.get("type") == EVENT_JOB_OUTCOME]
        selections.extend(event for event in events if event.get("type") == EVENT_SELECTION and _keep(event))
        verdicts.extend(event for event in events if event.get("type") == EVENT_VERDICT and _keep(event))
        if job_outcomes:
            latest = job_outcomes[-1]
            if _keep(latest):
                outcomes.append(latest)
            continue
        backfilled = backfill_job_outcome(job_dir)
        if backfilled is not None and _keep(backfilled):
            outcomes.append(backfilled)
    for path in sorted(glob.glob(os.path.join(job_root, "outcomes", "verdicts-*.jsonl"))):
        verdicts.extend(event for event in read_events(path, types=(EVENT_VERDICT,)) if _keep(event))
    return {"selections": selections, "verdicts": verdicts, "outcomes": outcomes}


def summarise(collected: Mapping[str, Sequence[Mapping[str, Any]]]) -> Dict[str, Any]:
    outcomes = collected.get("outcomes") or []
    verdicts = collected.get("verdicts") or []
    selections = collected.get("selections") or []

    by_cause: Counter = Counter()
    by_cause_source: Dict[str, Counter] = defaultdict(Counter)
    by_month: Dict[str, Counter] = defaultdict(Counter)
    for outcome in outcomes:
        cause = str(outcome.get("cause") or "unknown")
        by_cause[cause] += 1
        by_cause_source[cause]["backfilled" if outcome.get("backfilled") else "recorded"] += 1
        when = _parse_time(outcome.get("at") or outcome.get("ts"))
        if when is not None:
            by_month[when.strftime("%Y-%m")][cause] += 1

    by_check: Dict[str, Counter] = defaultdict(Counter)
    by_identity: Dict[str, Dict[str, Counter]] = defaultdict(lambda: defaultdict(Counter))
    scores: Dict[str, Dict[str, List[float]]] = defaultdict(lambda: {"pass": [], "fail": []})
    for verdict in verdicts:
        check = str(verdict.get("check") or "unknown")
        word = str(verdict.get("verdict") or "unknown")
        by_check[check][word] += 1
        by_identity[_identity(verdict)][check][word] += 1
        quality = _selected_quality(verdict)
        if quality is not None and word in ("pass", "fail"):
            scores[check][word].append(quality)

    calibration = {}
    for check, groups in sorted(scores.items()):
        calibration[check] = {
            "answers_with_score": len(groups["pass"]) + len(groups["fail"]),
            "pass_over_fail_probability": pass_over_fail_probability(groups["pass"], groups["fail"]),
        }

    selectors: Counter = Counter()
    multi_candidate = 0
    for selection in selections:
        selectors[str(selection.get("selector") or "unknown")] += 1
        if len(selection.get("candidates") or []) > 1:
            multi_candidate += 1

    return {
        "jobs": len(outcomes),
        "jobs_by_cause": dict(by_cause.most_common()),
        "jobs_by_cause_source": {cause: dict(counts) for cause, counts in by_cause_source.items()},
        "jobs_by_month": {month: dict(counts.most_common()) for month, counts in sorted(by_month.items())},
        "verdicts_by_check": {check: dict(counts) for check, counts in sorted(by_check.items())},
        "verdicts_by_answerer": {
            identity: {check: dict(counts) for check, counts in sorted(checks.items())}
            for identity, checks in sorted(by_identity.items())
        },
        "quality_score_calibration": calibration,
        "selections": {"total": len(selections), "multi_candidate": multi_candidate, "by_selector": dict(selectors)},
    }


def _print_text(report: Mapping[str, Any], out) -> None:
    jobs = report.get("jobs") or 0
    out.write(f"jobs {jobs}\n")
    sources = report.get("jobs_by_cause_source") or {}
    for cause, count in (report.get("jobs_by_cause") or {}).items():
        share = 100.0 * count / jobs if jobs else 0.0
        split = ", ".join(f"{key} {value}" for key, value in sorted((sources.get(cause) or {}).items()))
        out.write(f"  {count:6d} {share:5.1f}%  {cause}  ({split})\n")
    out.write("\nverdicts by check\n")
    for check, counts in (report.get("verdicts_by_check") or {}).items():
        out.write(f"  {check}: {dict(counts)}\n")
    out.write("\nverdicts by answering model\n")
    for identity, checks in (report.get("verdicts_by_answerer") or {}).items():
        out.write(f"  {identity}\n")
        for check, counts in checks.items():
            out.write(f"    {check}: {dict(counts)}\n")
    out.write("\nheuristic quality score vs verdict (0.5 = no information)\n")
    for check, values in (report.get("quality_score_calibration") or {}).items():
        probability = values.get("pass_over_fail_probability")
        shown = "n/a" if probability is None else f"{probability:.3f}"
        out.write(f"  {check}: {shown} over {values.get('answers_with_score')} scored answers\n")
    selections = report.get("selections") or {}
    out.write(
        f"\nselections {selections.get('total', 0)}, with more than one candidate "
        f"{selections.get('multi_candidate', 0)}, by selector {selections.get('by_selector', {})}\n"
    )


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument(
        "--job-root",
        default=os.getenv("REFINER_JOB_DIR") or os.path.join(os.getcwd(), "job_data"),
        help="Refiner job directory (default: $REFINER_JOB_DIR or ./job_data)",
    )
    parser.add_argument("--since", help="only events at or after this date (YYYY-MM-DD)")
    parser.add_argument("--json", action="store_true", help="print the report as JSON")
    args = parser.parse_args(argv)
    since = _parse_time(args.since) if args.since else None
    if args.since and since is None:
        since = _parse_time(f"{args.since}T00:00:00")
    report = summarise(collect(args.job_root, since=since))
    if args.json:
        json.dump(report, sys.stdout, indent=2, sort_keys=True)
        sys.stdout.write("\n")
    else:
        _print_text(report, sys.stdout)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
