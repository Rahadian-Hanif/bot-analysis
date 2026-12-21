"""Public main-market tickers and finalized five-minute candles for the paper scanner."""

import asyncio
import json
import logging
from dataclasses import replace

from .aggressive_paper_market import _MAX_BOOK_AGE_MS
from .full_universe import Pair, Ticker, parse_tickers
from .live_exchange import MarketSnapshot, VenueError, _amount
from .market import Candle
from .quote_paper import _now_ms
from .scanner_activity import ActivityCandle, _with_activity
from .training_strategy import BAR_MS


logger = logging.getLogger(__name__)
_URL = "wss://stream-cloud.tokocrypto.site/stream"
_PARTITION = 300
_BATCH = 150


def _connect():
    from websockets.asyncio.client import connect

    return connect(_URL, proxy=None, open_timeout=12, close_timeout=3, max_size=65_536)


async def _subscribe(socket, symbols: list[str], *, minutes=False) -> None:
    suffixes = ("@kline_1m",) if minutes else ("@ticker", "@kline_5m")
    for index in range(0, len(symbols), _BATCH):
        if index:
            await asyncio.sleep(1)
        streams = [s + suffix for s in symbols[index:index + _BATCH] for suffix in suffixes]
        await socket.send(json.dumps({"method": "SUBSCRIBE", "params": streams, "id": 1 + index // _BATCH}))


class MarketStream:
    def __init__(self):
        self._pairs: dict[str, Pair] = {}
        self._symbols: dict[str, str] = {}
        self._quotes: dict[str, dict] = {}
        self._bars: dict[str, dict[int, ActivityCandle | None]] = {}
        self.minutes_enabled = False
        self._minutes: dict[str, dict[int, ActivityCandle | None]] = {}
        self._changed = asyncio.Event()

    def configure(self, pairs: dict[str, Pair]) -> None:
        """Refresh trading rules in place. Only a new subscription set needs reconnection."""
        lookup = {}
        for name, pair in pairs.items():
            if pair.kind == 1 and name == pair.market and pair.symbol.isalnum():
                key = pair.symbol.lower()
                lookup[key] = name if key not in lookup else None
        symbols = {k: name for k, name in lookup.items() if name}
        self._pairs = {name: pairs[name] for name in symbols.values()}
        if symbols != self._symbols:
            self._symbols = symbols
            self._quotes.clear()
            self._bars = {k: v for k, v in self._bars.items() if k in self._pairs}
            self._minutes = {k: v for k, v in self._minutes.items() if k in self._pairs}
            self._changed.set()

    def tickers(self, now: int) -> dict[str, Ticker]:
        return parse_tickers(list(self._quotes.values()), self._pairs, now)

    def books(self, names: set[str], now: int) -> dict[str, MarketSnapshot]:
        pairs = {n: self._pairs[n] for n in names if n in self._pairs and self._pairs[n].rules}
        rows = [self._quotes[n] for n in pairs if n in self._quotes]
        books = {}
        for name, ticker in parse_tickers(rows, pairs, now).items():
            expiry = self._quotes[name]["closeTime"] + _MAX_BOOK_AGE_MS
            if expiry > now:
                books[name] = replace(
                    pairs[name].rules, bid=ticker.bid, ask=ticker.ask, bid_quantity=ticker.bid_qty,
                    ask_quantity=ticker.ask_qty, quote_expires_ms=expiry,
                )
        return books

    def closed(self, name: str) -> list[ActivityCandle]:
        bars = self._bars.get(name, {})
        return [bars[t] for t in sorted(bars) if bars[t] is not None]

    def minutes(self, name: str) -> list[ActivityCandle]:
        bars = self._minutes.get(name, {})
        return [bars[t] for t in sorted(bars) if bars[t] is not None]

    def _accept(self, message: dict, symbols: dict[str, str], now: int) -> None:
        stream, data = message.get("stream"), message.get("data")
        if not isinstance(stream, str) or not isinstance(data, dict):
            return
        symbol, _, channel = stream.partition("@")
        name = symbols.get(symbol)
        pair = self._pairs.get(name)
        event = data.get("E")
        if (not pair or data.get("s") != pair.symbol or type(event) is not int
                or not -2_000 <= now - event <= 90_000):
            return
        if channel == "ticker" and data.get("e") == "24hrTicker":
            end = data.get("C")
            if type(end) is not int or not -2_000 <= now - end <= 90_000:
                return
            stamp = min(now, event, end)
            row = dict(
                symbol=pair.symbol, closeTime=stamp, lastPrice=data.get("c"), priceChangePercent=data.get("P"),
                quoteVolume=data.get("q"), bidPrice=data.get("b"), bidQty=data.get("B"),
                askPrice=data.get("a"), askQty=data.get("A"),
            )
            old = self._quotes.get(name)
            if not old or stamp > old["closeTime"]:
                self._quotes[name] = row
            elif stamp == old["closeTime"] and old != row:
                # Keep a timestamp tombstone until a newer consistent event arrives.
                self._quotes[name] = dict(symbol=pair.symbol, closeTime=stamp)
        elif channel in ("kline_5m", "kline_1m") and data.get("e") == "kline":
            minute = channel == "kline_1m"
            if minute and not self.minutes_enabled:
                return
            width = 60_000 if minute else BAR_MS
            k = data.get("k")
            if (not isinstance(k, dict) or k.get("s") != pair.symbol or k.get("x") is not True
                    or k.get("i") != ("1m" if minute else "5m")
                    or type(k.get("t")) is not int or type(k.get("T")) is not int):
                return
            start, end = k["t"], k["T"]
            if start <= 0 or start % width or end != start + width - 1 or end > event or end >= now:
                return
            if now - end > 90_000:
                return
            try:
                last = _amount(k.get("c"))
            except VenueError:
                return
            row = [start, k.get("o"), k.get("h"), k.get("l"), last, k.get("v"), end, k.get("q")]
            bar = _with_activity(Candle(start, end, last), row)
            if not isinstance(bar, ActivityCandle):
                return
            bars = (self._minutes if minute else self._bars).setdefault(name, {})
            if bars.setdefault(start, bar) != bar:
                bars[start] = None
            if len(bars) > (7 if minute else 100):
                del bars[min(bars)]

    async def _watch(self, symbols: dict[str, str], *, minutes=False) -> None:
        delay = 2
        while True:
            started = _now_ms()
            try:
                async with _connect() as socket:
                    await _subscribe(socket, list(symbols), minutes=minutes)
                    while True:
                        raw = await asyncio.wait_for(socket.recv(), timeout=40)
                        try:
                            message = json.loads(raw)
                        except (ValueError, RecursionError):
                            continue
                        if isinstance(message, dict):
                            if "code" in message or "error" in message:
                                raise ValueError("Market subscription rejected")
                            channel = message.get("stream")
                            if isinstance(channel, str) and channel.endswith("@kline_1m") == minutes:
                                self._accept(message, symbols, _now_ms())
            except Exception as error:
                logger.warning("Public %s stream interrupted (%s)", "1m" if minutes else "market",
                               type(error).__name__)
            finally:
                if not minutes:
                    for name in symbols.values():
                        self._quotes.pop(name, None)
            if _now_ms() - started > 60_000:
                delay = 2
            await asyncio.sleep(delay)
            delay = min(delay * 2, 30)

    async def run(self) -> None:
        while True:
            self._changed.clear()
            entries = sorted(self._symbols.items())
            # Keep the optional radar feed off the sockets used for order books.
            tasks = [
                asyncio.create_task(self._watch(dict(entries[i:i + _PARTITION]), minutes=minute))
                for minute in ((False, True) if self.minutes_enabled else (False,))
                for i in range(0, len(entries), _PARTITION)
            ]
            try:
                await self._changed.wait()
            finally:
                for task in tasks:
                    task.cancel()
                await asyncio.gather(*tasks, return_exceptions=True)
                self._quotes.clear()
