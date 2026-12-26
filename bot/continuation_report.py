"""Dashboard-only snapshots of all radar breakouts, including blocked markets."""

import json
import os
import tempfile
from decimal import Decimal
from pathlib import Path

from .continuation import score
from .scanner_strategy import _fresh
from .training_strategy import BAR_MS

_FILE = "continuation.json"
_MINUTE = 60_000
_HOUR = 60 * _MINUTE


def _case(feed, model, event, row, book, signal, now):
    name = event["market"]
    current = row.get("signal_ms") == signal and row.get("signal") == "BUY"
    reason = (row.get("reason") if current else None) or event.get("reason")
    history = feed.candles.get(name)
    if not history or history[-1].close_time != signal:
        history = feed.stream.closed(name)
    # A blocked market can still have an illustrative estimate at the configured
    # budget. Such a quote must never be presented as an executable BUY.
    try:
        cap = Decimal(str(row.get("order_limit_usdt") or 0)) if current else Decimal(0)
    except ArithmeticError:
        cap = Decimal(0)
    sized = cap.is_finite() and 0 < cap <= feed.config.order_limit
    budget = cap if sized else feed.config.order_limit
    x, horizons = {}, []
    fresh = book is not None and _fresh(book, now) and bool(history) and history[-1].close_time == signal
    if fresh:
        x, horizons = score(model, history, book, signal, budget)
        if current and row.get("adaptive_cost") is True:
            horizons = model.predict(x, budget, early=True)
    else:
        reason = reason or "Menunggu candle dan kuotasi terbaru."
    admitted = (current and sized and fresh and row.get("admitted") is True and event.get("admitted") is True
                and not row.get("tracking_only") and row.get("status", "ready") == "ready")
    promoted = admitted and row.get("continuation") is True
    best = max((h for h in horizons if h["qualified"]),
               key=lambda h: (promoted and h["minutes"] == row.get("horizon_minutes"), h["estimated_net_usdt"]),
               default={})
    return dict(market=name, signal_ms=signal, observed_ms=now, admitted=admitted, promoted=promoted,
                qualified=bool(best), reason=reason, limit_usdt=float(budget), horizons=horizons,
                momentum_5_pct=x.get("momentum_5_pct", event.get("change_5m_pct")),
                momentum_15_pct=x.get("momentum_15_pct"), spread_pct=x.get("spread_pct"),
                volume_ratio=x.get("volume_ratio", event.get("volume_5m_ratio")),
                horizon_minutes=best.get("minutes"), estimated_net_usdt=best.get("estimated_net_usdt"),
                wins=best.get("wins"), neighbors=best.get("neighbors"))


def snapshot(feed, now, radar, rows, books, model):
    """Score from in-memory data only. Never change the scanner's shortlist or decisions."""
    signal = now - now % BAR_MS - 1
    report = dict(observed_ms=now, started_ms=radar["started_ms"], ends_ms=radar["ends_ms"],
                  mode="entry", total=radar["total"], ready=feed.crossover_stats.get("scanned", 0),
                  status="waiting", trained=0, active=[])
    if model is None or radar["observed_ms"] != now or not report["started_ms"] <= signal < now < report["ends_ms"]:
        return report
    report.update(status="running", trained=model.trained)
    if now - signal > _MINUTE:
        return report
    events = {e["market"]: e for e in radar["signals"] if "breakout" in e["flags"]}
    indexed = {r["market"]: r for r in rows}
    quotes = {n: books[n] for n in events if books.get(n) is not None and _fresh(books[n], now)}
    missing = events.keys() - quotes.keys()
    if missing:
        quotes.update(feed.stream.books(missing, now))
    for name, event in events.items():
        item = _case(feed, model, event, indexed.get(name, {}), quotes.get(name), signal, now)
        report["active"].append(item)
    return report


def _recent(active, history, now):
    seen = {(r["market"], r["signal_ms"]) for r in active}
    recent = []
    for row in history:
        key = row["market"], row["signal_ms"]
        if key not in seen and 0 <= now - row["observed_ms"] <= _HOUR:
            recent.append(row)
            seen.add(key)
            if len(recent) == 120:
                break
    return recent


def publish(directory: Path, report: dict, filename=_FILE):
    """Keep one observation per market and close. Commit the whole file atomically."""
    path = directory / filename
    now = report["observed_ms"]
    recent = []
    try:
        old = json.loads(path.read_bytes())
        if old["started_ms"] == report["started_ms"] and old["ends_ms"] <= report["ends_ms"]:
            if old["observed_ms"] >= now:
                return
            recent = _recent(report["active"], old["active"] + old["recent"], now)
    except (OSError, ValueError, KeyError, TypeError):
        pass
    data = json.dumps(dict(report, recent=recent), allow_nan=False, separators=(",", ":"))
    with tempfile.NamedTemporaryFile(dir=directory, mode="w", encoding="utf-8", delete=False) as temp:
        try:
            temp.write(data)
            temp.close()
            os.replace(temp.name, path)
        finally:
            Path(temp.name).unlink(missing_ok=True)


def read_report(directory: Path, now: int, filename=_FILE) -> dict:
    try:
        report = json.loads((directory / filename).read_bytes())
        stamp = report["observed_ms"]
        if now >= report["ends_ms"]:
            return dict(status="finished", observed_ms=stamp)
        if not report["started_ms"] <= stamp <= now or now - stamp > 25_000:
            return dict(status="stale", observed_ms=stamp)
        if report["status"] != "running":
            return dict(status="waiting", observed_ms=stamp)
        # A valid snapshot may outlive the last seconds of the BUY window.
        active = [r for r in report["active"] if r["signal_ms"] < stamp and now - r["signal_ms"] <= _MINUTE]
        recent = _recent(active, report["active"] + report["recent"], now)
        return dict(report, active=active, recent=recent)
    except (OSError, ValueError, TypeError, KeyError):
        return dict(status="waiting")
