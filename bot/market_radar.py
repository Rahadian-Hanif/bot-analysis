"""Read-only market observations. An alert is never a source of executable orders."""

import json
import math
import os
import tempfile
from pathlib import Path
from statistics import median

from .combined_strategy import breakout_level, crossover
from .scanner_activity import ActivityCandle
from .training_strategy import BAR_MS


_FILE = "market-radar.json"
_MINUTE = 60_000
_FLAGS = ("momentum", "volume", "breakout", "gainer")


def _value(number):
    value = float(number)
    return value if math.isfinite(value) else None


def _movement(bars, end, width, lookback):
    """Only use contiguous final candles. A short window can still measure price."""
    if len(bars) < 2 or bars[-1].close_time != end - 1:
        return None, None, False
    window = bars[-lookback - 1:]
    for i, bar in enumerate(reversed(window)):
        if (bar.open_time != end - (i + 1) * width or bar.close_time != end - i * width - 1
                or not bar.close.is_finite() or bar.close <= 0):
            if i < 2:
                return None, None, False
            window = window[-i:]
            break
    change = _value(100 * (window[-1].close / window[-2].close - 1))
    if len(window) != lookback + 1 or not all(
        isinstance(b, ActivityCandle) and b.quote_volume.is_finite() and b.quote_volume >= 0 for b in window
    ):
        return change, None, False
    baseline = median(b.quote_volume for b in window[:-1])
    if baseline <= 0:
        return change, None, False
    ratio = _value(window[-1].quote_volume / baseline)
    return change, ratio, bool(ratio is not None and ratio >= 2
                              and window[-1].quote_volume > window[-2].quote_volume)


def _reason(name, decision, bars, level, day, end, now):
    if decision and decision.get("signal") == "BUY" and decision.get("signal_ms") == end - 1:
        return decision.get("reason") or "Menunggu verifikasi worker."
    if level is not None and len(bars) >= 22 and crossover(
            [b.close for b in bars], end - 1, name)[1] == "SELL":
        return "BUY diblokir oleh sinyal SELL 5 menit."
    if day is not None and day >= 40:
        return "Kenaikan 24 jam mencapai batas filter 40%."
    if len(bars) != 100 or bars[-1].close_time != end - 1:
        return "BUY memerlukan 100 candle 5 menit lengkap."
    if level is not None:
        if now - end >= _MINUTE:
            return "Waktu konfirmasi BUY sudah lewat."
        if decision and decision.get("status") != "ready":
            return decision.get("reason") or "Data pasar belum siap."
        return "Menunggu kelayakan pasar dan model AI."
    return "Belum ada pemicu BUY yang terverifikasi."


def _order(row):
    flags = row["flags"]
    return ("breakout" not in flags, "momentum" not in flags, "gainer" not in flags,
            -max(row["change_1m_pct"] or 0, row["change_5m_pct"] or 0), row["market"])


def snapshot(feed, now, decisions):
    """Observe movers before any top-20 cut or trading cost/price-jump filter."""
    end, minute = now // BAR_MS * BAR_MS, now // _MINUTE * _MINUTE
    if feed.reason or feed.end != end or not feed.config.started_ms <= now < feed.config.ends_ms:
        return None
    pairs = {n: p for n, p in feed.pairs.items() if p.rules}
    ticks = feed.stream.tickers(now)
    ticks.update({n: t for n, t in feed.tickers.items() if n in pairs and pairs[n].kind == 3})
    movers = sorted((n for n in ticks if n in pairs and ticks[n].change_pct > 0),
                    key=lambda n: (-ticks[n].change_pct, n))[:10]
    indexed = {r["market"]: r for r in decisions}
    rows = {}
    minute_ready = five_ready = 0
    for name, pair in pairs.items():
        minutes = feed.stream.minutes(name) if pair.kind == 1 else feed.alternate_minutes.get(name, [])
        bars = feed.candles.get(name, [])
        if not bars or bars[-1].close_time != end - 1:
            # Even before 100 bars are available to the AI, the public
            # stream can provide a 5m return or a 21-bar breakout alert.
            bars = feed.stream.closed(name) if pair.kind == 1 else []
        if bars and bars[-1].close_time != end - 1:
            bars = []
        try:
            one, v1, rising1 = _movement(minutes, minute, _MINUTE, 5)
            five, v5, rising5 = _movement(bars, end, BAR_MS, 20)
            level = breakout_level(bars) if rising5 else None
            day = _value(ticks[name].change_pct) if name in ticks else None
        except (ArithmeticError, ValueError, TypeError):
            continue
        minute_ready += int(v1 is not None)
        five_ready += int(v5 is not None)
        flags = []
        if max(one or 0, five or 0) >= 1:
            flags.append("momentum")
        if rising1 or rising5:
            flags.append("volume")
        if level is not None:
            flags.append("breakout")
        if name in movers and day is not None and day >= 5:
            flags.append("gainer")
        if not flags and name not in movers:
            continue
        decision = indexed.get(name)
        current = (decision and decision.get("signal") == "BUY" and decision.get("signal_ms") == end - 1)
        rows[name] = dict(
            market=name, observed_ms=now, change_24h_pct=day, change_1m_pct=one, change_5m_pct=five,
            volume_1m_ratio=v1, volume_5m_ratio=v5, flags=flags,
            breakout_level=format(level, "f") if level is not None else None,
            trigger=decision.get("trigger") if current else None,
            admitted=bool(current and decision.get("admitted") is True and now - end < _MINUTE),
            reason=_reason(name, decision, bars, level, day, end, now),
        )
    signals = sorted((r for r in rows.values() if r["flags"]), key=_order)
    return dict(observed_ms=now, started_ms=feed.config.started_ms, ends_ms=feed.config.ends_ms,
                total=len(pairs), quoted=len(ticks.keys() & pairs.keys()), minute_ready=minute_ready,
                five_ready=five_ready, counts={k: sum(k in r["flags"] for r in signals) for k in _FLAGS},
                top=[rows[n] for n in movers if n in rows], signals=signals)


def read_report(directory: Path, now: int) -> dict:
    try:
        report = json.loads((directory / _FILE).read_bytes())
        stamp = report["observed_ms"]
        if now >= report["ends_ms"]:
            return dict(status="finished", observed_ms=stamp)
        if not report["started_ms"] <= stamp <= now or now - stamp > 25_000:
            return dict(status="stale", observed_ms=stamp)
        return dict(report, status="running")
    except (OSError, ValueError, TypeError, KeyError):
        return dict(status="waiting")


def publish(directory: Path, current: dict):
    """Replace a single bounded snapshot atomically. No writes to the trading ledger."""
    path = directory / _FILE
    now = current["observed_ms"]
    try:
        previous = json.loads(path.read_bytes())
        if previous["started_ms"] != current["started_ms"]:
            previous = {}
        elif previous["observed_ms"] >= now:
            return
    except (OSError, ValueError, TypeError, KeyError):
        previous = {}
    # Preserve short-lived bursts even if they disappear between snapshots.
    active = {(r["market"], tuple(r["flags"])) for r in current["signals"]}
    seen, recent = set(), []
    for row in previous.get("signals", []) + previous.get("recent", []):
        stamp = row["observed_ms"]
        width = _MINUTE if "momentum" in row["flags"] or "volume" in row["flags"] else BAR_MS
        key = (row["market"], stamp // width, tuple(row["flags"]))
        if (not 0 < now - stamp <= 3_600_000 or key in seen
                or (stamp // width == now // width and (row["market"], key[2]) in active)):
            continue
        seen.add(key)
        recent.append(row)
        if len(recent) == 120:
            break
    data = json.dumps(dict(current, recent=recent), allow_nan=False, separators=(",", ":"))
    with tempfile.NamedTemporaryFile(dir=directory, mode="w", encoding="utf-8", delete=False) as temp:
        try:
            temp.write(data)
            temp.close()
            os.replace(temp.name, path)
        finally:
            Path(temp.name).unlink(missing_ok=True)
