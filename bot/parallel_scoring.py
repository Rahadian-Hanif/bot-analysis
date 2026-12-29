"""Read-only diagnostics for one combined-scanner snapshot.

Only private copies of the six forecast requests bypass the BUY gates.
These values never participate in scanner ranking or in a live reservation.
"""

import sqlite3
from dataclasses import dataclass, replace
from decimal import Decimal
from math import isfinite
from pathlib import Path

from .candle_cache import CandleCache
from .combined_strategy import FAST_TRIGGERS, confident
from .exit_learning import load_paths, rescore
from .forward_paper import ForwardConfig
from .full_universe import Pair
from .multi_hold import COMBINED_STAGES as HORIZONS
from .scalping_paper import _expected_close


@dataclass(frozen=True)
class _Quote:
    bid: Decimal
    ask: Decimal


def _number(value):
    if type(value) in (int, float, str, Decimal):
        try:
            result = float(value)
            if isfinite(result):
                return result
        except (ValueError, OverflowError):
            pass
    return None


def _decimal(value):
    if _number(value) is not None:
        try:
            return Decimal(str(value))
        except ArithmeticError:
            pass
    return None


def _time(value):
    return value if type(value) is int and 0 < value < 2**53 else None


def _text(value):
    return value if isinstance(value, str) and value else None


def _horizons(row):
    forecasts = row.get("forecasts")
    indexed = {}
    if isinstance(forecasts, list):
        for f in forecasts:
            if isinstance(f, dict) and type(f.get("minutes")) is int:
                indexed[f["minutes"]] = f if f["minutes"] not in indexed else None
    results = []
    for minutes in HORIZONS:
        live = indexed.get(minutes) or {}
        admitted = live.get("admitted")
        results.append(dict(
            minutes=minutes, live_reason=_text(live.get("reason")) or "Tidak ada penilaian live untuk durasi ini.",
            live_admitted=admitted if type(admitted) is bool else None,
            live_estimate_usdt=_number(live.get("estimated_net_usdt")), wins=None,
            median_net_usdt=None, estimated_net_usdt=None, confident=None, score_reason=None,
        ))
    return results


def _candidate(row, observed, cap):
    row = row if isinstance(row, dict) else {}
    bid, ask = _decimal(row.get("bid")), _decimal(row.get("ask"))
    limit = _decimal(row.get("order_limit_usdt"))
    kind = row.get("kind")
    return dict(
        market=_text(row.get("market")), kind=kind if type(kind) is int and kind in (1, 3) else None,
        status=_text(row.get("status")), signal=_text(row.get("signal")), trigger=_text(row.get("trigger")),
        signal_ms=_time(row.get("signal_ms")), observed_ms=observed, admitted=row.get("admitted") is True,
        reason=_text(row.get("reason")), order_limit_usdt=str(min(cap, limit)) if limit is not None and limit >= 0 else None,
        quantity=_text(row.get("quantity")),
        bid=str(bid) if bid is not None and bid > 0 else None, ask=str(ask) if ask is not None and ask > 0 else None,
        bid_volume_usdt=_number(row.get("bid_volume_usdt")), ask_volume_usdt=_number(row.get("ask_volume_usdt")),
        horizons=_horizons(row),
    )


def _unavailable(row, reason):
    for item in row["horizons"]:
        item.update(wins=None, median_net_usdt=None, estimated_net_usdt=None, confident=None, score_reason=reason)


def _block(row, close):
    name = row["market"]
    if not name or not name.endswith("/USDT") or not name[:-5].isalnum() or row["kind"] is None:
        return "Identitas pair belum valid."
    if row["status"] != "ready":
        return row["reason"] or "Kandidat belum siap."
    if row["signal_ms"] != close:
        return "Waktu sinyal tidak sesuai dengan candle terakhir."
    if not row["bid"] or not row["ask"] or Decimal(row["bid"]) > Decimal(row["ask"]):
        return "Bid atau ask belum valid."
    if not row["order_limit_usdt"] or Decimal(row["order_limit_usdt"]) <= 0:
        return "Volume atau lot belum cukup untuk simulasi."
    return None


def _score(row, bars, model, config):
    if not bars or bars[-1].close_time != row["signal_ms"]:
        return _unavailable(row, "Riwayat 100 candle untuk waktu sinyal belum lengkap.")
    if model is None:
        return _unavailable(row, "Model SELL untuk pair ini belum tersedia.")

    # The replay needs only the observed spread. Never fabricate balances or
    # trading permissions. A candidate without a trigger uses adaptive exits.
    quote = _Quote(Decimal(row["bid"]), Decimal(row["ask"]))
    sized = replace(config, order_limit=Decimal(row["order_limit_usdt"]))
    requests = [dict(minutes=m, admitted=True) for m in HORIZONS]
    rescore(requests, model, [c.close for c in bars], row["signal_ms"], sized, quote,
            adaptive=row["trigger"] not in FAST_TRIGGERS)
    for horizon, result in zip(row["horizons"], requests):
        if result.get("exit_trained") is not True:
            horizon["score_reason"] = result.get("reason") or "Pembanding SELL belum lengkap."
            continue
        horizon.update(wins=result["wins"], median_net_usdt=result["median_net_usdt"],
                       estimated_net_usdt=result["estimated_net_usdt"], confident=confident(result))


def score_rows(directory: Path, snapshot: dict, config: ForwardConfig) -> list[dict]:
    """Score all candidates in original order, even when trend filters rejected them."""
    observed = _time(snapshot.get("last_observed_ms"))
    markets = snapshot.get("markets")
    if not isinstance(markets, list):
        return []
    cap = min(config.order_limit, Decimal(8))
    rows = [_candidate(raw, observed, cap) for raw in markets]
    coverage = snapshot.get("coverage")
    cutoff = _time(coverage.get("cutoff_ms")) if isinstance(coverage, dict) else None
    close = _expected_close(observed, "5m") if observed else None
    if not (cutoff and close and cutoff <= config.started_ms <= close < observed < config.ends_ms):
        for row in rows:
            _unavailable(row, "Waktu pengamatan atau periode pelatihan belum valid.")
        return rows

    # CandleCache keys its output by market. Load venues separately so the
    # same symbol can never inherit history from a different venue.
    groups = {1: [], 3: []}
    for row in rows:
        if reason := _block(row, close):
            _unavailable(row, reason)
        else:
            groups[row["kind"]].append(row)
    for kind, ready in groups.items():
        if not ready:
            continue
        pairs = [Pair(r["market"], kind, None) for r in ready]
        try:
            windows = CandleCache(directory).restore(pairs, close + 1)
            models = load_paths(directory, [(p.market, kind) for p in pairs], cutoff)
        except (OSError, sqlite3.Error, ValueError, ArithmeticError):
            for row in ready:
                _unavailable(row, "Riwayat atau model belum dapat dibaca.")
            continue
        for row in ready:
            name = row["market"]
            try:
                _score(row, windows.get(name), models.get((name, kind)), config)
            except (ArithmeticError, ValueError, TypeError, KeyError, IndexError):
                _unavailable(row, "Data skor SELL tidak valid.")
    return rows
