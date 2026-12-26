"""Watch the full public radar independently of the executable shortlist."""

from decimal import Decimal

from . import early_momentum, continuation_model
from .missed_features import signal_dynamics, _describe
from .scanner_strategy import _fresh
from .training_strategy import BAR_MS

FILE = "early-momentum.json"


def _case(feed, event, row, model, book, now, signal):
    history = feed.candles.get(event["market"])
    if not history or history[-1].close_time != signal:
        history = feed.stream.closed(event["market"])
    if not history or history[-1].close_time != signal:
        return None
    dynamics = signal_dynamics(history)
    if not dynamics:
        return None
    metrics = dict(_describe(history[-21:]), **dynamics)
    if not continuation_model.acceleration_pattern(metrics):
        return None
    confirmed = "breakout" in event["flags"]
    current = row.get("signal_ms") == signal and row.get("signal") == "BUY" and row.get("status") == "ready"
    fresh = book is not None and _fresh(book, now)
    admitted = (confirmed and fresh and current and event.get("admitted") is True
                and row.get("admitted") is True and not row.get("tracking_only"))
    required = spread = None
    allowed = float(min(feed.config.max_rise_bps, Decimal(120)))
    best = {}
    if fresh:
        cost = early_momentum.cost(feed.config, book)
        required = float(cost.required_rise_bps)
        x = early_momentum.features(history, book, signal)
        spread = x.get("spread_pct")
        cap = Decimal(str(row.get("order_limit_usdt") or 0)) if current else Decimal(0)
        budget = cap if cap.is_finite() and 0 < cap <= feed.config.order_limit else feed.config.order_limit
        if continuation_model.accelerating(x):
            candidates = model.predict(x, budget, early=True)
            best = max((p for p in candidates if p.get("neighbors") == 25),
                       key=lambda p: (admitted and row.get("adaptive_cost") is True
                                      and row.get("horizon_minutes") == p["minutes"],
                                      p["qualified"], p["estimated_net_usdt"]), default={})
        if admitted and row.get("adaptive_cost") is True:
            allowed = row["allowed_bps"]
    if not fresh:
        reason = "Menunggu bid dan ask terbaru."
    elif not confirmed:
        reason = "Menunggu penutupan di atas harga tertinggi 20 candle. Estimasi memakai breakout terdahulu."
    elif not admitted and required > allowed and required <= early_momentum.ceiling(feed.config):
        reason = "Biaya di atas batas dasar. Syarat lonjakan, AI dan simulasi SELL belum semuanya lolos."
    else:
        reason = event.get("reason")
    return dict(market=event["market"], signal_ms=signal, observed_ms=now,
                stage="confirmed" if confirmed else "early", admitted=admitted, reason=reason,
                required_bps=required, allowed_bps=allowed, spread_pct=spread, qualified=bool(best.get("qualified")),
                **{k: metrics[k] for k in ("momentum_5_pct", "volume_ratio", "accel_5_pp")},
                **{k: best.get(k) for k in ("minutes", "wins", "neighbors", "estimated_net_usdt")})


def snapshot(feed, now, radar, rows, books, model, coverage):
    signal = now // BAR_MS * BAR_MS - 1
    report = dict(observed_ms=now, started_ms=radar["started_ms"], ends_ms=radar["ends_ms"],
                  total=radar["total"], ready=feed.crossover_stats.get("scanned", 0),
                  continuous_scan=coverage.get("continuous_scan") is True, renew_at_ms=coverage.get("renew_at_ms"),
                  base_bps=float(min(feed.config.max_rise_bps, Decimal(120))),
                  max_bps=float(early_momentum.ceiling(feed.config)), active=[], status="waiting")
    if model is None or radar["observed_ms"] != now or not report["started_ms"] <= signal < now < report["ends_ms"]:
        return report
    report.update(status="running", trained=model.trained, learned_until_ms=model.learned_until_ms)
    if now - signal > 60_000:
        return report
    # A 3x rising bar always carries the radar's volume flag. Reuse live quotes
    # from the shared stream without adding REST calls or changing the shortlist.
    events = {v["market"]: v for v in radar["signals"]
              if (v.get("volume_5m_ratio") or 0) >= 3 and (v.get("change_5m_pct") or 0) >= .30}
    indexed = {row["market"]: row for row in rows}
    quotes = {k: books[k] for k in events if books.get(k) and _fresh(books[k], now)}
    if events.keys() - quotes.keys():
        quotes.update(feed.stream.books(events.keys() - quotes.keys(), now))
    for name, event in events.items():
        try:
            case = _case(feed, event, indexed.get(name, {}), model, quotes.get(name), now, signal)
        except (ValueError, ArithmeticError, KeyError, TypeError):
            continue
        if case:
            report["active"].append(case)
    return report
