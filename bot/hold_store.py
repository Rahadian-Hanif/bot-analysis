"""One forward BTC trial with atomic, independent portfolios on the same market snapshots."""

import json
import sqlite3
from contextlib import closing
from dataclasses import replace
from decimal import Decimal
from pathlib import Path

from .adaptive_strategy import Arm
from .forward_paper import ForwardConfig, _INITIAL_CASH, _json, _read_configuration
from .hold_arms import VARIANTS, advance_variant
from .live_exchange import MarketSnapshot
from .live_store import SCALPING_PILOT_MAX_DAILY_BUYS
from .scalping_store import QUOTE_INTERVAL_SECONDS


_INTERVAL_MS = QUOTE_INTERVAL_SECONDS * 1000
_LONGEST = max(v[0] for v in VARIANTS)
_SCHEMA = """
CREATE TABLE IF NOT EXISTS trial (
    id INTEGER PRIMARY KEY CHECK(id=1), config TEXT NOT NULL, model TEXT NOT NULL, summary TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS progress (
    id INTEGER PRIMARY KEY CHECK(id=1), observed_ms INTEGER NOT NULL,
    samples INTEGER NOT NULL, missing INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS portfolios (
    minutes INTEGER NOT NULL, trend TEXT NOT NULL, ai INTEGER NOT NULL,
    state TEXT NOT NULL, PRIMARY KEY(minutes,trend,ai)
);
CREATE TABLE IF NOT EXISTS events (
    observed_ms INTEGER NOT NULL, minutes INTEGER NOT NULL, trend TEXT NOT NULL, ai INTEGER NOT NULL,
    event TEXT NOT NULL, PRIMARY KEY(observed_ms,minutes,trend,ai)
);
CREATE TABLE IF NOT EXISTS signals (
    signal_ms INTEGER PRIMARY KEY, decision TEXT NOT NULL
);
"""


def _states(db: sqlite3.Connection) -> dict:
    return {(m, t, bool(a)): Arm.decode(s) for m, t, a, s in db.execute("SELECT * FROM portfolios")}


def _decision(observed: int, signal_ms: int, assessment: dict | None, events: dict) -> dict:
    baseline = events[VARIANTS[0]]
    bought = sum(e["action"] == "BUY" for e in events.values())
    trend = sum(e.get("block") == "trend" for e in events.values())
    ai = sum(e.get("block") == "ai" for e in events.values())
    return {
        **(assessment or {}), "signal_ms": signal_ms, "observed_ms": observed,
        "bought": bought, "blocked_trend": trend, "blocked_ai": ai,
        "blocked_risk": len(VARIANTS) - bought - trend - ai,
        "baseline_action": baseline["action"], "baseline_reason": baseline["reason"],
    }


def _reports(db: sqlite3.Connection, states: dict) -> list[dict]:
    counts = {v: dict(wins=0, completed_trades=0, blocked_trend=0, blocked_ai=0, blocked_risk=0)
              for v in VARIANTS}
    pending = {v: Decimal(0) for v in VARIANTS}
    for minutes, trend, ai, raw in db.execute(
        "SELECT minutes,trend,ai,event FROM events ORDER BY observed_ms"
    ):
        key = (minutes, trend, bool(ai))
        event = json.loads(raw)
        if event.get("buy_signal") and event["action"] != "BUY":
            counts[key]["blocked_" + (event.get("block") or "risk")] += 1
        if event["action"] == "SELL":
            pending[key] += Decimal(event["realized_usdt"])
            if event["closed"]:
                counts[key]["completed_trades"] += 1
                counts[key]["wins"] += int(pending[key] > 0)
                pending[key] = Decimal(0)

    baseline = states[VARIANTS[0]].portfolio
    rows = []
    for v in VARIANTS:
        arm = states[v]
        p = arm.portfolio
        row = arm.report()
        row.update(
            **counts[v], hold_minutes=v[0], trend=v[1], ai=v[2], baseline=v == VARIANTS[0],
            delta_net_usdt=str(p.equity - baseline.equity) if p.buys or baseline.buys else None,
            avg_realized_usdt=None,
        )
        if not p.buys:
            row.update(net_usdt=None, realized_usdt=None, drawdown_pct=None)
        elif not p.sells:
            row["realized_usdt"] = None
        elif counts[v]["completed_trades"]:
            row["avg_realized_usdt"] = str((p.realized - pending[v]) / counts[v]["completed_trades"])
        rows.append(row)
    return rows


class HoldStore:
    def __init__(self, directory: Path):
        self.path = directory / "hold-trial.db"

    def initialize(self) -> tuple[ForwardConfig, dict] | None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with closing(sqlite3.connect(self.path)) as db, db:
            db.executescript("BEGIN IMMEDIATE;\n" + _SCHEMA)
            saved = db.execute("SELECT config,model FROM trial").fetchone()
            if saved:
                return _read_configuration(saved[0]), json.loads(saved[1])
        return None

    def freeze(self, config: ForwardConfig, model: dict) -> tuple[ForwardConfig, dict]:
        if not 0 < model["cutoff_ms"] <= config.started_ms:
            raise ValueError("BTC training must precede the forward sample.")
        if config.ends_ms - config.started_ms <= _LONGEST * 60_000 + _INTERVAL_MS:
            raise ValueError("BTC trial must include the longest hold window.")
        summary = {k: model[k] for k in ("cutoff_ms", "status", "samples")}
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("BEGIN IMMEDIATE")
            saved = db.execute("SELECT config,model FROM trial").fetchone()
            if saved:
                return _read_configuration(saved[0]), json.loads(saved[1])
            db.execute("INSERT INTO trial VALUES (1,?,?,?)",
                       (_json(config), json.dumps(model, allow_nan=False), json.dumps(summary)))
            db.executemany("INSERT INTO portfolios VALUES (?,?,?,?)", [(*v, _json(Arm())) for v in VARIANTS])
        return config, model

    def observe(
        self, config: ForwardConfig, market: MarketSnapshot, observed: int,
        signal: tuple[int | None, str], trend_block: str | None,
        assessment: dict | None, *, has_context: bool,
    ) -> int | None:
        if not config.started_ms <= observed < config.ends_ms:
            return None
        if market.quote_expires_ms is None or observed >= market.quote_expires_ms:
            return None
        if (not market.bid.is_finite() or not market.ask.is_finite() or not 0 < market.bid <= market.ask
                or any(q is None or not q.is_finite() or q < 0 for q in (market.bid_quantity, market.ask_quantity))
                or signal[1] not in {"BUY", "SELL", "HOLD"}
                or trend_block not in {None, "trend_down", "trend_unavailable"}):
            raise ValueError("Invalid BTC paper book or signal.")
        if not has_context:
            signal, trend_block = (None, "HOLD"), None
        if assessment and assessment.get("signal_ms") != signal[0]:
            assessment = None

        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("BEGIN IMMEDIATE")
            if db.execute("SELECT config FROM trial").fetchone()[0] != _json(config):
                raise ValueError("BTC trial settings changed.")
            last = db.execute("SELECT observed_ms FROM progress").fetchone()
            if last and observed <= last[0]:
                return None
            states = _states(db)
            events = {}
            current = states[VARIANTS[0]]
            prior_signals = current.buy_signals
            deadlines = []
            for variant in VARIANTS:
                arm = states[variant]
                previous_buys = arm.buy_signals
                # Every arm stops opening positions at the same instant. Reserve
                # the final two hours for exits, even in the 15-minute control.
                window = replace(config, ends_ms=config.ends_ms - (_LONGEST - variant[0]) * 60_000)
                event = advance_variant(arm, variant, window, market, observed, *signal, trend_block, assessment)
                if event:
                    event.update(buy_signal=arm.buy_signals > previous_buys,
                                 closed=event["action"] == "SELL" and arm.opened_ms is None)
                    events[variant] = event
                    db.execute("INSERT INTO events VALUES (?,?,?,?,?)",
                               (observed, *variant, json.dumps(event, allow_nan=False)))
                if arm.opened_ms is not None:
                    deadlines.append(arm.opened_ms + variant[0] * 60_000)
            if current.buy_signals > prior_signals:
                decision = _decision(observed, signal[0], assessment, events)
                db.execute("INSERT INTO signals VALUES (?,?)", (signal[0], json.dumps(decision, allow_nan=False)))
            db.executemany("UPDATE portfolios SET state=? WHERE minutes=? AND trend=? AND ai=?",
                           [(_json(arm), *v) for v, arm in states.items()])
            db.execute(
                """INSERT INTO progress VALUES (1,?,1,?)
                   ON CONFLICT(id) DO UPDATE SET observed_ms=excluded.observed_ms,
                   samples=samples+1,missing=missing+excluded.missing""",
                (observed, int(not has_context)),
            )
            return min((t for t in deadlines if t > observed), default=None)

    def report(self, now: int) -> dict | None:
        if not self.path.is_file():
            return None
        with closing(sqlite3.connect(self.path.resolve().as_uri() + "?mode=ro", uri=True)) as db:
            db.execute("BEGIN")
            trial = db.execute("SELECT config,summary FROM trial").fetchone()
            if not trial:
                return None
            config = _read_configuration(trial[0])
            observed, samples, missing = db.execute("SELECT observed_ms,samples,missing FROM progress").fetchone() or (None, 0, 0)
            arms = _reports(db, _states(db))
            decisions = [json.loads(r[0]) for r in db.execute(
                "SELECT decision FROM signals ORDER BY signal_ms DESC LIMIT 20"
            )]
        stale = not observed or min(now, config.ends_ms) - observed > 3 * _INTERVAL_MS
        if now >= config.ends_ms:
            incomplete = stale or (samples - missing) * _INTERVAL_MS < (config.ends_ms - config.started_ms) * 0.9
            incomplete |= any(a["open_position_ms"] is not None for a in arms)
            status = "incomplete" if incomplete else "complete"
        elif not observed and now < config.started_ms + 3 * _INTERVAL_MS:
            status = "waiting"
        else:
            status = "stale" if stale else "running"
        return {
            "market": "BTC/USDT", "mode": "paper", "status": status,
            "started_ms": config.started_ms, "ends_ms": config.ends_ms, "last_observed_ms": observed,
            "quote_samples": samples, "missing_context_samples": missing,
            "model": json.loads(trial[1]), "initial_cash_usdt": str(_INITIAL_CASH),
            "order_limit_usdt": str(config.order_limit), "max_daily_loss_usdt": str(config.max_daily_loss),
            "max_daily_buys": SCALPING_PILOT_MAX_DAILY_BUYS, "fee_bps": str(config.fee_rate * 10000),
            "slippage_bps": str(config.slippage * 10000), "stop_loss_pct": str(config.stop_loss * 100),
            "buy_signals": arms[0]["buy_signals"], "arms": arms, "decisions": decisions,
        }
