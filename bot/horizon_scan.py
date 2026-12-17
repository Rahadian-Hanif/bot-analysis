"""Independent multi-horizon paper comparison sharing the public scanner's feed."""

import asyncio
import logging
import sqlite3
import zlib

from .full_feed import _ERRORS
from .full_models import _history, fit_horizons, load_horizons
from .horizon_paper import HorizonPaper
from .horizon_rules import opportunity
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
        self.bank = bank
        self.bank.train_longer = True
        self.models = {}
        self.retry = {}
        self.job = None

    async def _backfill(self, pair):
        # Reuse the rate-limited public client. Never block scanner observations
        # while older listings without cached long horizons are being upgraded.
        bars = await _history(self.bank.api, pair, self.bank.cutoff)
        return await asyncio.to_thread(fit_horizons, self.bank.path, pair, bars, self.bank.cutoff)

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
        extra = await self.sync(feed.pairs, names, now)
        rows = await asyncio.to_thread(ranked, self.bank.scanner, extra, names, books, candles, now)
        stats = dict(coverage, shortlisted=len(names), ready=sum(r["status"] == "ready" for r in rows),
                     horizon_ready=sum(len(m) == 3 for m in extra.values()))
        return await asyncio.to_thread(self.paper.observe, feed.config, now, books, candles, rows, baseline, stats)
