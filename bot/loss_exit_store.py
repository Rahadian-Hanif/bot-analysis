"""Paired 30/45-minute loss checks on fresh, shared BTC paper quotes."""

import json
import sqlite3
from contextlib import closing
from dataclasses import dataclass
from decimal import Decimal
from pathlib import Path

from .adaptive_paper import trial_config
from .adaptive_strategy import Arm, advance, liquidation_net
from .forward_paper import ForwardConfig, _INITIAL_CASH, _json, _read_configuration
from .live_exchange import MarketSnapshot
from .live_store import SCALPING_PILOT_MAX_DAILY_BUYS
from .scalping_store import MAX_HOLD_MINUTES, QUOTE_INTERVAL_SECONDS
from .timed_exit_store import TIME_CHECK_GRACE_SECONDS


_GROUPS = ("sma", "pilot")
_CHECKS = {"current": 0, "time_30": 30, "time_45": 45}
_ENTRY_WINDOW = max(_CHECKS.values()) + TIME_CHECK_GRACE_SECONDS // 60
_TICK_MS = QUOTE_INTERVAL_SECONDS * 1_000
_SCHEMA = """
CREATE TABLE IF NOT EXISTS trial (
    id INTEGER PRIMARY KEY CHECK (id=1), config TEXT NOT NULL,
    last_ms INTEGER, samples INTEGER NOT NULL DEFAULT 0, gaps INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS portfolios (
    strategy TEXT NOT NULL, variant TEXT NOT NULL, state TEXT NOT NULL,
    PRIMARY KEY (strategy, variant)
);
CREATE TABLE IF NOT EXISTS events (
    observed_ms INTEGER NOT NULL, strategy TEXT NOT NULL, variant TEXT NOT NULL,
    bid TEXT NOT NULL, ask TEXT NOT NULL, bid_quantity TEXT NOT NULL, ask_quantity TEXT NOT NULL,
    event TEXT NOT NULL, PRIMARY KEY (observed_ms, strategy, variant)
);
"""


@dataclass(slots=True)
class _Account(Arm):
    checked: bool = False
    time_exits: int = 0
    time_checks_missed: int = 0
    completed_trades: int = 0

    def step(
        self, strategy: str, variant: str, config: ForwardConfig, book: MarketSnapshot, now: int,
        signal: tuple[int | None, str], block: str | None,
    ) -> dict | None:
        minutes = _CHECKS[variant]
        cap = MAX_HOLD_MINUTES if strategy == "pilot" and not minutes else None
        reason = f"Posisi masih rugi setelah biaya pada pemeriksaan menit ke-{minutes}."
        check = None

        def policy(action: str) -> str | None:
            nonlocal check
            regular = "Sinyal SELL SMA 9/21." if action == "SELL" else None
            if not minutes or self.checked or self.opened_ms is None:
                return regular
            due = self.opened_ms + minutes * 60_000
            if now > due + TIME_CHECK_GRACE_SECONDS * 1_000:
                self.checked = True
                self.time_checks_missed += 1
                check = {"action": "MISSED", "due_ms": due}
                return regular
            if regular or now < due:
                return regular
            net = liquidation_net(self.portfolio, book, config.fee_rate)
            if net is None:
                return None  # Wait for executable bid depth within the grace period.
            self.checked = True
            check = {"action": "CHECK", "due_ms": due, "liquidation_net_usdt": str(net)}
            return reason if net < 0 else None

        event = advance(
            self, strategy, config, book, now, *signal, block, None, max_hold_minutes=cap,
            entry_window_minutes=_ENTRY_WINDOW, exit_policy=policy,
        )
        if event is None:
            return check
        if event["action"] == "BUY":
            self.checked = False
            if strategy == "sma":
                event["reason"] = "SMA 9/21 naik pada candle 15 menit."
        elif event["action"] == "SELL":
            if self.opened_ms is None:
                self.completed_trades += 1
                self.time_exits += int(event["reason"] == reason)
        if check:
            event["check"] = check
        return event

    def deadline(self, strategy: str, variant: str) -> int | None:
        if self.opened_ms is None or self.checked or self.pending_exit:
            return None
        minutes = _CHECKS[variant] or (MAX_HOLD_MINUTES if strategy == "pilot" else 0)
        return self.opened_ms + minutes * 60_000 if minutes else None

    def metrics(self, control: "_Account") -> dict:
        p, base = self.portfolio, control.portfolio
        row = self.report()
        comparable = p.buys and base.buys
        row.update(
            completed_trades=self.completed_trades, time_exits=self.time_exits,
            time_checks_missed=self.time_checks_missed,
            delta_net_usdt=str(p.equity - base.equity) if comparable else None,
            delta_drawdown_pp=str(p.drawdown_pct - base.drawdown_pct) if comparable else None,
        )
        if not p.buys:
            row.update(net_usdt=None, drawdown_pct=None)
        if not p.sells:
            row["realized_usdt"] = None
        return row


def _accounts(db: sqlite3.Connection) -> dict:
    rows = db.execute("SELECT strategy,variant,state FROM portfolios")
    return {(group, variant): _Account.decode(state) for group, variant, state in rows}


class LossExitStore:
    def __init__(self, directory: Path):
        self.path = directory / "loss-exit.db"

    def initialize(self, now_ms: int) -> ForwardConfig:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with closing(sqlite3.connect(self.path)) as db, db:
            db.executescript("BEGIN IMMEDIATE;\n" + _SCHEMA)
            saved = db.execute("SELECT config FROM trial").fetchone()
            if saved:
                return _read_configuration(saved[0])
            config = trial_config(now_ms)
            db.execute("INSERT INTO trial(id,config) VALUES(1,?)", (_json(config),))
            db.executemany("INSERT INTO portfolios VALUES (?,?,?)",
                           [(g, v, _json(_Account())) for g in _GROUPS for v in _CHECKS])
            return config

    def observe(
        self, config: ForwardConfig, book: MarketSnapshot, observed: int, *,
        baseline: tuple[int | None, str], scalp: tuple[int | None, str], scalp_buy_block: str | None = None,
    ) -> int | None:
        if not config.started_ms <= observed < config.ends_ms:
            return None
        if book.quote_expires_ms is None or observed >= book.quote_expires_ms:
            return None
        if (not book.bid.is_finite() or not book.ask.is_finite() or not 0 < book.bid <= book.ask
                or any(q is None or not q.is_finite() or q < 0 for q in (book.bid_quantity, book.ask_quantity))
                or any(s[1] not in {"BUY", "HOLD", "SELL"} for s in (baseline, scalp))
                or scalp_buy_block not in {None, "trend_down", "trend_unavailable"}):
            raise ValueError("Invalid BTC quote or signal.")
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("BEGIN IMMEDIATE")
            frozen, last = db.execute("SELECT config,last_ms FROM trial").fetchone()
            if frozen != _json(config):
                raise ValueError("The paper parameters differ from the frozen comparison.")
            if last is not None and observed <= last:
                return None
            gap = observed - (last or config.started_ms) > 3 * _TICK_MS
            deadlines = []
            for (group, variant), account in _accounts(db).items():
                signal, block = (baseline, None) if group == "sma" else (scalp, scalp_buy_block)
                event = account.step(group, variant, config, book, observed, signal, block)
                if event:
                    db.execute("INSERT INTO events VALUES (?,?,?,?,?,?,?,?)", (
                        observed, group, variant, str(book.bid), str(book.ask), str(book.bid_quantity),
                        str(book.ask_quantity), json.dumps(event, allow_nan=False),
                    ))
                db.execute("UPDATE portfolios SET state=? WHERE strategy=? AND variant=?",
                           (_json(account), group, variant))
                deadline = account.deadline(group, variant)
                if deadline and deadline > observed:
                    deadlines.append(deadline)
            db.execute("UPDATE trial SET last_ms=?, samples=samples+1, gaps=gaps+?", (observed, int(gap)))
            return min(deadlines, default=None)

    def report(self, now_ms: int) -> dict | None:
        if not self.path.is_file():
            return None
        with closing(sqlite3.connect(self.path.resolve().as_uri() + "?mode=ro", uri=True)) as db:
            db.execute("BEGIN")
            frozen, last, samples, gaps = db.execute("SELECT config,last_ms,samples,gaps FROM trial").fetchone()
            config = _read_configuration(frozen)
            accounts = _accounts(db)
        groups = {
            g: {v: accounts[g, v].metrics(accounts[g, "current"]) for v in _CHECKS} for g in _GROUPS
        }
        stale = min(now_ms, config.ends_ms) - (last or config.started_ms) > 3 * _TICK_MS
        if now_ms >= config.ends_ms:
            incomplete = stale or samples * _TICK_MS < (config.ends_ms - config.started_ms) * 0.9
            incomplete |= any(a.opened_ms is not None or a.time_checks_missed for a in accounts.values())
            status = "incomplete" if incomplete else "complete"
        else:
            status = "stale" if stale else "running" if last else "waiting"
        return {
            "market": "BTC/USDT", "mode": "paper", "status": status, "groups": groups,
            "started_ms": config.started_ms, "ends_ms": config.ends_ms, "last_observed_ms": last,
            "quote_samples": samples, "quote_gaps": gaps, "quote_interval_seconds": QUOTE_INTERVAL_SECONDS,
            "initial_cash_usdt": str(_INITIAL_CASH), "order_limit_usdt": str(config.order_limit),
            "max_daily_loss_usdt": str(config.max_daily_loss), "max_daily_buys": SCALPING_PILOT_MAX_DAILY_BUYS,
            "fee_bps": str(config.fee_rate * 10_000), "stop_loss_pct": str(config.stop_loss * 100),
            "time_check_grace_seconds": TIME_CHECK_GRACE_SECONDS,
        }
