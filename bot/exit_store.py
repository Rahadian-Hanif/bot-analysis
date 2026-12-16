"""Atomic, forward-only comparison of BTC paper SELL policies on identical quotes."""

import json
import sqlite3
from contextlib import closing
from decimal import Decimal
from pathlib import Path

from . import shadow_buy
from .adaptive_strategy import Arm
from .exit_policy import MINUTES, VARIANTS, advance_exit
from .forward_paper import ForwardConfig, _INITIAL_CASH, _json, _read_configuration
from .live_exchange import MarketSnapshot
from .live_store import SCALPING_PILOT_MAX_DAILY_BUYS
from .scalping_store import QUOTE_INTERVAL_SECONDS


_INTERVAL_MS = QUOTE_INTERVAL_SECONDS * 1000
_SCHEMA = """
CREATE TABLE IF NOT EXISTS trial (
    id INTEGER PRIMARY KEY CHECK(id=1), config TEXT NOT NULL, model TEXT NOT NULL, summary TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS progress (
    id INTEGER PRIMARY KEY CHECK(id=1), observed_ms INTEGER NOT NULL,
    samples INTEGER NOT NULL, missing INTEGER NOT NULL, gaps INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS portfolios (
    minutes INTEGER, trend TEXT, ai INTEGER, adaptive INTEGER, state TEXT NOT NULL, stats TEXT NOT NULL,
    PRIMARY KEY(minutes,trend,ai,adaptive)
);
CREATE TABLE IF NOT EXISTS quotes (
    observed_ms INTEGER PRIMARY KEY, bid TEXT NOT NULL, ask TEXT NOT NULL,
    bid_quantity TEXT NOT NULL, ask_quantity TEXT NOT NULL,
    signal_ms INTEGER, signal TEXT NOT NULL, trend_up INTEGER, trend_block TEXT, assessment TEXT
);
CREATE TABLE IF NOT EXISTS events (
    observed_ms INTEGER NOT NULL, arm TEXT NOT NULL, event TEXT NOT NULL, PRIMARY KEY(observed_ms,arm)
);
""" + shadow_buy._SCHEMA


def _load(db: sqlite3.Connection) -> dict:
    records = db.execute("SELECT minutes,trend,ai,adaptive,state,stats FROM portfolios")
    return {(m, t, bool(a), bool(x)): (Arm.decode(state), json.loads(stats))
            for m, t, a, x, state, stats in records}


def _record(stats: dict, arm: Arm, event: dict, crossed: bool) -> None:
    if crossed and event["action"] != "BUY":
        stats["blocked_" + (event.get("block") or "risk")] += 1
    if event["action"] == "DEFER":
        stats["deferred"] += 1
    if event["action"] == "SELL":
        net = Decimal(stats["partial"]) + Decimal(event["realized_usdt"])
        if arm.opened_ms is None:
            stats["wins"] += int(net > 0)
            stats["completed_trades"] += 1
            stats["last_exit_reason"] = event["reason"]
            stats["partial"] = "0"
        else:
            stats["partial"] = str(net)


def _reports(db: sqlite3.Connection) -> list[dict]:
    states = _load(db)
    rows = []
    for variant in VARIANTS:
        minutes, trend, ai, adaptive = variant
        arm, stats = states[variant]
        p = arm.portfolio

        def delta(key):
            other = states[key][0].portfolio
            return str(p.equity - other.equity) if p.buys or other.buys else None

        partial = Decimal(stats.pop("partial"))
        row = arm.report()
        row.update(
            **stats, hold_minutes=minutes, trend=trend, ai=ai, adaptive_sell=adaptive,
            baseline=variant == VARIANTS[0], delta_net_usdt=delta(VARIANTS[0]),
            paired_delta_usdt=delta((minutes, trend, ai, False)), defer_until_ms=arm.defer_until_ms,
            avg_realized_usdt=str((p.realized - partial) / stats["completed_trades"]) if stats["completed_trades"] else None,
        )
        if not p.buys:
            row.update(net_usdt=None, drawdown_pct=None)
        if not p.sells:
            row["realized_usdt"] = None
        rows.append(row)
    return rows


class ExitStore:
    def __init__(self, directory: Path):
        self.path = directory / "exit-trial.db"

    def initialize(self) -> tuple[ForwardConfig, dict] | None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with closing(sqlite3.connect(self.path)) as db, db:
            db.executescript("BEGIN IMMEDIATE;\n" + _SCHEMA)
            saved = db.execute("SELECT config, model FROM trial").fetchone()
            if saved:
                return _read_configuration(saved[0]), json.loads(saved[1])
        return None

    def freeze(self, config: ForwardConfig, model: dict) -> tuple[ForwardConfig, dict]:
        if not 0 < model["cutoff_ms"] <= config.started_ms:
            raise ValueError("The training cutoff must precede the new trial.")
        if config.ends_ms - config.started_ms <= max(MINUTES) * 60_000 + _INTERVAL_MS:
            raise ValueError("BTC trial must cover even the longest holding period.")
        summary = {k: model[k] for k in ("status", "samples", "long_samples", "long_status", "cutoff_ms")}
        stats = dict(completed_trades=0, wins=0, partial="0", last_exit_reason=None, deferred=0,
                     blocked_trend=0, blocked_ai=0, blocked_risk=0)
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("BEGIN IMMEDIATE")
            saved = db.execute("SELECT config, model FROM trial").fetchone()
            if saved:
                return _read_configuration(saved[0]), json.loads(saved[1])
            db.execute("INSERT INTO trial VALUES (1,?,?,?)",
                       (_json(config), json.dumps(model, allow_nan=False), json.dumps(summary)))
            db.executemany("INSERT INTO portfolios VALUES (?,?,?,?,?,?)",
                           [(*v, _json(Arm()), json.dumps(stats)) for v in VARIANTS])
        return config, model

    def observe(
        self, config: ForwardConfig, book: MarketSnapshot, observed: int,
        signal: tuple[int | None, str], trend_block: str | None, assessment: dict | None, trend_up: bool | None,
    ) -> int | None:
        if not config.started_ms <= observed < config.ends_ms:
            return None
        if book.quote_expires_ms is None or observed >= book.quote_expires_ms:
            return None
        if (not book.bid.is_finite() or not book.ask.is_finite() or not 0 < book.bid <= book.ask
                or any(q is None or not q.is_finite() or q < 0 for q in (book.bid_quantity, book.ask_quantity))
                or signal[1] not in {"BUY", "HOLD", "SELL"}
                or trend_block not in {None, "trend_down", "trend_unavailable"}):
            raise ValueError("Invalid BTC trial quote or signal.")
        if trend_up is None:
            signal, trend_block = (None, "HOLD"), None
        if assessment and assessment.get("signal_ms") != signal[0]:
            assessment = None
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("BEGIN IMMEDIATE")
            if db.execute("SELECT config FROM trial").fetchone()[0] != _json(config):
                raise ValueError("The paper config differs from the frozen trial.")
            last = db.execute("SELECT observed_ms FROM progress").fetchone()
            if last and observed <= last[0]:
                return None
            gap = bool(last and observed - last[0] > 3 * _INTERVAL_MS)
            states = _load(db)
            deadlines = shadow_buy.update_shadows(db, config, book, observed, *signal, trend_up)
            rejected = []
            crossed = False
            for variant in VARIANTS:
                arm, stats = states[variant]
                before = arm.buy_signals
                event = advance_exit(arm, variant, config, book, observed, *signal, trend_block, assessment, trend_up)
                if event:
                    new_buy = arm.buy_signals > before
                    crossed |= new_buy
                    if new_buy and event["action"] != "BUY":
                        rejected.append(event)
                    _record(stats, arm, event, new_buy)
                    db.execute("INSERT INTO events VALUES (?,?,?)",
                               (observed, event["arm"], json.dumps(event, allow_nan=False)))
                if arm.opened_ms is not None:
                    deadlines.append(arm.opened_ms + variant[0] * 60_000)
                    if arm.defer_until_ms:
                        deadlines.append(arm.defer_until_ms)
            if rejected:
                shadow_buy.open_shadow(db, config, book, observed, signal[0], rejected)
                deadlines.append(observed + min(MINUTES) * 60_000)
            db.executemany("UPDATE portfolios SET state=?,stats=? WHERE minutes=? AND trend=? AND ai=? AND adaptive=?",
                           [(_json(arm), json.dumps(stats), *v) for v, (arm, stats) in states.items()])
            # One book per poll, shared by all arms and every concurrent shadow.
            db.execute("INSERT INTO quotes VALUES (?,?,?,?,?,?,?,?,?,?)",
                       (observed, str(book.bid), str(book.ask), str(book.bid_quantity), str(book.ask_quantity),
                        *signal, trend_up, trend_block, json.dumps(assessment, allow_nan=False) if crossed else None))
            db.execute(
                """INSERT INTO progress VALUES (1,?,1,?,?)
                   ON CONFLICT(id) DO UPDATE SET observed_ms=excluded.observed_ms, samples=samples+1,
                       missing=missing+excluded.missing, gaps=gaps+excluded.gaps""",
                (observed, int(trend_up is None), int(gap)),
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
            progress = db.execute("SELECT observed_ms,samples,missing,gaps FROM progress").fetchone()
            observed, samples, missing, gaps = progress or (None, 0, 0, 0)
            arms = _reports(db)
            shadow = shadow_buy.shadow_report(db, now >= config.ends_ms)
        stale = not observed or min(now, config.ends_ms) - observed > 3 * _INTERVAL_MS
        if now >= config.ends_ms:
            partial = stale or (samples - missing) * _INTERVAL_MS < (config.ends_ms - config.started_ms) * 0.9
            partial |= any(a["open_position_ms"] is not None for a in arms) or bool(shadow["outstanding"])
            status = "incomplete" if partial else "complete"
        elif not observed and now < config.started_ms + 3 * _INTERVAL_MS:
            status = "waiting"
        else:
            status = "stale" if stale else "running"
        return {
            "market": "BTC/USDT", "mode": "paper", "status": status,
            "started_ms": config.started_ms, "ends_ms": config.ends_ms, "last_observed_ms": observed,
            "quote_samples": samples, "missing_context_samples": missing, "quote_gaps": gaps,
            "model": json.loads(trial[1]), "initial_cash_usdt": str(_INITIAL_CASH),
            "order_limit_usdt": str(config.order_limit), "max_daily_loss_usdt": str(config.max_daily_loss),
            "max_daily_buys": SCALPING_PILOT_MAX_DAILY_BUYS, "fee_bps": str(config.fee_rate * 10000),
            "slippage_bps": str(config.slippage * 10000), "stop_loss_pct": str(config.stop_loss * 100),
            "buy_signals": arms[0]["buy_signals"], "arms": arms, "shadow": shadow,
        }
