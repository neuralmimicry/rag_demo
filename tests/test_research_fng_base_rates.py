"""Fear & Greed base rates for the research index (offline tests).

All prices and readings here are synthetic. The fake kline endpoint copies the
shape of the public Binance klines response (rows of open time, OHLC strings,
volume, close time) and honours ``startTime`` and ``limit``.
"""

import json
import logging
import math
import random
import urllib.parse

from refiner.ai.rag_engine import RagDocument, RagIndex, RagStore
from refiner.workflows.research import fng_base_rates as br
from refiner.workflows.research import market_feeds as mf

HOUR = 3600
DAY = 86400
T0 = 1767225600  # 2026-01-01T00:00:00Z
DAYS = 200
FORWARD_DAYS = 31

# Runs of labels: (label, value, days)
PATTERN = (
    ("Neutral", 50, 12),
    ("Extreme Fear", 12, 20),
    ("Fear", 35, 25),
    ("Extreme Fear", 9, 30),
    ("Greed", 65, 40),
    ("Extreme Fear", 20, 3),
    ("Fear", 30, 30),
    ("Extreme Fear", 15, 40),
)
assert sum(days for _, _, days in PATTERN) == DAYS


def _readings():
    rows = []
    t = T0
    for label, value, days in PATTERN:
        for _ in range(days):
            rows.append((t, value, label))
            t += DAY
    return rows


def _market(*, band_drift=0.0, seed=7):
    """Hourly and daily candles: Extreme Fear days are twice as volatile."""

    rng = random.Random(seed)
    labels = {t: label for t, _, label in _readings()}
    hourly = {}
    price = 100.0
    end = T0 + (DAYS + FORWARD_DAYS) * DAY
    t = T0
    while t < end:
        day = t - (t - T0) % DAY
        fear = labels.get(day) == "Extreme Fear"
        sigma = 0.012 if fear else 0.006
        drift = band_drift if fear else 0.0
        close = price * math.exp(drift + sigma * rng.gauss(0.0, 1.0))
        hourly[t] = (price, max(price, close) * 1.001, min(price, close) * 0.999, close)
        price = close
        t += HOUR
    daily = {}
    for day in range(T0, end, DAY):
        hours = [hourly[day + i * HOUR] for i in range(24)]
        daily[day] = (hours[0][0], max(h[1] for h in hours), min(h[2] for h in hours), hours[-1][3])
    return hourly, daily


NOW = T0 + (DAYS + FORWARD_DAYS) * DAY + 30 * 60  # half an hour into an open candle


class FakeKlines:
    """Serves synthetic klines like the public endpoint, with one open candle."""

    def __init__(self, markets, clock):
        self.markets = markets
        self.clock = clock
        self.calls = []

    def __call__(self, url: str) -> bytes:
        parsed = urllib.parse.urlparse(url)
        if not parsed.path.endswith("/api/v3/klines"):
            raise RuntimeError(f"unexpected url {url}")
        query = dict(urllib.parse.parse_qsl(parsed.query))
        self.calls.append((parsed.netloc, query["symbol"], query["interval"], int(query["startTime"])))
        hourly, daily = self.markets[query["symbol"]]
        step = HOUR if query["interval"] == "1h" else DAY
        candles = hourly if step == HOUR else daily
        start = int(query["startTime"]) // 1000
        now = self.clock()
        rows = []
        for t in sorted(candles):
            if t < start or t > now:
                continue
            o, h, low, c = candles[t]
            rows.append([t * 1000, f"{o:.8f}", f"{h:.8f}", f"{low:.8f}", f"{c:.8f}", "1.0", (t + step) * 1000 - 1])
            if len(rows) >= int(query["limit"]):
                break
        return json.dumps(rows).encode("utf-8")


def _fng_payload(readings):
    rows = [
        {"value": str(value), "value_classification": label, "timestamp": str(t)}
        for t, value, label in sorted(readings, reverse=True)
    ]
    return json.dumps({"name": "Fear and Greed Index", "data": rows}).encode("utf-8")


FNG_FEED = mf.FeedSpec("fear-greed", "fear_greed", "https://feeds.test/fng", "alternative.me", "free", "Crypto Fear & Greed Index")


def _base_rates(tmp_path, fetch, clock=lambda: NOW, **config):
    cfg = br.BaseRatesConfig(cache_dir=str(tmp_path / "cache"), **config)
    return br.FearGreedBaseRates(cfg, fetch=fetch, clock=clock, sleep=lambda _s: None)


def test_hac_with_no_lag_is_the_robust_difference_of_means() -> None:
    rng = random.Random(3)
    dummy = [1.0 if i % 3 == 0 else 0.0 for i in range(90)]
    values = [rng.gauss(1.0 if d else 0.0, 1.0) for d in dummy]
    b, t = br.hac_dummy_t(values, dummy, 0)
    band = [v for v, d in zip(values, dummy) if d]
    rest = [v for v, d in zip(values, dummy) if not d]
    m1, m0 = sum(band) / len(band), sum(rest) / len(rest)
    var = sum((v - m1) ** 2 for v in band) / len(band) ** 2 + sum((v - m0) ** 2 for v in rest) / len(rest) ** 2
    assert math.isclose(b, m1 - m0)
    assert math.isclose(t, (m1 - m0) / math.sqrt(var), rel_tol=1e-9)
    # Labels come in runs and the series is persistent, as with the index:
    # the HAC standard error is wider than the naive one.
    runs = [1.0 if (i // 15) % 2 else 0.0 for i in range(300)]
    noise = [rng.gauss(0.0, 1.0) for _ in range(300)]
    persistent = [sum(noise[max(0, i - 9) : i + 1]) for i in range(300)]
    _, naive = br.hac_dummy_t(persistent, runs, 0)
    _, robust = br.hac_dummy_t(persistent, runs, 15)
    assert abs(robust) < abs(naive)


def test_run_info_counts_runs_and_the_current_run() -> None:
    info = br.run_info(_readings())
    assert info.label == "Extreme Fear"
    assert info.run_day == 40
    assert info.run_start == T0 + (DAYS - 40) * DAY
    assert info.runs == 4 and info.days == 93 and info.total_days == DAYS
    assert info.longer_runs == 0
    assert (info.value_low, info.value_high) == (9, 20)

    # A missing day breaks a run.
    gappy = [row for row in _readings() if row[0] != T0 + (DAYS - 10) * DAY]
    assert br.run_info(gappy).run_day == 9


def test_cache_backfills_in_pages_then_fetches_only_new_closed_candles(tmp_path) -> None:
    hourly, daily = _market()
    clock = {"now": T0 + 100 * DAY + 1800}
    fetch = FakeKlines({"BTCUSDT": (hourly, daily)}, lambda: clock["now"])
    cache = br.KlineCache(str(tmp_path / "cache"), fetch, clock=lambda: clock["now"], sleep=lambda _s: None)

    candles, complete = cache.update("BTCUSDT", "1h", T0, deadline=float("inf"))
    assert complete
    assert len(candles) == 100 * 24  # the open candle is left out
    assert max(candles) == T0 + 100 * DAY - HOUR
    assert len(fetch.calls) == 3  # 2400 candles in pages of 1000
    assert all(call[0] == "api.binance.com" for call in fetch.calls)

    clock["now"] += DAY
    fetch.calls.clear()
    candles, complete = cache.update("BTCUSDT", "1h", T0, deadline=float("inf"))
    assert complete and len(candles) == 101 * 24
    assert fetch.calls == [("api.binance.com", "BTCUSDT", "1h", (T0 + 100 * DAY) * 1000)]
    assert br.KlineCache(str(tmp_path / "cache"), fetch).load("BTCUSDT", "1h") == candles


def test_cache_uses_the_mirror_and_resumes_after_the_deadline(tmp_path) -> None:
    hourly, daily = _market()
    fake = FakeKlines({"BTCUSDT": (hourly, daily)}, lambda: NOW)

    def primary_blocked(url):
        if url.startswith("https://api.binance.com/"):
            raise RuntimeError("451 unavailable here")
        return fake(url)

    ticks = {"n": 0}

    def clock():
        ticks["n"] += 1
        return NOW

    cache = br.KlineCache(str(tmp_path / "cache"), primary_blocked, clock=clock, sleep=lambda _s: None)
    _, complete = cache.update("BTCUSDT", "1h", T0, deadline=NOW)  # deadline already reached
    assert not complete
    candles, complete = cache.update("BTCUSDT", "1h", T0, deadline=float("inf"))
    assert complete and len(candles) == (DAYS + FORWARD_DAYS) * 24
    assert {call[0] for call in fake.calls} == {"data-api.binance.vision"}


def test_base_rates_measure_the_band_against_all_days(tmp_path) -> None:
    markets = {"BTCUSDT": _market(seed=7), "ETHUSDT": _market(seed=11)}
    rates = _base_rates(tmp_path, FakeKlines(markets, lambda: NOW))
    lines = rates.block(_readings())
    assert lines, rates.last_error
    text = "\n".join(lines)

    assert lines[0] == (
        "Run: day 40 since 2026-06-10; 0 of 3 earlier runs lasted 40+ days (small sample)."
    )
    assert (
        "Extreme Fear days (index 9-20; 93 of 200, 4 runs) vs all days; mean return % next 1h/24h/7d/30d, share up %:"
        in text
    )
    assert any(line.startswith("BTC ") for line in lines) and any(line.startswith("ETH ") for line in lines)
    vol_line = next(line for line in lines if line.startswith("Hourly vol %"))
    # Twice the hourly sigma on Extreme Fear days; all days mix both regimes.
    btc = mf_re_numbers(vol_line.split("BTC", 1)[1])
    assert 1.1 <= btc[0] <= 1.3 and btc[0] > btc[1]
    assert "Hours over 0.70 %:" in text
    reading = lines[-1]
    assert reading.startswith("Reading: direction no different at any horizon")
    assert "volatility higher (t " in reading
    assert "big hourly moves split evenly" in reading

    # Cached per reading date: a second call computes nothing new.
    calls = len(rates.cache._fetch.calls)
    assert rates.block(_readings()) == lines
    assert len(rates.cache._fetch.calls) == calls


def mf_re_numbers(text):
    import re

    return [float(value) for value in re.findall(r"[-+]?\d+\.\d+", text)]


def test_direction_sentence_follows_the_numbers(tmp_path) -> None:
    # Extreme Fear days drift up strongly here, so the text must say so.
    markets = {"BTCUSDT": _market(band_drift=0.002, seed=5)}
    rates = _base_rates(tmp_path, FakeKlines(markets, lambda: NOW), symbols=("BTCUSDT",))
    lines = rates.block(_readings())
    assert lines and "direction differs: BTC" in lines[-1] and "higher (t +" in lines[-1]


def test_document_stays_ascii_short_and_one_chunk(tmp_path) -> None:
    markets = {"BTCUSDT": _market(seed=7), "ETHUSDT": _market(seed=11)}
    rates = _base_rates(tmp_path, FakeKlines(markets, lambda: NOW))
    items = mf.parse_fear_greed(FNG_FEED, _fng_payload(_readings()), rates.block)
    text = items[0].document().text

    assert text.isascii()
    # Its reserved part of Gail's 1,800-byte research window; see
    # tests/test_research_evidence_window.py.
    assert len(text.encode("utf-8")) <= mf.FEAR_GREED_MAX_BYTES, len(text)
    assert "; last 8 from " in text and "Run: day 40" in text
    assert text.endswith("Data from alternative.me; prices: Binance spot REST API klines.")
    index = RagIndex.build(name="crypto", documents=[items[0].document()])
    assert len(index.chunks) == 1


def test_prices_unavailable_publishes_the_reading_alone_and_warns_once(tmp_path, caplog) -> None:
    calls = []

    def offline(url):
        calls.append(url)
        raise RuntimeError("offline")

    clock = {"now": float(NOW)}
    rates = _base_rates(tmp_path, offline, clock=lambda: clock["now"])
    plain = mf.parse_fear_greed(FNG_FEED, _fng_payload(_readings()))[0].document().text
    with caplog.at_level(logging.WARNING, logger=br.__name__):
        first = mf.parse_fear_greed(FNG_FEED, _fng_payload(_readings()), rates.block)[0].document().text
        tried = len(calls)
        clock["now"] += 1800  # next refresh cycle, inside the retry window
        second = mf.parse_fear_greed(FNG_FEED, _fng_payload(_readings()), rates.block)[0].document().text
        assert len(calls) == tried  # no new fetch inside the retry window
        clock["now"] += br.DEFAULT_RETRY_AFTER_SECONDS
        mf.parse_fear_greed(FNG_FEED, _fng_payload(_readings()), rates.block)
        assert len(calls) > tried
    assert first == second == plain
    assert plain.endswith("Data from alternative.me (https://alternative.me/crypto/fear-and-greed-index/).")
    warnings = [record for record in caplog.records if "base rates unavailable" in record.getMessage()]
    assert len(warnings) == 1


def test_refresher_publishes_base_rates_and_cache_is_never_an_owner(tmp_path) -> None:
    store = RagStore(str(tmp_path / "rag"))
    placeholder = RagIndex.build(
        name="crypto",
        documents=[RagDocument("gail-bootstrap-crypto", "gail-trading-bootstrap", "Bootstrap placeholder.", {})],
    )
    store.save_index("trader", placeholder)
    markets = {"BTCUSDT": _market(seed=7), "ETHUSDT": _market(seed=11)}
    klines = FakeKlines(markets, lambda: NOW)
    payloads = {"https://feeds.test/fng": _fng_payload(_readings())}

    def fetch(url):
        if url in payloads:
            return payloads[url]
        return klines(url)

    published = []

    def _publish(owner, name, documents, *, version_id, metadata):
        store.save_index(owner, RagIndex.build(name=name, documents=documents))
        published.append(owner)
        return {"documents": len(documents)}

    refresher = mf.ResearchFeedRefresher(
        mf.FeedsConfig(feeds=(FNG_FEED,), retention_days=365),
        rag_root=store.root,
        load_index=lambda owner, name: store.load_index(owner, name),
        publish=_publish,
        fetch=fetch,
        clock=lambda: NOW,
    )
    report = refresher.run_once()
    assert published == ["trader"], report
    text = store.load_index("trader", "crypto").chunks[0].text
    assert "Hourly vol %" in text and "Reading: " in text

    cache_dir = tmp_path / "rag" / br.CACHE_DIRNAME
    assert sorted(path.name for path in cache_dir.iterdir()) == [
        "BTCUSDT-1d.json.gz",
        "BTCUSDT-1h.json.gz",
        "ETHUSDT-1d.json.gz",
        "ETHUSDT-1h.json.gz",
    ]
    assert mf.discover_owners(store.root, "crypto") == ["trader"]
    assert store.list_indexes(br.CACHE_DIRNAME) == []

    # Same reading next cycle: nothing changes and nothing is fetched.
    calls = len(klines.calls)
    again = refresher.run_once()
    assert again.published == {} and again.unchanged == ["trader"]
    assert len(klines.calls) == calls


def test_config_from_env() -> None:
    default = mf.FeedsConfig.from_env({}).base_rates
    assert default.enabled and default.symbols == ("BTCUSDT", "ETHUSDT") and default.hurdle_pct == 0.70
    assert default.cache_dir == ""
    custom = mf.FeedsConfig.from_env(
        {
            "REFINER_RESEARCH_FEEDS_BASE_RATES": "0",
            "REFINER_RESEARCH_FEEDS_BASE_RATE_SYMBOLS": "btcusdt, sol-usdt,BTCUSDT",
            "REFINER_RESEARCH_FEEDS_HURDLE_PCT": "100",
            "REFINER_RESEARCH_FEEDS_CACHE_DIR": "/data/cache",
        }
    ).base_rates
    assert not custom.enabled
    assert custom.symbols == ("BTCUSDT", "SOLUSDT")
    assert custom.hurdle_pct == 20.0 and custom.cache_dir == "/data/cache"
    # Disabled base rates: the refresher builds no calculator.
    refresher = mf.ResearchFeedRefresher(
        mf.FeedsConfig(feeds=(FNG_FEED,), base_rates=custom),
        rag_root="/nonexistent",
        load_index=lambda *_: None,
        publish=lambda *_, **__: {},
    )
    assert refresher.base_rates is None


def test_a_failed_page_keeps_earlier_pages_and_a_long_backfill_resumes_next_cycle(tmp_path) -> None:
    hourly, daily = _market()
    fake = FakeKlines({"BTCUSDT": (hourly, daily)}, lambda: NOW)
    pages = {"n": 0}

    def flaky(url):
        pages["n"] += 1
        if pages["n"] == 3:
            raise RuntimeError("429 too many requests")
        return fake(url)

    cache = br.KlineCache(str(tmp_path / "cache"), flaky, bases=("https://api.binance.com",), clock=lambda: NOW, sleep=lambda _s: None)
    try:
        cache.update("BTCUSDT", "1h", T0, deadline=float("inf"))
    except RuntimeError:
        pass
    assert len(cache.load("BTCUSDT", "1h")) == 2000  # two good pages kept

    # A backfill cut short by the time budget is not a failure: the next
    # cycle continues at once instead of waiting out the retry interval.
    markets = {"BTCUSDT": _market(seed=7)}
    clock = {"now": float(NOW)}
    ticking = {"n": 0}

    def slow_clock():
        ticking["n"] += 1
        return clock["now"] + ticking["n"] * 10.0

    rates = br.FearGreedBaseRates(
        br.BaseRatesConfig(cache_dir=str(tmp_path / "cache2"), symbols=("BTCUSDT",), budget_seconds=25.0),
        fetch=FakeKlines(markets, lambda: NOW),
        clock=slow_clock,
        sleep=lambda _s: None,
    )
    assert rates.block(_readings()) is None and "not finished" in rates.last_error
    for _ in range(10):
        lines = rates.block(_readings())
        if lines:
            break
    assert lines and lines[0].startswith("Run: day 40")
