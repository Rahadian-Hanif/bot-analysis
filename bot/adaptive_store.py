"""One immutable forward trial. Commit both portfolios and replay data together."""

import json
import sqlite3
from contextlib import closing
from decimal import Decimal
from pathlib import Path

from .adaptive_strategy import HOLD_MS, Arm, advance, liquidation_net
from .forward_paper import ForwardConfig, _INITIAL_CASH, _json, _read_configuration
from .live_exchange import MarketSnapshot
from .live_store import SCALPING_PILOT_MAX_DAILY_BUYS
from .scalping_store import QUOTE_INTERVAL_SECONDS


_SCHEMA = """
CREATE TABLE IF NOT EXISTS trial (
    id INTEGER PRIMARY KEY CHECK(id=1),
    config TEXT NOT NULL,
    model TEXT NOT NULL,
    summary TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS progress (
    id INTEGER PRIMARY KEY CHECK(id=1),
    observed_ms INTEGER NOT NULL,
    samples INTEGER NOT NULL,
    missing_context_samples INTEGER NOT NULL,
    current_state TEXT NOT NULL,
    adaptive_state TEXT NOT NULL,
    assessment TEXT
);
CREATE TABLE IF NOT EXISTS trades (
    trade_id INTEGER PRIMARY KEY,
    arm TEXT NOT NULL,
    opened_ms INTEGER NOT NULL,
    closed_ms INTEGER,
    buy_price TEXT NOT NULL,
    sell_price TEXT,
    peak_net_usdt TEXT,
    realized_usdt TEXT,
    exit_reason TEXT,
    comparison_ms INTEGER,
    comparison_net_usdt TEXT,
    comparison_reason TEXT
);
CREATE TABLE IF NOT EXISTS quotes (
    trade_id INTEGER NOT NULL REFERENCES trades(trade_id),
    observed_ms INTEGER NOT NULL,
    bid TEXT NOT NULL,
    ask TEXT NOT NULL,
    bid_quantity TEXT,
    ask_quantity TEXT,
    net_usdt TEXT,
    PRIMARY KEY(trade_id, observed_ms)
);
CREATE TABLE IF NOT EXISTS decisions (id INTEGER PRIMARY KEY, event TEXT NOT NULL);
"""
_ARMS = ("current", "adaptive")


def _amount(value: Decimal | None) -> str | None:
    return str(value) if value is not None else None


def _record_trade(
    db: sqlite3.Connection, state: Arm, event: dict | None, market: MarketSnapshot,
    observed: int, net: Decimal | None,
) -> None:
    if event and event["action"] == "BUY":
        cursor = db.execute(
            "INSERT INTO trades(arm,opened_ms,buy_price) VALUES (?,?,?)",
            (event["arm"], observed, event["price"]),
        )
        state.trade_id = event["trade_id"] = cursor.lastrowid
    if state.trade_id is None:
        return
    trade = db.execute("SELECT * FROM trades WHERE trade_id=?", (state.trade_id,)).fetchone()
    realized = Decimal(trade["realized_usdt"] or 0)
    if net is not None:
        net += realized
    db.execute(
        "INSERT INTO quotes VALUES (?,?,?,?,?,?,?)",
        (state.trade_id, observed, str(market.bid), str(market.ask), _amount(market.bid_quantity),
         _amount(market.ask_quantity), _amount(net)),
    )
    peak = trade["peak_net_usdt"]
    if net is not None and (peak is None or net > Decimal(peak)):
        db.execute("UPDATE trades SET peak_net_usdt=? WHERE trade_id=?", (str(net), state.trade_id))
    if state.comparison_ms == observed and not (event and event["action"] == "SELL"):
        db.execute(
            "UPDATE trades SET comparison_ms=?, comparison_net_usdt=?, comparison_reason=? WHERE trade_id=?",
            (observed, state.comparison_net_usdt, state.comparison_reason, state.trade_id),
        )
    if event and event["action"] == "SELL":
        realized += Decimal(event["realized_usdt"])
        db.execute(
            "UPDATE trades SET closed_ms=?,sell_price=?,realized_usdt=?,exit_reason=? WHERE trade_id=?",
            (observed if state.opened_ms is None else None, event["price"], str(realized), event["reason"], state.trade_id),
        )
        if state.opened_ms is None:
            state.trade_id = None


class AdaptiveStore:
    def __init__(self, directory: Path):
        self.path = directory / "adaptive-scalping.db"

    def _connect(self, *, read_only: bool = False) -> sqlite3.Connection:
        target = self.path.resolve().as_uri() + "?mode=ro" if read_only else self.path
        db = sqlite3.connect(target, uri=read_only, timeout=5)
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA foreign_keys=ON")
        return db

    def initialize(self) -> tuple[ForwardConfig, dict] | None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with closing(self._connect()) as db, db:
            db.executescript("BEGIN IMMEDIATE;\n" + _SCHEMA)
            row = db.execute("SELECT config,model FROM trial").fetchone()
            if row:
                return _read_configuration(row["config"]), json.loads(row["model"])
        return None

    def freeze(self, config: ForwardConfig, model: dict) -> tuple[ForwardConfig, dict]:
        if not 0 < model["cutoff_ms"] <= config.model_generated_ms <= config.started_ms:
            raise ValueError("Training must finish before forward observations.")
        summary = {key: model[key] for key in ("status", "samples", "cutoff_ms")}
        with closing(self._connect()) as db, db:
            db.execute(
                "INSERT INTO trial VALUES(1,?,?,?) ON CONFLICT(id) DO NOTHING",
                (_json(config), json.dumps(model, allow_nan=False), json.dumps(summary)),
            )
            saved = db.execute("SELECT config,model FROM trial").fetchone()
            return _read_configuration(saved["config"]), json.loads(saved["model"])

    def observe(
        self, config: ForwardConfig, market: MarketSnapshot, observed: int,
        signal: tuple[int | None, str], trend_block: str | None, assessment: dict | None,
    ) -> int | None:
        if not config.started_ms <= observed < config.ends_ms:
            return None
        if market.quote_expires_ms is None or observed >= market.quote_expires_ms:
            return None
        if (
            not market.bid.is_finite() or not market.ask.is_finite() or not 0 < market.bid <= market.ask
            or any(q is not None and (not q.is_finite() or q < 0) for q in (market.bid_quantity, market.ask_quantity))
            or signal[1] not in {"BUY", "SELL", "HOLD"}
            or trend_block not in {None, "trend_down", "trend_unavailable"}
            or assessment and assessment["signal_ms"] > observed
        ):
            raise ValueError("Invalid BTC paper observation.")
        with closing(self._connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            if db.execute("SELECT config FROM trial").fetchone()["config"] != _json(config):
                raise ValueError("Frozen adaptive paper settings changed.")
            row = db.execute("SELECT * FROM progress").fetchone()
            if row and observed <= row["observed_ms"]:
                return None
            if row and row["assessment"] and assessment:
                saved = json.loads(row["assessment"])
                if saved["signal_ms"] == assessment["signal_ms"] and assessment["neighbors"]:
                    # Keep the forecast at the decision quote until this signal expires.
                    assessment = saved
            states = {}
            for name in _ARMS:
                state = Arm.decode(row[name + "_state"]) if row else Arm()
                previous = state.portfolio
                event = advance(state, name, config, market, observed, *signal, trend_block, assessment)
                if state.trade_id is not None or state.opened_ms is not None:
                    # Include both the first quote after BUY and the last quote before SELL.
                    holding = previous if state.trade_id is not None else state.portfolio
                    net = liquidation_net(holding, market, config.fee_rate)
                    _record_trade(db, state, event, market, observed, net)
                if event:
                    db.execute("INSERT INTO decisions(event) VALUES (?)", (json.dumps(event, allow_nan=False),))
                states[name] = state
            db.execute(
                """
                INSERT INTO progress VALUES (1,?,1,?,?,?,?)
                ON CONFLICT(id) DO UPDATE SET observed_ms=excluded.observed_ms, samples=samples+1,
                    missing_context_samples=missing_context_samples+excluded.missing_context_samples,
                    current_state=excluded.current_state, adaptive_state=excluded.adaptive_state,
                    assessment=excluded.assessment
                """,
                (observed, int(assessment is None), _json(states["current"]), _json(states["adaptive"]),
                 json.dumps(assessment, allow_nan=False) if assessment else None),
            )
            return min((s.opened_ms + HOLD_MS for s in states.values() if s.opened_ms is not None), default=None)

    def report(self, now: int) -> dict | None:
        if not self.path.is_file():
            return None
        with closing(self._connect(read_only=True)) as db:
            db.execute("BEGIN")
            trial = db.execute("SELECT config,summary FROM trial").fetchone()
            if trial is None:
                return None
            config = _read_configuration(trial["config"])
            row = db.execute("SELECT * FROM progress").fetchone()
            observed = row["observed_ms"] if row else None
            samples = row["samples"] if row else 0
            missing = row["missing_context_samples"] if row else 0
            arms = {name: (Arm.decode(row[name + "_state"]) if row else Arm()).report() for name in _ARMS}
            trades = [dict(t) for t in db.execute("SELECT * FROM trades ORDER BY trade_id DESC")]
            decisions = [json.loads(d[0]) for d in db.execute("SELECT event FROM decisions ORDER BY id DESC LIMIT 40")]

        interval = QUOTE_INTERVAL_SECONDS * 1000
        stale = observed is None or min(now, config.ends_ms) - observed > 3 * interval
        if now >= config.ends_ms:
            partial = stale or (samples - missing) * interval < (config.ends_ms - config.started_ms) * 0.9
            partial = partial or any(arm["open_position_ms"] is not None for arm in arms.values())
            status = "incomplete" if partial else "complete"
        elif not observed and now < config.started_ms + 3 * interval:
            status = "waiting"
        else:
            status = "stale" if stale else "running"
        return {
            "mode": "paper", "market": "BTC/USDT", "status": status,
            "started_ms": config.started_ms, "ends_ms": config.ends_ms, "last_observed_ms": observed,
            "quote_samples": samples, "missing_context_samples": missing, "model": json.loads(trial["summary"]),
            "initial_cash_usdt": str(_INITIAL_CASH),
            "order_limit_usdt": str(config.order_limit), "max_daily_loss_usdt": str(config.max_daily_loss),
            "max_daily_buys": SCALPING_PILOT_MAX_DAILY_BUYS, "fee_bps": str(config.fee_rate * 10_000),
            "arms": arms, "decisions": decisions, "trades": trades,
            "assessment": json.loads(row["assessment"]) if row and row["assessment"] else None,
        }

    def replay(self, trade_id: int) -> list[dict]:
        if not self.path.is_file():
            return []
        with closing(self._connect(read_only=True)) as db:
            return [dict(row) for row in db.execute(
                "SELECT * FROM quotes WHERE trade_id=? ORDER BY observed_ms", (trade_id,),
            )]
