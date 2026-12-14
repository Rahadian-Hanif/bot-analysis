"""Record independent BTC paper strategies against the same valid market quote."""

import json
import sqlite3
from contextlib import closing
from dataclasses import dataclass, field, replace
from decimal import Decimal
from pathlib import Path

from .forward_paper import (
    ForwardConfig, _MAX_SIGNAL_AGE_MS, _PORTFOLIO_DECIMALS, _Portfolio, _advance, _json, _report_portfolio,
)
from .live_entry_cost import estimate_entry_cost
from .live_exchange import MarketSnapshot
from .live_worker import FEE_RESERVE, _size


MAX_HOLD_MINUTES = 15
QUOTE_INTERVAL_SECONDS = 15
_HOLD_MS = MAX_HOLD_MINUTES * 60_000
_LATE_EXIT_MS = QUOTE_INTERVAL_SECONDS * 1_000
_ARMS = ("baseline", "scalp")
_NO_SIGNAL = (None, "HOLD")
_SCHEMA = """
CREATE TABLE IF NOT EXISTS scalping_periods (
    starts_ms INTEGER PRIMARY KEY,
    config_json TEXT NOT NULL,
    first_observed_ms INTEGER NOT NULL,
    last_observed_ms INTEGER NOT NULL,
    last_bid TEXT NOT NULL,
    last_ask TEXT NOT NULL,
    quote_samples INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS scalping_arms (
    starts_ms INTEGER NOT NULL,
    name TEXT NOT NULL,
    state_json TEXT NOT NULL,
    PRIMARY KEY (starts_ms, name)
);
"""


@dataclass(frozen=True, slots=True)
class _Arm:
    portfolio: _Portfolio = field(default_factory=_Portfolio)
    last_signal_ms: int | None = None
    opened_ms: int | None = None
    position_blocked: bool = False
    buy_signals: int = 0
    trend_filtered_buys: int = 0
    trend_unavailable_buys: int = 0
    daily_loss_halts: int = 0
    time_exits: int = 0
    blocked_time_exits: int = 0
    late_time_exits: int = 0
    max_hold_ms: int = 0
    max_exit_delay_ms: int = 0


def _deadline(state: _Arm) -> int | None:
    return state.opened_ms + _HOLD_MS if state.opened_ms is not None else None


def _decode_arm(payload: str) -> _Arm:
    saved = json.loads(payload)
    portfolio = saved.pop("portfolio")
    for name in _PORTFOLIO_DECIMALS:
        portfolio[name] = Decimal(portfolio[name])
    return _Arm(portfolio=_Portfolio(**portfolio), **saved)


def _step(
    state: _Arm, config: ForwardConfig, market: MarketSnapshot, observed: int, *,
    signal_ms: int | None, signal: str, is_scalp: bool, buy_block: str | None = None,
) -> _Arm:
    if (
        type(signal_ms) is not int or not config.started_ms <= signal_ms <= observed
        or observed - signal_ms > _MAX_SIGNAL_AGE_MS
        or state.last_signal_ms is not None and signal_ms <= state.last_signal_ms
    ):
        signal_ms, signal, buy_block = None, "HOLD", None

    deadline = _deadline(state) if is_scalp else None
    timed = deadline is not None and observed >= deadline
    buy_signal = signal == "BUY"
    if timed:
        order_signal = "SELL"
    elif buy_signal and (
        observed >= config.ends_ms - _HOLD_MS - _LATE_EXIT_MS
        or is_scalp and state.opened_ms is not None
    ):
        # Leave a complete hold window before the cutoff, and never extend an existing scalp.
        order_signal = "HOLD"
    else:
        order_signal = signal
    entry = None
    if order_signal == "BUY":
        entry = estimate_entry_cost(
            bid=market.bid, ask=market.ask, fee_rate=config.fee_rate, slippage=config.slippage,
            max_rise_bps=config.max_rise_bps,
        )
    portfolio, fill, _ = _advance(
        state.portfolio, config, market, "baseline", observed, signal_ms, order_signal, None, entry,
    )
    if buy_signal and order_signal != "BUY":
        portfolio = replace(portfolio, skipped_buys=portfolio.skipped_buys + 1)

    halted_today = portfolio.daily_halted and (
        not state.portfolio.daily_halted or state.portfolio.day != portfolio.day
    )
    updated = replace(
        state, portfolio=portfolio,
        last_signal_ms=signal_ms if signal_ms is not None else state.last_signal_ms,
        buy_signals=state.buy_signals + (buy_signal or buy_block is not None),
        trend_filtered_buys=state.trend_filtered_buys + (buy_block == "trend_down"),
        trend_unavailable_buys=state.trend_unavailable_buys + (buy_block == "trend_unavailable"),
        daily_loss_halts=state.daily_loss_halts + halted_today,
    )
    if fill is not None and fill[3] == "BUY":
        return replace(updated, opened_ms=state.opened_ms if state.opened_ms is not None else observed)

    if fill is not None and fill[3] == "SELL" and state.opened_ms is not None:
        held_ms = observed - state.opened_ms
        updated = replace(updated, max_hold_ms=max(state.max_hold_ms, held_ms))
        # Lot rounding can leave dust, while an exchange size limit can leave a tradable remainder.
        close_size = _size(portfolio.btc / (1 + FEE_RESERVE), market.bid, market)
        if not close_size:
            delay_ms = observed - deadline if timed else 0
            return replace(
                updated, opened_ms=None, position_blocked=False,
                time_exits=state.time_exits + timed,
                late_time_exits=state.late_time_exits + (timed and delay_ms > _LATE_EXIT_MS),
                max_exit_delay_ms=max(state.max_exit_delay_ms, delay_ms),
            )

    if timed and not state.position_blocked:
        return replace(updated, position_blocked=True, blocked_time_exits=state.blocked_time_exits + 1)
    return updated


def _report_arm(state: _Arm, name: str) -> dict:
    return {
        **_report_portfolio(state.portfolio),
        "last_signal_ms": state.last_signal_ms,
        "buy_signals": state.buy_signals,
        "trend_filtered_buys": state.trend_filtered_buys,
        "trend_unavailable_buys": state.trend_unavailable_buys,
        "daily_loss_halts": state.daily_loss_halts,
        "time_exits": state.time_exits,
        "blocked_time_exits": state.blocked_time_exits,
        "late_time_exits": state.late_time_exits,
        "max_exit_delay_seconds": state.max_exit_delay_ms / 1_000,
        "max_hold_seconds": state.max_hold_ms / 1_000,
        "open_position_ms": state.opened_ms,
        "open_time_exit_blocked": state.position_blocked,
        "open_deadline_ms": _deadline(state) if name == "scalp" else None,
    }


class ScalpingStore:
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
        self, config: ForwardConfig, market: MarketSnapshot, observed: int, *,
        baseline: tuple[int | None, str] = _NO_SIGNAL,
        scalp: tuple[int | None, str] = _NO_SIGNAL,
        scalp_buy_block: str | None = None,
    ) -> int | None:
        """Update both strategies atomically and return the active scalp deadline."""
        if type(observed) is not int or not config.started_ms <= observed < config.ends_ms:
            return None
        if market.quote_expires_ms is None or observed >= market.quote_expires_ms:
            return None
        if (
            not market.bid.is_finite() or not market.ask.is_finite() or not 0 < market.bid <= market.ask
            or any(qty is not None and (not qty.is_finite() or qty < 0) for qty in (market.bid_quantity, market.ask_quantity))
            or any(signal not in {"BUY", "SELL", "HOLD"} for _, signal in (baseline, scalp))
            or scalp_buy_block is not None and (scalp_buy_block not in {"trend_down", "trend_unavailable"} or scalp[1] != "HOLD")
        ):
            raise ValueError("Scalping paper requires a valid market quote and strategies' signals.")

        start = config.started_ms
        config_json = _json(config)
        with closing(self._connect()) as connection, connection:
            connection.execute("BEGIN IMMEDIATE")
            period = connection.execute("SELECT * FROM scalping_periods WHERE starts_ms = ?", (start,)).fetchone()
            saved = {
                row["name"]: _decode_arm(row["state_json"])
                for row in connection.execute("SELECT name, state_json FROM scalping_arms WHERE starts_ms = ?", (start,))
            }
            if period is not None:
                if period["config_json"] != config_json:
                    raise ValueError("The paper period risk settings are frozen.")
                if observed <= period["last_observed_ms"]:
                    return _deadline(saved["scalp"])

            states = {}
            for name, (signal_ms, signal) in zip(_ARMS, (baseline, scalp)):
                is_scalp = name == "scalp"
                states[name] = _step(
                    saved.get(name, _Arm()), config, market, observed,
                    signal_ms=signal_ms, signal=signal, is_scalp=is_scalp,
                    buy_block=scalp_buy_block if is_scalp else None,
                )
            connection.execute(
                """
                INSERT INTO scalping_periods VALUES (?, ?, ?, ?, ?, ?, 1)
                ON CONFLICT(starts_ms) DO UPDATE SET
                    last_observed_ms=excluded.last_observed_ms, last_bid=excluded.last_bid,
                    last_ask=excluded.last_ask, quote_samples=scalping_periods.quote_samples + 1
                """,
                (start, config_json, observed, observed, str(market.bid), str(market.ask)),
            )
            connection.executemany(
                """
                INSERT INTO scalping_arms VALUES (?, ?, ?)
                ON CONFLICT(starts_ms,name) DO UPDATE SET state_json=excluded.state_json
                """,
                ((start, name, _json(state)) for name, state in states.items()),
            )
            return _deadline(states["scalp"])

    def report(self) -> dict[int, dict]:
        if not self.path.is_file():
            return {}
        with closing(self._connect(read_only=True)) as connection:
            connection.execute("BEGIN")
            periods = {}
            for row in connection.execute(
                """
                SELECT starts_ms, first_observed_ms, last_observed_ms, last_bid, last_ask, quote_samples
                FROM scalping_periods ORDER BY starts_ms
                """,
            ):
                periods[row["starts_ms"]] = {**dict(row), "arms": {}}
            for row in connection.execute("SELECT starts_ms, name, state_json FROM scalping_arms"):
                periods[row["starts_ms"]]["arms"][row["name"]] = _report_arm(_decode_arm(row["state_json"]), row["name"])
            return periods
