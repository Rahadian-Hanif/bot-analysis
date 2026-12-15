"""Read-only pilot observer. Only the research database receives scores and labels."""

import json
import os
import sqlite3
from contextlib import closing

from .config import INTERVAL_MS
from .live_store import LiveStore
from .live_worker import ENTRY_COST_LIMIT
from .scalping_ai import ScalpScore, ScalpingShadow
from .scalping_ai_live_data import ScalpingFeatures, read_scalping_outcomes


SCHEMA = """
CREATE TABLE IF NOT EXISTS shadow_risk (
    signal_ms INTEGER PRIMARY KEY,
    observed_ms INTEGER NOT NULL,
    recorded_ms INTEGER NOT NULL,
    action TEXT NOT NULL CHECK (action IN ('BUY', 'SKIP')),
    order_status TEXT,
    has_fill INTEGER NOT NULL,
    reason TEXT NOT NULL,
    spread_bps TEXT,
    required_rise_bps TEXT,
    score_json TEXT NOT NULL,
    actual_net_usdt TEXT
);
"""

_DEPTH_LIMIT = "Volume ask tidak cukup untuk BUY pilot."
_BUY_REASON = "BUY pilot scalping lolos sinyal 5 menit, tren 15 menit, dan batas risiko."


def _features(row: sqlite3.Row) -> ScalpingFeatures | None:
    if row["features_json"] is None:
        return None
    try:
        values = json.loads(row["features_json"])
        if not isinstance(values, list) or any(type(value) not in (float, int) for value in values):
            return None
        return ScalpingFeatures(row["signal_ms"], row["observed_ms"], tuple(values))
    except (ValueError, TypeError, OverflowError):
        return None


def _signals(db: sqlite3.Connection, live: LiveStore, started_ms: int, now: int) -> list[sqlite3.Row]:
    # Order reservations advance by candle. Revisit the pending reservation
    # while avoiding a reread of every historical feature vector on each tick.
    first_buy, first_skip = db.execute(
        """
        SELECT COALESCE(MIN(signal_ms) FILTER (WHERE order_status = 'pending'),
                        MAX(signal_ms) FILTER (WHERE action = 'BUY') + 1, 0),
               COALESCE(MAX(signal_ms) FILTER (WHERE action = 'SKIP') + 1, 0)
        FROM shadow_risk
        """,
    ).fetchone()
    # Cost-limit refusals have no strategy tag. They can only come from the
    # pilot while it is collecting. Never copy free-form venue error messages.
    collecting = os.getenv("LIVE_SCALPING_PILOT", "off").strip().lower() == "collect"
    with closing(live._connect(read_only=True)) as source:
        return source.execute(
            """
            SELECT tag.signal_ms, tag.observed_ms, tag.features_json, 'BUY' AS action,
                   o.status AS order_status, CAST(o.executed_qty AS NUMERIC) > 0 AS has_fill,
                   ? AS reason, cost.spread_bps, cost.required_rise_bps
            FROM live_scalping_orders AS tag JOIN live_orders AS o USING (client_id)
            LEFT JOIN live_decision_entry_cost AS cost ON cost.candle_close = tag.signal_ms
            WHERE tag.client_id = tag.buy_client_id AND o.side = 'BUY' AND o.candle_close = tag.signal_ms
              AND o.candle_close >= ? AND tag.observed_ms >= ? AND tag.observed_ms <= o.created_ms
              AND o.created_ms <= ?
            UNION ALL
            SELECT d.candle_close, ?, NULL, 'SKIP', NULL, 0, d.reason, cost.spread_bps, cost.required_rise_bps
            FROM live_decisions AS d JOIN live_decision_entry_cost AS cost USING (candle_close)
            WHERE d.candle_close BETWEEN ? AND ? AND (d.candle_close + 1) % ? = 0
              AND d.signal = 'BUY' AND d.action = 'SKIP'
              AND (d.reason = ? OR (? AND d.reason = ?))
              AND NOT EXISTS (SELECT 1 FROM live_orders WHERE candle_close = d.candle_close)
            ORDER BY 1
            """,
            (_BUY_REASON, first_buy, started_ms, now, now, max(started_ms, first_skip), now, INTERVAL_MS["5m"],
             _DEPTH_LIMIT, collecting, ENTRY_COST_LIMIT),
        ).fetchall()


def observe_risk(
    db: sqlite3.Connection, live: LiveStore, shadow: ScalpingShadow, started_ms: int, now: int,
) -> None:
    """Freeze the first score per reservation, then track fills and confirmed SELL results."""
    for row in _signals(db, live, started_ms, now):
        signal = row["signal_ms"]
        saved = db.execute(
            "SELECT action, order_status, has_fill FROM shadow_risk WHERE signal_ms = ?", (signal,),
        ).fetchone()
        if saved and saved["action"] == "BUY":
            if saved["order_status"] != row["order_status"] or saved["has_fill"] != row["has_fill"]:
                db.execute(
                    "UPDATE shadow_risk SET order_status = ?, has_fill = ? WHERE signal_ms = ?",
                    (row["order_status"], row["has_fill"], signal),
                )
            continue
        # Use the original quote timestamp (including after observer downtime).
        # SKIPs lack a feature vector and quote time. Their timestamp is first sight.
        features = _features(row)
        if features is None:
            score = ScalpScore("missing_features", 0, 0).public()
            score.update(cutoff_ms=None, examples=None)
        else:
            score = shadow.score(features).public()
        spread = row["spread_bps"]
        if spread is None and features is not None:
            spread = str(features.values[2])
        db.execute(
            """
            INSERT INTO shadow_risk (signal_ms, observed_ms, recorded_ms, action, order_status, has_fill,
                                     reason, spread_bps, required_rise_bps, score_json)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(signal_ms) DO UPDATE SET
                observed_ms = excluded.observed_ms, recorded_ms = excluded.recorded_ms, action = excluded.action,
                order_status = excluded.order_status, has_fill = excluded.has_fill, reason = excluded.reason,
                spread_bps = excluded.spread_bps, required_rise_bps = excluded.required_rise_bps,
                score_json = excluded.score_json
            WHERE shadow_risk.action = 'SKIP' AND excluded.action = 'BUY'
            """,
            (signal, row["observed_ms"], now, row["action"], row["order_status"], row["has_fill"],
             row["reason"], spread, row["required_rise_bps"], json.dumps(score, allow_nan=False)),
        )

    unresolved = {row[0] for row in db.execute(
        "SELECT signal_ms FROM shadow_risk WHERE has_fill AND actual_net_usdt IS NULL",
    )}
    if unresolved:
        for outcome in read_scalping_outcomes(live, cutoff_ms=now):
            if outcome.signal_ms not in unresolved:
                continue
            db.execute(
                """UPDATE shadow_risk SET actual_net_usdt = ?
                   WHERE signal_ms = ? AND has_fill AND actual_net_usdt IS NULL""",
                (str(outcome.net_usdt), outcome.signal_ms),
            )


def risk_report(db: sqlite3.Connection) -> dict:
    total, scored = db.execute(
        "SELECT COUNT(*), COUNT(json_extract(score_json, '$.would_buy')) FROM shadow_risk",
    ).fetchone()
    signals = []
    for row in db.execute(
        """SELECT signal_ms, observed_ms, recorded_ms, action, order_status, has_fill, reason,
                  spread_bps, required_rise_bps, score_json, actual_net_usdt
           FROM shadow_risk ORDER BY signal_ms DESC LIMIT 20""",
    ):
        signal = dict(row)
        signal["has_fill"] = bool(signal["has_fill"])
        signal["score"] = json.loads(signal.pop("score_json"))
        signals.append(signal)
    return {"total": total, "scored": scored, "signals": signals}
