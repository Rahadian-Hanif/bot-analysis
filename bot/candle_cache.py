"""Restartable five-minute scanner history. No quotes, signals or account data."""

import json
import sqlite3
import zlib
from contextlib import closing
from decimal import Decimal
from pathlib import Path

from .full_universe import Pair
from .market import Candle
from .scanner_activity import ActivityCandle
from .training_strategy import BAR_MS


_SIZE = 100
_SPAN = _SIZE * BAR_MS
_SCHEMA = """
CREATE TABLE IF NOT EXISTS windows (
    market TEXT NOT NULL, kind INTEGER NOT NULL, symbol TEXT NOT NULL,
    end_ms INTEGER NOT NULL, payload BLOB NOT NULL,
    PRIMARY KEY(market, kind, symbol)
)
"""


def _boundary(end: int) -> bool:
    return type(end) is int and end > _SPAN and end % BAR_MS == 0


def _valid(bars: list[Candle], end: int) -> bool:
    if len(bars) != _SIZE or not _boundary(end):
        return False
    for i, bar in enumerate(bars):
        start = end - _SPAN + i * BAR_MS
        if (not isinstance(bar, Candle) or type(bar.open_time) is not int or type(bar.close_time) is not int
                or bar.open_time != start or bar.close_time != start + BAR_MS - 1
                or not isinstance(bar.close, Decimal) or not bar.close.is_finite() or bar.close <= 0):
            return False
        if isinstance(bar, ActivityCandle):
            if not all(isinstance(x, Decimal) and x.is_finite() for x in (bar.high, bar.low, bar.quote_volume)):
                return False
            if not (0 < bar.low <= bar.close <= bar.high and bar.quote_volume >= 0):
                return False
    return True


def _pack(pair: Pair, bars: list[Candle]) -> bytes:
    # Include the identity inside the checksummed stream so a misplaced row cannot
    # lend another market its history. Preserve Decimal precision and missing activity.
    rows = []
    for bar in bars:
        row = [bar.open_time, bar.close_time, str(bar.close)]
        if isinstance(bar, ActivityCandle):
            row.extend((str(bar.high), str(bar.low), str(bar.quote_volume)))
        rows.append(row)
    return zlib.compress(json.dumps([pair.market, pair.kind, pair.symbol, rows], separators=(",", ":")).encode(), 3)


def _unpack(pair: Pair, end: int, payload: bytes) -> list[Candle] | None:
    try:
        market, kind, symbol, rows = json.loads(zlib.decompress(payload))
        if (type(kind) is not int or (market, kind, symbol) != (pair.market, pair.kind, pair.symbol)
                or not isinstance(rows, list) or len(rows) != _SIZE):
            return None
        bars = []
        for row in rows:
            if (not isinstance(row, list) or len(row) not in (3, 6)
                    or not all(isinstance(x, str) for x in row[2:])):
                return None
            cls = ActivityCandle if len(row) == 6 else Candle
            bars.append(cls(row[0], row[1], *map(Decimal, row[2:])))
        return bars if _valid(bars, end) else None
    except (ArithmeticError, TypeError, ValueError, RecursionError, zlib.error):
        # A damaged window is a cache miss. Other pairs can still be restored.
        return None


class CandleCache:
    def __init__(self, directory: Path):
        self.path = directory / "scanner-candles.db"

    def restore(self, pairs: list[Pair], end: int) -> dict[str, list[Candle]]:
        """Return intact overlapping windows. The feed must still merge through end - 1."""
        if not pairs or not _boundary(end) or not self.path.is_file():
            return {}
        restored = {}
        uri = self.path.resolve().as_uri() + "?mode=ro"
        with closing(sqlite3.connect(uri, uri=True, timeout=0.25)) as db:
            db.execute("BEGIN")
            for pair in pairs:
                if type(pair.kind) is not int or pair.kind not in (1, 3):
                    continue
                row = db.execute("""
                    SELECT end_ms,payload FROM windows
                    WHERE market=? AND kind=? AND symbol=? AND end_ms>? AND end_ms<=?
                """, (pair.market, pair.kind, pair.symbol, end - _SPAN, end)).fetchone()
                if row and (bars := _unpack(pair, *row)):
                    restored[pair.market] = bars
        return restored

    def save(self, entries: list[tuple[Pair, list[Candle]]], end: int) -> int:
        """Atomically save only complete current windows and age out non-overlapping history."""
        if not _boundary(end):
            raise ValueError("Expected a closed five-minute boundary.")
        records = [
            (pair.market, pair.kind, pair.symbol, end, _pack(pair, bars))
            for pair, bars in entries
            if type(pair.kind) is int and pair.kind in (1, 3) and _valid(bars, end)
        ]
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with closing(sqlite3.connect(self.path, timeout=0.25)) as db, db:
            db.execute("BEGIN IMMEDIATE")
            db.execute(_SCHEMA)
            db.execute("DELETE FROM windows WHERE end_ms<=?", (end - _SPAN,))
            db.executemany("""
                INSERT INTO windows VALUES(?,?,?,?,?)
                ON CONFLICT(market,kind,symbol) DO UPDATE SET end_ms=excluded.end_ms, payload=excluded.payload
                WHERE excluded.end_ms > windows.end_ms
                   OR (excluded.end_ms = windows.end_ms AND excluded.payload != windows.payload)
            """, records)
            return db.execute("SELECT COUNT(DISTINCT market) FROM windows WHERE end_ms<=?", (end,)).fetchone()[0]
