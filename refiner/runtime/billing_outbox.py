"""Durable outbox for Billing writes that failed (REFINER-G06).

When Refiner is configured with a Billing service, token debits, reserves,
releases and payment captures are written there: Billing (backed by nmchain)
is the system of record.  Before this module, a failed Billing call only
logged a warning and recorded the event in Refiner's local ledger.  Nothing
ever sent it to Billing later, so usage went uncharged and paid top-ups were
never credited where balances are read.

Now every such failure is also written to this outbox, one JSON file per
event, on the job-data volume (``<REFINER_JOB_DIR>/billing_outbox``), and a
background replayer delivers it once Billing answers again.

Design:

* **Idempotent.**  Each event carries the ``request_id`` it was first sent
  with; the caller generates one when it had none.  nmchain rejects a second
  event with the same request id ("already processed"), which the replayer
  counts as delivered.  An event that reached Billing just before a timeout is
  therefore never applied twice.
* **Durable.**  Files are written to a temporary name, flushed with ``fsync``
  and hard-linked into ``pending/``, so a crash never leaves half a record and
  a second enqueue of the same key is a no-op.
* **Safe with several replicas.**  A replayer claims an event by renaming it
  into ``inflight/``.  Only one rename can win.  A claim older than
  ``claim_ttl_sec`` (a replica died mid-delivery) is moved back to
  ``pending/``.
* **Backoff.**  A failed delivery is retried with exponential backoff, from
  ``base_backoff_sec`` up to ``max_backoff_sec``.  Events are never dropped;
  :meth:`BillingOutbox.stats` reports the backlog for metrics and alerting.

The module has no Flask or Billing imports; the caller passes the delivery
function.
"""

from __future__ import annotations

import hashlib
import json
import os
import threading
import time
import uuid
from typing import Any, Callable, Dict, List, Optional, Tuple

KIND_TOKEN_EVENT = "token_event"
KIND_PAYMENT_CAPTURE = "payment_capture"

#: Text in a Billing or nmchain error that means "this request id was
#: already applied", which a replay treats as delivered.
DUPLICATE_MARKERS = ("already processed", "duplicate request", "request_id_conflict")


def new_request_id(prefix: str = "refiner-billing") -> str:
    """A fresh idempotency key for an event that had none."""
    return f"{prefix}:{uuid.uuid4().hex}"


def is_duplicate_error(exc: BaseException) -> bool:
    text = str(exc).lower()
    return any(marker in text for marker in DUPLICATE_MARKERS)


class BillingOutbox:
    """Directory-backed queue of Billing events awaiting delivery."""

    def __init__(
        self,
        root: str,
        *,
        base_backoff_sec: float = 30.0,
        max_backoff_sec: float = 3600.0,
        claim_ttl_sec: float = 600.0,
        clock: Callable[[], float] = time.time,
    ):
        self.root = root
        self.pending_dir = os.path.join(root, "pending")
        self.inflight_dir = os.path.join(root, "inflight")
        self.tmp_dir = os.path.join(root, "tmp")
        self.base_backoff_sec = max(1.0, float(base_backoff_sec))
        self.max_backoff_sec = max(self.base_backoff_sec, float(max_backoff_sec))
        self.claim_ttl_sec = max(30.0, float(claim_ttl_sec))
        self._clock = clock
        self._lock = threading.Lock()
        self._counters = {
            "enqueued_total": 0,
            "delivered_total": 0,
            "duplicate_total": 0,
            "failed_attempts_total": 0,
        }
        self._last_error = ""
        self._last_replay_at: Optional[float] = None

    # -- storage -----------------------------------------------------------

    def _ensure_dirs(self) -> None:
        for path in (self.pending_dir, self.inflight_dir, self.tmp_dir):
            os.makedirs(path, mode=0o700, exist_ok=True)

    @staticmethod
    def _file_name(key: str) -> str:
        return hashlib.sha256(key.encode("utf-8")).hexdigest()[:40] + ".json"

    def _write_tmp(self, record: Dict[str, Any]) -> str:
        self._ensure_dirs()
        tmp_path = os.path.join(self.tmp_dir, f"{uuid.uuid4().hex}.tmp")
        fd = os.open(tmp_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                json.dump(record, handle, sort_keys=True)
                handle.flush()
                os.fsync(handle.fileno())
        except BaseException:
            try:
                os.unlink(tmp_path)
            except OSError:
                pass
            raise
        return tmp_path

    def _fsync_dir(self, path: str) -> None:
        try:
            fd = os.open(path, os.O_RDONLY)
        except OSError:
            return
        try:
            os.fsync(fd)
        except OSError:
            pass
        finally:
            os.close(fd)

    def _exists(self, name: str) -> bool:
        if os.path.exists(os.path.join(self.pending_dir, name)):
            return True
        return os.path.exists(os.path.join(self.inflight_dir, name))

    # -- public API ----------------------------------------------------------

    def enqueue(self, kind: str, key: str, args: Dict[str, Any], *, error: str = "") -> bool:
        """Persist one event.  Returns False when ``key`` is already queued."""
        if not key:
            raise ValueError("billing outbox events need an idempotency key")
        name = self._file_name(key)
        if self._exists(name):
            return False
        now = self._clock()
        record = {
            "version": 1,
            "kind": kind,
            "key": key,
            "args": args,
            "created_at": now,
            "attempts": 0,
            "next_attempt_at": now,
            "last_error": str(error or "")[:500],
        }
        tmp_path = self._write_tmp(record)
        final = os.path.join(self.pending_dir, name)
        try:
            os.link(tmp_path, final)
        except FileExistsError:
            return False
        finally:
            try:
                os.unlink(tmp_path)
            except OSError:
                pass
        self._fsync_dir(self.pending_dir)
        with self._lock:
            self._counters["enqueued_total"] += 1
        return True

    def _reclaim_stale(self) -> None:
        now = self._clock()
        try:
            names = os.listdir(self.inflight_dir)
        except FileNotFoundError:
            return
        for name in names:
            path = os.path.join(self.inflight_dir, name)
            try:
                if now - os.path.getmtime(path) < self.claim_ttl_sec:
                    continue
                os.rename(path, os.path.join(self.pending_dir, name))
            except OSError:
                continue

    def _load(self, path: str) -> Optional[Dict[str, Any]]:
        try:
            with open(path, "r", encoding="utf-8") as handle:
                data = json.load(handle)
            return data if isinstance(data, dict) else None
        except (OSError, ValueError):
            return None

    def _due(self) -> List[Tuple[float, str]]:
        now = self._clock()
        due: List[Tuple[float, str]] = []
        try:
            names = os.listdir(self.pending_dir)
        except FileNotFoundError:
            return due
        for name in names:
            if not name.endswith(".json"):
                continue
            record = self._load(os.path.join(self.pending_dir, name))
            if record is None:
                continue
            if float(record.get("next_attempt_at") or 0) <= now:
                due.append((float(record.get("created_at") or 0), name))
        due.sort()
        return due

    def replay(self, deliver: Callable[[str, Dict[str, Any]], Any], *, limit: int = 100) -> Dict[str, int]:
        """Deliver due events in creation order.  Never raises for one event.

        ``deliver(kind, args)`` must raise on failure.  An error that says
        the request id was already processed counts as delivered.
        """
        result = {"delivered": 0, "duplicate": 0, "failed": 0, "skipped": 0}
        if not os.path.isdir(self.pending_dir):
            return result
        self._ensure_dirs()
        self._reclaim_stale()
        for _created, name in self._due()[: max(1, int(limit))]:
            pending_path = os.path.join(self.pending_dir, name)
            inflight_path = os.path.join(self.inflight_dir, name)
            try:
                os.rename(pending_path, inflight_path)
                os.utime(inflight_path, None)
            except FileNotFoundError:
                result["skipped"] += 1  # another replica claimed it
                continue
            record = self._load(inflight_path)
            if record is None:
                result["skipped"] += 1
                continue
            error_text = ""
            try:
                deliver(str(record.get("kind") or ""), dict(record.get("args") or {}))
                outcome = "delivered"
            except Exception as exc:  # noqa: BLE001 - every failure is retried
                outcome = "duplicate" if is_duplicate_error(exc) else "failed"
                error_text = str(exc)[:500]
            if outcome in {"delivered", "duplicate"}:
                try:
                    os.unlink(inflight_path)
                except OSError:
                    pass
                result[outcome] += 1
                with self._lock:
                    self._counters["delivered_total"] += 1
                    if outcome == "duplicate":
                        self._counters["duplicate_total"] += 1
                continue
            attempts = int(record.get("attempts") or 0) + 1
            delay = min(self.max_backoff_sec, self.base_backoff_sec * (2 ** min(attempts - 1, 20)))
            record.update(
                {
                    "attempts": attempts,
                    "next_attempt_at": self._clock() + delay,
                    "last_error": error_text,
                }
            )
            try:
                tmp_path = self._write_tmp(record)
                os.replace(tmp_path, pending_path)
                os.unlink(inflight_path)
            except OSError:
                # Leave the claim in place; it is reclaimed after the TTL.
                pass
            result["failed"] += 1
            with self._lock:
                self._counters["failed_attempts_total"] += 1
                self._last_error = error_text
        with self._lock:
            self._last_replay_at = self._clock()
        return result

    def stats(self) -> Dict[str, Any]:
        """Backlog and counters for metrics.  Counters are per process."""
        now = self._clock()
        pending = 0
        oldest: Optional[float] = None
        for directory in (self.pending_dir, self.inflight_dir):
            try:
                names = [name for name in os.listdir(directory) if name.endswith(".json")]
            except FileNotFoundError:
                continue
            pending += len(names)
            for name in names:
                record = self._load(os.path.join(directory, name))
                if record and record.get("created_at") is not None:
                    created = float(record["created_at"])
                    oldest = created if oldest is None else min(oldest, created)
        try:
            inflight = len([n for n in os.listdir(self.inflight_dir) if n.endswith(".json")])
        except FileNotFoundError:
            inflight = 0
        with self._lock:
            counters = dict(self._counters)
            last_error = self._last_error
            last_replay_at = self._last_replay_at
        return {
            "pending": pending,
            "inflight": inflight,
            "oldest_age_seconds": round(now - oldest, 3) if oldest is not None else 0.0,
            "last_error": last_error,
            "last_replay_at": last_replay_at,
            **counters,
        }


__all__ = [
    "BillingOutbox",
    "DUPLICATE_MARKERS",
    "KIND_PAYMENT_CAPTURE",
    "KIND_TOKEN_EVENT",
    "is_duplicate_error",
    "new_request_id",
]
