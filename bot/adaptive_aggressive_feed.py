"""Full USDT universe for the independent paper observer, without scanner writes."""

import asyncio
import logging
import sqlite3
from contextlib import closing
from decimal import Decimal

from . import adaptive_aggressive_model as model, combined_strategy, multi_signals
from .buy_diagnostics import database
from .candle_cache import CandleCache
from .full_feed import Feed
from .quote_paper import _now_ms
from .training_strategy import BAR_MS


logger = logging.getLogger(__name__)
_ERRORS = (sqlite3.Error, OSError, ValueError, KeyError, ArithmeticError, TypeError)


def _learn(config, signal):
    """Reject delayed diagnostics or a different trading cost regime."""
    with closing(sqlite3.connect(database().resolve().as_uri() + "?mode=ro", uri=True, timeout=.3)) as db:
        db.execute("PRAGMA temp_store=MEMORY")
        db.execute("PRAGMA query_only=ON")
        row = db.execute("SELECT period,ends,observed,fee,slip FROM monitor WHERE id=1").fetchone()
        now = _now_ms()
        if (not row or not row[0] <= now < signal < row[1] or not 0 <= now - row[2] <= 45_000
                or Decimal(row[3]) != config.fee_rate or Decimal(row[4]) != config.slippage):
            return None
        return model.train(db, row[0], signal, as_of=now)


def _control(directory, now):
    # Never open a paper or trading store for writing. Combined mode reads
    # the live scanner's public verdict and its matching full-market snapshot.
    if not combined_strategy.enabled() or not multi_signals.enabled():
        return None
    return multi_signals.opportunity_report(directory, now)


def _restore(cache, pairs, end):
    restored = {}
    # Release the read lock between small groups while the scanner is saving.
    for offset in range(0, len(pairs), 16):
        restored.update(cache.restore(pairs[offset:offset + 16], end))
    return restored


class PaperFeed:
    def __init__(self, api, config, directory):
        self.directory = directory
        self.cache = CandleCache(directory)
        # Keep cache=None on the feed: only the research scanner owns the cache.
        self.feed = Feed(api, config)
        self.end = self.restore_ms = self.retry_ms = 0
        self.ready = set()
        self.patterns = {}
        self.model = None
        self.training = None

    def prepare(self, now, end):
        # Only prepare the *next* model in the quiet interval. Leave the
        # candle-close traffic and the portfolio's exit loop undisturbed.
        if self.training and self.training.done():
            try:
                fitted = self.training.result()
                if fitted:
                    self.model = fitted
            except _ERRORS as error:
                logger.warning("Paper model delayed (%s)", type(error).__name__)
            finally:
                self.training = None
        target = end + BAR_MS - 1
        if (self.training is None and 90_000 <= now - end < BAR_MS - 20_000
                and now >= self.retry_ms and (self.model is None or self.model.cutoff != target)):
            self.retry_ms = now + 30_000
            self.training = asyncio.create_task(asyncio.to_thread(_learn, self.feed.config, target))

    async def _candles(self, now, end):
        if end != self.end:
            self.end = end
            self.ready.clear()
            self.patterns.clear()
            self.restore_ms = self.retry_ms = 0
        feed = self.feed
        await feed.refresh(now)
        missing = []
        for name, pair in feed.pairs.items():
            if not pair.rules or name in self.ready:
                continue
            if feed._merge(name, end):
                self.ready.add(name)
            else:
                missing.append(pair)
        if missing and now >= self.restore_ms:
            self.restore_ms = now + 12_000
            try:
                restored = await asyncio.to_thread(_restore, self.cache, missing, end)
            except _ERRORS as error:
                logger.warning("Paper candle history delayed (%s)", type(error).__name__)
            else:
                for name, history in restored.items():
                    feed.candles[name] = history
                    if feed._merge(name, end):
                        self.ready.add(name)

    async def snapshot(self, state):
        now = _now_ms()
        end = now // BAR_MS * BAR_MS
        await self._candles(now, end)
        feed = self.feed
        signal = end - 1
        self.prepare(now, end)
        if feed.config.started_ms <= end and now - signal <= 60_000:
            # Evaluate each closed window once, including late-arriving assets.
            for name in self.ready - self.patterns.keys():
                self.patterns[name] = model.setup(feed.candles[name], signal)
        patterns = {n: x for n, x in self.patterns.items() if x}
        required = {state[arm]["position"]["market"] for arm in ("baseline", "aggressive")
                    if state[arm]["position"]}
        report = None
        if now - signal <= 60_000:
            try:
                report = await asyncio.to_thread(_control, self.directory, _now_ms())
            except _ERRORS as error:
                logger.warning("Paper reference delayed (%s)", type(error).__name__)
            if report:
                required.update(r["market"] for r in report["markets"] if r.get("admitted"))
            required.update(patterns)
        books = await feed._books([feed.pairs[n] for n in sorted(required)
                                   if n in feed.pairs and feed.pairs[n].rules])
        stamp = _now_ms()
        candles = {n: feed.candles[n] for n in required if n in self.ready}
        return dict(now=stamp, signal=signal, total=sum(bool(p.rules) for p in feed.pairs.values()),
                    ready=len(self.ready), books=books, candles=candles, patterns=patterns,
                    model=self.model, report=report, feed_issue=feed.reason)
