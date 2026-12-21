"""Independent multi-horizon paper comparison sharing the public scanner's feed."""

import asyncio
import logging
import sqlite3
import zlib

from .combined_scan import CombinedScan
from .combined_strategy import enabled as combined_enabled
from .full_feed import _ERRORS
from .full_models import _history, load_horizons
from .horizon_paper import HorizonPaper
from .horizon_rules import opportunity
from .paper180 import Paper180, rank_180
from .paper180_bank import PaperBank
from .scanner_readiness import Readiness
from .scanner_strategy import _rank


logger = logging.getLogger(__name__)


def ranked(scanner, extra, names, books, candles, now):
    names = tuple(name for name in names if name in scanner.models)
    fresh, rows = scanner.scan(books, candles, now, markets=names)
    for row in rows:
        name = row["market"]
        if row["status"] != "ready" or row["signal"] != "BUY":
            continue
        try:
            decision = opportunity(scanner.models[name], scanner.estimators[name], extra.get(name),
                                   candles[name], scanner.config, fresh[name])
            row.update(decision)
        except (ArithmeticError, ValueError, KeyError):
            row.update(admitted=False, reason="Model atau data horizon belum valid.")
    return sorted(rows, key=_rank)


class HorizonScan:
    def __init__(self, directory, bank):
        self.paper = HorizonPaper(directory)
        self.trial = Paper180(directory)
        self.experimental = PaperBank(directory, bank)
        self.combined = CombinedScan(directory, bank) if combined_enabled() else None
        self.readiness = Readiness()
        self.bank = bank
        self.bank.train_longer = True
        self.models = {}
        self.retry = {}
        self.job = None

    async def _backfill(self, pair):
        # Reuse the rate-limited public client. Never block scanner observations
        # while older listings without cached long horizons are being upgraded.
        bars = await _history(self.bank.api, pair, self.bank.cutoff)
        return await self.bank.longer(pair, bars)

    def required(self):
        required = self.paper.required()
        try:
            return required | self.trial.required()
        except (sqlite3.Error, OSError, ValueError, KeyError):
            logger.warning("Paper 180m holdings unavailable")
            return required

    async def sync(self, pairs, selected, now):
        if self.job and self.job[1].done():
            key, task = self.job
            self.job = None
            try:
                self.models[key] = task.result()
            except (*_ERRORS, zlib.error, sqlite3.Error) as exc:
                self.retry[key] = now + 180_000
                logger.warning("Horizon model delayed for %s (%s)", key[0], type(exc).__name__)
        desired = {(name, pairs[name].kind): pairs[name] for name in selected
                   if name in pairs and self.bank.active.get(name) == pairs[name].kind
                   and name in self.bank.scanner.estimators}
        self.models = {key: model for key, model in self.models.items() if key in desired}
        for key, pair in desired.items():
            if key in self.models or self.retry.get(key, 0) > now:
                continue
            try:
                models = await asyncio.to_thread(load_horizons, self.bank.path, pair, self.bank.cutoff)
            except (*_ERRORS, zlib.error, sqlite3.Error) as exc:
                self.retry[key] = now + 180_000
                logger.warning("Horizon data unavailable for %s (%s)", key[0], type(exc).__name__)
                continue
            if models is not None:
                self.models[key] = models
            elif self.job is None:
                self.job = (key, asyncio.create_task(self._backfill(pair)))
        return {k[0]: models for k, models in self.models.items()}

    async def observe(self, feed, now, books, candles, baseline, coverage):
        names = feed.dynamic_selected if not coverage.get("reason") else []
        active = names
        if self.combined and not coverage.get("reason"):
            active = list(dict.fromkeys([*names, *feed.focus, *feed.crossovers, *feed.breakouts]))
        extra = await self.sync(feed.pairs, [*active, *feed.standby], now)
        if self.combined:
            try:
                live_coverage = dict(coverage, crossover=feed.crossover_stats)
                await self.combined.observe(feed, now, active, books, candles, extra, live_coverage)
            except (*_ERRORS, sqlite3.Error, KeyError, TypeError) as error:
                logger.warning("Combined scanner delayed (%s)", type(error).__name__)
        rows = await asyncio.to_thread(ranked, self.bank.scanner, extra, names, books, candles, now)
        readiness = self.readiness.measure(feed, names, rows, self.bank.scanner.estimators, extra,
                                           books, candles, now)
        stats = dict(coverage, shortlisted=len(names), ready=sum(r["status"] == "ready" for r in rows),
                     horizon_ready=len(names) - readiness["missing_horizons"], readiness=readiness)
        # Publish the original signal first. Experimental rows and trades stay
        # in an independent database that the live worker never reads.
        deadline = await asyncio.to_thread(self.paper.observe, feed.config, now, books, candles, rows, baseline, stats)
        try:
            eligible = [n for n in names if n in extra and len(extra[n]) == 3]
            models = await self.experimental.sync(feed.pairs, eligible, now, train=not self.combined)
            candidate = await asyncio.to_thread(rank_180, rows, models, candles, feed.config, books, now=now)
            other = await asyncio.to_thread(self.trial.observe, feed.config, now, books, candles, candidate, rows,
                                            dict(stats, model180_ready=len(models)))
            if other and (not deadline or other < deadline):
                deadline = other
        except (*_ERRORS, sqlite3.Error, KeyError, TypeError) as error:
            logger.warning("Paper 180m observation delayed (%s)", type(error).__name__)
        return deadline
