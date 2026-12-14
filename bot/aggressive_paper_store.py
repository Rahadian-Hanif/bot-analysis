"""Store independently simulated paper policies against shared public quotes."""

import json
import sqlite3
from contextlib import closing
from dataclasses import dataclass, field, replace
from decimal import Decimal
from pathlib import Path
from typing import Literal

from .forward_paper import (
    ForwardConfig, _MAX_SIGNAL_AGE_MS, _PORTFOLIO_DECIMALS, _Portfolio, _advance, _json, _report_portfolio,
)
from .live_entry_cost import estimate_entry_cost
from .live_exchange import MarketSnapshot
from .live_worker import FEE_RESERVE, _size
from .timed_exit_store import TIME_CHECK_GRACE_SECONDS


_ARMS = ("current", "aggressive")
_HOLD_BUFFER_MS = 15_000
_SCHEMA = """
CREATE TABLE IF NOT EXISTS aggressive_paper_pairs (
    starts_ms INTEGER NOT NULL,
    experiment TEXT NOT NULL,
    config_json TEXT NOT NULL,
    first_observed_ms INTEGER NOT NULL,
    last_observed_ms INTEGER NOT NULL,
    last_bid TEXT NOT NULL,
    last_ask TEXT NOT NULL,
    quote_samples INTEGER NOT NULL,
    current_state TEXT NOT NULL,
    aggressive_state TEXT NOT NULL,
    PRIMARY KEY (starts_ms, experiment)
);
"""


@dataclass(frozen=True, slots=True)
class ArmObservation:
    signal_ms: int | None = None
    signal: Literal["BUY", "SELL", "HOLD"] = "HOLD"
    admitted: bool = True
    exit_policy: Literal["none", "loss", "time"] = "none"
    hold_minutes: int = 0

    def __post_init__(self) -> None:
        if self.signal not in {"BUY", "SELL", "HOLD"} or type(self.admitted) is not bool:
            raise ValueError("A paper arm needs a known signal and admission outcome.")
        if (
            type(self.hold_minutes) is not int
            or not (self.exit_policy == "none" and self.hold_minutes == 0
                    or self.exit_policy in {"loss", "time"} and 0 < self.hold_minutes <= 1_440)
        ):
            raise ValueError("A timed paper arm needs a positive period in minutes.")


@dataclass(frozen=True, slots=True)
class _Arm:
    portfolio: _Portfolio = field(default_factory=_Portfolio)
    last_signal_ms: int | None = None
    opened_ms: int | None = None
    loss_checked: bool = False
    buy_signals: int = 0
    blocked_buys: int = 0
    daily_loss_halts: int = 0
    time_exits: int = 0
    time_checks_missed: int = 0


def _decode_arm(payload: str) -> _Arm:
    values = json.loads(payload)
    portfolio = values.pop("portfolio")
    for name in _PORTFOLIO_DECIMALS:
        portfolio[name] = Decimal(portfolio[name])
    return _Arm(portfolio=_Portfolio(**portfolio), **values)


def _step(
    state: _Arm, config: ForwardConfig, market: MarketSnapshot, observed_ms: int,
    observation: ArmObservation, entry_buffer_ms: int,
) -> _Arm:
    signal_ms, signal = observation.signal_ms, observation.signal
    if (
        type(signal_ms) is not int or not config.started_ms <= signal_ms <= observed_ms
        or observed_ms - signal_ms > _MAX_SIGNAL_AGE_MS
        or state.last_signal_ms is not None and signal_ms <= state.last_signal_ms
    ):
        signal_ms, signal = None, "HOLD"

    deadline = state.opened_ms + observation.hold_minutes * 60_000 if state.opened_ms is not None else None
    due = observation.exit_policy == "time" and deadline is not None and observed_ms >= deadline
    buy_signal = signal == "BUY"
    blocked = buy_signal and not observation.admitted
    if due:
        order_signal = "SELL"
    elif buy_signal and (
        blocked or observed_ms >= config.ends_ms - entry_buffer_ms
        or observation.exit_policy == "time" and state.opened_ms is not None
    ):
        order_signal = "HOLD"
    else:
        order_signal = signal

    cost = None
    if order_signal == "BUY":
        cost = estimate_entry_cost(
            bid=market.bid, ask=market.ask, fee_rate=config.fee_rate, slippage=config.slippage,
            max_rise_bps=config.max_rise_bps,
        )
    portfolio, fill, _ = _advance(
        state.portfolio, config, market, "baseline", observed_ms, signal_ms, order_signal, None, cost,
    )

    loss_checked, missed = state.loss_checked, state.time_checks_missed
    timed = due and fill is not None and fill[3] == "SELL"
    if observation.exit_policy == "loss" and deadline is not None and not loss_checked:
        if observed_ms > deadline + TIME_CHECK_GRACE_SECONDS * 1_000:
            loss_checked, missed = True, missed + 1
        elif fill is None and observed_ms >= deadline:
            closed, sell, _ = _advance(state.portfolio, config, market, "baseline", observed_ms, None, "SELL", None, None)
            if sell is not None:
                loss_checked = True
                if closed.realized < state.portfolio.realized:
                    portfolio, fill, timed = closed, sell, True

    if buy_signal and order_signal != "BUY":
        portfolio = replace(portfolio, skipped_buys=portfolio.skipped_buys + 1)
    opened_ms = state.opened_ms
    if fill is not None and fill[3] == "BUY":
        opened_ms, loss_checked = observed_ms, False
    elif fill is not None and fill[3] == "SELL" and not _size(portfolio.btc / (1 + FEE_RESERVE), market.bid, market):
        opened_ms, loss_checked = None, False

    halted_today = portfolio.daily_halted and (
        not state.portfolio.daily_halted or state.portfolio.day != portfolio.day
    )
    return replace(
        state, portfolio=portfolio, last_signal_ms=signal_ms if signal_ms is not None else state.last_signal_ms,
        opened_ms=opened_ms, loss_checked=loss_checked, buy_signals=state.buy_signals + buy_signal,
        blocked_buys=state.blocked_buys + blocked, daily_loss_halts=state.daily_loss_halts + halted_today,
        time_exits=state.time_exits + timed, time_checks_missed=missed,
    )


def _report_arm(state: _Arm) -> dict:
    return {
        **_report_portfolio(state.portfolio),
        "buy_signals": state.buy_signals,
        "blocked_buys": state.blocked_buys,
        "daily_loss_halts": state.daily_loss_halts,
        "time_exits": state.time_exits,
        "time_checks_missed": state.time_checks_missed,
        "open_position_ms": state.opened_ms,
    }


class AggressivePaperStore:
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
        self, config: ForwardConfig, market: MarketSnapshot, observed_ms: int,
        pairs: dict[str, tuple[ArmObservation, ArmObservation]],
    ) -> None:
        """Apply one executable quote to both arms of every included paper pair."""
        if type(observed_ms) is not int or not config.started_ms <= observed_ms < config.ends_ms:
            return
        if market.quote_expires_ms is None or observed_ms >= market.quote_expires_ms or not pairs:
            return
        if (
            not market.bid.is_finite() or not market.ask.is_finite() or not 0 < market.bid <= market.ask
            or any(qty is not None and (not qty.is_finite() or qty < 0)
                   for qty in (market.bid_quantity, market.ask_quantity))
        ):
            raise ValueError("A paper comparison requires valid public prices and volumes.")

        config_json = _json(config)
        with closing(self._connect()) as connection, connection:
            connection.execute("BEGIN IMMEDIATE")
            rows = dict((row["experiment"], row) for row in connection.execute(
                "SELECT * FROM aggressive_paper_pairs WHERE starts_ms = ?", (config.started_ms,),
            ))
            for experiment, observations in pairs.items():
                current, aggressive = observations
                row = rows.get(experiment)
                policies = [(arm.exit_policy, arm.hold_minutes) for arm in observations]
                frozen_json = json.dumps([config_json, policies])
                if row is not None:
                    if row["config_json"] != frozen_json:
                        raise ValueError("Paper risk and exit settings cannot change during a comparison period.")
                    if observed_ms <= row["last_observed_ms"]:
                        continue

                longest_hold = max((minutes for policy, minutes in policies if policy == "time"), default=0)
                entry_buffer_ms = longest_hold * 60_000 + _HOLD_BUFFER_MS if longest_hold else 0
                current_state, aggressive_state = (
                    _step(_decode_arm(row[f"{name}_state"]) if row is not None else _Arm(),
                          config, market, observed_ms, observation, entry_buffer_ms)
                    for name, observation in zip(_ARMS, (current, aggressive), strict=True)
                )
                connection.execute(
                    """
                    INSERT INTO aggressive_paper_pairs VALUES (?, ?, ?, ?, ?, ?, ?, 1, ?, ?)
                    ON CONFLICT(starts_ms, experiment) DO UPDATE SET
                        last_observed_ms=excluded.last_observed_ms, last_bid=excluded.last_bid,
                        last_ask=excluded.last_ask, quote_samples=aggressive_paper_pairs.quote_samples + 1,
                        current_state=excluded.current_state, aggressive_state=excluded.aggressive_state
                    """,
                    (config.started_ms, experiment, frozen_json, observed_ms, observed_ms, str(market.bid), str(market.ask),
                     _json(current_state), _json(aggressive_state)),
                )

    def report(self) -> dict[int, dict[str, dict]]:
        if not self.path.is_file():
            return {}
        with closing(self._connect(read_only=True)) as connection:
            periods = {}
            for row in connection.execute("SELECT * FROM aggressive_paper_pairs ORDER BY starts_ms, experiment"):
                arms = {name: _report_arm(_decode_arm(row[f"{name}_state"])) for name in _ARMS}
                periods.setdefault(row["starts_ms"], {})[row["experiment"]] = {
                    **{key: row[key] for key in (
                        "first_observed_ms", "last_observed_ms", "last_bid", "last_ask", "quote_samples",
                    )},
                    "arms": arms,
                }
            return periods
