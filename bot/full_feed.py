"""Public Tokocrypto listing, two venue feeds and a shared executable book per paper cycle."""

import asyncio
import logging
from dataclasses import replace

import httpx

from .aggressive_paper_market import _PUBLIC, _quote_expiry
from .forward_paper import ForwardConfig
from .full_stream import MarketStream
from .full_universe import Pair, Ticker, eligible, parse_universe, shortlist
from .live_exchange import MarketSnapshot, VenueError, _amount, _backoff, _best_level
from .market import Candle, _closed_candles
from .quote_paper import _now_ms
from .scalping_paper import _expected_close
from .scanner_activity import _with_activity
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


async def _next_ticker(api: Public, pair: Pair, end: int) -> Ticker:
    # Type 3 has no common bulk ticker. Derive the trailing day from 288 closed candles.
    rows = await _candles(api, pair, end, 288)
    _history(rows, end, 288)
    rows.sort(key=lambda row: row[0])
    if any(len(row) < 8 for row in rows):
        raise ValueError("Missing quote volume")
    volume = sum(_amount(row[7]) for row in rows)
    first, last = _amount(rows[0][1]), _amount(rows[-1][4])
    if not first or not last:
        raise ValueError("Invalid daily range")
    level = await _next_book(api, pair)
    return Ticker(market=pair.market, last=last, change_pct=100 * (last / first - 1), volume=volume,
                  bid=level.bid, ask=level.ask, bid_qty=level.bid_quantity, ask_qty=level.ask_quantity)


class Feed:
    def __init__(self, api: Public, config: ForwardConfig):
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
        self.candles: dict[str, list[Candle]] = {}
        self.reason = None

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
                self.pairs, self.universe_ms = pairs, now
                self.stream.configure(pairs)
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
            if isinstance(value, Ticker):
                tickers[value.market] = value
        prior = self.tickers if self.end == end - BAR_MS else {}
        self.selected = shortlist(tickers, self.pairs, self.config, prior)
        if self.dynamic:
            self.dynamic_selected = shortlist(tickers, self.pairs, self.config, prior, dynamic=True)
        self.tickers, self.end, self.ticker_ms = tickers, end, now
        self.reason = None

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
            if bar.open_time in merged and bar.close != merged[bar.open_time].close:
                self.candles.pop(name, None)
                return False
            merged[bar.open_time] = bar
        window = [merged[t] for t in range(end - 100 * BAR_MS, end, BAR_MS) if t in merged]
        if len(window) == 100:
            self.candles[name] = window
            return True
        return False

    async def _backfill(self, pair: Pair, end: int) -> None:
        try:
            rows = await _candles(self.api, pair, end, 100)
            self.candles[pair.market] = _history(rows, end, 100)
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
        for pair in pairs:
            n = pair.market
            if n in self.pending or self._merge(n, end) or now < self.retry.get(n, 0):
                continue
            if (pair.kind == 1 and now - end < 15_000 and n in self.candles
                    and self.candles[n][-1].close_time == end - BAR_MS - 1):
                continue
            self.pending[n] = asyncio.create_task(self._backfill(pair, end))
        if self.pending:
            await asyncio.wait(self.pending.values(), timeout=0.25)
        return {n: self.candles[n] for n in active if self._merge(n, end)}

    async def snapshot(self, required: set[str]):
        now = _now_ms()
        await self.refresh(now)
        end = _expected_close(_now_ms(), "5m") + 1
        names = tuple(dict.fromkeys((*sorted(required), *MARKETS, *self.selected, *self.dynamic_selected)))
        pairs = [self.pairs[n] for n in names if n in self.pairs and self.pairs[n].rules]
        candles = await self._update(pairs, end)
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
