"""Persist three paper portfolios and match time-stop exits with baseline outcomes."""

import sqlite3
from contextlib import closing
from dataclasses import dataclass, field, replace
from decimal import Decimal
from pathlib import Path

from .forward_paper import (
    ForwardConfig, _MAX_SIGNAL_AGE_MS, _Portfolio, _PORTFOLIO_DECIMALS,
    _advance, _decode, _json, _report_portfolio,
)
from .live_entry_cost import LiveEntryCost, estimate_entry_cost
from .live_exchange import MarketSnapshot


ARMS = {"baseline": 0, "time_45": 45, "time_90": 90}
TIME_CHECK_GRACE_SECONDS = 120
_SCHEMA = """
CREATE TABLE IF NOT EXISTS timed_periods (
    starts_ms INTEGER PRIMARY KEY,
    last_observed_ms INTEGER,
    last_signal_ms INTEGER,
    last_bid TEXT,
    last_ask TEXT,
    quote_samples INTEGER NOT NULL DEFAULT 0,
    buy_signals INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS timed_arms (
    starts_ms INTEGER NOT NULL,
    arm TEXT NOT NULL,
    portfolio TEXT NOT NULL,
    buy_signal_ms INTEGER,
    opened_ms INTEGER,
    time_checked INTEGER NOT NULL,
    missed_checks INTEGER NOT NULL,
    PRIMARY KEY (starts_ms, arm)
);
CREATE TABLE IF NOT EXISTS timed_trades (
    starts_ms INTEGER NOT NULL,
    arm TEXT NOT NULL,
    buy_signal_ms INTEGER NOT NULL,
    opened_ms INTEGER NOT NULL,
    buy_price TEXT NOT NULL,
    sold_ms INTEGER,
    sell_price TEXT,
    net_usdt TEXT,
    time_exit INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (starts_ms, arm, buy_signal_ms)
);
"""


@dataclass(frozen=True, slots=True)
class _Arm:
    portfolio: _Portfolio = field(default_factory=_Portfolio)
    buy_signal_ms: int | None = None
    opened_ms: int | None = None
    time_checked: bool = False
    missed_checks: int = 0


def _step(
    state: _Arm, config: ForwardConfig, market: MarketSnapshot, minutes: int,
    observed: int, signal_ms: int | None, signal: str, entry_cost: LiveEntryCost | None,
) -> tuple[_Arm, tuple | None, bool]:
    """Give regular SELLs and protective exits priority over a single timed check."""
    portfolio, fill, _ = _advance(
        state.portfolio, config, market, "baseline", observed, signal_ms, signal, None, entry_cost,
    )
    timed = False
    if minutes and state.opened_ms is not None and not state.time_checked:
        deadline = state.opened_ms + minutes * 60_000
        if observed > deadline + TIME_CHECK_GRACE_SECONDS * 1_000:
            state = replace(state, time_checked=True, missed_checks=state.missed_checks + 1)
        elif fill is None and observed >= deadline:
            proposed, exit_fill, _ = _advance(
                state.portfolio, config, market, "baseline", observed, None, "SELL", None, None,
            )
            if exit_fill is not None:
                state = replace(state, time_checked=True)
                if proposed.realized < state.portfolio.realized:
                    portfolio, fill, timed = proposed, exit_fill, True
    if fill is not None and fill[3] == "BUY":
        state = replace(state, buy_signal_ms=signal_ms, opened_ms=observed, time_checked=False)
    elif fill is not None and fill[3] == "SELL":
        state = replace(state, buy_signal_ms=None, opened_ms=None, time_checked=False)
    return replace(state, portfolio=portfolio), fill, timed


def _decode_arm(row: sqlite3.Row) -> _Arm:
    return _Arm(
        _Portfolio(**_decode(row["portfolio"], _PORTFOLIO_DECIMALS)),
        row["buy_signal_ms"], row["opened_ms"], bool(row["time_checked"]), row["missed_checks"],
    )


def _comparison(exits: list[sqlite3.Row], baseline: dict[int, sqlite3.Row]) -> dict[str, int]:
    counts = dict.fromkeys(("baseline_profitable", "baseline_loss", "baseline_breakeven", "pending", "unmatched"), 0)
    for trade in exits:
        control = baseline.get(trade["buy_signal_ms"])
        if control is None:
            counts["unmatched"] += 1
        elif control["sold_ms"] is None:
            counts["pending"] += 1
        elif control["sold_ms"] <= trade["sold_ms"]:
            counts["unmatched"] += 1
        else:
            net = Decimal(control["net_usdt"])
            outcome = "baseline_profitable" if net > 0 else "baseline_loss" if net < 0 else "baseline_breakeven"
            counts[outcome] += 1
    return counts


class TimedExitStore:
    def __init__(self, path: Path):
        self.path = path

    def _connect(self, *, read_only: bool = False) -> sqlite3.Connection:
        target = self.path.resolve().as_uri() + "?mode=ro" if read_only else self.path
        connection = sqlite3.connect(target, uri=read_only, timeout=5)
        connection.row_factory = sqlite3.Row
        return connection

    def initialize(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with closing(self._connect()) as connection, connection:
            connection.executescript("BEGIN IMMEDIATE;\n" + _SCHEMA)

    def observe(
        self, config: ForwardConfig, market: MarketSnapshot, observed: int, signal_ms: int | None, signal: str,
    ) -> None:
        if not config.started_ms <= observed < config.ends_ms:
            return
        if market.quote_expires_ms is None or observed >= market.quote_expires_ms:
            return
        with closing(self._connect()) as connection, connection:
            connection.execute("BEGIN IMMEDIATE")
            start = config.started_ms
            connection.execute("INSERT OR IGNORE INTO timed_periods (starts_ms) VALUES (?)", (start,))
            period = connection.execute("SELECT * FROM timed_periods WHERE starts_ms = ?", (start,)).fetchone()
            last_observed, last_signal = period["last_observed_ms"], period["last_signal_ms"]
            if last_observed is not None and observed <= last_observed:
                return
            if (
                signal not in {"BUY", "SELL"} or signal_ms is None or not start <= signal_ms <= observed
                or observed - signal_ms > _MAX_SIGNAL_AGE_MS
                or last_signal is not None and signal_ms <= last_signal
            ):
                signal_ms, signal = None, "HOLD"
            cost = None
            if signal == "BUY":
                cost = estimate_entry_cost(
                    bid=market.bid, ask=market.ask, fee_rate=config.fee_rate, slippage=config.slippage,
                    max_rise_bps=config.max_rise_bps,
                )

            saved = {row["arm"]: _decode_arm(row) for row in connection.execute(
                "SELECT * FROM timed_arms WHERE starts_ms = ?", (start,),
            )}
            for arm, minutes in ARMS.items():
                previous = saved.get(arm) or _Arm()
                updated, fill, timed = _step(previous, config, market, minutes, observed, signal_ms, signal, cost)
                connection.execute(
                    """
                    INSERT INTO timed_arms VALUES (?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(starts_ms, arm) DO UPDATE SET portfolio=excluded.portfolio,
                        buy_signal_ms=excluded.buy_signal_ms, opened_ms=excluded.opened_ms,
                        time_checked=excluded.time_checked, missed_checks=excluded.missed_checks
                    """,
                    (start, arm, _json(updated.portfolio), updated.buy_signal_ms, updated.opened_ms,
                     updated.time_checked, updated.missed_checks),
                )
                if fill is not None and fill[3] == "BUY":
                    connection.execute(
                        """
                        INSERT INTO timed_trades (starts_ms, arm, buy_signal_ms, opened_ms, buy_price)
                        VALUES (?, ?, ?, ?, ?)
                        """,
                        (start, arm, signal_ms, observed, fill[6]),
                    )
                elif fill is not None and previous.buy_signal_ms is not None:
                    realized = updated.portfolio.realized - previous.portfolio.realized
                    connection.execute(
                        """
                        UPDATE timed_trades SET sold_ms = ?, sell_price = ?, net_usdt = ?, time_exit = ?
                        WHERE starts_ms = ? AND arm = ? AND buy_signal_ms = ? AND sold_ms IS NULL
                        """,
                        (observed, fill[6], str(realized), timed, start, arm, previous.buy_signal_ms),
                    )
            connection.execute(
                """
                UPDATE timed_periods SET last_observed_ms = ?, last_signal_ms = COALESCE(?, last_signal_ms),
                    last_bid = ?, last_ask = ?, quote_samples = quote_samples + 1, buy_signals = buy_signals + ?
                WHERE starts_ms = ?
                """,
                (observed, signal_ms, str(market.bid), str(market.ask), signal == "BUY", start),
            )

    def report(self) -> dict[int, dict]:
        if not self.path.is_file():
            return {}
        with closing(self._connect(read_only=True)) as connection:
            connection.execute("BEGIN")
            periods = {}
            for period in connection.execute("SELECT * FROM timed_periods ORDER BY starts_ms"):
                start = period["starts_ms"]
                trades = connection.execute("SELECT * FROM timed_trades WHERE starts_ms = ?", (start,)).fetchall()
                baseline = {row["buy_signal_ms"]: row for row in trades if row["arm"] == "baseline"}
                arms = {}
                for row in connection.execute("SELECT * FROM timed_arms WHERE starts_ms = ?", (start,)):
                    arm = row["arm"]
                    state = _decode_arm(row)
                    exits = [trade for trade in trades if trade["arm"] == arm and trade["time_exit"]]
                    arms[arm] = {
                        **_report_portfolio(state.portfolio), "time_exits": len(exits),
                        "time_checks_missed": state.missed_checks, "comparison": _comparison(exits, baseline),
                    }
                periods[start] = {**dict(period), "arms": arms}
        return periods
