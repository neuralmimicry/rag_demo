"""The Fear & Greed document survives in Gail's prompt whatever its neighbours are.

Gail (``src/trading/refiner.rs`` and ``advisor.rs``) sorts Refiner's matches by
their newest numeric time, writes its own header and one line per match, cleans
the text and cuts it at 1,800 bytes. ``_gail_window`` repeats those steps, so
these tests fail when a change here would lose the end of the base rates there.
"""

import datetime as dt
import json
import re

import pytest

from assistant_pipeline.retrieval.pinned import pin_matches
from refiner.ai.rag_engine import RagDocument, RagIndex, RagStore
from refiner.workflows.research import fng_base_rates as br
from refiner.workflows.research import market_feeds as mf

DAY = 86400
TODAY = 1798588800  # 2026-12-30T00:00:00Z
NOW = TODAY + 19 * 3600 + 600
SITE_HINTS = ("bloomberg.com", "reuters.com", "cnbc.com")
QUERY = "crypto market sentiment news BTC price outlook"
FNG_FEED = mf.DEFAULT_FEEDS[0]
FNG_URL = "https://alternative.me/crypto/fear-and-greed-index/"

# Made-up figures in the shape and length of the real block.
BLOCK = [
    "Run: day 11 since 2026-12-20; 1 of 111 earlier runs lasted 11+ days (small sample).",
    "Since 2022-02-22, Extreme Fear days (index 1-11; 111 of 2222, 33 runs) vs all days; "
    "mean return % next 1h/24h/7d/30d, share up %:",
    "BTC -1.11/+1.11/+1.1/+1.1 vs +2.22/+2.22/+2.2/+2.2, up 11/11/22/22.",
    "ETH +3.33/+3.33/+3.3/+3.3 vs +4.44/+4.44/+4.4/+4.4, up 33/33/44/44.",
    "Hourly vol %: BTC 2.22 vs 1.11 (+99 %), ETH 4.44 vs 3.33 (+33 %).",
    "Worst drop in the day %: BTC -2.2 vs -1.1, ETH -4.4 vs -3.3.",
    "Hours over 0.70 %: BTC 22 vs 11 % (up/down 11.1/11.1), ETH 44 vs 33 % (up/down 22.2/22.2).",
    "Reading: direction no different at any horizon (max |t| 1.1); volatility higher (t 2.2+); "
    "drop deeper (t 3.3+); big hourly moves split evenly.",
]


def _payload(classification="Extreme Fear", value=10, latest=TODAY):
    rows = [
        {"value": str(value + (i % 3)), "value_classification": classification, "timestamp": str(latest - i * DAY)}
        for i in range(12)
    ]
    rows[0]["value"] = str(value)
    return json.dumps({"data": rows}).encode("utf-8")


def _fear_greed(block=BLOCK, **payload):
    return mf.parse_fear_greed(FNG_FEED, _payload(**payload), lambda _readings: list(block))[0]


def _press(number, *, published=TODAY + 19 * 3600, filler="Zinsentscheidung für Märkte – 市场情绪 🟠 crypto market sentiment BTC price outlook news "):
    link = f"https://www.press-{number}.example.org/" + "a-very-long-path/" * 50 + f"{number}.htm"
    return mf.FeedItem(
        feed_id="press",
        item_id=f"press-{number}",
        title=mf._clean_text(filler * 10, limit=mf.TITLE_MAX_CHARS),
        summary=mf._clean_text(f"{number} " + filler * 20, limit=mf.SUMMARY_MAX_CHARS),
        url=link,
        publisher="Example Central Bank",
        terms="",
        label="press release",
        published_unix=published,
    )


def _index(items, now=NOW):
    return RagIndex.build(name="crypto", documents=[item.document() for item in mf.put_in_force(items, now=now)])


def _query(index, *, top_k=5):
    return pin_matches(index, index.search(QUERY, limit=top_k, min_score=0.3), top_k=top_k)


def _gail_time(match):
    times = []
    for key, value in match.metadata.items():
        if not any(part in key.lower() for part in ("time", "date", "publish", "update", "create", "stamp")):
            continue
        if isinstance(value, bool):
            continue
        if isinstance(value, (int, float)):
            times.append(int(value))
        elif isinstance(value, str) and (found := re.search(r"\d{4}-\d{2}-\d{2}", value)):
            times.append(int(dt.datetime.fromisoformat(found.group(0) + "T00:00:00+00:00").timestamp()))
    return max(times) if times else None


def _gail_window(matches, *, now=NOW, cut=mf.GAIL_RESEARCH_WINDOW_BYTES):
    """Gail's merge_research_contexts, sanitize_untrusted_text and byte cut."""

    dated = sorted(matches, key=lambda m: (_gail_time(m) is None, -(_gail_time(m) or 0), -m.score))
    sources = sorted({label for m in matches for label in (m.source, m.citation) if label})[:12]
    lines = [
        f"Preferred sites: {', '.join(SITE_HINTS)}",
        f"Matched sources: {', '.join(sources)}",
        "Time relevance policy: newest timestamped evidence ranks above older or undated matches.",
        f"Reference date (UTC): {dt.datetime.fromtimestamp(now, dt.timezone.utc):%Y-%m-%d}",
        f"Timestamp coverage: {len(dated)}/{len(dated)} matches carried parseable dates.",
    ]
    blocks = []
    for rank, match in enumerate(dated, 1):
        stamp = _gail_time(match)
        date = f"{dt.datetime.fromtimestamp(stamp, dt.timezone.utc):%Y-%m-%d}" if stamp else "unknown"
        age = max(0, now - stamp) // DAY if stamp else "unknown"
        blocks.append(f"[rank={rank} date={date} age_days={age} source={match.source}]\n{match.text.strip()}")
    text = "\n".join(lines) + "\n\n" + "\n\n".join(blocks)
    text = re.sub("[\u00ad\u200b-\u200f\u202a-\u202e\u2060-\u206f\ufe00-\ufe0f\ufeff]", "", text)
    text = re.sub(r"(?im)^(\s*)(#{1,6}\s*)?(system|assistant|user|developer|tool|instructions?)\s*:", r"\1(quoted) \3:", text)
    return text.encode("utf-8")[:cut].decode("utf-8", "ignore"), text


def test_the_phrase_gail_reads_the_regime_from_is_pinned() -> None:
    # Gail takes its Fear & Greed regime value, and tags every decision with
    # it, by finding "Crypto Fear & Greed Index for YYYY-MM-DD: N of 100" in
    # this text (parse_fear_greed in src/trading/regime_tags.rs; the dataset
    # builder also reads the label in brackets). Any other wording or date
    # format makes the regime "unknown" there, without an error.
    first_line = _fear_greed().document().text.splitlines()[0]
    assert first_line == "Crypto Fear & Greed Index for 2026-12-30: 10 of 100 (Extreme Fear)."
    window, _ = _gail_window(_query(_index([_fear_greed(), *(_press(n) for n in range(6))])))
    assert window.count("Crypto Fear & Greed Index for 2026-12-30: 10 of 100") == 1


def test_long_multibyte_neighbours_of_the_same_day_cannot_cut_the_block() -> None:
    item = _fear_greed()
    neighbours = [_press(n, published=TODAY + 19 * 3600 + n) for n in range(8)]
    assert all(len(n.document().text.encode("utf-8")) > len(n.document().text) > 1000 for n in neighbours)

    matches = _query(_index([*neighbours, item]))
    window, uncut = _gail_window(matches)

    assert len(matches) == 5 and matches[0].metadata["feed_id"] == "fear-greed"
    assert len(uncut.encode("utf-8")) > mf.GAIL_RESEARCH_WINDOW_BYTES  # the cut is real
    assert len(window.encode("utf-8")) <= mf.GAIL_RESEARCH_WINDOW_BYTES
    assert item.text in window
    assert "[rank=1 date=2026-12-30 age_days=0 source=" + FNG_URL + "]\nCrypto Fear & Greed" in window
    assert item.text.splitlines()[-2].startswith("Reading: ")
    assert item.text.endswith("Data from alternative.me; prices: Binance spot REST API klines.")
    # The next match still gets the rest of the window.
    assert "[rank=2 " in window


def test_header_and_rank_line_leave_the_reserved_length() -> None:
    # Five matches with the longest labels a feed can have.
    labels = [f"{n}{'x' * mf.SOURCE_LABEL_MAX_CHARS}"[: mf.SOURCE_LABEL_MAX_CHARS] for n in range(4)]
    items = [_fear_greed()]
    for n, label in enumerate(labels):
        press = _press(n)
        press.url = f"https://{label}/{'p' * 900}"
        items.append(press)
    _, uncut = _gail_window(_query(_index(items)))
    before = uncut.split("Crypto Fear & Greed Index for ", 1)[0]
    assert all(label in before for label in labels)
    assert len(before.encode("utf-8")) + mf.FEAR_GREED_MAX_BYTES <= mf.GAIL_RESEARCH_WINDOW_BYTES


def test_longest_document_drops_optional_lines_only() -> None:
    label = "Extremely Extreme Greed " * 2  # the parser keeps 40 characters
    signs = dict(zip((name for name, _ in br.HORIZONS), (1, -1, 1, -1)))
    stats = br.BandStats(
        days=9999,
        total_days=9999,
        forward={name: (-123.45, 100.0, -123.45, 100.0, sign * 12.3) for name, sign in signs.items()},
        vol=(12.34, 10.12, 12.3),
        drop=(-12.3, -10.1, -12.3),
        hurdle=(100.0, 100.0, 100.0, 100.0, -12.3),
    )
    info = br.RunInfo(
        label=mf._clean_text(label, limit=40),
        value_low=100,
        value_high=100,
        days=9999,
        total_days=9999,
        runs=999,
        run_day=999,
        run_start=TODAY,
        longer_runs=1,
    )
    block = br.format_block(info, {"BTCUSDT": stats, "ETHUSDT": stats}, first_day=TODAY, hurdle_pct=0.7)
    item = _fear_greed(block, classification=label, value=100)

    assert "Worst drop in the day" in "\n".join(block) and "Worst drop in the day" not in item.text
    assert len(item.text.encode("utf-8")) <= mf.FEAR_GREED_MAX_BYTES, len(item.text)
    lines = item.text.splitlines()
    for kept in ("Crypto Fear & Greed Index for ", "Run: day ", "Since ", "BTC ", "ETH ", "Reading: ", "Data from alternative.me"):
        assert any(line.startswith(kept) for line in lines), kept
    reading = next(line for line in lines if line.startswith("Reading: "))
    assert reading == block[-1] and reading.count("(t ") >= 8  # whole, with every horizon of both coins
    assert len(RagIndex.build(name="crypto", documents=[item.document()]).chunks) == 1


def test_multibyte_characters_in_the_block_cannot_exceed_its_bytes() -> None:
    item = _fear_greed([line.replace("Extreme Fear", "Extrême Peur 极度恐惧") for line in BLOCK], classification="Extrême Peur 极度恐惧")
    assert item.text.isascii() and len(item.text.encode("utf-8")) <= mf.FEAR_GREED_MAX_BYTES
    assert item.text.startswith("Crypto Fear & Greed Index for 2026-12-30: 10 of 100 (Extreme Peur")
    window, _ = _gail_window(_query(_index([item, *(_press(n) for n in range(5))])))
    assert item.text in window


def test_a_normal_document_keeps_every_line() -> None:
    text = _fear_greed().text
    assert len(text) <= mf.FEAR_GREED_MAX_BYTES
    assert all(line in text for line in BLOCK)
    assert "Previous reading (2026-12-29)" in text and "Gauges cryptocurrency" in text


def test_a_reading_that_is_no_longer_current_keeps_its_own_date() -> None:
    old = _fear_greed(latest=TODAY - 3 * DAY)
    stamped = mf.put_in_force([old, _press(1)], now=NOW)
    assert stamped[0].updated_unix is None
    assert mf.put_in_force([_fear_greed(latest=TODAY - 2 * DAY)], now=NOW)[0].updated_unix == NOW


def test_a_neighbour_dated_in_the_future_does_not_go_first() -> None:
    items = [_press(1, published=NOW + 7200), _fear_greed()]
    window, _ = _gail_window(_query(_index(items)))
    assert re.search(r"\[rank=1 [^\n]*\]\nCrypto Fear & Greed Index for 2026-12-30", window)


def test_pinning_leaves_other_indexes_alone_and_keeps_the_score_of_a_match() -> None:
    own = RagIndex.build(name="notes", documents=[RagDocument("a", "a.md", "crypto market sentiment news", {})])
    found = own.search(QUERY, limit=5, min_score=0.0)
    assert pin_matches(own, found, top_k=5) == found
    assert pin_matches(own, [], top_k=5) == []

    index = _index([_fear_greed(), _press(1)])
    ranked = index.search(QUERY, limit=5, min_score=0.0)
    pinned = pin_matches(index, ranked, top_k=5)
    assert {m.chunk_id: m.score for m in pinned} == {m.chunk_id: m.score for m in ranked}
    only = pin_matches(index, [], top_k=5)
    assert [m.metadata["feed_id"] for m in only] == ["fear-greed"] and only[0].score == 0.0


@pytest.mark.parametrize(
    "url, publisher, expected",
    [
        ("https://www.federalreserve.gov/newsevents/x.htm", "Board", "federalreserve.gov"),
        ("https://" + "sub." * 40 + "example.org/x", "P", ("sub." * 10)),
        ("", "Banque centrale européenne", "Banque centrale europeenne"),
        ("https://[broken/x", "P", "P"),
    ],
)
def test_source_labels_are_short(url, publisher, expected) -> None:
    item = _press(1)
    item.url, item.publisher = url, publisher
    document = item.document()
    assert document.source == expected and len(document.source) <= mf.SOURCE_LABEL_MAX_CHARS
    assert document.metadata["url"] == url and document.metadata["source_url"] == url


def _refresher(store, payloads, clock):
    def fetch(url):
        if url not in payloads:
            raise RuntimeError("offline")
        return payloads[url]

    def publish(owner, name, documents, *, version_id, metadata):
        store.save_index(owner, RagIndex.build(name=name, documents=documents))
        return {"documents": len(documents), "version_id": version_id}

    rss = mf.FeedSpec("press", "rss", "https://feeds.test/rss", "Example Central Bank", "", "press release")
    return mf.ResearchFeedRefresher(
        mf.FeedsConfig(owners=("trader",), feeds=(FNG_FEED, rss), base_rates=br.BaseRatesConfig(enabled=False)),
        rag_root=store.root,
        load_index=store.load_index,
        publish=publish,
        fetch=fetch,
        clock=lambda: clock["now"],
    )


def _rss(*titles):
    items = "".join(
        f"<item><title>{title}</title><link>https://www.example.org/{n}.htm</link>"
        f"<description>{'市场 ' * 300}</description><pubDate>Wed, 30 Dec 2026 {10 + n}:00:00 GMT</pubDate></item>"
        for n, title in enumerate(titles)
    )
    return f'<?xml version="1.0" encoding="utf-8"?><rss version="2.0"><channel>{items}</channel></rss>'.encode("utf-8")


def test_refresher_republishes_an_old_layout_once_and_keeps_the_reading_first(tmp_path) -> None:
    store = RagStore(str(tmp_path / "rag"))
    payloads = {FNG_FEED.url: _payload(), "https://feeds.test/rss": _rss("Crypto market news one")}
    clock = {"now": float(TODAY + 11 * 3600)}
    refresher = _refresher(store, payloads, clock)
    assert "trader" in refresher.run_once().published
    assert refresher.run_once().unchanged == ["trader"]

    # The same items in the form an earlier release published.
    index = store.load_index("trader", "crypto")
    for chunk in index.chunks:
        for key in ("document_layout", "evidence_pinned", "updated_at_unix"):
            chunk.metadata.pop(key, None)
    store.save_index("trader", index)
    assert "trader" in refresher.run_once().published
    assert refresher.run_once().unchanged == ["trader"]

    # A newer press release arrives while the index API is down.
    clock["now"] = float(TODAY + 13 * 3600)
    payloads["https://feeds.test/rss"] = _rss("Crypto market news one", "Crypto market news two", "Crypto market news three")
    del payloads[FNG_FEED.url]
    report = refresher.run_once()
    assert "trader" in report.published and "fear-greed" in report.failed
    matches = _query(store.load_index("trader", "crypto"))
    window, _ = _gail_window(matches, now=int(clock["now"]))
    assert len(matches) == 4
    assert re.search(r"\[rank=1 [^\n]*\]\nCrypto Fear & Greed Index for 2026-12-30", window)
