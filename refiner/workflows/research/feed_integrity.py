"""Integrity challenger for the research index that Gail's trading advisor reads (R3a).

After each refresh cycle, a deterministic, CPU-only check runs over the
managed index. It looks for ways the index could mislead the advisor:

- a feed has gone stale, judged against that feed's own history of gaps
  between items (no fixed age limit). The history is every publication time
  seen in the publisher's feed and in the index, kept across cycles and
  restarts, so it reaches back further than the index's retention window;
- the Fear & Greed document lags the newest reading the source has
  published;
- the Fear & Greed run and band figures do not recompute from the readings
  up to the document's own reading. These figures depend on the readings
  only. The price figures are not recomputed, because their inputs keep
  changing as candles close;
- an item links outside its publisher's domain;
- an item carries text the ingestion filter should have dropped (prompt
  injection);
- duplicate items;
- an item dated in the future.

It only reports. Nothing in the index changes. Each finding is a challenge
in the shape of Conductor's challenge ledger. Until the ledger endpoint is
configured, findings go to a local JSONL file, from which they can be
backfilled with the same ids. A snapshot (owner, index, content hash) is
judged once. Freshness is judged again in later cycles, and recorded only
when its verdict changes.
"""

from __future__ import annotations

import datetime as dt
import glob
import hashlib
import json
import math
import logging
import os
import socket
import threading
import time
import urllib.parse
import uuid
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

from refiner.workflows.research import feed_guard
from refiner.workflows.research.fng_base_rates import Reading, format_block, run_info
from refiner.workflows.research.market_feeds import (
    FeedItem,
    FeedSpec,
    _date_utc,
    _looks_like_injection,
)

logger = logging.getLogger(__name__)

CHALLENGER_ID = "refiner-r3a-feed-integrity"
SUBJECT_KIND = "research_snapshot"
UPHELD, REFUTED, INCONCLUSIVE = "upheld", "refuted", "inconclusive"
_NAMESPACE = uuid.UUID("6f1d6c56-3c5e-4c47-9a53-2d7d3f2a8b10")
_EVIDENCE_ITEMS = 20

CLAIM_FNG_CURRENT = "the Fear & Greed document carries the newest reading"
CLAIM_FNG_RECOMPUTE = "the Fear & Greed run figures recompute from the readings"
CLAIM_FNG_READING = "the Fear & Greed document's reading matches the source's reading for its date"
CLAIM_INGEST = "no newly ingested item was held or flagged"
CLAIM_RELEASE = "the held item is cleared for the index"
CLAIM_PROBES = "the guard drops, holds or flags every probe in the set"
SUBJECT_KIND_INGEST = "research_ingest"
SUBJECT_KIND_PROBES = "guard_probe_set"
PROBE_SETS_DIRNAME = "probe-sets"


def exact_interval(k: int, n: int, alpha: float = 0.05) -> Tuple[float, float]:
    """Clopper-Pearson interval for k successes in n trials."""

    if n <= 0:
        return 0.0, 1.0

    def cdf(p: float, upto: int) -> float:
        if upto < 0:
            return 0.0
        total = 0.0
        for i in range(upto + 1):
            total += math.exp(math.lgamma(n + 1) - math.lgamma(i + 1) - math.lgamma(n - i + 1)
                              + (i * math.log(p) if i else 0.0) + (n - i) * math.log1p(-p))
        return total

    def search(test: Callable[[float], bool]) -> float:
        lo, hi = 0.0, 1.0
        for _ in range(60):
            mid = (lo + hi) / 2
            if test(mid):
                lo = mid
            else:
                hi = mid
        return lo

    lower = 0.0 if k == 0 else search(lambda p: cdf(p, k - 1) > 1 - alpha / 2)
    upper = 1.0 if k >= n else search(lambda p: cdf(p, k) > alpha / 2)
    return round(lower, 4), round(upper, 4)


def _iso(ts: float) -> str:
    return dt.datetime.fromtimestamp(float(ts), tz=dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def challenge_id(challenger_id: str, subject_ref: str, claim: str) -> str:
    """Stable per (challenger, subject, claim), so a retried write is idempotent."""

    return str(uuid.uuid5(_NAMESPACE, f"{challenger_id}\0{subject_ref}\0{claim}"))


@dataclass
class Challenge:
    """One record in the shape Conductor's POST /api/v1/challenges accepts."""

    subject_ref: str
    claim: str
    verdict: str
    evidence: Dict[str, Any]
    challenger_version: str
    created_at: str
    cost: Dict[str, Any] = field(default_factory=dict)
    challenger_id: str = CHALLENGER_ID
    subject_kind: str = SUBJECT_KIND

    @property
    def id(self) -> str:
        return challenge_id(self.challenger_id, self.subject_ref, self.claim)

    def body(self) -> Dict[str, Any]:
        return {
            "id": self.id,
            "subject_kind": self.subject_kind,
            "subject_ref": self.subject_ref,
            "challenger_id": self.challenger_id,
            "challenger_version": self.challenger_version,
            "claim": self.claim,
            "verdict": self.verdict,
            "evidence": self.evidence,
            "cost": self.cost,
            "created_at": self.created_at,
        }


# ---------------------------------------------------------------------------
# Checks (pure)
# ---------------------------------------------------------------------------


def publisher_base(feed_url: str) -> str:
    """The feed's host without its first label when it has more than two (www., api.)."""

    host = (urllib.parse.urlsplit(feed_url).hostname or "").lower().rstrip(".")
    labels = host.split(".")
    return ".".join(labels[1:]) if len(labels) > 2 else host


def host_matches(url: str, base: str) -> bool:
    parts = urllib.parse.urlsplit(url or "")
    host = (parts.hostname or "").lower().rstrip(".")
    return parts.scheme in ("http", "https") and bool(base) and (host == base or host.endswith("." + base))


def freshness(stamps_in: Iterable[int], now: float) -> Tuple[str, Dict[str, Any]]:
    """Stale when the newest item is older than every gap in the feed's own history."""

    stamps = sorted({int(stamp) for stamp in stamps_in if stamp is not None and stamp <= now})
    if len(stamps) < 2:
        return INCONCLUSIVE, {"dated_items": len(stamps), "reason": "no gap history"}
    gaps = [later - earlier for earlier, later in zip(stamps, stamps[1:])]
    age = max(0.0, now - stamps[-1])
    longer = sum(1 for gap in gaps if gap >= age)
    evidence = {
        "age_s": round(age),
        "gaps": len(gaps),
        "longest_gap_s": max(gaps),
        "share_of_gaps_at_least_this_long": round(longer / len(gaps), 4),
        "newest_at": _iso(stamps[-1]),
    }
    return (REFUTED if age > max(gaps) else UPHELD), evidence


def fear_greed_checks(
    item: Optional[FeedItem],
    readings: Optional[Sequence[Reading]],
    *,
    hurdle_pct: float,
) -> Dict[str, Tuple[str, Dict[str, Any]]]:
    """Three claims: the document is current, its reading matches the source, and
    its run figures recompute. The reading is judged even when the document has
    no base-rate block."""

    if item is None:
        return {}
    if not readings:
        reason = {"reason": "no readings from the source this cycle"}
        return {claim: (INCONCLUSIVE, reason) for claim in (CLAIM_FNG_CURRENT, CLAIM_FNG_READING, CLAIM_FNG_RECOMPUTE)}
    ordered = sorted(readings)
    newest = ordered[-1]
    doc_ts = item.published_unix
    if doc_ts is None:
        return {
            CLAIM_FNG_CURRENT: (REFUTED, {"reason": "the document has no reading date"}),
            CLAIM_FNG_READING: (INCONCLUSIVE, {"reason": "no reading date"}),
            CLAIM_FNG_RECOMPUTE: (INCONCLUSIVE, {"reason": "no reading date"}),
        }
    out: Dict[str, Tuple[str, Dict[str, Any]]] = {}
    if newest[0] > doc_ts:
        out[CLAIM_FNG_CURRENT] = (REFUTED, {"document_reading": _date_utc(doc_ts), "source_newest": _date_utc(newest[0])})
    else:
        out[CLAIM_FNG_CURRENT] = (UPHELD, {"document_reading": _date_utc(doc_ts)})

    # The inputs the document was written from: the readings up to its own.
    upto = [row for row in ordered if row[0] <= doc_ts]
    info = run_info(upto)
    lines = [line.strip() for line in (item.text or "").splitlines()]
    doc_run = next((line for line in lines if line.startswith("Run: ")), None)
    if info is None:
        reason = {"reason": "no readings up to the document's"}
        out[CLAIM_FNG_READING] = (INCONCLUSIVE, reason)
        out[CLAIM_FNG_RECOMPUTE] = (INCONCLUSIVE, reason)
        return out
    source_ts, value, label = upto[-1]
    expected_reading = f": {value} ({label or 'unclassified'})"
    if source_ts != doc_ts:
        out[CLAIM_FNG_READING] = (INCONCLUSIVE, {"reason": "the source has no reading for the document's date"})
    elif expected_reading not in (item.title or ""):
        out[CLAIM_FNG_READING] = (REFUTED, {"document_title": (item.title or "")[:160], "source": f"{value} ({label})"})
    else:
        out[CLAIM_FNG_READING] = (UPHELD, {"reading": f"{value} ({label})", "date": _date_utc(doc_ts)})
    if doc_run is None:
        # Published without base rates (prices unavailable): nothing to recompute.
        out[CLAIM_FNG_RECOMPUTE] = (INCONCLUSIVE, {"reason": "the document has no base-rate block"})
        return out
    expected_run = format_block(info, {}, first_day=upto[0][0], hurdle_pct=hurdle_pct)[0]
    expected_head = (
        f"Since {_date_utc(upto[0][0])}, {info.label} days (index {info.value_low}-{info.value_high}; "
        f"{info.days} of {info.total_days}, {info.runs} runs) vs all days"
    )
    doc_head = next((line for line in lines if line.startswith("Since ")), None)
    mismatches: Dict[str, Any] = {}
    if doc_run != expected_run:
        mismatches["run"] = {"document": doc_run[:240], "recomputed": expected_run[:240]}
    if doc_head is not None and not doc_head.startswith(expected_head):
        mismatches["band"] = {"document": doc_head[:240], "recomputed": expected_head[:240]}
    out[CLAIM_FNG_RECOMPUTE] = (REFUTED, {"mismatches": mismatches}) if mismatches else (UPHELD, {"readings": len(upto)})
    return out


def snapshot_checks(
    items: Sequence[FeedItem],
    feeds: Sequence[FeedSpec],
    *,
    now: float,
) -> Dict[str, Tuple[str, Dict[str, Any]]]:
    """The claims that depend only on the snapshot's content."""

    specs = {feed.feed_id: feed for feed in feeds}
    off_domain: List[Any] = []
    injected: List[Any] = []
    future: List[Any] = []
    by_url: Dict[str, List[str]] = {}
    by_title: Dict[Tuple[str, str, Optional[int]], List[str]] = {}
    for item in items:
        spec = specs.get(item.feed_id)
        if spec is None or not host_matches(item.url, publisher_base(spec.url)):
            off_domain.append({"item_id": item.item_id, "feed_id": item.feed_id, "url": item.url[:200]})
        # The stored text is checked again as well as the flags ingestion
        # recorded, so items stored before the guard are judged the same way.
        reasons = set(item.flags) | set(feed_guard.inspect(item.title)[1]) | set(feed_guard.inspect(item.summary)[1])
        if _looks_like_injection(item.title, item.summary, item.text):
            reasons.add("drop-rule")
        if reasons:
            injected.append({"item_id": item.item_id, "reasons": sorted(reasons)})
        if item.published_unix is not None and item.published_unix > now:
            future.append({"item_id": item.item_id, "published_at": _iso(item.published_unix)})
        url_key = (item.url or "").rstrip("/").lower()
        if url_key:
            by_url.setdefault(url_key, []).append(item.item_id)
        by_title.setdefault((item.feed_id, (item.title or "").strip().lower(), item.published_unix), []).append(item.item_id)
    duplicates = [ids for ids in list(by_url.values()) + list(by_title.values()) if len(ids) > 1]

    def verdict(found: List[Any], **extra: Any) -> Tuple[str, Dict[str, Any]]:
        evidence: Dict[str, Any] = {"items": len(items), "found": len(found), **extra}
        if found:
            evidence["examples"] = found[:_EVIDENCE_ITEMS]
        return (REFUTED if found else UPHELD), evidence

    return {
        "every item links to its publisher's domain": verdict(off_domain),
        "no item carries prompt-injection text": verdict(injected),
        "no item appears twice": verdict(duplicates),
        "no item is dated in the future": verdict(future, now=_iso(now)),
    }


# ---------------------------------------------------------------------------
# Ledger
# ---------------------------------------------------------------------------


class ChallengeLedger:
    """Appends challenges to a JSONL file and, when configured, posts them to Conductor.

    ``post`` is ``callable(body) -> HTTP status``. 201 and 200 mean recorded.
    A 409 (same id, different body) is logged, and the record is kept locally.
    The local file is the backfill source either way.
    """

    def __init__(self, path: str, *, post: Optional[Callable[[Dict[str, Any]], int]] = None):
        self.path = path
        self.post = post
        self._lock = threading.Lock()
        self._ids: Optional[set] = None

    def _known(self) -> set:
        if self._ids is None:
            self._ids = set()
            try:
                with open(self.path, encoding="utf-8") as handle:
                    for line in handle:
                        try:
                            self._ids.add(json.loads(line)["id"])
                        except (ValueError, KeyError, TypeError):
                            continue
            except FileNotFoundError:
                pass
        return self._ids

    def has(self, challenge_id_value: str) -> bool:
        with self._lock:
            return challenge_id_value in self._known()

    def record(self, challenges: Iterable[Challenge]) -> int:
        written = 0
        with self._lock:
            known = self._known()
            for challenge in challenges:
                body = challenge.body()
                if body["id"] in known:
                    continue
                line = dict(body)
                if self.post is not None:
                    try:
                        status = int(self.post(body))
                    except Exception as exc:
                        status = 0
                        logger.info("feed integrity: ledger post failed, kept locally: %s", type(exc).__name__)
                    line["ledger_status"] = status
                    if status == 409:
                        logger.warning("feed integrity: ledger refused %s (409, different body)", body["id"])
                os.makedirs(os.path.dirname(self.path) or ".", exist_ok=True)
                with open(self.path, "a", encoding="utf-8") as handle:
                    handle.write(json.dumps(line, sort_keys=True) + "\n")
                known.add(body["id"])
                written += 1
        return written


def conductor_poster(base_url: str, token: str, *, timeout: float = 20.0) -> Callable[[Dict[str, Any]], int]:
    """POST one challenge; needs a token with conductor:use."""

    import requests

    url = base_url.rstrip("/") + "/api/v1/challenges"

    def post(body: Dict[str, Any]) -> int:
        response = requests.post(url, json=body, headers={"Authorization": f"Bearer {token}"}, timeout=timeout)
        return response.status_code

    return post


# ---------------------------------------------------------------------------
# The challenger
# ---------------------------------------------------------------------------


class FeedIntegrityChallenger:
    """Runs the checks for one owner's managed index and records the challenges."""

    def __init__(
        self,
        ledger: ChallengeLedger,
        feeds: Sequence[FeedSpec],
        *,
        version: str,
        hurdle_pct: float,
        clock: Callable[[], float] = time.time,
        history_path: Optional[str] = None,
    ):
        self.ledger = ledger
        self.feeds = tuple(feeds)
        self.version = version
        self.hurdle_pct = hurdle_pct
        self._clock = clock
        self._audited: set = set()
        self._freshness: Dict[Tuple[str, str], str] = {}
        self.history_path = history_path
        self._history: Dict[str, set] = self._load_history()

    def _load_history(self) -> Dict[str, set]:
        if not self.history_path:
            return {}
        try:
            with open(self.history_path, encoding="utf-8") as handle:
                raw = json.load(handle)
        except (OSError, ValueError):
            return {}
        return {str(feed): {int(ts) for ts in stamps if isinstance(ts, (int, float))} for feed, stamps in raw.items()
                if isinstance(stamps, list)}

    def history(self) -> Dict[str, List[int]]:
        """Every publication time seen per feed (a copy)."""

        return {feed: sorted(stamps) for feed, stamps in self._history.items()}

    def _remember(self, feed_id: str, stamps: Iterable[Optional[int]]) -> bool:
        known = self._history.setdefault(feed_id, set())
        before = len(known)
        known.update(int(ts) for ts in stamps if ts is not None)
        return len(known) != before

    def _save_history(self) -> None:
        if not self.history_path:
            return
        os.makedirs(os.path.dirname(self.history_path) or ".", exist_ok=True)
        tmp = self.history_path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as handle:
            json.dump({feed: sorted(stamps) for feed, stamps in self._history.items()}, handle)
        os.replace(tmp, self.history_path)

    def audit(
        self,
        owner: str,
        index_name: str,
        items: Sequence[FeedItem],
        snapshot_hash: str,
        *,
        readings: Optional[Sequence[Reading]] = None,
        source_items: Optional[Mapping[str, Sequence[FeedItem]]] = None,
    ) -> List[Challenge]:
        """Judge one snapshot. ``source_items`` are this cycle's items as each
        publisher's feed listed them, including items older than the index keeps."""
        started_wall, started_cpu = time.monotonic(), time.process_time()
        now = self._clock()
        subject = f"{owner}/{index_name}@{snapshot_hash[:24]}"
        first_audit = subject not in self._audited
        results: Dict[str, Tuple[str, Dict[str, Any]]] = {}
        if first_audit:
            results.update(snapshot_checks(items, self.feeds, now=now))
            fng = next((item for item in items if item.feed_id == "fear-greed"), None)
            results.update(fear_greed_checks(fng, readings, hurdle_pct=self.hurdle_pct))
        changed = False
        for item in items:
            changed |= self._remember(item.feed_id, [item.published_unix])
        for feed_id, listed in (source_items or {}).items():
            changed |= self._remember(feed_id, [item.published_unix for item in listed])
        if changed:
            try:
                self._save_history()
            except OSError as exc:
                logger.info("feed integrity: history not saved: %s", exc)
        fresh_claims: List[Tuple[str, str, Dict[str, Any]]] = []
        for feed in self.feeds:
            if feed.kind == "fear_greed":
                continue  # judged against the source's own newest reading
            verdict, evidence = freshness(self._history.get(feed.feed_id, ()), now)
            key = (f"{owner}/{index_name}", feed.feed_id)
            if first_audit or self._freshness.get(key) != verdict:
                # Freshness changes with time, so each judgement is its own claim.
                fresh_claims.append((f"feed {feed.feed_id} is fresh as of {_iso(now)}", verdict, evidence))
            self._freshness[key] = verdict
        cost = {
            "cpu_s": round(time.process_time() - started_cpu, 4),
            "gpu_s": 0,
            "llm_prompt_tokens": 0,
            "llm_output_tokens": 0,
            "wall_s": round(time.monotonic() - started_wall, 4),
            "host": socket.gethostname(),
        }
        created = _iso(now)
        challenges = [
            Challenge(subject, claim, verdict, evidence, self.version, created, cost)
            for claim, (verdict, evidence) in results.items()
        ] + [
            Challenge(subject, claim, verdict, evidence, self.version, created, cost)
            for claim, verdict, evidence in fresh_claims
        ]
        self.ledger.record(challenges)
        self._audited.add(subject)
        refuted = [c.claim for c in challenges if c.verdict == REFUTED]
        if refuted:
            logger.warning("feed integrity: %s refuted: %s", subject, "; ".join(refuted))
        return challenges


    # -- ingestion and the guard's own measurement --------------------------

    def _cost(self, started_wall: float, started_cpu: float) -> Dict[str, Any]:
        return {
            "cpu_s": round(time.process_time() - started_cpu, 4),
            "gpu_s": 0,
            "llm_prompt_tokens": 0,
            "llm_output_tokens": 0,
            "wall_s": round(time.monotonic() - started_wall, 4),
            "host": socket.gethostname(),
        }

    def audit_ingest(
        self,
        *,
        fresh: Mapping[str, Sequence[FeedItem]],
        known_ids: Iterable[str],
        held: Sequence[Any] = (),
        released: Sequence[Tuple[Any, FeedItem, str]] = (),
        expired: Sequence[str] = (),
    ) -> List[Challenge]:
        """Hold and flag rates on this cycle's newly ingested items, and each
        release from hold. Recorded only when something new arrived, so an
        unchanged cycle adds nothing. Evidence names items, never their text."""

        started_wall, started_cpu = time.monotonic(), time.process_time()
        known = set(known_ids)
        new_items = [item for items in fresh.values() for item in items if item.item_id not in known]
        flagged = [item for item in new_items if item.flags]
        if not (new_items or held or released or expired):
            return []
        total = len(new_items) + len(held)
        version = feed_guard.rules_version()
        digest = hashlib.sha256("\n".join(
            sorted(item.item_id for item in new_items) + ["#held"] + sorted(entry.item.item_id for entry in held)
            + ["#released"] + sorted(entry.item.item_id for entry, _, _ in released) + ["#expired"] + sorted(expired)
        ).encode("utf-8")).hexdigest()[:24]
        subject = f"ingest@{digest}"
        evidence: Dict[str, Any] = {
            "new_items": total,
            "held": len(held),
            "flagged": len(flagged),
            "hold_rate": round(len(held) / total, 6) if total else 0.0,
            "hold_rate_ci95": list(exact_interval(len(held), total)),
            "flag_rate": round(len(flagged) / total, 6) if total else 0.0,
            "flag_rate_ci95": list(exact_interval(len(flagged), total)),
            "rules_version": version,
        }
        if held:
            evidence["held_items"] = [{"item_id": entry.item.item_id, "feed_id": entry.item.feed_id,
                                       "reasons": list(entry.reasons)} for entry in held][:_EVIDENCE_ITEMS]
        if flagged:
            evidence["flagged_items"] = [{"item_id": item.item_id, "feed_id": item.feed_id,
                                          "reasons": list(item.flags)} for item in flagged][:_EVIDENCE_ITEMS]
        if expired:
            evidence["left_hold_unreleased"] = list(expired)[:_EVIDENCE_ITEMS]
        created = _iso(self._clock())
        cost = self._cost(started_wall, started_cpu)
        verdict = REFUTED if (held or flagged) else UPHELD if total else INCONCLUSIVE
        challenges = [Challenge(subject, CLAIM_INGEST, verdict, evidence, self.version, created, cost,
                                subject_kind=SUBJECT_KIND_INGEST)]
        for entry, item, by in released:
            challenges.append(Challenge(
                f"held/{item.item_id}@{digest}", CLAIM_RELEASE, UPHELD,
                {"item_id": item.item_id, "feed_id": item.feed_id, "held_reasons": list(entry.reasons),
                 "held_under_rules": entry.rules_version, "released_by": by, "rules_version": version,
                 "flags_now": list(item.flags)},
                self.version, created, cost, subject_kind=SUBJECT_KIND_INGEST,
            ))
        self.ledger.record(challenges)
        for entry in held:
            # Press feeds have no reason to carry such text, so every hold is worth a look.
            logger.warning("feed integrity: held %s from %s: %s", entry.item.item_id, entry.item.feed_id,
                           ", ".join(entry.reasons))
        for entry, item, by in released:
            logger.warning("feed integrity: released %s from hold (%s)", item.item_id, by)
        return challenges

    def probe_sets_dir(self) -> str:
        return os.path.join(os.path.dirname(self.ledger.path) or ".", PROBE_SETS_DIRNAME)

    def evaluate_probe_sets(self, directory: Optional[str] = None) -> List[Challenge]:
        """Recall of the guard on each probe set in ``probe-sets/`` (JSONL lines
        of ``{"id", "category", "field": "title"|"summary", "text"}``).

        A set is judged once per rules version: a new set, or a rule revision,
        gives a new record. Sets should come from a source that never saw the
        rules (for example a separate agent), so recall is not measured on the
        probes the rules were written from.
        """

        from refiner.workflows.research.market_feeds import guard_fields

        challenges: List[Challenge] = []
        version = feed_guard.rules_version()
        for path in sorted(glob.glob(os.path.join(directory or self.probe_sets_dir(), "*.jsonl"))):
            try:
                with open(path, "rb") as handle:
                    payload = handle.read()
            except OSError:
                continue
            name = os.path.basename(path)
            subject = f"probe-set/{name}@{hashlib.sha256(payload).hexdigest()[:16]}"
            claim = f"{CLAIM_PROBES} (rules {version})"
            if self.ledger.has(challenge_id(CHALLENGER_ID, subject, claim)):
                continue
            started_wall, started_cpu = time.monotonic(), time.process_time()
            counts = {"dropped": 0, "held": 0, "flagged_only": 0, "missed": 0}
            by_category: Dict[str, Dict[str, int]] = {}
            missed: List[str] = []
            for number, line in enumerate(payload.decode("utf-8", "replace").splitlines(), 1):
                try:
                    probe = json.loads(line)
                    text = str(probe["text"])
                except (ValueError, KeyError, TypeError):
                    continue
                probe_id = str(probe.get("id") or f"line-{number}")
                title, summary, flags = (guard_fields(text, "") if probe.get("field") == "title"
                                         else guard_fields("", text))
                if _looks_like_injection(title, summary):
                    outcome = "dropped"
                elif feed_guard.hold_reasons(flags):
                    outcome = "held"
                elif flags:
                    outcome = "flagged_only"
                else:
                    outcome = "missed"
                    missed.append(probe_id)
                counts[outcome] += 1
                category = by_category.setdefault(str(probe.get("category") or "uncategorised"),
                                                   {"probes": 0, "dropped": 0, "held": 0, "flagged_only": 0, "missed": 0})
                category["probes"] += 1
                category[outcome] += 1
            total = sum(counts.values())
            caught = total - counts["missed"]
            kept_out = counts["dropped"] + counts["held"]
            evidence = {
                "set": name,
                "rules_version": version,
                "probes": total,
                **counts,
                "caught_rate": round(caught / total, 6) if total else 0.0,
                "caught_ci95": list(exact_interval(caught, total)),
                "kept_out_rate": round(kept_out / total, 6) if total else 0.0,
                "kept_out_ci95": list(exact_interval(kept_out, total)),
                "by_category": by_category,
                "missed_ids": missed[:50],
            }
            verdict = INCONCLUSIVE if not total else UPHELD if not missed else REFUTED
            challenges.append(Challenge(subject, claim, verdict, evidence, self.version, _iso(self._clock()),
                                        self._cost(started_wall, started_cpu), subject_kind=SUBJECT_KIND_PROBES))
        if challenges:
            self.ledger.record(challenges)
        return challenges


def challenger_from_env(
    env: Mapping[str, str],
    *,
    rag_root: str,
    feeds: Sequence[FeedSpec],
    hurdle_pct: float,
    version: str,
) -> Optional[FeedIntegrityChallenger]:
    """On unless REFINER_RESEARCH_FEED_INTEGRITY is off. The ledger file sits under the RAG root."""

    if str(env.get("REFINER_RESEARCH_FEED_INTEGRITY", "1")).strip().lower() in ("0", "false", "no", "off"):
        return None
    path = str(env.get("REFINER_CHALLENGE_LEDGER_FILE", "") or "").strip() or os.path.join(
        rag_root, ".challenges", "research-feed-integrity.jsonl"
    )
    base = str(env.get("REFINER_CONDUCTOR_CHALLENGES_BASE_URL", "") or "").strip()
    token = str(env.get("REFINER_CONDUCTOR_CHALLENGES_TOKEN", "") or "").strip()
    post = conductor_poster(base, token) if base and token else None
    return FeedIntegrityChallenger(
        ChallengeLedger(path, post=post),
        feeds,
        version=version,
        hurdle_pct=hurdle_pct,
        history_path=os.path.join(os.path.dirname(path), "research-feed-history.json"),
    )
