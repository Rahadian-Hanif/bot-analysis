"""Publish one combined ranking. Only the live worker can turn it into an order."""

import asyncio
import json
import logging
import sqlite3
from contextlib import closing
from decimal import Decimal

from . import combined_models, continuation, exit_learning, momentum_priority
from .combined_strategy import evaluate
from .horizon_rules import safe_size
from .paper180_bank import PaperBank, save_model
from .scalping_paper import _expected_close
from .scanner_readiness import Readiness
from .scanner_strategy import _rank
from .surge_priority import SurgePriority


logger = logging.getLogger(__name__)
_FILE = "combined-signals.db"
_SCHEMA = """
CREATE TABLE IF NOT EXISTS snapshot (
    id INTEGER PRIMARY KEY CHECK(id=1), observed_ms INTEGER NOT NULL, payload TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS signals (
    signal_ms INTEGER NOT NULL, market TEXT NOT NULL, payload TEXT NOT NULL,
    PRIMARY KEY(signal_ms, market)
);
"""
_FIELDS = ("market", "signal_ms", "trigger", "reason", "admitted", "dynamic_trend",
           "horizon_minutes", "estimated_net_usdt", "wins", "median_net_usdt", "exit_trained", "continuation",
           "adaptive_cost", "required_rise_bps", "allowed_bps")


def _encode(value):
    return json.dumps(value, allow_nan=False, separators=(",", ":"))


def publish(directory, config, now, rows, coverage):
    # A historical decision is never a candidate. Only an unexpired row in
    # the *latest* atomic snapshot can be selected by the worker.
    report = dict(mode="combined", started_ms=config.started_ms, ends_ms=config.ends_ms,
                  last_observed_ms=now, coverage=coverage, markets=rows)
    with closing(sqlite3.connect(directory / _FILE, timeout=1)) as db, db:
        db.executescript("BEGIN IMMEDIATE;\n" + _SCHEMA)
        last = db.execute("SELECT observed_ms FROM snapshot WHERE id=1").fetchone()
        if last and now <= last[0]:
            return
        db.execute("""INSERT INTO snapshot VALUES(1,?,?) ON CONFLICT(id)
                      DO UPDATE SET observed_ms=excluded.observed_ms,payload=excluded.payload""",
                   (now, _encode(report)))
        for row in rows:
            if (row.get("signal") != "BUY" or row.get("signal_ms") != _expected_close(now, "5m")
                    or not 0 < now - row["signal_ms"] <= 60_000):
                continue
            event = dict(observed_ms=now, **{k: row.get(k) for k in _FIELDS})
            # Preserve a passing decision even if volume later disappears.
            db.execute("""INSERT INTO signals VALUES(?,?,?) ON CONFLICT(signal_ms,market)
                          DO UPDATE SET payload=excluded.payload WHERE ?""",
                       (row["signal_ms"], row["market"], _encode(event), bool(event["admitted"])))


def read_report(directory, now, *, history=False):
    path = directory / _FILE
    if not path.is_file():
        return None
    with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=.5)) as db:
        db.execute("BEGIN")
        row = db.execute("SELECT payload FROM snapshot WHERE id=1").fetchone()
        if not row:
            return None
        data = json.loads(row[0])
        if history:
            data["last_decisions"] = [json.loads(r[0]) for r in db.execute(
                "SELECT payload FROM signals ORDER BY signal_ms DESC,market LIMIT 20"
            )]
    if data.get("mode") != "combined":
        return None
    stats = data["coverage"]
    if now >= data["ends_ms"]:
        status = "finished"
    elif not 0 <= now - data["last_observed_ms"] <= 25_000:
        status = "stale"
    elif (stats.get("reason") or not stats.get("ready") or stats["long_ready"] < stats["shortlisted"]
          or stats.get("exit_ready", 0) < stats["shortlisted"]):
        status = "partial"
    else:
        status = "running"
    return dict(data, status=status)


class CombinedBank(PaperBank):
    """Reuse one rate-limited download job for both research and live forecasts."""

    def __init__(self, directory, bank):
        super().__init__(directory, bank)
        self.paper_path = self.path
        self.path = directory / combined_models.FILENAME

    def _read(self, missing):
        models = combined_models.load_models(self.path, missing, self.bank.cutoff)
        paths = exit_learning.load_paths(self.path.parent, missing, self.bank.cutoff)
        return {key: (value, paths[key]) for key, value in models.items() if key in paths}

    def _active(self):
        return ({name: value for (name, _), (value, _) in self.models.items()},
                {name: model for (name, _), (_, model) in self.models.items() if model is not None})

    async def _train(self, pair):
        bars = await self.history(pair)
        trained = await asyncio.to_thread(exit_learning.save_paths, self.path.parent, pair, bars, self.bank.cutoff)
        models = await asyncio.to_thread(combined_models.save_models, self.path, pair, bars, self.bank.cutoff)
        await asyncio.to_thread(save_model, self.paper_path, pair, bars, self.bank.cutoff)
        return models, trained


def rank(scanner, extra, long_models, names, pairs, books, candles, now, *, paths, learner=None):
    fresh, rows = scanner.scan(books, candles, now, markets=tuple(n for n in names if n in scanner.models))
    for row in rows:
        name = row["market"]
        row.update(admitted=False, kind=pairs[name].kind)
        if row["status"] != "ready":
            continue
        try:
            models = {**extra.get(name, {}), **long_models.get(name, {})}
            result = evaluate(scanner.models[name], scanner.estimators[name], models, candles[name],
                              scanner.config, fresh[name], market=name, now=now, exit_models=paths.get(name, {}),
                              continuation_model=learner)
            row.update(result)
            if result["signal"] == "BUY" and not result["admitted"]:
                limit = Decimal(result["order_limit_usdt"])
                row["quantity"] = str(safe_size(fresh[name], limit, scanner.config.stop_loss))
        except (ArithmeticError, ValueError, KeyError, TypeError):
            row.update(admitted=False, status="invalid", reason="Model atau data strategi tidak valid.")
    return sorted(rows, key=_rank)


class CombinedScan:
    def __init__(self, directory, bank):
        self.directory = directory
        self.bank = bank
        self.models = CombinedBank(directory, bank)
        self.readiness = Readiness()
        self.surge = SurgePriority()
        self.learner = continuation.Learner()

    async def observe(self, feed, now, names, books, candles, extra, coverage):
        scanner = self.bank.scanner
        active = [name for name in names if name in scanner.estimators]
        long_models, paths = await self.models.sync(feed.pairs, active, now)
        learner = await asyncio.to_thread(self.learner.current, feed.config, now) if continuation.enabled() else None
        rows = await asyncio.to_thread(rank, scanner, extra, long_models, names, feed.pairs, books, candles, now,
                                       paths=paths, learner=learner)
        rows, priority = await asyncio.to_thread(momentum_priority.prioritize, rows, candles, feed.config, now)
        rows, surge = await asyncio.to_thread(self.surge.prioritize, rows, candles, feed.config, now)
        readiness = self.readiness.measure(feed, names, rows, scanner.estimators, extra, books, candles, now)
        stats = dict(coverage, shortlisted=len(names), exit_ready=len(paths), momentum=priority, surge=surge,
                     ready=sum(r["status"] == "ready" and r["market"] in paths for r in rows),
                     horizon_ready=len(names) - readiness["missing_horizons"], readiness=readiness,
                     model180_ready=sum(180 in m for m in long_models.values()),
                     model240_ready=sum(240 in m for m in long_models.values()),
                     long_ready=sum(len(m) == 2 and len(extra.get(n, {})) == 3 for n, m in long_models.items()))
        await asyncio.to_thread(publish, self.directory, feed.config, now, rows, stats)
        if getattr(feed, "radar", False):
            # Optional diagnostics run after the executable snapshot. The
            # worker reads only the independently validated combined rows.
            from . import market_radar

            try:
                report = market_radar.snapshot(feed, now, rows)
                if report:
                    feed.radar_focus = [r["market"] for r in report["signals"]
                                        if any(f != "volume" for f in r["flags"])]
                    await asyncio.to_thread(market_radar.publish, self.directory, report)
                    if continuation.enabled():
                        from . import continuation_report

                        view = continuation_report.snapshot(feed, now, report, rows, books, learner)
                        await asyncio.to_thread(continuation_report.publish, self.directory, view)
                        from . import early_momentum, early_report

                        if early_momentum.enabled():
                            early = early_report.snapshot(feed, now, report, rows, books, learner, coverage)
                            await asyncio.to_thread(continuation_report.publish, self.directory, early,
                                                    early_report.FILE)
            except (OSError, ValueError, ArithmeticError, KeyError, TypeError) as error:
                logger.warning("Market radar publication delayed (%s)", type(error).__name__)
        await asyncio.to_thread(self.surge.record, self.directory, feed.config.started_ms, now, surge)
