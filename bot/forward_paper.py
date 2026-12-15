"""Persist two independent paper portfolios valued from the same public quote."""

import json
import sqlite3
import time
from contextlib import closing
from dataclasses import asdict, dataclass, replace
from datetime import datetime
from decimal import Decimal
from math import isfinite
from pathlib import Path

from .config import Settings
from .forward_health import summarize_health
from .forward_weekly import WEEKLY_SCHEMA, begin_weekly_tracking, outcome_counts, record_weekly_mark, weekly_report
from .live_entry_cost import LiveEntryCost, estimate_entry_cost
from .live_exchange import MarketSnapshot
from .live_store import LiveState
from .live_worker import FEE_RESERVE, JAKARTA, propose_order
from .training_model import BuyScore


_ZERO = Decimal(0)
_INITIAL_CASH = Decimal("1000")
_MAX_SIGNAL_AGE_MS = 60_000
_ARMS = ("baseline", "candidate")
_CONFIG_DECIMALS = ("fee_rate", "order_limit", "stop_loss", "max_daily_loss", "max_position", "max_rise_bps", "slippage")
_PORTFOLIO_DECIMALS = (
    "cash", "btc", "cost", "realized", "equity", "peak", "drawdown_pct", "daily_reference", "fees", "spread_cost",
)
_SCHEMA = """
CREATE TABLE IF NOT EXISTS forward_run (
    id INTEGER PRIMARY KEY CHECK(id = 1),
    config_json TEXT NOT NULL,
    last_observed_ms INTEGER,
    last_signal_ms INTEGER,
    last_bid TEXT,
    last_ask TEXT,
    signals INTEGER NOT NULL DEFAULT 0,
    unscored_buys INTEGER NOT NULL DEFAULT 0,
    quote_samples INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS forward_portfolios (
    arm TEXT PRIMARY KEY CHECK(arm IN ('baseline','candidate')),
    state_json TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS forward_health (
    id INTEGER PRIMARY KEY CHECK(id = 1),
    first_heartbeat_ms INTEGER NOT NULL,
    heartbeat_ms INTEGER NOT NULL,
    last_candle_ms INTEGER,
    retry_until_ms INTEGER
);
CREATE TABLE IF NOT EXISTS forward_fills (
    id INTEGER PRIMARY KEY,
    observed_ms INTEGER NOT NULL,
    signal_ms INTEGER,
    arm TEXT NOT NULL REFERENCES forward_portfolios(arm),
    side TEXT NOT NULL CHECK(side IN ('BUY','SELL')),
    bid TEXT NOT NULL,
    ask TEXT NOT NULL,
    price TEXT NOT NULL,
    quantity TEXT NOT NULL,
    fee TEXT NOT NULL,
    fee_asset TEXT NOT NULL CHECK(fee_asset IN ('BTC','USDT')),
    reason TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS forward_buy_decisions (
    signal_ms INTEGER NOT NULL,
    arm TEXT NOT NULL REFERENCES forward_portfolios(arm),
    observed_ms INTEGER NOT NULL,
    score REAL,
    cutoff REAL NOT NULL,
    code TEXT NOT NULL,
    reason TEXT NOT NULL,
    bid TEXT,
    ask TEXT,
    spread_bps TEXT,
    entry_rise_bps TEXT,
    max_entry_rise_bps TEXT NOT NULL,
    quantity_available TEXT,
    quantity_requested TEXT,
    baseline_outcome_usdt TEXT,
    PRIMARY KEY (signal_ms, arm)
);
"""
_SAVE_BUY_DECISION = """
INSERT INTO forward_buy_decisions (
    signal_ms, arm, observed_ms, score, cutoff, code, reason, bid, ask, spread_bps,
    entry_rise_bps, max_entry_rise_bps, quantity_available, quantity_requested
) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
ON CONFLICT(signal_ms, arm) DO UPDATE SET
    observed_ms = excluded.observed_ms,
    score = CASE WHEN excluded.code IN ('quote_missing', 'signal_expired')
        THEN COALESCE(excluded.score, forward_buy_decisions.score) ELSE excluded.score END,
    code = excluded.code, reason = excluded.reason, bid = excluded.bid, ask = excluded.ask,
    spread_bps = excluded.spread_bps, entry_rise_bps = excluded.entry_rise_bps,
    quantity_available = excluded.quantity_available, quantity_requested = excluded.quantity_requested
WHERE forward_buy_decisions.code IN ('quote_missing', 'signal_expired')
  AND (excluded.code != 'quote_missing' OR forward_buy_decisions.code = 'quote_missing')
  AND excluded.observed_ms >= forward_buy_decisions.observed_ms
"""


@dataclass(frozen=True, slots=True)
class ForwardConfig:
    started_ms: int
    ends_ms: int
    model_generated_ms: int
    fee_rate: Decimal
    order_limit: Decimal
    stop_loss: Decimal
    max_daily_loss: Decimal
    max_position: Decimal
    max_rise_bps: Decimal
    cutoff: float
    model: BuyScore | None
    slippage: Decimal = Decimal("0.001")

    def __post_init__(self) -> None:
        timestamps = (self.started_ms, self.ends_ms, self.model_generated_ms)
        if any(type(value) is not int or not 0 < value < 2**63 for value in timestamps):
            raise ValueError("Forward experiment requires valid timestamps")
        if self.model_generated_ms > self.started_ms or self.started_ms >= self.ends_ms:
            raise ValueError("The frozen model must precede an ordered experiment window")
        if any(not getattr(self, field).is_finite() for field in _CONFIG_DECIMALS):
            raise ValueError("Forward experiment requires finite risk and fee settings")
        if (
            not 0 <= self.fee_rate < 1 or not 0 <= self.slippage < 1 or not 0 < self.stop_loss < 1
            or not 0 < self.order_limit <= self.max_position or self.max_daily_loss <= 0 or self.max_rise_bps <= 0
            or not isfinite(self.cutoff) or not 0 <= self.cutoff <= 1
        ):
            raise ValueError("Forward experiment risk, fee, or cutoff is invalid")
        if self.model is not None and (
            not self.model.weights or len(self.model.means) != len(self.model.weights)
            or len(self.model.scales) != len(self.model.weights)
            or any(not isfinite(value) for value in (*self.model.means, *self.model.scales, *self.model.weights,
                                                     self.model.intercept))
            or any(scale <= 0 for scale in self.model.scales)
        ):
            raise ValueError("Forward experiment requires a valid frozen BUY model")


@dataclass(frozen=True, slots=True)
class _Portfolio:
    cash: Decimal = _INITIAL_CASH
    btc: Decimal = _ZERO
    cost: Decimal = _ZERO
    realized: Decimal = _ZERO
    equity: Decimal = _INITIAL_CASH
    peak: Decimal = _INITIAL_CASH
    drawdown_pct: Decimal = _ZERO
    daily_reference: Decimal = _ZERO
    fees: Decimal = _ZERO
    spread_cost: Decimal = _ZERO
    day: str | None = None
    daily_halted: bool = False
    buys: int = 0
    sells: int = 0
    skipped_buys: int = 0


@dataclass(frozen=True, slots=True)
class _BuyDecision:
    code: str
    reason: str
    quantity: Decimal | None = None


def _decode(payload: str, decimals: tuple[str, ...]) -> dict:
    values = json.loads(payload)
    for field in decimals:
        if field in values:
            values[field] = Decimal(values[field])
    return values


def _read_configuration(payload: str) -> ForwardConfig:
    values = _decode(payload, _CONFIG_DECIMALS)
    frozen = values.pop("model")
    model = BuyScore(
        tuple(frozen["means"]), tuple(frozen["scales"]), tuple(frozen["weights"]), frozen["intercept"],
    ) if frozen is not None else None
    return ForwardConfig(model=model, **values)


def _json(value) -> str:
    return json.dumps(asdict(value), default=str, allow_nan=False)


def _settings(config: ForwardConfig) -> Settings:
    return Settings(
        symbol="BTC/USDT", interval="15m", initial_quote=_INITIAL_CASH, trade_quote=config.order_limit,
        max_position_quote=config.max_position, max_daily_loss_quote=config.max_daily_loss,
        stop_loss=config.stop_loss, fee_rate=config.fee_rate, slippage=config.slippage, poll_seconds=30,
        fast_ma=9, slow_ma=21, live_fee_rate=config.fee_rate, live_max_entry_rise_bps=config.max_rise_bps,
    )


def _live_state(portfolio: _Portfolio, config: ForwardConfig) -> LiveState:
    return LiveState(
        enabled=True, order_limit=config.order_limit, revision=0, enabled_since_ms=config.started_ms,
        quantity=portfolio.btc, entry_cost=portfolio.cost, realized_pnl=portfolio.realized, day=portfolio.day,
        day_start_equity=portfolio.daily_reference, daily_halted=portfolio.daily_halted,
        activity_state="paper", activity_message="", heartbeat_ms=None,
    )


def _advance(
    portfolio: _Portfolio, config: ForwardConfig, market: MarketSnapshot,
    arm: str, observed_ms: int, signal_ms: int | None, signal: str, score: float | None,
    entry_cost: LiveEntryCost | None,
    candidate_rejection: str | None = None,
    *, other_value: Decimal = _ZERO, other_risk_pnl: Decimal = _ZERO,
) -> tuple[_Portfolio, tuple | None, _BuyDecision | None]:
    day = datetime.fromtimestamp(observed_ms / 1000, JAKARTA).date().isoformat()
    conservative = portfolio.realized + portfolio.btc * market.bid * (1 - FEE_RESERVE) - portfolio.cost + other_risk_pnl
    if portfolio.day != day:
        portfolio = replace(portfolio, day=day, daily_reference=conservative, daily_halted=False)
    if conservative <= portfolio.daily_reference - config.max_daily_loss:
        portfolio = replace(portfolio, daily_halted=True)

    virtual_market = replace(market, free_base=portfolio.btc, free_quote=portfolio.cash)
    state = _live_state(portfolio, config)
    if other_risk_pnl:
        # Other coins' residuals affect the common daily limit, never the active lot's stop-loss.
        state = replace(state, day_start_equity=portfolio.daily_reference - other_risk_pnl)
    order, reason = propose_order(state, signal, virtual_market, _settings(config))
    decision = None
    if entry_cost is not None:
        if order is None:
            decision = _BuyDecision("risk_or_size", reason)
        elif order.side == "SELL":
            decision = _BuyDecision("sell_instead", reason)
        elif arm == "candidate" and score is None:
            decision = _BuyDecision("score_missing", "Data untuk menghitung skor BUY tidak tersedia.", order.quantity)
            order = None
        elif arm == "candidate" and (candidate_rejection is not None or score < config.cutoff):
            decision = _BuyDecision("below_cutoff", candidate_rejection or "Skor BUY di bawah ambang.", order.quantity)
            order = None
        elif not entry_cost.within_limit:
            decision = _BuyDecision("cost_limit", "Kenaikan harga untuk impas melebihi batas biaya BUY.", order.quantity)
            order = None
        else:
            decision = _BuyDecision("filled", "BUY paper terisi pada harga ask.", order.quantity)
    if order is not None:
        depth = market.ask_quantity if order.side == "BUY" else market.bid_quantity
        if depth is None or depth < order.quantity:
            if entry_cost is not None:
                if order.side == "BUY":
                    decision = _BuyDecision("insufficient_depth", "Volume pada harga ask tidak mencukupi.", order.quantity)
                else:
                    decision = _BuyDecision("sell_instead", f"{reason} Volume bid kurang untuk SELL.")
            order = None

    fill = None
    if order is not None:
        gross = order.price * order.quantity
        midpoint = (market.bid + market.ask) / 2
        spread_cost = portfolio.spread_cost + abs(order.price - midpoint) * order.quantity
        fees = portfolio.fees + gross * config.fee_rate
        if order.side == "BUY":
            fee, fee_asset = order.quantity * config.fee_rate, "BTC"
            portfolio = replace(
                portfolio, cash=portfolio.cash - gross, btc=portfolio.btc + order.quantity - fee,
                cost=portfolio.cost + gross, buys=portfolio.buys + 1, fees=fees, spread_cost=spread_cost,
            )
        else:
            fee, fee_asset = gross * config.fee_rate, "USDT"
            basis = portfolio.cost * order.quantity / portfolio.btc
            proceeds = gross - fee
            portfolio = replace(
                portfolio, cash=portfolio.cash + proceeds, btc=portfolio.btc - order.quantity,
                cost=portfolio.cost - basis, realized=portfolio.realized + proceeds - basis,
                sells=portfolio.sells + 1, fees=fees, spread_cost=spread_cost,
            )
        fill = (
            observed_ms, signal_ms, arm, order.side, str(market.bid), str(market.ask), str(order.price),
            str(order.quantity), str(fee), fee_asset, reason,
        )
    if signal == "BUY" and (order is None or order.side != "BUY"):
        portfolio = replace(portfolio, skipped_buys=portfolio.skipped_buys + 1)
    equity = portfolio.cash + portfolio.btc * market.bid * (1 - config.fee_rate) + other_value
    peak = max(portfolio.peak, equity)
    drawdown = max(portfolio.drawdown_pct, (peak - equity) / peak * 100)
    return replace(portfolio, equity=equity, peak=peak, drawdown_pct=drawdown), fill, decision


def _report_portfolio(portfolio: _Portfolio) -> dict:
    return {
        "cash_usdt": str(portfolio.cash), "btc": str(portfolio.btc), "equity_usdt": str(portfolio.equity),
        "net_usdt": str(portfolio.equity - _INITIAL_CASH), "realized_usdt": str(portfolio.realized),
        "drawdown_pct": str(portfolio.drawdown_pct), "completed_trades": portfolio.sells,
        "avg_realized_usdt": str(portfolio.realized / portfolio.sells) if portfolio.sells else None,
        "fees_usdt": str(portfolio.fees), "spread_cost_usdt": str(portfolio.spread_cost),
        "buys": portfolio.buys, "sells": portfolio.sells, "skipped_buys": portfolio.skipped_buys,
    }


def _buy_report(connection: sqlite3.Connection) -> tuple[list[dict], dict[str, int], dict[str, int]]:
    if connection.execute("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'forward_buy_decisions'").fetchone() is None:
        return [], outcome_counts(()), {"buy_signals": 0, "filtered_buys": 0}
    decisions = [dict(row) for row in connection.execute(
        """
        SELECT decision.observed_ms, decision.signal_ms, decision.arm, decision.score, decision.cutoff,
            decision.code, decision.reason, decision.bid, decision.ask, decision.spread_bps,
            decision.entry_rise_bps, decision.max_entry_rise_bps, decision.quantity_available, decision.quantity_requested,
            baseline.baseline_outcome_usdt
        FROM forward_buy_decisions AS decision
        LEFT JOIN forward_buy_decisions AS baseline ON baseline.signal_ms = decision.signal_ms AND baseline.arm = 'baseline'
        ORDER BY decision.signal_ms DESC, decision.arm LIMIT 40
        """
    )]
    outcomes = connection.execute(
        """
        SELECT baseline.baseline_outcome_usdt
        FROM forward_buy_decisions AS candidate
        JOIN forward_buy_decisions AS baseline ON baseline.signal_ms = candidate.signal_ms AND baseline.arm = 'baseline'
        WHERE candidate.arm = 'candidate' AND candidate.code = 'below_cutoff' AND baseline.code = 'filled'
        """
    )
    counts = dict(connection.execute(
        """
        SELECT COUNT(*) AS buy_signals, COUNT(CASE WHEN code = 'below_cutoff' THEN 1 END) AS filtered_buys
        FROM forward_buy_decisions WHERE arm = 'candidate'
        """
    ).fetchone())
    return decisions, outcome_counts(row[0] for row in outcomes), counts


def _has_position(connection: sqlite3.Connection) -> bool:
    rows = connection.execute("SELECT state_json FROM forward_portfolios")
    return any(Decimal(json.loads(row["state_json"])["btc"]) > 0 for row in rows)


def _health_report(
    connection: sqlite3.Connection, *, now_ms: int, ends_ms: int, quote_ms: int | None, has_position: bool,
) -> dict:
    telemetry = None
    if connection.execute("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'forward_health'").fetchone():
        row = connection.execute("SELECT * FROM forward_health WHERE id = 1").fetchone()
        telemetry = dict(row) if row is not None else None
    return summarize_health(
        now_ms=now_ms, ends_ms=ends_ms, quote_ms=quote_ms, telemetry=telemetry, has_position=has_position,
    )


class ForwardStore:
    def __init__(self, path: Path):
        self.path = Path(path)

    def _connect(self, *, read_only: bool = False) -> sqlite3.Connection:
        target = self.path.resolve().as_uri() + "?mode=ro" if read_only else self.path
        connection = sqlite3.connect(target, uri=read_only, timeout=5)
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA foreign_keys=ON")
        return connection

    def initialize(self, config: ForwardConfig) -> ForwardConfig:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with closing(self._connect()) as connection, connection:
            connection.executescript("BEGIN IMMEDIATE;\n" + _SCHEMA + WEEKLY_SCHEMA)
            row = connection.execute("SELECT config_json FROM forward_run WHERE id = 1").fetchone()
            if row is not None:
                return _read_configuration(row["config_json"])
            connection.execute("INSERT INTO forward_run (id, config_json) VALUES (1, ?)", (_json(config),))
            connection.executemany(
                "INSERT INTO forward_portfolios (arm, state_json) VALUES (?, ?)",
                ((arm, _json(_Portfolio())) for arm in _ARMS),
            )
            return config

    def configuration(self) -> ForwardConfig | None:
        if not self.path.is_file():
            return None
        with closing(self._connect(read_only=True)) as connection:
            row = connection.execute("SELECT config_json FROM forward_run WHERE id = 1").fetchone()
            return _read_configuration(row["config_json"]) if row is not None else None

    def has_position(self) -> bool:
        with closing(self._connect(read_only=True)) as connection:
            return _has_position(connection)

    def start_weekly_tracking(self, now_ms: int) -> None:
        with closing(self._connect()) as connection, connection:
            begin_weekly_tracking(connection, now_ms)

    def record_heartbeat(
        self, now_ms: int, *, last_candle_ms: int | None = None, retry_until_ms: int | None = None,
    ) -> None:
        """Keep the last valid source candle across failed reads and intentional retries."""
        with closing(self._connect()) as connection, connection:
            connection.execute(
                """
                INSERT INTO forward_health (id, first_heartbeat_ms, heartbeat_ms, last_candle_ms, retry_until_ms)
                VALUES (1, ?, ?, ?, ?)
                ON CONFLICT(id) DO UPDATE SET
                    heartbeat_ms = excluded.heartbeat_ms,
                    last_candle_ms = NULLIF(MAX(COALESCE(forward_health.last_candle_ms, 0),
                                              COALESCE(excluded.last_candle_ms, 0)), 0),
                    retry_until_ms = excluded.retry_until_ms
                WHERE excluded.heartbeat_ms >= forward_health.heartbeat_ms
                """,
                (now_ms, now_ms, last_candle_ms, retry_until_ms),
            )

    def health(self) -> dict | None:
        if not self.path.is_file():
            return None
        with closing(self._connect(read_only=True)) as connection:
            connection.execute("BEGIN")
            run = connection.execute("SELECT config_json, last_observed_ms FROM forward_run WHERE id = 1").fetchone()
            if run is None:
                return None
            config = _read_configuration(run["config_json"])
            return _health_report(
                connection, now_ms=time.time_ns() // 1_000_000, ends_ms=config.ends_ms,
                quote_ms=run["last_observed_ms"], has_position=_has_position(connection),
            )

    def last_signal_ms(self) -> int | None:
        with closing(self._connect(read_only=True)) as connection:
            row = connection.execute("SELECT last_signal_ms FROM forward_run WHERE id = 1").fetchone()
            return row["last_signal_ms"] if row is not None else None

    def record_unavailable_buy(
        self, signal_ms: int, observed_ms: int, *, score: float | None, expired: bool = False,
    ) -> None:
        """Record a known BUY without an executable quote, keeping the signal available for retries."""
        code = "signal_expired" if expired else "quote_missing"
        reason = "Jendela eksekusi sinyal BUY berakhir." if expired else "Kutipan bid/ask yang valid tidak tersedia."
        with closing(self._connect()) as connection, connection:
            connection.execute("BEGIN IMMEDIATE")
            row = connection.execute("SELECT config_json, last_signal_ms FROM forward_run WHERE id = 1").fetchone()
            if row is None:
                raise ValueError("Initialize the forward paper experiment first")
            config = _read_configuration(row["config_json"])
            if (
                not config.started_ms <= signal_ms <= observed_ms < config.ends_ms
                or (row["last_signal_ms"] is not None and signal_ms <= row["last_signal_ms"])
            ):
                return
            connection.executemany(
                _SAVE_BUY_DECISION,
                ((signal_ms, arm, observed_ms, score, config.cutoff, code, reason, None, None, None, None,
                  str(config.max_rise_bps), None, None) for arm in _ARMS),
            )

    def apply_market(
        self, market: MarketSnapshot, observed_ms: int, signal_ms: int | None = None,
        signal: str = "HOLD", score: float | None = None, *, candidate_rejection: str | None = None,
    ) -> None:
        if (
            type(observed_ms) is not int or not 0 < observed_ms < 2**63
            or not market.bid.is_finite() or not market.ask.is_finite() or not 0 < market.bid <= market.ask
            or any(size is not None and (not size.is_finite() or size < 0)
                   for size in (market.bid_quantity, market.ask_quantity))
            or signal not in ("BUY", "SELL", "HOLD")
            or score is not None and (not isfinite(score) or not 0 <= score <= 1)
            or candidate_rejection is not None and (signal != "BUY" or score is None or not candidate_rejection)
        ):
            raise ValueError("Forward paper requires valid timestamps, quote, signal and score")
        if market.quote_expires_ms is not None and observed_ms >= market.quote_expires_ms:
            return
        with closing(self._connect()) as connection, connection:
            connection.execute("BEGIN IMMEDIATE")
            run = connection.execute("SELECT * FROM forward_run WHERE id = 1").fetchone()
            if run is None:
                raise ValueError("Initialize the forward paper experiment first")
            config = _read_configuration(run["config_json"])
            if (
                not config.started_ms <= observed_ms < config.ends_ms
                or run["last_observed_ms"] is not None and observed_ms <= run["last_observed_ms"]
            ):
                return
            if (
                type(signal_ms) is not int or not config.started_ms <= signal_ms <= observed_ms
                or observed_ms - signal_ms > _MAX_SIGNAL_AGE_MS
                or run["last_signal_ms"] is not None and signal_ms <= run["last_signal_ms"]
            ):
                signal_ms, signal = None, "HOLD"
            entry_cost = None
            if signal == "BUY":
                entry_cost = estimate_entry_cost(
                    bid=market.bid, ask=market.ask, fee_rate=config.fee_rate, slippage=config.slippage,
                    max_rise_bps=config.max_rise_bps,
                )
            weekly_tracking = connection.execute(
                "SELECT 1 FROM forward_weekly_tracking WHERE id = 1 AND tracked_since_ms <= ?", (observed_ms,),
            ).fetchone()
            rows = connection.execute("SELECT arm, state_json FROM forward_portfolios").fetchall()
            for row in rows:
                arm = row["arm"]
                previous = _Portfolio(**_decode(row["state_json"], _PORTFOLIO_DECIMALS))
                state, fill, decision = _advance(
                    previous, config, market, arm, observed_ms, signal_ms, signal, score, entry_cost, candidate_rejection,
                )
                connection.execute("UPDATE forward_portfolios SET state_json = ? WHERE arm = ?", (_json(state), arm))
                if weekly_tracking is not None:
                    record_weekly_mark(
                        connection, observed_ms=observed_ms, arm=arm, prior_equity=previous.equity,
                        equity=state.equity, sold=state.sells > previous.sells,
                    )
                if decision is not None and entry_cost is not None:
                    connection.execute(
                        _SAVE_BUY_DECISION,
                        (signal_ms, arm, observed_ms, score, config.cutoff, decision.code, decision.reason,
                         str(market.bid), str(market.ask), str(entry_cost.spread_bps), str(entry_cost.required_rise_bps),
                         str(entry_cost.max_rise_bps), None if market.ask_quantity is None else str(market.ask_quantity),
                         None if decision.quantity is None else str(decision.quantity)),
                    )
                if fill is not None:
                    sale = connection.execute(
                        """
                        INSERT INTO forward_fills
                        (observed_ms, signal_ms, arm, side, bid, ask, price, quantity, fee, fee_asset, reason)
                        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """, fill,
                    )
                    if arm == "baseline" and fill[3] == "SELL":
                        connection.execute(
                            """
                            UPDATE forward_buy_decisions SET baseline_outcome_usdt = ?
                            WHERE arm = 'baseline' AND code = 'filled' AND baseline_outcome_usdt IS NULL
                                AND signal_ms = (
                                    SELECT CASE WHEN side = 'BUY' THEN signal_ms END FROM forward_fills
                                    WHERE arm = 'baseline' AND id < ? ORDER BY id DESC LIMIT 1
                                )
                            """,
                            (str(state.realized - previous.realized), sale.lastrowid),
                        )
            connection.execute(
                """
                UPDATE forward_run SET last_observed_ms = ?, last_signal_ms = COALESCE(?, last_signal_ms),
                    last_bid = ?, last_ask = ?, quote_samples = quote_samples + 1, signals = signals + ?,
                    unscored_buys = unscored_buys + ?
                WHERE id = 1
                """,
                (observed_ms, signal_ms, str(market.bid), str(market.ask), int(signal in ("BUY", "SELL")),
                 int(signal == "BUY" and score is None)),
            )

    def report(self) -> dict | None:
        if not self.path.is_file():
            return None
        with closing(self._connect(read_only=True)) as connection:
            connection.execute("BEGIN")
            run = connection.execute("SELECT * FROM forward_run WHERE id = 1").fetchone()
            if run is None:
                return None
            config = _read_configuration(run["config_json"])
            arms = {
                row["arm"]: _report_portfolio(_Portfolio(**_decode(row["state_json"], _PORTFOLIO_DECIMALS)))
                for row in connection.execute("SELECT arm, state_json FROM forward_portfolios")
            }
            fills = [dict(fill) for fill in connection.execute(
                """
                SELECT observed_ms, signal_ms, arm, side, bid, ask, price, quantity, fee, fee_asset, reason
                FROM forward_fills ORDER BY id DESC LIMIT 20
                """
            )]
            decisions, filtered_outcomes, buy_counts = _buy_report(connection)
            now_ms = time.time_ns() // 1_000_000
            health = _health_report(
                connection, now_ms=now_ms, ends_ms=config.ends_ms, quote_ms=run["last_observed_ms"],
                has_position=any(Decimal(arm["btc"]) > 0 for arm in arms.values()),
            )
            weekly = weekly_report(
                connection, experiment_start_ms=config.started_ms, experiment_end_ms=config.ends_ms,
                now_ms=now_ms, alert_path=self.path.with_name("forward-alerts.db"),
            ) if config.model is not None else None
        status = "ended" if now_ms >= config.ends_ms else (
            "running" if run["last_observed_ms"] is not None else "waiting"
        )
        return {
            "status": status, "started_ms": config.started_ms, "ends_ms": config.ends_ms,
            "model_generated_ms": config.model_generated_ms, "last_observed_ms": run["last_observed_ms"],
            "last_signal_ms": run["last_signal_ms"], "signals": run["signals"], "quote_samples": run["quote_samples"],
            "unscored_buys": run["unscored_buys"],
            "last_bid": run["last_bid"], "last_ask": run["last_ask"], "order_limit_usdt": str(config.order_limit),
            "arms": arms, "recent_fills": fills,
            "recent_buy_decisions": decisions, "filtered_outcomes": filtered_outcomes,
            "health": health, "weekly": weekly, **buy_counts,
        }
