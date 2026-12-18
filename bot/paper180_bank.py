"""Independent paper models. Only one background download on the shared rate limiter."""

import asyncio
import json
import logging
import sqlite3
from contextlib import closing

from .full_feed import _ERRORS
from .full_models import _BARS, _history
from .paper180 import decode_180, train_180


logger = logging.getLogger(__name__)
_SCHEMA = """
CREATE TABLE IF NOT EXISTS forecast (
    market TEXT NOT NULL, kind INTEGER NOT NULL, cutoff_ms INTEGER NOT NULL, payload TEXT NOT NULL,
    PRIMARY KEY(market, kind, cutoff_ms)
)
"""


def save_model(path, pair, bars, cutoff):
    payload = train_180(bars, cutoff)
    decode_180(payload, cutoff)
    with closing(sqlite3.connect(path, timeout=1)) as db, db:
        db.execute(_SCHEMA)
        db.execute("INSERT OR IGNORE INTO forecast VALUES(?,?,?,?)",
                   (pair.market, pair.kind, cutoff, json.dumps(payload, allow_nan=False)))
    return read_models(path, [(pair.market, pair.kind)], cutoff)[pair.market, pair.kind]


def read_models(path, keys, cutoff):
    found = {}
    if not keys or not path.is_file():
        return found
    with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=.25)) as db:
        for name, kind in keys:
            row = db.execute("SELECT payload FROM forecast WHERE market=? AND kind=? AND cutoff_ms=?",
                             (name, kind, cutoff)).fetchone()
            if row:
                try:
                    found[name, kind] = decode_180(json.loads(row[0]), cutoff)
                except (ValueError, ArithmeticError, TypeError, KeyError):
                    logger.warning("Invalid paper 180m model for %s", name)
                    found[name, kind] = {}
    return found


class PaperBank:
    def __init__(self, directory, bank):
        self.path = directory / "paper-180-models.db"
        self.bank = bank
        self.job = None
        self.models = {}
        self.retry = {}
        self.next_start = 0

    async def history(self, pair):
        # A single 1,000-bar page yields only 25 disjoint labels. Use up to
        # 2,000 bars so the nearest 25 can be chosen from a larger population.
        bars = self.bank.recent.get((pair.market, pair.kind))
        if bars is None:
            bars = await _history(self.bank.api, pair, self.bank.cutoff)
        if len(bars) == _BARS:
            older = await _history(self.bank.api, pair, bars[0].open_ms)
            bars = older + bars
        return bars

    async def _train(self, pair):
        bars = await self.history(pair)
        return await asyncio.to_thread(save_model, self.path, pair, bars, self.bank.cutoff)

    def _read(self, missing):
        return read_models(self.path, missing, self.bank.cutoff)

    async def sync(self, pairs, names, now, *, train=True):
        if self.job and self.job[1].done():
            key, task = self.job
            self.job = None
            try:
                self.models[key] = task.result()
            except (*_ERRORS, sqlite3.Error) as error:
                self.retry[key] = now + 600_000
                logger.warning("Paper 180m training delayed for %s (%s)", key[0], type(error).__name__)
        desired = {(n, pairs[n].kind): pairs[n] for n in names}
        self.models = {k: v for k, v in self.models.items() if k in desired}
        missing = [k for k in desired if k not in self.models and self.retry.get(k, 0) <= now]
        if missing:
            self.models.update(await asyncio.to_thread(self._read, missing))
        # Prefer idle capacity, but don't starve the trial indefinitely when
        # listings rotate constantly. All requests still obey Public.get.
        idle = not self.bank.api.pace.locked()
        if train and not self.job and now >= self.next_start and (idle or now - self.next_start >= 300_000):
            for key in missing:
                if key not in self.models:
                    self.job = key, asyncio.create_task(self._train(desired[key]))
                    self.next_start = now + 300_000
                    break
        return self._active()

    def _active(self):
        return {n: models for (n, _), models in self.models.items() if 180 in models}
