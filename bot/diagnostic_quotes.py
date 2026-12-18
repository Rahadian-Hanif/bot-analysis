"""Public, read-only quotes for rejected signals outside the live shortlist."""

import asyncio
import logging

import httpx

from .aggressive_paper_market import _MAX_BOOK_AGE_MS
from .full_feed import _LIST
from .full_stream import MarketStream
from .full_universe import Pair, parse_universe
from .live_exchange import MarketSnapshot, VenueError, _get_response
from .quote_paper import _now_ms


logger = logging.getLogger(__name__)
_REFRESH = 3600
_BATCH_SECONDS = 15
Key = tuple[str, int]
Book = tuple[int, MarketSnapshot]


class QuoteFeed:
    """Own the WebSocket independently of the scanner. REST only reads the directory."""

    def __init__(self):
        self._stream = MarketStream()
        self._pairs: dict[str, Pair] = {}
        self._expires_ms = 0
        self._wanted: set[Key] = set()
        self._active: dict[str, Pair] = {}
        self._handoff: dict[Key, Book] = {}
        self._changed = asyncio.Event()

    def set_markets(self, markets: set[Key]) -> None:
        wanted = {(name, k) for name, k in markets if type(k) is int and k == 1}
        if wanted != self._wanted:
            self._wanted = wanted
            self._changed.set()

    def rules(self, market: str, kind: int) -> MarketSnapshot | None:
        pair = self._pairs.get(market)
        if pair and type(kind) is int and pair.kind == kind and _now_ms() < self._expires_ms:
            return pair.rules
        return None

    def books(self, now: int) -> dict[Key, Book]:
        if now >= self._expires_ms:
            return {}
        names = {name for name, pair in self._active.items()
                 if (name, 1) in self._wanted and pair == self._pairs.get(name)}
        result = {key: value for key, value in self._handoff.items()
                  if key[0] in names and 0 <= now - value[0] < _MAX_BOOK_AGE_MS}
        for name, book in self._stream.books(names, now).items():
            stamp = book.quote_expires_ms - _MAX_BOOK_AGE_MS
            key = (name, 1)
            if (0 <= now - stamp < _MAX_BOOK_AGE_MS
                    and (key not in result or result[key][0] <= stamp)):
                result[key] = stamp, book
                self._handoff.pop(key, None)
        return result

    def _configure(self) -> bool:
        active = {name: pair for name, pair in self._pairs.items()
                  if pair.kind == 1 and pair.rules and (name, 1) in self._wanted}
        if active == self._active:
            return False
        # MarketStream clears its cache on resubscribe. Retain only fresh prices
        # for unchanged pairs during the handoff, with their original timestamps.
        self._handoff = self.books(_now_ms()) if active.keys() != self._active.keys() else {}
        self._active = active
        self._stream.configure(active)
        return True

    async def _subscriptions(self) -> None:
        while True:
            await self._changed.wait()
            self._changed.clear()
            if self._configure():
                await asyncio.sleep(_BATCH_SECONDS)

    async def _directory(self, client: httpx.AsyncClient) -> None:
        retry = 60
        while True:
            try:
                response = await _get_response(client, _LIST, headers={"Cache-Control": "no-cache"})
                pairs = parse_universe(response.json())
                if not any(pair.rules for pair in pairs.values()):
                    raise ValueError("No valid spot listings")
            except (VenueError, ValueError, TypeError, ArithmeticError, RecursionError) as exc:
                logger.warning("Diagnostic listings delayed (%s)", type(exc).__name__)
                if _now_ms() >= self._expires_ms:
                    self._pairs = {}
                    self._changed.set()
                await asyncio.sleep(max(retry, getattr(exc, "retry_after", None) or 0))
                retry = min(900, retry * 2)
            else:
                self._pairs = pairs
                self._expires_ms = _now_ms() + 2 * _REFRESH * 1000
                self._changed.set()
                retry = 60
                await asyncio.sleep(_REFRESH)

    async def run(self) -> None:
        async with httpx.AsyncClient(timeout=6, trust_env=False, follow_redirects=False) as client:
            jobs = [asyncio.create_task(coro) for coro in (
                self._stream.run(), self._subscriptions(), self._directory(client)
            )]
            try:
                await asyncio.gather(*jobs)
            finally:
                for task in jobs:
                    task.cancel()
                await asyncio.gather(*jobs, return_exceptions=True)
                self._pairs.clear()
                self._active.clear()
                self._handoff.clear()
                self._expires_ms = 0
