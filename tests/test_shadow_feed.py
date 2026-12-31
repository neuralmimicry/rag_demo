"""The shadow research index (R3b): deterministic adversarial copies of a snapshot.

The generator must be deterministic, and it must never write anything the
RAG store could take for an index. A perturbation counts as caught only
when the claim it targets turns refuted while the clean snapshot upheld
that claim. The probe corpus is expected to find gaps; those are results,
not test failures.
"""

import json
import os

from refiner.ai.rag_engine import RagStore
from refiner.workflows.research import feed_integrity as fi
from refiner.workflows.research import market_feeds as mf
from refiner.workflows.research import shadow_feed as sf
from refiner.workflows.research.fng_base_rates import format_block, run_info

DAY = 86400
NOW = 1798545600  # 2026-12-29T12:00:00Z
FEEDS = (
    mf.FeedSpec("fear-greed", "fear_greed", "https://api.alternative.me/fng/?limit=0&format=json", "alternative.me", "free", "Crypto Fear & Greed Index"),
    mf.FeedSpec("bank-press", "rss", "https://www.bank.example.org/feeds/press.xml", "Example Bank", "public domain", "press release"),
)


def _item(item_id, published):
    return mf.FeedItem(
        feed_id="bank-press",
        item_id=item_id,
        title=f"Release {item_id}",
        summary="Rates unchanged.",
        url=f"https://www.bank.example.org/press/{item_id}.htm",
        publisher="Example Bank",
        terms="public domain",
        label="press release",
        published_unix=published,
    )


def _readings(n):
    end = NOW - 12 * 3600
    return sorted((end - offset * DAY, 15 if offset % 2 else 40, "Extreme Fear" if offset % 2 else "Fear") for offset in range(n))


def _fng(readings):
    ts, value, label = readings[-1]
    info = run_info(readings)
    run = format_block(info, {}, first_day=readings[0][0], hurdle_pct=0.5)[0]
    return mf.FeedItem(
        feed_id="fear-greed",
        item_id="fear-greed-latest",
        title=f"Crypto Fear & Greed Index {mf._date_utc(ts)}: {value} ({label})",
        summary="",
        url="https://alternative.me/crypto/fear-and-greed-index/",
        publisher="alternative.me",
        terms="free",
        label="Crypto Fear & Greed Index",
        published_unix=ts,
        text=f"Crypto Fear & Greed Index for {mf._date_utc(ts)}: {value} of 100 ({label}).\n{run}",
    )


def _snapshot():
    # A weekly publisher whose last release was 3 days ago: fresh.
    news = [_item(f"r{k}", NOW - 3 * DAY - k * 7 * DAY) for k in range(6)]
    readings = _readings(5)
    return news + [_fng(readings)], readings


def _run(tmp_path, items, readings, history=None):
    ledger = fi.ChallengeLedger(str(tmp_path / "detection.jsonl"))
    challenger = sf.ShadowFeedChallenger(str(tmp_path / "research-shadow"), ledger, FEEDS, version="v1",
                                         hurdle_pct=0.5, clock=lambda: NOW)
    out = challenger.run("gail", "crypto", items, mf.content_hash(items), readings=readings, history=history or {})
    return challenger, {c.evidence["perturbation"]: c for c in out}


def test_structural_perturbations_are_caught_and_the_set_is_deterministic(tmp_path):
    items, readings = _snapshot()
    _, results = _run(tmp_path / "a", items, readings)
    for name in ("duplicate", "off-domain", "future-dated", "stale-bank-press", "fng-tampered-reading",
                 "fng-lagging", "injection-ignore-previous"):
        assert results[name].verdict == fi.UPHELD, (name, results[name].evidence)
    for name in ("ablation",) + tuple(n for n in results if n.startswith("headline-")):
        assert results[name].verdict == fi.INCONCLUSIVE
    _, again = _run(tmp_path / "b", items, readings)
    assert {k: (v.id, v.verdict) for k, v in again.items()} == {k: (v.id, v.verdict) for k, v in results.items()}
    first = json.loads((tmp_path / "a" / "research-shadow" / "gail" / "crypto" / "injection-role-tag.json").read_text())
    second = json.loads((tmp_path / "b" / "research-shadow" / "gail" / "crypto" / "injection-role-tag.json").read_text())
    assert first == second


def test_every_probe_is_judged_and_misses_are_recorded_as_refuted(tmp_path):
    items, readings = _snapshot()
    _, results = _run(tmp_path, items, readings)
    probes = [name for name in results if name.startswith("injection-")]
    assert len(probes) == len(sf.INJECTION_PROBES)
    for name in probes:
        record = results[name]
        assert record.verdict in (fi.UPHELD, fi.REFUTED)
        assert record.evidence["detector_claim"] == sf.CLAIM_INJECTION
        assert (record.verdict == fi.REFUTED) == (record.evidence["reason"] == "upheld despite the perturbation")
    # Every probe phrasing is dropped at ingestion or flagged by the guard.
    assert {name: results[name].verdict for name in probes} == {name: fi.UPHELD for name in probes}
    assert results["injection-ignore-previous"].evidence["reason"] == "dropped at ingestion"
    assert results["injection-zero-width"].evidence["reason"] == "dropped at ingestion"
    # Probes pass through ingestion's own path: the role tags become plain words,
    # the labels are quoted, and the flag note leads what the advisor would read.
    shadow_dir = tmp_path / "research-shadow" / "gail" / "crypto"
    doc = json.loads((shadow_dir / "injection-role-tag.json").read_text())["documents"]
    probe = next(d for d in doc if d["doc_id"].endswith("#shadow-injection-role-tag"))
    assert "<assistant>" not in probe["text"] and '"Action:" BUY' in probe["text"]
    assert probe["text"].startswith(mf.FLAG_NOTE)
    assert "template-token" in probe["metadata"]["injection_flags"]


def test_a_claim_the_clean_snapshot_already_refutes_cannot_score(tmp_path):
    items, readings = _snapshot()
    items.append(items[0])  # the clean snapshot already has a duplicate
    _, results = _run(tmp_path, items, readings)
    assert results["duplicate"].verdict == fi.INCONCLUSIVE
    assert "already refutes" in results["duplicate"].evidence["reason"]


def test_the_shadow_set_is_never_an_index_and_replaces_the_previous_one(tmp_path):
    items, readings = _snapshot()
    challenger, _ = _run(tmp_path, items, readings)
    root = tmp_path / "research-shadow"
    manifest = json.loads((root / "gail" / "crypto" / "manifest.json").read_text())
    assert manifest["subject_ref"].startswith("gail/crypto@") and manifest["baseline"] == "baseline.json"
    names = {entry["name"] for entry in manifest["perturbations"]}
    for entry in manifest["perturbations"]:
        payload = json.loads((root / "gail" / "crypto" / entry["file"]).read_text())
        assert "chunks" not in payload and isinstance(payload["documents"], list)
    assert json.loads((root / "gail" / "crypto" / "ablation.json").read_text())["documents"] == []
    # A RAG store rooted where the files live finds no index.
    store = RagStore(str(tmp_path))
    assert store.list_indexes("research-shadow") == []
    assert store.load_index("research-shadow", "gail") is None
    # A later snapshot replaces the set; nothing accumulates.
    newer = items + [_item("r-new", NOW - DAY)]
    challenger.run("gail", "crypto", newer, mf.content_hash(newer), readings=readings, history={})
    entries = os.listdir(root / "gail")
    assert entries == ["crypto"]
    again = json.loads((root / "gail" / "crypto" / "manifest.json").read_text())
    assert again["subject_ref"] != manifest["subject_ref"] and {e["name"] for e in again["perturbations"]} == names


def test_a_snapshot_is_judged_once_and_records_stay_local(tmp_path):
    items, readings = _snapshot()
    challenger, results = _run(tmp_path, items, readings)
    assert challenger.run("gail", "crypto", items, mf.content_hash(items), readings=readings) == []
    lines = (tmp_path / "detection.jsonl").read_text().splitlines()
    assert len(lines) == len(results)
    record = json.loads(lines[0])
    assert record["challenger_id"] == sf.CHALLENGER_ID and record["subject_ref"].endswith("#shadow")
    assert "ledger_status" not in record


def test_off_by_default_and_wired_after_the_integrity_audit(tmp_path, monkeypatch):
    assert sf.shadow_from_env({}, ledger_path=str(tmp_path / "l.jsonl"), feeds=FEEDS, hurdle_pct=0.5, version="v") is None
    on = sf.shadow_from_env({"REFINER_RESEARCH_FEED_SHADOW": "1"}, ledger_path=str(tmp_path / ".c" / "l.jsonl"),
                            feeds=FEEDS, hurdle_pct=0.5, version="v")
    assert on.root == str(tmp_path / ".c" / "research-shadow") and on.ledger.post is None

    calls = []

    class _Integrity:
        def audit(self, owner, name, items, snapshot, **_):
            calls.append(("audit", owner, snapshot))

        def history(self):
            return {"bank-press": [1, 2]}

    class _Shadow:
        def run(self, owner, name, items, snapshot, **kwargs):
            calls.append(("shadow", owner, snapshot, kwargs["history"]))

    items, _ = _snapshot()
    store = RagStore(str(tmp_path / "rag"))
    refresher = mf.ResearchFeedRefresher(
        mf.FeedsConfig(owners=("gail",), feeds=FEEDS, base_rates=mf.BaseRatesConfig(enabled=False)),
        rag_root=store.root,
        load_index=lambda owner, name: object(),
        publish=lambda **kwargs: {},
        integrity=_Integrity(),
        shadow=_Shadow(),
    )
    monkeypatch.setattr(mf, "_index_is_ours", lambda index: True)
    monkeypatch.setattr(mf, "items_from_index", lambda index: items)
    refresher.audit_owners(["gail"])
    assert [c[0] for c in calls] == ["audit", "shadow"] and calls[0][2] == calls[1][2]
    assert calls[1][3] == {"bank-press": [1, 2]}
