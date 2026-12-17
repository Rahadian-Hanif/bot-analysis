"""Frozen scanner models. Only train shortlisted markets and keep source candles out of the live database."""

import asyncio
import json
import logging
import sqlite3
import zlib
from contextlib import closing
from pathlib import Path

from .adaptive_model import load_estimator, train
from .full_feed import Public, _ERRORS, _HOUR, endpoint
from .full_universe import Pair
from .horizon_model import decode_horizons, train_horizons
from .scanner_feed import MARKETS
from .scanner_strategy import Scanner
from .training_market import _parse_bar
from .training_strategy import BAR_MS


logger = logging.getLogger(__name__)
_BARS = 1000
_SCHEMA = """
CREATE TABLE IF NOT EXISTS frozen (id INTEGER PRIMARY KEY CHECK(id=1), cutoff_ms INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS models (
  market TEXT NOT NULL, kind INTEGER NOT NULL, data BLOB NOT NULL, PRIMARY KEY(market,kind)
);
CREATE TABLE IF NOT EXISTS candidate_models (
  market TEXT NOT NULL, kind INTEGER NOT NULL, data BLOB NOT NULL, PRIMARY KEY(market,kind)
);
CREATE TABLE IF NOT EXISTS horizon_models (
  market TEXT NOT NULL, kind INTEGER NOT NULL, cutoff_ms INTEGER NOT NULL, data BLOB NOT NULL,
  PRIMARY KEY(market,kind,cutoff_ms)
);
"""


def _save(db, name, kind, model):
    packed = zlib.compress(json.dumps(model, allow_nan=False, separators=(",", ":")).encode(), 3)
    sql = ("INSERT OR IGNORE INTO models VALUES(?,?,?)" if name in MARKETS
           else "INSERT OR IGNORE INTO candidate_models VALUES(?,?,?)")
    db.execute(sql, (name, kind, packed))


def freeze(directory: Path, before: int) -> int:
    """Copy the original eight frozen models once. A standalone install can train them instead."""
    with closing(sqlite3.connect(directory / "full-models.db")) as db, db:
        db.executescript("BEGIN IMMEDIATE;\n" + _SCHEMA)
        existing = db.execute("SELECT cutoff_ms FROM frozen WHERE id=1").fetchone()
        if existing:
            if not 0 < existing[0] <= before:
                raise ValueError("Invalid cached cutoff")
            return existing[0]
        cutoff = before // _HOUR * _HOUR
        source = directory / "market-scanner.db"
        if source.is_file():
            with closing(sqlite3.connect(source.resolve().as_uri() + "?mode=ro", uri=True)) as original:
                saved = original.execute("SELECT cutoff_ms,models FROM trial WHERE id=1").fetchone()
            if saved and 0 < saved[0] <= before:
                models = json.loads(saved[1])
                if set(models) != set(MARKETS) or any(m["cutoff_ms"] != saved[0] for m in models.values()):
                    raise ValueError("Inconsistent reference model set")
                cutoff = saved[0]
                for name, model in models.items():
                    _save(db, name, 1, model)
        db.execute("INSERT INTO frozen VALUES(1,?)", (cutoff,))
        return cutoff


def _read(path, pair):
    with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)) as db:
        sql = ("SELECT data FROM models WHERE market=? AND kind=?" if pair.market in MARKETS
               else "SELECT data FROM candidate_models WHERE market=? AND kind=?")
        row = db.execute(sql, (pair.market, pair.kind)).fetchone()
    return json.loads(zlib.decompress(row[0])) if row else None


async def _history(api: Public, pair: Pair, cutoff: int):
    # Never page through months of data on the same IP as live. Freeze one page per new symbol.
    response = await api.get(endpoint(pair, "klines"), symbol=pair.symbol, interval="5m",
                             limit=_BARS, endTime=cutoff - 1)
    rows = response.json()
    if not isinstance(rows, list) or len(rows) > _BARS:
        raise ValueError("Invalid history")
    bars = []
    for i, row in enumerate(rows):
        stamp = cutoff - (len(rows) - i) * BAR_MS
        if (not isinstance(row, list) or len(row) < 7 or row[0] != stamp
                or type(row[6]) is not int or row[6] != stamp + BAR_MS - 1):
            raise ValueError("Incomplete historical page")
        bars.append(_parse_bar(row[0], row[1:6], cutoff - _BARS * BAR_MS, cutoff))
    return bars


def _fit(path, pair, bars, cutoff):
    model = train(bars, cutoff)
    with closing(sqlite3.connect(path)) as db, db:
        _save(db, pair.market, pair.kind, model)
    return model


def load_horizons(path, pair, cutoff):
    with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)) as db:
        row = db.execute("SELECT data FROM horizon_models WHERE market=? AND kind=? AND cutoff_ms=?",
                         (pair.market, pair.kind, cutoff)).fetchone()
    return decode_horizons(json.loads(zlib.decompress(row[0])), cutoff) if row else None


def fit_horizons(path, pair, bars, cutoff):
    model = train_horizons(bars, cutoff)
    decode_horizons(model, cutoff)
    encoded = zlib.compress(json.dumps(model, allow_nan=False, separators=(",", ":")).encode(), 3)
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("INSERT OR IGNORE INTO horizon_models VALUES(?,?,?,?)",
                   (pair.market, pair.kind, cutoff, encoded))
    return load_horizons(path, pair, cutoff)


def _decode(model, cutoff):
    if model["cutoff_ms"] != cutoff:
        raise ValueError("Invalid model date")
    estimator = load_estimator(model) if model["status"] == "ready" else None
    return {k: v for k, v in model.items() if k != "estimator"}, estimator


class ModelBank:
    """Bound concurrent downloads and resident estimators independently of the listing count."""
    def __init__(self, directory: Path, cutoff: int, api: Public, scanner: Scanner):
        self.path = directory / "full-models.db"
        self.cutoff = cutoff
        self.api = api
        self.scanner = scanner
        self.active = {}
        self.pending = {}
        self.retry = {}
        self.lanes = asyncio.Lock()
        self.next_download = 0
        self.train_longer = False
        self.recent = {}

    async def longer(self, pair, bars):
        models = await asyncio.to_thread(fit_horizons, self.path, pair, bars, self.cutoff)
        # Allow the independent 180m experiment to reuse a recent training
        # page. Never write experimental data into the live model tables.
        self.recent[pair.market, pair.kind] = bars
        if len(self.recent) > 24:
            self.recent.pop(next(iter(self.recent)))
        return models

    async def _load(self, pair: Pair):
        model = await asyncio.to_thread(_read, self.path, pair)
        if model is None:
            async with self.lanes:
                loop = asyncio.get_running_loop()
                await asyncio.sleep(max(0, self.next_download - loop.time()))
                self.next_download = loop.time() + 9
                bars = await _history(self.api, pair, self.cutoff)
                model = await asyncio.to_thread(_fit, self.path, pair, bars, self.cutoff)
                if self.train_longer and model["status"] == "ready":
                    # Use the same pre-trial candles for new listings, without a second download.
                    await self.longer(pair, bars)
                logger.info("Trained %s from %d closed candles, %d samples", pair.market, len(bars), model["samples"])
        return await asyncio.to_thread(_decode, model, self.cutoff)

    def sync(self, pairs: dict[str, Pair], names: tuple[str, ...], now: int) -> None:
        desired = {n: pairs[n].kind for n in names if n in pairs and pairs[n].rules}
        for n, kind in list(self.active.items()):
            if desired.get(n) != kind:
                self.scanner.models.pop(n, None)
                self.scanner.estimators.pop(n, None)
                self.active.pop(n)
        for n, (kind, task) in list(self.pending.items()):
            if not task.done():
                if desired.get(n) != kind:
                    task.cancel()
                continue
            self.pending.pop(n)
            if task.cancelled():
                continue
            try:
                metadata, estimator = task.result()
            except (*_ERRORS, sqlite3.Error, zlib.error) as error:
                self.retry[n] = now + 120_000
                logger.warning("Training delayed for %s (%s)", n, type(error).__name__)
                continue
            if desired.get(n) == kind:
                self.active[n] = kind
                self.scanner.models[n] = metadata
                if estimator:
                    self.scanner.estimators[n] = estimator
        for n, kind in desired.items():
            if n not in self.active and n not in self.pending and now >= self.retry.get(n, 0):
                self.pending[n] = (kind, asyncio.create_task(self._load(pairs[n])))
