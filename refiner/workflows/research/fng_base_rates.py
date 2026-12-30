"""Historical base rates for the Crypto Fear & Greed Index.

The research index carries the latest Fear & Greed reading. A bare "10 of 100
(Extreme Fear)" invites a reader, human or model, to treat it as a direction or
as extra execution risk. This module adds what the history says about days that
carried the same label: forward BTC and ETH returns, intraday volatility, the
worst drop within the day, and how often hourly moves clear the trading hurdle,
each against all days, with Newey-West t-statistics for the difference, plus
where the current run of such days stands.

Sources:

* the full alternative.me index history (free API; commercial use allowed;
  "Data from alternative.me");
* Binance spot REST API klines (``/api/v3/klines`` on api.binance.com, with
  the data-api.binance.vision REST mirror as fallback; no key). This is the
  REST API, not the data.binance.vision bulk archive, whose dataset terms
  differ.

Only derived aggregates reach the RAG document, for internal advisory use: the
refresher writes only to managed trading indexes (Gail's service index), and
RAG queries are scoped to the caller's own indexes, so customers never see
these numbers.
Raw klines stay in a local cache so later runs fetch only the new candles.

Everything in the generated text is computed from the data. The sentences that
read the numbers ("no reliable difference", "higher") are chosen by the same
t-statistics that are printed, never written in advance. The text is ASCII
only and short, because it shares a fixed research window in Gail's advisory
prompt with other matches.
"""

from __future__ import annotations

import datetime as dt
import gzip
import json
import logging
import math
import os
import time
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, List, Mapping, Optional, Sequence, Tuple

logger = logging.getLogger(__name__)

HOUR = 3600
DAY = 86400

DEFAULT_KLINE_BASES: Tuple[str, ...] = ("https://api.binance.com", "https://data-api.binance.vision")
DEFAULT_SYMBOLS: Tuple[str, ...] = ("BTCUSDT", "ETHUSDT")
# Gail's one-hour hurdle: 0.2 % fee and 0.05 % slippage per side plus 0.2 % edge.
DEFAULT_HURDLE_PCT = 0.70
DEFAULT_BUDGET_SECONDS = 150.0
DEFAULT_REQUEST_GAP_SECONDS = 0.25
DEFAULT_RETRY_AFTER_SECONDS = 3600.0
CACHE_DIRNAME = ".research-feeds-cache"
KLINE_LIMIT = 1000
# A |t| below this is reported as "no reliable difference". Two standard errors
# is the usual convention; the study behind this feature used the same cut.
T_RELIABLE = 2.0
SMALL_SAMPLE_RUNS = 10

# (label, seconds after the reading's 00:00 UTC timestamp)
HORIZONS: Tuple[Tuple[str, int], ...] = (("1h", HOUR), ("24h", DAY), ("7d", 7 * DAY), ("30d", 30 * DAY))

Reading = Tuple[int, int, str]  # (00:00 UTC timestamp, value 0-100, classification)
Candle = Tuple[float, float, float, float]  # open, high, low, close


# ---------------------------------------------------------------------------
# Statistics helpers (pure Python; time-ordered inputs)
# ---------------------------------------------------------------------------


def _mean(values: Sequence[float]) -> float:
    return sum(values) / len(values) if values else float("nan")


def _std(values: Sequence[float]) -> float:
    if len(values) < 2:
        return float("nan")
    mean = _mean(values)
    return math.sqrt(sum((value - mean) ** 2 for value in values) / (len(values) - 1))


def hac_dummy_t(values: Sequence[float], dummy: Sequence[float], lag: int) -> Tuple[float, float]:
    """Newey-West (Bartlett) t-statistic for b in ``y = a + b * D + e``.

    ``b`` is the band mean minus the mean of the other days; the HAC variance
    absorbs the overlap of neighbouring forward windows and the persistence of
    the index. Returns ``(b, t)``; ``t`` is NaN when it cannot be estimated.
    """

    n = len(values)
    n1 = sum(dummy)
    if n < 3 or n1 < 2 or n1 > n - 2:
        return float("nan"), float("nan")
    mean1 = sum(y for y, d in zip(values, dummy) if d) / n1
    mean0 = sum(y for y, d in zip(values, dummy) if not d) / (n - n1)
    b = mean1 - mean0
    # (X'X)^-1 for X = [1, D]
    det = n * n1 - n1 * n1
    inv = ((n1 / det, -n1 / det), (-n1 / det, n / det))
    resid = [y - (mean1 if d else mean0) for y, d in zip(values, dummy)]
    g0 = resid
    g1 = [e * d for e, d in zip(resid, dummy)]
    s00 = sum(e * e for e in g0)
    s01 = sum(a * c for a, c in zip(g0, g1))
    s11 = sum(e * e for e in g1)
    for step in range(1, max(0, int(lag)) + 1):
        weight = 1.0 - step / (lag + 1.0)
        c00 = sum(g0[i] * g0[i - step] for i in range(step, n))
        c01 = sum(g0[i] * g1[i - step] for i in range(step, n))
        c10 = sum(g1[i] * g0[i - step] for i in range(step, n))
        c11 = sum(g1[i] * g1[i - step] for i in range(step, n))
        s00 += weight * 2.0 * c00
        s01 += weight * (c01 + c10)
        s11 += weight * 2.0 * c11
    # V = inv S inv; only V[1][1] is needed.
    a, c = inv[1][0], inv[1][1]
    var_b = a * a * s00 + 2.0 * a * c * s01 + c * c * s11
    if not var_b > 0:
        return b, float("nan")
    return b, b / math.sqrt(var_b)


def hac_mean_t(values: Sequence[float], lag: int) -> float:
    """Newey-West t-statistic for the mean of a time-ordered series."""

    n = len(values)
    if n < 3:
        return float("nan")
    mean = _mean(values)
    resid = [value - mean for value in values]
    s = sum(e * e for e in resid)
    for step in range(1, max(0, int(lag)) + 1):
        weight = 1.0 - step / (lag + 1.0)
        s += weight * 2.0 * sum(resid[i] * resid[i - step] for i in range(step, n))
    if not s > 0:
        return float("nan")
    return mean / math.sqrt(s / (n * n))


def _horizon_lag(seconds: int) -> int:
    # Bartlett lag covering the overlap of neighbouring windows, plus a few days
    # for the persistence of the index itself.
    return seconds // DAY + 5


# ---------------------------------------------------------------------------
# Kline cache
# ---------------------------------------------------------------------------


class KlineCache:
    """Closed spot candles per symbol and interval, kept on disk.

    The first update backfills from ``start``; later updates fetch only the
    candles after the newest closed one. Files are gzip JSON lists of
    ``[open_time_s, open, high, low, close]`` written atomically.
    """

    INTERVALS = {"1h": HOUR, "1d": DAY}

    def __init__(
        self,
        cache_dir: str,
        fetch: Callable[[str], bytes],
        *,
        bases: Sequence[str] = DEFAULT_KLINE_BASES,
        clock: Callable[[], float] = time.time,
        sleep: Callable[[float], Any] = time.sleep,
        request_gap: float = DEFAULT_REQUEST_GAP_SECONDS,
    ):
        self.cache_dir = cache_dir
        self._fetch = fetch
        self._bases = tuple(base.rstrip("/") for base in bases if str(base).startswith("https://")) or DEFAULT_KLINE_BASES
        self._clock = clock
        self._sleep = sleep
        self._request_gap = max(0.0, float(request_gap))
        self.requests = 0

    def _path(self, symbol: str, interval: str) -> str:
        return os.path.join(self.cache_dir, f"{symbol}-{interval}.json.gz")

    def load(self, symbol: str, interval: str) -> Dict[int, Candle]:
        path = self._path(symbol, interval)
        if not os.path.isfile(path):
            return {}
        with gzip.open(path, "rt", encoding="utf-8") as handle:
            rows = json.load(handle)
        out: Dict[int, Candle] = {}
        for row in rows if isinstance(rows, list) else []:
            try:
                out[int(row[0])] = (float(row[1]), float(row[2]), float(row[3]), float(row[4]))
            except (TypeError, ValueError, IndexError):
                continue
        return out

    def _save(self, symbol: str, interval: str, candles: Mapping[int, Candle]) -> None:
        os.makedirs(self.cache_dir, exist_ok=True)
        path = self._path(symbol, interval)
        tmp = f"{path}.tmp"
        rows = [[t, *candles[t]] for t in sorted(candles)]
        with gzip.open(tmp, "wt", encoding="utf-8") as handle:
            json.dump(rows, handle, separators=(",", ":"))
        os.replace(tmp, path)

    def _get(self, query: str) -> Any:
        last_error: Optional[Exception] = None
        for base in self._bases:
            try:
                self.requests += 1
                return json.loads(self._fetch(f"{base}/api/v3/klines?{query}").decode("utf-8"))
            except Exception as exc:  # try the next public mirror
                last_error = exc
        raise RuntimeError(f"klines unavailable: {type(last_error).__name__}: {str(last_error)[:120]}")

    def update(self, symbol: str, interval: str, start: int, deadline: float) -> Tuple[Dict[int, Candle], bool]:
        """Fetch new closed candles. Returns ``(candles, complete)``.

        ``complete`` is False when the deadline stopped the backfill; what was
        fetched is saved, so the next update continues from there.
        """

        step = self.INTERVALS[interval]
        candles = self.load(symbol, interval)
        cursor = (max(candles) + step) if candles else int(start)
        changed = False
        complete = True
        try:
            while True:
                now = self._clock()
                if cursor + step > now:
                    break  # the next candle has not closed yet
                if now >= deadline:
                    complete = False
                    break
                if self.requests:
                    self._sleep(self._request_gap)
                batch = self._get(f"symbol={symbol}&interval={interval}&startTime={cursor * 1000}&limit={KLINE_LIMIT}")
                if not isinstance(batch, list) or not batch:
                    break
                newest = cursor
                for row in batch:
                    try:
                        open_s = int(row[0]) // 1000
                        close_ms = int(row[6])
                        candle = (float(row[1]), float(row[2]), float(row[3]), float(row[4]))
                    except (TypeError, ValueError, IndexError):
                        continue
                    if close_ms >= now * 1000:
                        continue  # still open: fetched again next time
                    candles[open_s] = candle
                    newest = max(newest, open_s + step)
                    changed = True
                if newest <= cursor or len(batch) < KLINE_LIMIT:
                    break
                cursor = newest
        finally:
            # Keep what was fetched, even when a later page failed.
            if changed:
                self._save(symbol, interval, candles)
        return candles, complete


# ---------------------------------------------------------------------------
# Per-day metrics and band statistics
# ---------------------------------------------------------------------------


@dataclass
class DayMetrics:
    t: int
    label: str
    forward: Dict[str, float] = field(default_factory=dict)
    vol: Optional[float] = None
    drop: Optional[float] = None
    hours: List[float] = field(default_factory=list)


def day_metrics(readings: Sequence[Reading], daily: Mapping[int, Candle], hourly: Mapping[int, Candle]) -> List[DayMetrics]:
    """Forward returns and intraday risk for each reading day (time order).

    Entry is the 00:00 UTC open of the reading day (the reading is published
    then). +1 h is that hour's close; +24 h, +7 d and +30 d are the daily
    closes 1, 7 and 30 days after entry. Only closed candles are used.
    """

    out: List[DayMetrics] = []
    for t, _value, label in sorted(readings):
        day = daily.get(t)
        if day is None or not day[0] > 0:
            continue
        entry = day[0]
        rec = DayMetrics(t=t, label=label)
        first_hour = hourly.get(t)
        if first_hour is not None and first_hour[0] > 0:
            rec.forward["1h"] = (first_hour[3] / first_hour[0] - 1.0) * 100.0
        for name, seconds in HORIZONS[1:]:
            last = daily.get(t + seconds - DAY)
            if last is not None:
                rec.forward[name] = (last[3] / entry - 1.0) * 100.0
        rec.drop = (day[2] / entry - 1.0) * 100.0
        candles = [hourly.get(t + i * HOUR) for i in range(24)]
        have = [c for c in candles if c is not None and c[0] > 0 and c[3] > 0]
        if len(have) >= 20:
            rec.vol = _std([math.log(c[3] / c[0]) for c in have]) * 100.0
            rec.hours = [(c[3] / c[0] - 1.0) * 100.0 for c in have]
        out.append(rec)
    return out


@dataclass
class BandStats:
    days: int
    total_days: int
    forward: Dict[str, Tuple[float, float, float, float, float]]  # band mean, band %up, all mean, all %up, t
    vol: Tuple[float, float, float]  # band, all, t
    drop: Tuple[float, float, float]  # band, all, t
    hurdle: Tuple[float, float, float, float, float]  # band share, all share, band up, band down, skew t


def band_stats(metrics: Sequence[DayMetrics], label: str, hurdle_pct: float) -> Optional[BandStats]:
    band = [m for m in metrics if m.label == label]
    if len(band) < 2:
        return None
    forward: Dict[str, Tuple[float, float, float, float, float]] = {}
    for name, seconds in HORIZONS:
        rows = [(m.forward[name], m.label == label) for m in metrics if name in m.forward]
        if not rows:
            continue
        values = [value for value, _ in rows]
        in_band = [value for value, flag in rows if flag]
        if len(in_band) < 2:
            continue
        _, t_stat = hac_dummy_t(values, [1.0 if flag else 0.0 for _, flag in rows], _horizon_lag(seconds))
        forward[name] = (
            _mean(in_band),
            100.0 * sum(1 for value in in_band if value > 0) / len(in_band),
            _mean(values),
            100.0 * sum(1 for value in values if value > 0) / len(values),
            t_stat,
        )

    def _pair(getter: Callable[[DayMetrics], Optional[float]]) -> Tuple[float, float, float]:
        rows = [(getter(m), m.label == label) for m in metrics if getter(m) is not None]
        values = [float(value) for value, _ in rows]
        in_band = [float(value) for value, flag in rows if flag]
        if len(in_band) < 2:
            return float("nan"), float("nan"), float("nan")
        _, t_stat = hac_dummy_t(values, [1.0 if flag else 0.0 for _, flag in rows], _horizon_lag(DAY))
        return _mean(in_band), _mean(values), t_stat

    band_hours = [h for m in band for h in m.hours]
    all_hours = [h for m in metrics for h in m.hours]
    skew_series = [
        (sum(1 for h in m.hours if h > hurdle_pct) - sum(1 for h in m.hours if h < -hurdle_pct)) / len(m.hours)
        for m in band
        if m.hours
    ]
    if band_hours and all_hours:
        hurdle = (
            100.0 * sum(1 for h in band_hours if abs(h) > hurdle_pct) / len(band_hours),
            100.0 * sum(1 for h in all_hours if abs(h) > hurdle_pct) / len(all_hours),
            100.0 * sum(1 for h in band_hours if h > hurdle_pct) / len(band_hours),
            100.0 * sum(1 for h in band_hours if h < -hurdle_pct) / len(band_hours),
            hac_mean_t(skew_series, _horizon_lag(DAY)),
        )
    else:
        hurdle = (float("nan"),) * 5
    return BandStats(
        days=len(band),
        total_days=len(metrics),
        forward=forward,
        vol=_pair(lambda m: m.vol),
        drop=_pair(lambda m: m.drop),
        hurdle=hurdle,
    )


# ---------------------------------------------------------------------------
# Runs of the current label
# ---------------------------------------------------------------------------


@dataclass
class RunInfo:
    label: str
    value_low: int
    value_high: int
    days: int
    total_days: int
    runs: int
    run_day: int
    run_start: int
    longer_runs: int  # earlier runs that lasted at least run_day days


def run_info(readings: Sequence[Reading]) -> Optional[RunInfo]:
    """Where the latest reading's run of same-label days stands in history."""

    ordered = sorted(readings)
    if not ordered:
        return None
    label = ordered[-1][2]
    runs: List[Tuple[int, int]] = []  # (start, length)
    prev_t: Optional[int] = None
    for t, _value, row_label in ordered:
        if row_label == label:
            if runs and prev_t is not None and t - prev_t == DAY and runs[-1][0] + runs[-1][1] * DAY == t:
                runs[-1] = (runs[-1][0], runs[-1][1] + 1)
            else:
                runs.append((t, 1))
        prev_t = t
    current = runs[-1]
    values = [value for _t, value, row_label in ordered if row_label == label]
    return RunInfo(
        label=label,
        value_low=min(values),
        value_high=max(values),
        days=len(values),
        total_days=len(ordered),
        runs=len(runs),
        run_day=current[1],
        run_start=current[0],
        longer_runs=sum(1 for _start, length in runs[:-1] if length >= current[1]),
    )


# ---------------------------------------------------------------------------
# Text
# ---------------------------------------------------------------------------


def _date(ts: int) -> str:
    return dt.datetime.fromtimestamp(int(ts), tz=dt.timezone.utc).strftime("%Y-%m-%d")


def _signed(value: float, places: int) -> str:
    if value != value:  # NaN
        return "n/a"
    text = f"{value:+.{places}f}"
    return "+0" + text[2:] if text.startswith("-0") and float(text) == 0 else text


def _plain(value: float, places: int) -> str:
    return "n/a" if value != value else f"{value:.{places}f}"


def _coin(symbol: str) -> str:
    return symbol[:-4] if symbol.endswith("USDT") else symbol


def _reliable(values: Sequence[float]) -> List[float]:
    return [value for value in values if value == value]


def format_block(
    info: RunInfo,
    stats: Mapping[str, BandStats],
    *,
    first_day: int,
    hurdle_pct: float,
) -> List[str]:
    """The compact ASCII base-rate lines added to the index document."""

    small = " (small sample)" if info.longer_runs < SMALL_SAMPLE_RUNS else ""
    lines = [
        f"Run: day {info.run_day} since {_date(info.run_start)}; "
        f"{info.longer_runs} of {info.runs - 1} earlier runs lasted {info.run_day}+ days{small}."
    ]
    if not stats:
        return lines
    horizons = [name for name, _ in HORIZONS]
    names = [name for name in horizons if all(name in s.forward for s in stats.values())]
    head = (
        f"Since {_date(first_day)}, {info.label} days (index {info.value_low}-{info.value_high}; "
        f"{info.days} of {info.total_days}, {info.runs} runs) vs all days"
    )
    lines.append(f"{head}; mean return % next {'/'.join(names)}, share up %:" if names else f"{head}.")
    if names:
        for symbol, s in stats.items():
            places = [2 if name in ("1h", "24h") else 1 for name in names]
            band = "/".join(_signed(s.forward[name][0], p) for name, p in zip(names, places))
            base = "/".join(_signed(s.forward[name][2], p) for name, p in zip(names, places))
            up = "/".join(f"{s.forward[name][1]:.0f}" for name in names)
            lines.append(f"{_coin(symbol)} {band} vs {base}, up {up}.")
    vol_parts = []
    drop_parts = []
    hurdle_parts = []
    for symbol, s in stats.items():
        coin = _coin(symbol)
        if s.vol[0] == s.vol[0] and s.vol[1] > 0:
            uplift = _signed((s.vol[0] / s.vol[1] - 1.0) * 100.0, 0)
            vol_parts.append(f"{coin} {_plain(s.vol[0], 2)} vs {_plain(s.vol[1], 2)} ({uplift} %)")
        if s.drop[0] == s.drop[0]:
            drop_parts.append(f"{coin} {_signed(s.drop[0], 1)} vs {_signed(s.drop[1], 1)}")
        if s.hurdle[0] == s.hurdle[0]:
            hurdle_parts.append(
                f"{coin} {_plain(s.hurdle[0], 0)} vs {_plain(s.hurdle[1], 0)} % "
                f"(up/down {_plain(s.hurdle[2], 1)}/{_plain(s.hurdle[3], 1)})"
            )
    if vol_parts:
        lines.append(f"Hourly vol %: {', '.join(vol_parts)}.")
    if drop_parts:
        lines.append(f"Worst drop in the day %: {', '.join(drop_parts)}.")
    if hurdle_parts:
        lines.append(f"Hours over {_plain(hurdle_pct, 2)} %: {', '.join(hurdle_parts)}.")
    lines.append("Reading: " + _reading_sentence(stats) + ".")
    return lines


def _reading_sentence(stats: Mapping[str, BandStats]) -> str:
    parts: List[str] = []
    direction = []  # (symbol, horizon, t)
    for symbol, s in stats.items():
        for name, row in s.forward.items():
            if row[4] == row[4]:
                direction.append((symbol, name, row[4]))
    if direction:
        strong = [(sym, name, t) for sym, name, t in direction if abs(t) >= T_RELIABLE]
        if not strong:
            peak = max(abs(t) for _, _, t in direction)
            parts.append(f"direction no different at any horizon (max |t| {peak:.1f})")
        else:
            parts.append(
                "direction differs: "
                + ", ".join(f"{_coin(sym)} {name} {'higher' if t > 0 else 'lower'} (t {t:+.1f})" for sym, name, t in strong)
                + f", rest |t| < {T_RELIABLE:.0f}"
            )
    for key, noun, higher, lower in (("vol", "volatility", "higher", "lower"), ("drop", "drop", "deeper", "shallower")):
        ts = _reliable([getattr(s, key)[2] for s in stats.values()])
        if key == "drop":
            ts = [-t for t in ts]  # a more negative drop is deeper
        if not ts:
            continue
        if all(t >= T_RELIABLE for t in ts):
            parts.append(f"{noun} {higher} (t {min(ts):.1f}+)")
        elif all(t <= -T_RELIABLE for t in ts):
            parts.append(f"{noun} {lower} (t {-max(ts):.1f}+)")
        else:
            parts.append(f"{noun} not reliably different")
    skews = [(sym, s.hurdle[4]) for sym, s in stats.items() if s.hurdle[4] == s.hurdle[4]]
    if skews:
        skewed = [(sym, t) for sym, t in skews if abs(t) >= T_RELIABLE]
        if not skewed:
            parts.append("big hourly moves split evenly")
        else:
            parts.append(
                "big hourly moves skew "
                + ", ".join(f"{_coin(sym)} {'up' if t > 0 else 'down'} (t {t:+.1f})" for sym, t in skewed)
            )
    return "; ".join(parts) if parts else "too little history to compare"


# ---------------------------------------------------------------------------
# Orchestration
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class BaseRatesConfig:
    enabled: bool = True
    cache_dir: str = ""
    symbols: Tuple[str, ...] = DEFAULT_SYMBOLS
    kline_bases: Tuple[str, ...] = DEFAULT_KLINE_BASES
    hurdle_pct: float = DEFAULT_HURDLE_PCT
    budget_seconds: float = DEFAULT_BUDGET_SECONDS
    retry_after_seconds: float = DEFAULT_RETRY_AFTER_SECONDS


class FearGreedBaseRates:
    """Computes the base-rate lines once per new reading date and caches them.

    ``block(readings)`` returns the lines for the newest reading, or ``None``
    when prices are not available yet (the caller then publishes the reading
    without base rates). A failure is logged once and retried after
    ``retry_after_seconds``; it never raises.
    """

    def __init__(
        self,
        config: BaseRatesConfig,
        *,
        fetch: Callable[[str], bytes],
        clock: Callable[[], float] = time.time,
        sleep: Callable[[float], Any] = time.sleep,
    ):
        self.config = config
        self._clock = clock
        self.cache = KlineCache(config.cache_dir, fetch, bases=config.kline_bases, clock=clock, sleep=sleep)
        self._key: Optional[Tuple[int, str, int]] = None
        self._lines: Optional[List[str]] = None
        self._retry_at = 0.0
        self._failing = False
        self._incomplete = False
        self.last_error = ""

    def block(self, readings: Sequence[Reading]) -> Optional[List[str]]:
        if not self.config.enabled or not readings:
            return None
        ordered = sorted(readings)
        key = (ordered[-1][0], ordered[-1][2], len(ordered))
        if key == self._key:
            return list(self._lines or [])
        now = self._clock()
        if now < self._retry_at:
            return None
        self._incomplete = False
        try:
            lines = self._compute(ordered, deadline=now + self.config.budget_seconds)
        except Exception as exc:
            lines = None
            self.last_error = f"{type(exc).__name__}: {str(exc)[:160]}"
        if lines is None and self._incomplete:
            # The first backfill is long; it carries on in the next cycle.
            logger.info("research feeds: %s", self.last_error)
            return None
        if lines is None:
            self._retry_at = now + self.config.retry_after_seconds
            if not self._failing:
                logger.warning("research feeds: Fear & Greed base rates unavailable: %s", self.last_error or "incomplete")
            self._failing = True
            return None
        if self._failing:
            logger.info("research feeds: Fear & Greed base rates available again")
        self._failing = False
        self._key = key
        self._lines = lines
        return list(lines)

    def _compute(self, readings: Sequence[Reading], *, deadline: float) -> Optional[List[str]]:
        info = run_info(readings)
        if info is None:
            return None
        start = readings[0][0]
        stats: Dict[str, BandStats] = {}
        for symbol in self.config.symbols:
            daily, done_daily = self.cache.update(symbol, "1d", start, deadline)
            hourly, done_hourly = self.cache.update(symbol, "1h", start, deadline)
            if not (done_daily and done_hourly):
                self._incomplete = True
                self.last_error = f"backfill of {symbol} not finished within {self.config.budget_seconds:.0f} s; continues next cycle"
                return None
            metrics = day_metrics(readings, daily, hourly)
            result = band_stats(metrics, info.label, self.config.hurdle_pct)
            if result is None:
                continue
            stats[symbol] = result
        if not stats:
            self.last_error = "no price history overlaps the index"
            return None
        return format_block(info, stats, first_day=start, hurdle_pct=self.config.hurdle_pct)
