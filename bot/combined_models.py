"""Frozen 3h/4h data for the combined spot strategy, separate from simulation wallets."""

import json
import sqlite3
from contextlib import closing

from .horizon_model import decode_horizons, train_horizons
from .training_strategy import BAR_MS


DURATIONS = (180, 240)
FILENAME = "combined-models.db"
_SCHEMA = """
CREATE TABLE IF NOT EXISTS models (
  market TEXT NOT NULL, kind INTEGER NOT NULL, cutoff_ms INTEGER NOT NULL,
  payload TEXT NOT NULL, PRIMARY KEY(market,kind,cutoff_ms)
)
"""


def load_models(path, keys, cutoff):
    if not keys or not path.is_file():
        return {}
    models = {}
    with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=.25)) as db:
        for name, kind in keys:
            row = db.execute("SELECT payload FROM models WHERE market=? AND kind=? AND cutoff_ms=?",
                             (name, kind, cutoff)).fetchone()
            if not row:
                continue
            data = json.loads(row[0])
            if (data["market"], data["kind"]) != (name, kind):
                raise ValueError("Frozen model identity mismatch")
            models[name, kind] = decode_horizons(data, cutoff, horizons=DURATIONS)
    return models


def save_models(path, pair, bars, cutoff):
    if len(bars) > 2000 or not bars or bars[-1].open_ms + BAR_MS != cutoff:
        raise ValueError("Invalid combined training window")
    data = train_horizons(bars, cutoff, horizons=DURATIONS)
    data.update(market=pair.market, kind=pair.kind)
    decode_horizons(data, cutoff, horizons=DURATIONS)
    with closing(sqlite3.connect(path, timeout=1)) as db, db:
        db.execute(_SCHEMA)
        db.execute("INSERT OR IGNORE INTO models VALUES(?,?,?,?)",
                   (pair.market, pair.kind, cutoff, json.dumps(data, allow_nan=False)))
    key = pair.market, pair.kind
    return load_models(path, [key], cutoff)[key]
