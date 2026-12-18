"""Optional ordering of already-admitted BUYs. No admission, sizing or order code."""

import json
import logging
import os
import sqlite3
from contextlib import closing
from decimal import Decimal
from pathlib import Path

from .missed_features import _describe, signal_dynamics
from .missed_model import features
from .momentum_model import fit
from .training_strategy import BAR_MS

logger = logging.getLogger(__name__)


def enabled():
    return os.getenv("LIVE_MOMENTUM_PRIORITY", "off").strip().lower() == "on"


def _load(path, config, now):
    # A stale observer, wrong pilot or different cost basis must never reorder the scan.
    uri = path.resolve().as_uri() + "?mode=ro"
    with closing(sqlite3.connect(uri, uri=True, timeout=.025)) as db:
        row = db.execute("""
            SELECT m.observed,m.fee,m.slip,p.training FROM momentum_reports p
            JOIN monitor m ON m.period=p.period JOIN missed_reports b ON b.period=m.period
            WHERE m.id=1 AND m.period=? AND m.ends=? AND p.revision=b.revision
            AND length(p.training)<=1500000
        """, (config.started_ms, config.ends_ms)).fetchone()
    if (not row or not 0 <= now - row[0] <= 45_000
            or Decimal(row[1]) != config.fee_rate or Decimal(row[2]) != config.slippage):
        return None
    bank = json.loads(row[3])
    return bank if isinstance(bank, list) and len(bank) <= 1800 else None


def _score(row, history, model):
    if not history or history[-1].close_time != row["signal_ms"]:
        return None
    window = history[-21:]
    dynamics = signal_dynamics(window)
    if not dynamics:
        return None
    inputs = features(row, {**_describe(window), **dynamics})
    return model.predict(inputs)


def _order(rows, candles, now, signal, bank):
    candidates = [i for i, r in enumerate(rows)
                  if r.get("signal") == "BUY" and r.get("status") == "ready"
                  and r.get("signal_ms") == signal and not r.get("tracking_only")]
    if not candidates:
        return rows, dict(state="ready", active=[])
    model = fit(bank, signal)
    scores = {}
    for i in candidates:
        row = rows[i]
        result = _score(row, candles.get(row["market"]), model)
        if result:
            scores[i] = dict(market=row["market"], trigger=row.get("trigger"), observed_ms=now,
                             signal_ms=signal, admitted=row.get("admitted") is True, promoted=False, **result)

    # Rearrange references at exactly the admitted slots. Never touch a row's
    # values. The worker still checks cooldowns and independently re-evaluates
    # the chosen candidate against the exchange, including the original profit gate.
    slots = [i for i in candidates if rows[i].get("admitted") is True]
    complete = all(i in scores for i in slots)
    indices = list(range(len(rows)))
    if complete and len(slots) > 1:
        order = sorted(slots, key=lambda i: -scores[i]["estimate_usdt"])
        for slot, i in zip(slots, order):
            indices[slot] = i
        scores[order[0]]["promoted"] = order[0] != slots[0]
    active = [scores[i] for i in indices if i in scores]
    state = "ready" if complete and scores else "fallback"
    return [rows[i] for i in indices], dict(state=state, active=active)


def prioritize(rows, candles, config, now):
    """Keep the existing ranking whenever the optional model cannot compare all admitted BUYs."""
    if not enabled():
        return rows, dict(state="off", active=[])
    try:
        signal = now - now % BAR_MS - 1
        if not config.started_ms <= signal < now < config.ends_ms or now - signal > 60_000:
            return rows, dict(state="standby", active=[])
        path = Path(os.getenv("DIAGNOSTICS_DIR", "data/diagnostics")) / "observations.db"
        bank = _load(path, config, now)
        if bank:
            return _order(rows, candles, now, signal, bank)
    except Exception as exc:
        # An optional model failure cannot take down the combined scanner.
        logger.warning("Momentum ranking unavailable (%s)", type(exc).__name__)
    return rows, dict(state="fallback", active=[])
