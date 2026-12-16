"""Public Tokocrypto listing, two venue feeds and a shared executable book per paper cycle."""

import asyncio
import json
import logging
from dataclasses import replace

import httpx

from .aggressive_paper_market import _PUBLIC, _quote_expiry
from .forward_paper import ForwardConfig
from .full_universe import Pair, Ticker, eligible, parse_tickers, parse_universe, shortlist
from .live_exchange import MarketSnapshot, VenueError, _amount, _backoff, _best_level
from .market import Candle, _TIME_URL, _closed_candles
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


class Public:
    def __init__(self, client: httpx.AsyncClient, *, spacing: float = 0.45):
        self.client = client
        self.lanes = asyncio.Semaphore(3)
        self.pace = asyncio.Lock()
        self.spacing = spacing
        self.next_request = 0
        self.resume_ms = 0

    async def get(self, url: str, **params) -> httpx.Response:
        async with self.lanes:
            if url.startswith(_PUBLIC):
                async with self.pace:
                    loop = asyncio.get_running_loop()
                    await asyncio.sleep(max(0, self.next_request - loop.time()))
                    self.next_request = loop.time() + self.spacing
            if _now_ms() < self.resume_ms:
                raise ValueError("Waiting for public feed rate limit")
            response = await self.client.get(url, params=params, headers={"Cache-Control": "no-cache"})
            delay = _backoff(response)
            if delay:
                self.resume_ms = max(self.resume_ms, _now_ms() + 1000 * delay)
                logger.warning("Public scanner paused for %ds", delay)
            response.raise_for_status()
            return response


def _prices(rules: MarketSnapshot, bid, ask, bid_qty, ask_qty, expiry: int) -> MarketSnapshot:
    bid, ask, bid_qty, ask_qty = map(_amount, (bid, ask, bid_qty, ask_qty))
    if not 0 < bid <= ask or not bid_qty or not ask_qty:
        raise ValueError("No two-sided book")
    return replace(rules, bid=bid, ask=ask, bid_quantity=bid_qty, ask_quantity=ask_qty, quote_expires_ms=expiry)


def _bulk_books(payload: list, pairs: list[Pair], expiry: int) -> dict[str, MarketSnapshot]:
    if not isinstance(payload, list):
        raise ValueError("Invalid book ticker list")
    requested = {p.symbol: p for p in pairs if p.kind == 1 and p.rules}
    result, seen = {}, set()
    for row in payload:
        if not isinstance(row, dict) or not isinstance(row.get("symbol"), str):
            continue
        pair = requested.get(row["symbol"])
        if not pair:
            continue
        if pair.market in seen:
            result.pop(pair.market, None)
            continue
        seen.add(pair.market)
        try:
            result[pair.market] = _prices(pair.rules, row.get("bidPrice"), row.get("askPrice"),
                                          row.get("bidQty"), row.get("askQty"), expiry)
        except _ERRORS:
            continue
    return result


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
        self.config = config
        self.pairs: dict[str, Pair] = {}
        self.universe_ms = self.ticker_ms = self.end = 0
        self.tickers: dict[str, Ticker] = {}
        self.selected: list[str] = []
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
            except _ERRORS as error:
                logger.warning("Listing refresh delayed (%s)", type(error).__name__)
                if not self.pairs or now - self.universe_ms >= 2 * _HOUR:
                    self.reason = "Menunggu daftar pasangan USDT yang valid."
                    return
        try:
            clock = (await self.api.get(_TIME_URL)).json()
            stamp = clock.get("timestamp") if isinstance(clock, dict) else None
            if type(stamp) is not int or stamp < end or abs(stamp - _now_ms()) > 10_000:
                raise ValueError("Exchange clock delayed")
            response = await self.api.get(_PUBLIC + "/ticker/24hr")
            tickers = parse_tickers(response.json(), self.pairs, _now_ms())
            if not tickers:
                raise ValueError("No current tickers")
        except _ERRORS as error:
            self.reason = "Menunggu ringkasan pasar USDT terkini."
            logger.warning("Full market ranking delayed (%s)", type(error).__name__)
            return
        alternate = [p for p in self.pairs.values() if p.kind == 3 and p.rules]
        for value in await asyncio.gather(*(_next_ticker(self.api, p, end) for p in alternate), return_exceptions=True):
            if isinstance(value, Ticker):
                tickers[value.market] = value
        prior = self.tickers if self.end == end - BAR_MS else {}
        self.selected = shortlist(tickers, self.pairs, self.config, prior)
        self.tickers, self.end, self.ticker_ms = tickers, end, now
        self.reason = None

    async def _books(self, pairs: list[Pair]) -> dict[str, MarketSnapshot]:
        async def main():
            symbols = [p.symbol for p in pairs if p.kind == 1]
            if not symbols:
                return {}
            keys = json.dumps(symbols, ensure_ascii=False, separators=(",", ":"))
            response = await self.api.get(_PUBLIC + "/ticker/bookTicker", symbols=keys)
            return _bulk_books(response.json(), pairs, _quote_expiry(response, _now_ms()))

        other = [p for p in pairs if p.kind == 3]
        bulk, *extra = await asyncio.gather(main(), *(_next_book(self.api, p) for p in other), return_exceptions=True)
        books = bulk if isinstance(bulk, dict) else {}
        if isinstance(bulk, Exception):
            logger.warning("Bulk book delayed (%s)", type(bulk).__name__)
        for pair, result in zip(other, extra):
            if isinstance(result, MarketSnapshot):
                books[pair.market] = result
        return books

    async def snapshot(self, required: set[str]):
        now = _now_ms()
        await self.refresh(now)
        end = _expected_close(_now_ms(), "5m") + 1
        names = tuple(dict.fromkeys((*MARKETS, *self.selected, *sorted(required))))
        pairs = [self.pairs[n] for n in names if n in self.pairs and self.pairs[n].rules]
        self.candles = {k: v for k, v in self.candles.items() if k in names and v[-1].close_time == end - 1}

        async def update(p: Pair):
            try:
                rows = await _candles(self.api, p, end, 100)
                self.candles[p.market] = _history(rows, end, 100)
            except _ERRORS:
                pass

        if end == self.end:
            await asyncio.gather(*(update(p) for p in pairs if p.market not in self.candles))
        books = await self._books(pairs)
        stamp = _now_ms()
        coverage = dict(
            total=len(self.pairs), eligible=sum(eligible(p, self.config.order_limit) for p in self.pairs.values()),
            tickers=len(self.tickers), shortlisted=len(self.selected), universe_ms=self.universe_ms or None,
            ticker_ms=self.ticker_ms or None, reason=self.reason,
        )
        if self.end != _expected_close(stamp, "5m") + 1:
            coverage.update(tickers=0, shortlisted=0, reason=self.reason or "Menunggu candle tertutup yang baru.")
        return books, self.candles, coverage
