"""Public Tokocrypto listing, two venue feeds and a shared executable book per paper cycle."""

import asyncio
import logging
import sqlite3
from dataclasses import replace

import httpx

from .aggressive_paper_market import _PUBLIC, _quote_expiry
from .candle_cache import CandleCache
from .combined_strategy import breakout_level, crossover
from .forward_paper import ForwardConfig
from .full_stream import MarketStream
from .full_universe import Pair, Ticker, eligible, parse_universe, ranked_markets, shortlist
from .live_exchange import MarketSnapshot, VenueError, _amount, _backoff, _best_level
from .market import Candle, _closed_candles
from .quote_paper import _now_ms
from .scalping_paper import _expected_close
from .scanner_activity import ActivityCandle, _with_activity
from .scanner_feed import MARKETS
from .training_strategy import BAR_MS


logger = logging.getLogger(__name__)
_NEXT = "https://cloudme-toko.2meta.app/api/v1"
_LIST = "https://www.tokocrypto.com/open/v1/common/symbols"
_ERRORS = (ValueError, ArithmeticError, OSError, httpx.HTTPError, VenueError, asyncio.TimeoutError)
_HOUR = 3_600_000


def endpoint(pair: Pair, resource: str) -> str:
    if pair.kind not in (1, 3):
        raise ValueError("Unknown Tokocrypto market type")
    return (_PUBLIC if pair.kind == 1 else _NEXT) + "/" + resource


def _quiet_delay(now: int) -> float:
    # Other bots fetch market data at 5m closes. Keep the first 90 and last 60 seconds clear.
    phase = now % BAR_MS
    if phase < 90_000:
        return (90_000 - phase) / 1000
    if phase >= BAR_MS - 60_000:
        return (BAR_MS + 90_000 - phase) / 1000
    return 0


class Public:
    def __init__(self, client: httpx.AsyncClient, *, spacing: float = 15.0):
        self.client = client
        self.lanes = asyncio.Semaphore(3)
        self.pace = asyncio.Lock()
        self.spacing = spacing
        self.next_request_ms = 0
        self.resume_ms = 0

    async def get(self, url: str, **params) -> httpx.Response:
        if url.startswith(_PUBLIC):
            # Only candle backfills use the main REST venue. Leave quotes to WebSocket.
            async with self.pace:
                while self.spacing:
                    now = _now_ms()
                    delay = max(_quiet_delay(now), (max(self.next_request_ms, self.resume_ms) - now) / 1000)
                    if not delay:
                        break
                    await asyncio.sleep(delay)
                self.next_request_ms = _now_ms() + int(self.spacing * 1000)
        async with self.lanes:
            if _now_ms() < self.resume_ms:
                raise ValueError("Waiting for public feed rate limit")
            response = await self.client.get(url, params=params, headers={"Cache-Control": "no-cache"})
            delay = _backoff(response)
            if delay:
                self.resume_ms = max(self.resume_ms, _now_ms() + 1000 * delay)
                if url.startswith(_PUBLIC):
                    self.next_request_ms = max(self.next_request_ms, _now_ms() + 900_000)
                logger.warning("Public scanner paused for %ds", delay)
            response.raise_for_status()
            return response


def _prices(rules: MarketSnapshot, bid, ask, bid_qty, ask_qty, expiry: int) -> MarketSnapshot:
    bid, ask, bid_qty, ask_qty = map(_amount, (bid, ask, bid_qty, ask_qty))
    if not 0 < bid <= ask or not bid_qty or not ask_qty:
        raise ValueError("No two-sided book")
    return replace(rules, bid=bid, ask=ask, bid_quantity=bid_qty, ask_quantity=ask_qty, quote_expires_ms=expiry)


async def _next_book(api: Public, pair: Pair) -> MarketSnapshot:
    response = await api.get(endpoint(pair, "depth"), symbol=pair.symbol, limit=5)
    expiry = _quote_expiry(response, _now_ms())
    depth = response.json()
    if not isinstance(depth, dict) or depth.get("symbol") != pair.symbol or not pair.rules:
        raise ValueError("Unknown order book")
    bid, bid_qty = _best_level(depth, "bids")
    ask, ask_qty = _best_level(depth, "asks")
    return _prices(pair.rules, bid, ask, bid_qty, ask_qty, expiry)


def _history(rows: list, end: int, size: int) -> list[Candle]:
    bars = _closed_candles(rows, end, size)
    if len(bars) != size or any(
        c.open_time != end - (size - i) * BAR_MS or c.close_time != c.open_time + BAR_MS - 1
        for i, c in enumerate(bars)
    ) or len({r[0] for r in rows}) != len(rows):
        raise ValueError("Incomplete finalized candles")
    by_time = {r[0]: r for r in rows}
    return [_with_activity(bar, by_time[bar.open_time]) for bar in bars]


async def _candles(api: Public, pair: Pair, end: int, limit: int) -> list:
    response = await api.get(endpoint(pair, "klines"), symbol=pair.symbol, interval="5m",
                             limit=limit, endTime=end - 1)
    rows = response.json()
    if not isinstance(rows, list) or len(rows) != limit:
        raise ValueError("Incomplete public history")
    return rows


async def _next_ticker(api: Public, pair: Pair, end: int) -> tuple[Ticker, list[Candle]]:
    # Type 3 has no common bulk ticker. Derive the trailing day from 288 closed candles.
    rows = await _candles(api, pair, end, 288)
    history = _history(rows, end, 288)
    rows.sort(key=lambda row: row[0])
    if any(len(row) < 8 for row in rows):
        raise ValueError("Missing quote volume")
    volume = sum(_amount(row[7]) for row in rows)
    first, last = _amount(rows[0][1]), _amount(rows[-1][4])
    if not first or not last:
        raise ValueError("Invalid daily range")
    level = await _next_book(api, pair)
    tick = Ticker(market=pair.market, last=last, change_pct=100 * (last / first - 1), volume=volume,
                  bid=level.bid, ask=level.ask, bid_qty=level.bid_quantity, ask_qty=level.ask_quantity)
    return tick, history[-100:]


async def _alternate_minutes(api, pair, end):
    """Secondary venue has no shared stream. Only the most recent closed minutes matter."""
    result = await api.get(endpoint(pair, "klines"), symbol=pair.symbol, interval="1m",
                           limit=6, endTime=end - 1)
    rows = result.json()
    if not isinstance(rows, list) or len(rows) != 6:
        return []
    bars = []
    for i, row in enumerate(rows):
        start = end - (6 - i) * 60_000
        if not isinstance(row, list) or len(row) < 8 or row[0] != start or row[6] != start + 59_999:
            return []
        bar = _with_activity(Candle(start, start + 59_999, _amount(row[4])), row)
        if not isinstance(bar, ActivityCandle):
            return []
        bars.append(bar)
    return bars


class Feed:
    def __init__(self, api: Public, config: ForwardConfig, cache: CandleCache | None = None):
        self.api = api
        self.stream = MarketStream()
        self.pending = {}
        self.retry = {}
        self.config = config
        self.pairs: dict[str, Pair] = {}
        self.universe_ms = self.ticker_ms = self.end = 0
        self.tickers: dict[str, Ticker] = {}
        self.selected: list[str] = []
        self.dynamic = False
        self.dynamic_selected: list[str] = []
        self.focus: list[str] = []
        self.combined = False
        self.radar = False
        self.breakouts: list[str] = []
        self.radar_focus: list[str] = []
        self.minute_job = None
        self.minute_end = 0
        self.alternate_minutes = {}
        self.crossovers: list[str] = []
        self.crossover_stats = {}
        self.prior = {}
        self.warm_cursor = 0
        self.warming = None
        self.candles: dict[str, list[Candle]] = {}
        self.reason = None
        self.cache = cache
        self.cache_ok = False
        self.cached = 0
        self.saved = {}
        self.standby: list[str] = []
        self.preview_ms = 0
        self.background = []

    async def _directory(self, pairs: dict[str, Pair], end: int) -> None:
        # A relisted symbol on another venue must start with its own history.
        changed = {n for n, p in self.pairs.items() if n not in pairs or not pairs[n].rules
                   or p.kind != pairs[n].kind or p.symbol != pairs[n].symbol}
        for n in changed:
            if task := self.pending.pop(n, None):
                task.cancel()
            self.candles.pop(n, None)
            self.retry.pop(n, None)
            self.saved.pop(n, None)
            self.alternate_minutes.pop(n, None)
        self.pairs = pairs
        self.stream.configure(pairs)
        if not self.cache:
            return
        new = [p for n, p in pairs.items() if p.rules and n not in self.candles]
        try:
            restored = await asyncio.to_thread(self.cache.restore, new, end)
            self.candles.update(restored)
            self.saved.update({n: bars[-1].close_time + 1 for n, bars in restored.items()})
            self.cached, self.cache_ok = len(self.saved), True
        except (sqlite3.Error, OSError, ValueError) as error:
            self.cache_ok = False
            logger.warning("Candle cache restore unavailable (%s)", type(error).__name__)

    async def refresh(self, now: int) -> None:
        end = _expected_close(now, "5m") + 1
        if end == self.end and not self.reason:
            return
        if now - self.universe_ms >= _HOUR or not self.pairs:
            try:
                payload = (await self.api.get(_LIST)).json()
                pairs = parse_universe(payload)
                if not pairs or not any(p.rules for p in pairs.values()):
                    raise ValueError("No valid spot rules")
                await self._directory(pairs, end)
                self.universe_ms = now
            except _ERRORS as error:
                logger.warning("Listing refresh delayed (%s)", type(error).__name__)
                if not self.pairs or now - self.universe_ms >= 2 * _HOUR:
                    self.reason = "Menunggu daftar pasangan USDT yang valid."
                    return
        # Each main ticker already carries exchange event time and close time.
        tickers = self.stream.tickers(now)
        if not tickers:
            self.reason = "Menunggu harga dan volume dari WebSocket."
            return
        alternate = [p for p in self.pairs.values() if p.kind == 3 and p.rules]
        for value in await asyncio.gather(*(_next_ticker(self.api, p, end) for p in alternate), return_exceptions=True):
            if isinstance(value, tuple):
                tick, history = value
                tickers[tick.market] = tick
                self.candles[tick.market] = history
        prior = self.tickers if self.end == end - BAR_MS else {}
        self.prior = prior
        self.selected = shortlist(tickers, self.pairs, self.config, prior)
        if self.dynamic:
            self.dynamic_selected = shortlist(tickers, self.pairs, self.config, prior, dynamic=True)
            if self.combined:
                # The original eight markets can compete outside the top 20,
                # subject to the same spread, momentum and sellability gates.
                tracked = {n: tickers[n] for n in MARKETS if n in tickers}
                self.focus = shortlist(tracked, self.pairs, self.config, prior, dynamic=True)
        self.tickers, self.end, self.ticker_ms = tickers, end, now
        self.standby = []
        self.background = [n for n, p in self.pairs.items() if p.rules and p.kind == 1]
        self.reason = None

    async def _read_minutes(self, alternate, end):
        # This task does not hold up publication of the trading snapshot.
        for pair in alternate:
            if end != self.minute_end:
                return
            try:
                bars = await _alternate_minutes(self.api, pair, end)
                if bars and self.pairs.get(pair.market) == pair:
                    self.alternate_minutes[pair.market] = bars
            except _ERRORS as exc:
                logger.warning("Minute radar delayed for %s (%s)", pair.market, type(exc).__name__)

    def _scan_crossovers(self, end: int, now: int) -> list[str]:
        """Check every valid spot listing before applying any top-N cut to SMA signals.

        Repeat on each observation: the last closed kline can arrive after
        the first ticker snapshot. Only closed, gap-free windows participate.
        """
        self.crossovers = []
        self.breakouts = []
        self.crossover_stats = {}
        if not (self.combined and self.dynamic) or self.reason or end != self.end:
            return []
        missing, detected, breaking = [], set(), set()
        total = scanned = 0
        for name, pair in self.pairs.items():
            if not pair.rules:
                continue
            total += 1
            if not self._merge(name, end):
                if pair.kind == 1:
                    missing.append(name)
                continue
            prices = [bar.close for bar in self.candles[name]]
            if any(not price.is_finite() or price <= 0 for price in prices):
                continue
            scanned += 1
            signal = crossover(prices, end - 1, name)[1]
            if signal == "BUY":
                detected.add(name)
            elif self.radar and signal == "HOLD" and breakout_level(self.candles[name]) is not None:
                breaking.add(name)
        # Do not discard a late first ticker. Keep the prior 5m observation
        # for the existing price-jump filter and require a fresh book later.
        candidates = detected | breaking
        ticks = {name: self.tickers[name] for name in candidates if name in self.tickers}
        if candidates - ticks.keys():
            late = self.stream.tickers(now)
            ticks.update({n: late[n] for n in candidates - ticks.keys() if n in late})
        ranked = ranked_markets(ticks, self.pairs, self.config, self.prior, dynamic=True)
        if breaking:
            from .early_momentum import ceiling, screenable

            maximum = ceiling(self.config)
            if maximum > self.config.max_rise_bps:
                # Keep wider books out of the normal shortlist. Existing filters
                # for price jumps, lots, stop liquidity and pair status still apply.
                widened = {n: ticks[n] for n in breaking - set(ranked) if n in ticks
                           and screenable(self.candles[n], ticks[n], end - 1)}
                ranked.extend(ranked_markets(widened, self.pairs, replace(self.config, max_rise_bps=maximum),
                                             self.prior, dynamic=True))
        qualified = [n for n in ranked if n in detected]
        existing = set(self.dynamic_selected) | set(self.focus)
        self.crossovers = [n for n in qualified if n not in existing]
        self.breakouts = [n for n in ranked if n in breaking and n not in existing]
        self.crossover_stats = dict(total=total, scanned=scanned, detected=len(detected),
                                    qualified=len(qualified), added=len(self.crossovers), active_ms=end)
        return missing

    def _warm_missing(self, missing, work, now, end):
        """Offer one missing history to the existing paced queue after urgent jobs."""
        if not missing or not 90_000 <= now - end < BAR_MS - 60_000:
            return
        if self.warming in self.pending and not self.pending[self.warming].done():
            if self.warming in missing and self.pairs[self.warming] not in work:
                work.append(self.pairs[self.warming])
            return
        if self.api.pace.locked() or now < max(self.api.resume_ms, self.api.next_request_ms):
            return
        busy = {pair.market for pair in work} | self.pending.keys()
        # Use alternate free slots to prepare moving markets. No extra REST lanes.
        if self.radar and self.warm_cursor % 2 == 0:
            for name in self.radar_focus:
                if name in missing and name not in busy and now >= self.retry.get(name, 0):
                    self.warming = name
                    self.warm_cursor += 1
                    work.append(self.pairs[name])
                    return
        for _ in range(len(missing)):
            name = missing[self.warm_cursor % len(missing)]
            self.warm_cursor += 1
            if name not in busy and now >= self.retry.get(name, 0):
                self.warming = name
                work.append(self.pairs[name])
                break

    def _prepare(self, now: int) -> None:
        # Preview the next ranking on the existing WebSocket feed. Never publish
        # these names, ticker timestamps or prices as actual signal candidates.
        if (not self.dynamic or self.reason or not 60_000 <= now - self.end < BAR_MS - 60_000
                or now - self.preview_ms < 45_000):
            return
        self.preview_ms = now
        preview = shortlist(self.stream.tickers(now), self.pairs, self.config, self.tickers, dynamic=True)
        active = set((*MARKETS, *self.selected, *self.dynamic_selected, *self.crossovers, *self.breakouts))
        self.standby = [name for name in preview if name not in active][:8]

    async def _persist(self, names, end: int) -> None:
        if not self.cache:
            return
        # Gradually roll inactive markets forward on streaming data alone. No
        # extra REST calls or batches of hundreds of writes at a candle close.
        if _now_ms() - end >= 60_000:
            batch, self.background = self.background[:40], self.background[40:]
            names = set(names) | {n for n in batch if n in self.pairs and self._merge(n, end)}
        entries = [(self.pairs[n], self.candles[n]) for n in names if self.saved.get(n) != end]
        if not entries and self.cache_ok:
            return
        try:
            self.cached = await asyncio.to_thread(self.cache.save, entries, end)
            self.saved.update({pair.market: end for pair, _ in entries})
            self.cache_ok = True
        except (sqlite3.Error, OSError, ValueError) as error:
            self.cache_ok = False
            logger.warning("Candle cache write unavailable (%s)", type(error).__name__)

    async def _books(self, pairs: list[Pair]) -> dict[str, MarketSnapshot]:
        other = [p for p in pairs if p.kind == 3]
        extra = await asyncio.gather(*(_next_book(self.api, p) for p in other), return_exceptions=True)
        books = self.stream.books({p.market for p in pairs if p.kind == 1}, _now_ms())
        for pair, result in zip(other, extra):
            if isinstance(result, MarketSnapshot):
                books[pair.market] = result
        return books

    def _merge(self, name: str, end: int) -> bool:
        # Match the last 100 closed candles, keeping all gaps visible until backfilled.
        merged = {b.open_time: b for b in self.candles.get(name, [])}
        for bar in self.stream.closed(name):
            if not end - 100 * BAR_MS <= bar.open_time < end:
                continue
            if bar.open_time in merged and bar.close != merged[bar.open_time].close:
                self.candles.pop(name, None)
                self.saved.pop(name, None)
                return False
            merged[bar.open_time] = bar
        window = [merged[t] for t in range(end - 100 * BAR_MS, end, BAR_MS) if t in merged]
        if len(window) == 100:
            self.candles[name] = window
            return True
        return False

    async def _backfill(self, pair: Pair, end: int) -> None:
        try:
            # A short outage needs only the missing suffix plus one shared
            # close. A different close invalidates the cached prefix.
            previous = self.candles.get(pair.market, [])
            gap = (end - previous[-1].close_time - 1) // BAR_MS if previous else 100
            count = gap + 1 if 0 < gap < 99 else 100
            bars = _history(await _candles(self.api, pair, end, count), end, count)
            if count < 100:
                if previous[-1].close != bars[0].close:
                    self.candles.pop(pair.market, None)
                    self.saved.pop(pair.market, None)
                    return
                bars = previous[gap:-1] + bars
            self.candles[pair.market] = bars
        except _ERRORS:
            self.retry[pair.market] = _now_ms() + 75_000

    async def _update(self, pairs: list[Pair], end: int) -> dict[str, list[Candle]]:
        now = _now_ms()
        active = {p.market for p in pairs}
        for n, task in list(self.pending.items()):
            if task.done():
                self.pending.pop(n)
                if not task.cancelled():
                    task.result()
            elif n not in active:
                task.cancel()
        ready = {n for n in active if self._merge(n, end)}
        for n in ready & self.pending.keys():
            self.pending[n].cancel()
        # Keep the shared REST queue short so that a rotated shortlist, model
        # training and urgent gaps don't wait behind dozens of speculative jobs.
        queued = sum(not t.done() and self.pairs[n].kind == 1 for n, t in self.pending.items())
        for pair in pairs:
            n = pair.market
            if n in self.pending or n in ready or now < self.retry.get(n, 0):
                continue
            if pair.kind == 1:
                if now - end < 15_000 and n in self.candles and self.candles[n][-1].close_time == end - BAR_MS - 1:
                    continue
                if self.api.spacing and queued >= 2:
                    continue
                queued += 1
            self.pending[n] = asyncio.create_task(self._backfill(pair, end))
        if self.pending:
            await asyncio.wait(self.pending.values(), timeout=0.25)
        return {n: self.candles[n] for n in active if self._merge(n, end)}

    async def snapshot(self, required: set[str]):
        now = _now_ms()
        await self.refresh(now)
        now = _now_ms()
        end = _expected_close(now, "5m") + 1
        if self.radar and not self.reason and now // 60_000 * 60_000 > self.minute_end:
            self.minute_end = now // 60_000 * 60_000
            alternate = [p for p in self.pairs.values() if p.kind == 3 and p.rules]
            if alternate and (not self.minute_job or self.minute_job.done()):
                self.minute_job = asyncio.create_task(self._read_minutes(alternate, self.minute_end))
        missing = self._scan_crossovers(end, now)
        self._prepare(now)
        names = tuple(dict.fromkeys((*sorted(required), *self.dynamic_selected, *self.selected, *MARKETS,
                                     *self.crossovers, *self.breakouts)))
        pairs = [self.pairs[n] for n in names if n in self.pairs and self.pairs[n].rules]
        warm = [self.pairs[n] for n in self.standby if n in self.pairs and n not in names]
        # After the entry window, give one likely newcomer a turn even when
        # coverage is partial. Holdings always get first access to the queue.
        if warm and 150_000 <= now - end < 210_000:
            held = [pair for pair in pairs if pair.market in required]
            rest = [pair for pair in pairs if pair.market not in required]
            work = held + warm[:1] + rest + warm[1:]
        else:
            work = pairs + warm
        self._warm_missing(missing, work, now, end)
        available = await self._update(work, end)
        await self._persist(available.keys(), end)
        candles = {n: available[n] for n in names if n in available}
        books = await self._books(pairs)
        stamp = _now_ms()
        coverage = dict(
            total=len(self.pairs), eligible=sum(eligible(p, self.config.order_limit) for p in self.pairs.values()),
            tickers=len(self.tickers), shortlisted=len(self.selected), universe_ms=self.universe_ms or None,
            ticker_ms=self.ticker_ms or None, reason=self.reason,
        )
        if self.end != _expected_close(stamp, "5m") + 1:
            coverage.update(tickers=0, shortlisted=0, reason=self.reason or "Menunggu candle tertutup yang baru.")
        return books, candles, coverage
