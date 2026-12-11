import sqlite3
from contextlib import closing
from dataclasses import dataclass
from decimal import Decimal
from pathlib import Path


_STATE_SCHEMA = """
CREATE TABLE IF NOT EXISTS paper_state (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    symbol TEXT NOT NULL,
    interval TEXT NOT NULL,
    cash TEXT NOT NULL,
    quantity TEXT NOT NULL,
    entry_cost TEXT NOT NULL,
    last_candle_open INTEGER,
    day TEXT,
    day_start_equity TEXT
)
"""

_DECISIONS_SCHEMA = """
CREATE TABLE IF NOT EXISTS decisions (
    candle_open INTEGER PRIMARY KEY,
    candle_close INTEGER NOT NULL CHECK (candle_close >= candle_open),
    price TEXT NOT NULL,
    signal TEXT NOT NULL,
    action TEXT NOT NULL,
    reason TEXT NOT NULL,
    equity TEXT NOT NULL,
    fill_price TEXT,
    fill_quantity TEXT,
    fee TEXT,
    fast_ma_value TEXT,
    slow_ma_value TEXT
)
"""

_MA_COLUMNS = ("fast_ma_value", "slow_ma_value")

_SELECT_STATE = """
SELECT symbol, interval, cash, quantity, entry_cost,
       last_candle_open, day, day_start_equity
FROM paper_state WHERE id = 1
"""

_SELECT_DECISIONS = """
SELECT *
FROM decisions ORDER BY candle_open DESC LIMIT ?
"""


@dataclass(frozen=True)
class PaperState:
    cash: Decimal
    quantity: Decimal
    entry_cost: Decimal
    last_candle_open: int | None
    day: str | None
    day_start_equity: Decimal | None


def _connect(path: str, *, read_only: bool = False) -> sqlite3.Connection:
    target = Path(path).resolve().as_uri() + "?mode=ro" if read_only else path
    connection = sqlite3.connect(target, uri=read_only, timeout=5)
    connection.row_factory = sqlite3.Row
    return connection


def _select_state(connection: sqlite3.Connection) -> sqlite3.Row:
    row = connection.execute(_SELECT_STATE).fetchone()
    if row is None:
        raise sqlite3.DatabaseError("Paper trading state is missing")
    return row


def _decimal_text(value: Decimal | None) -> str | None:
    return None if value is None else str(value)


def _decision_dict(row: sqlite3.Row) -> dict:
    decision = dict(row)
    # The API can open an existing database while the worker is still starting.
    for column in _MA_COLUMNS:
        decision.setdefault(column, None)
    return decision


def initialize(path: str, initial_cash: Decimal, symbol: str, interval: str) -> None:
    Path(path).parent.mkdir(parents=True, exist_ok=True)
    with closing(_connect(path)) as connection:
        connection.execute("PRAGMA journal_mode = WAL")
        with connection:
            connection.execute("BEGIN IMMEDIATE")
            connection.execute(_STATE_SCHEMA)
            connection.execute(_DECISIONS_SCHEMA)
            connection.execute(
                """
                INSERT INTO paper_state (id, symbol, interval, cash, quantity, entry_cost)
                VALUES (1, ?, ?, ?, '0', '0') ON CONFLICT (id) DO NOTHING
                """,
                (symbol, interval, str(initial_cash)),
            )
            row = _select_state(connection)
            if (row["symbol"], row["interval"]) != (symbol, interval):
                raise ValueError(
                    f"Database belongs to {row['symbol']} at {row['interval']}. "
                    "Use a separate database for a different symbol or interval."
                )
            columns = {row["name"] for row in connection.execute("PRAGMA table_info(decisions)")}
            for column in _MA_COLUMNS:
                if column not in columns:
                    connection.execute(f"ALTER TABLE decisions ADD COLUMN {column} TEXT")


def load_state(path: str) -> PaperState:
    with closing(_connect(path, read_only=True)) as connection:
        row = _select_state(connection)
    day_start_equity = row["day_start_equity"]
    return PaperState(
        cash=Decimal(row["cash"]),
        quantity=Decimal(row["quantity"]),
        entry_cost=Decimal(row["entry_cost"]),
        last_candle_open=row["last_candle_open"],
        day=row["day"],
        day_start_equity=Decimal(day_start_equity) if day_start_equity is not None else None,
    )


def record_decision(
    path: str,
    expected_last_candle: int | None,
    state: PaperState,
    *,
    candle_close: int,
    price: Decimal,
    signal: str,
    action: str,
    reason: str,
    equity: Decimal,
    fill_price: Decimal | None,
    fill_quantity: Decimal | None,
    fee: Decimal | None,
    fast_ma_value: Decimal | None = None,
    slow_ma_value: Decimal | None = None,
) -> bool:
    candle_open = state.last_candle_open
    if candle_open is None:
        raise ValueError("A decision requires a candle open timestamp")

    with closing(_connect(path)) as connection, connection:
        updated = connection.execute(
            """
            UPDATE paper_state
            SET cash = ?, quantity = ?, entry_cost = ?, last_candle_open = ?,
                day = ?, day_start_equity = ?
            WHERE id = 1 AND last_candle_open IS ?
                AND (last_candle_open IS NULL OR last_candle_open < ?)
            """,
            (
                str(state.cash),
                str(state.quantity),
                str(state.entry_cost),
                candle_open,
                state.day,
                _decimal_text(state.day_start_equity),
                expected_last_candle,
                candle_open,
            ),
        )
        if updated.rowcount != 1:
            return False

        connection.execute(
            """
            INSERT INTO decisions (candle_open, candle_close, price, signal, action,
                                   reason, equity, fill_price, fill_quantity, fee,
                                   fast_ma_value, slow_ma_value)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                candle_open,
                candle_close,
                str(price),
                signal,
                action,
                reason,
                str(equity),
                _decimal_text(fill_price),
                _decimal_text(fill_quantity),
                _decimal_text(fee),
                _decimal_text(fast_ma_value),
                _decimal_text(slow_ma_value),
            ),
        )
    return True


def read_status(path: str) -> dict:
    with closing(_connect(path, read_only=True)) as connection, connection:
        connection.execute("BEGIN")
        state = dict(_select_state(connection))
        latest = connection.execute(_SELECT_DECISIONS, (1,)).fetchone()
    state["latest_decision"] = _decision_dict(latest) if latest is not None else None
    return state


def read_decisions(path: str, limit: int) -> list[dict]:
    if limit < 0:
        raise ValueError("Decision limit must be non-negative")
    with closing(_connect(path, read_only=True)) as connection:
        return [_decision_dict(row) for row in connection.execute(_SELECT_DECISIONS, (limit,))]


def read_new_decisions(path: str, after_candle_open: int | None, limit: int = 200) -> list[dict]:
    if limit < 0:
        raise ValueError("Decision limit must be non-negative")
    after = -1 if after_candle_open is None else after_candle_open
    with closing(_connect(path, read_only=True)) as connection:
        rows = connection.execute(
            "SELECT * FROM decisions WHERE candle_open > ? ORDER BY candle_open LIMIT ?",
            (after, limit),
        )
        return [_decision_dict(row) for row in rows]
