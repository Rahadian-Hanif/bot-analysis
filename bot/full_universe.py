"""Tokocrypto's USDT spot directory and preselection for paper evaluation."""

from dataclasses import dataclass, replace
from decimal import Decimal

from .aggressive_paper_market import _snapshot_rules
from .forward_paper import ForwardConfig
from .live_entry_cost import estimate_entry_cost
from .live_exchange import MarketSnapshot, VenueError, _amount
from .live_worker import FEE_RESERVE
from .scanner_strategy import _depth_block


_MAX_TICKER_AGE_MS = 90_000
_SHORTLIST_SIZE = 20


@dataclass(frozen=True, slots=True)
class Pair:
    market: str
    kind: int
    rules: MarketSnapshot | None

    @property
    def symbol(self) -> str:
        return self.market.replace("/", "")


@dataclass(frozen=True, slots=True)
class Ticker:
    market: str
    last: Decimal
    change_pct: Decimal
    volume: Decimal  # 24-hour turnover in USDT
    bid: Decimal
    ask: Decimal
    bid_qty: Decimal
    ask_qty: Decimal


def _rules(row: dict, market: str) -> MarketSnapshot | None:
    base = row["baseAsset"]
    enabled = row.get("spotTradingEnable")
    if (
        row.get("symbol") != base + "_USDT" or type(enabled) not in (int, bool) or enabled != 1
        or row.get("status", "TRADING") != "TRADING"
        or not isinstance(row.get("permissions"), list) or "SPOT" not in row["permissions"]
    ):
        return None
    # Translate the official spot flag to the schema used by the eight-market scanner.
    translated = dict(row, symbol=base + "USDT", status="TRADING", isSpotTradingAllowed=True)
    try:
        rules = _snapshot_rules({"symbols": [translated]}, market)
    except (VenueError, ArithmeticError):
        return None
    return rules if rules.min_notional > 0 else None


def parse_universe(payload: dict) -> dict[str, Pair]:
    """Count all identifiable USDT listings. Ambiguous or disabled entries cannot trade."""
    data = payload.get("data") if isinstance(payload, dict) else None
    rows = data.get("list") if isinstance(data, dict) else None
    if not isinstance(rows, list) or type(payload.get("code")) is not int or payload["code"] != 0:
        raise ValueError("Invalid Tokocrypto symbol directory.")
    pairs = {}
    for row in rows:
        if not isinstance(row, dict) or row.get("quoteAsset") != "USDT":
            continue
        base = row.get("baseAsset")
        # Numeric prefixes and Unicode token names are valid. Exclude path and query delimiters.
        if not isinstance(base, str) or not base.isalnum() or len(base) > 46 or base == "USDT":
            continue
        market = base + "/USDT"
        kind = row.get("type")
        if market in pairs or type(kind) is not int or kind not in (1, 3):
            pairs[market] = Pair(market, 0, None)
        else:
            pairs[market] = Pair(market, kind, _rules(row, market))
    if not pairs:
        raise ValueError("No USDT listing in the Tokocrypto directory.")
    return pairs


def eligible(pair: Pair, budget: Decimal) -> bool:
    """Check the minimum before quote-dependent lot rounding and exit validation."""
    return bool(pair.kind in (1, 3) and pair.rules and budget.is_finite() and budget > 0
                and pair.rules.min_notional * (1 + FEE_RESERVE) <= budget)


def _valid(ticker: Ticker) -> bool:
    positive = (ticker.last, ticker.bid, ticker.ask, ticker.bid_qty, ticker.ask_qty, ticker.volume)
    return (
        all(n.is_finite() and n > 0 for n in positive) and ticker.bid <= ticker.ask
        and ticker.change_pct.is_finite() and ticker.change_pct > -100
    )


def parse_tickers(payload: list, pairs: dict[str, Pair], now: int) -> dict[str, Ticker]:
    """Restrict the much larger upstream 24h feed to unambiguous, current main listings."""
    if not isinstance(payload, list):
        raise ValueError("Invalid bulk ticker response.")
    markets = {pair.symbol: name for name, pair in pairs.items() if pair.kind == 1}
    seen = set()
    tickers = {}
    for row in payload:
        symbol = row.get("symbol") if isinstance(row, dict) else None
        name = markets.get(symbol) if isinstance(symbol, str) else None
        if not name:
            continue
        if name in seen:
            tickers.pop(name, None)
            continue
        seen.add(name)
        stamp = row.get("closeTime")
        change = row.get("priceChangePercent")
        if (
            type(stamp) is not int or not -2_000 <= now - stamp <= _MAX_TICKER_AGE_MS
            or type(change) not in (str, int, Decimal)
        ):
            continue
        try:
            ticker = Ticker(
                name, _amount(row.get("lastPrice")), Decimal(change), _amount(row.get("quoteVolume")),
                _amount(row.get("bidPrice")), _amount(row.get("askPrice")),
                _amount(row.get("bidQty")), _amount(row.get("askQty")),
            )
            if _valid(ticker):
                tickers[name] = ticker
        except (VenueError, ArithmeticError):
            continue
    return tickers


def _momentum(change_pct: Decimal, peak: Decimal) -> Decimal:
    """Reward a rise up to the peak and progressively discount a larger jump."""
    return max(Decimal(-1), 1 - abs(change_pct / peak - 1))


def _priority(tick: Ticker, previous: Ticker | None, rules: MarketSnapshot, config: ForwardConfig,
              *, dynamic: bool = False) -> Decimal | None:
    cost = estimate_entry_cost(
        bid=tick.bid, ask=tick.ask, fee_rate=config.fee_rate,
        slippage=config.slippage, max_rise_bps=config.max_rise_bps,
    )
    book = replace(rules, bid=tick.bid, ask=tick.ask, bid_quantity=tick.bid_qty, ask_quantity=tick.ask_qty)
    if not cost.within_limit:
        return None
    if dynamic:
        from .horizon_rules import sized_limit
        if not sized_limit(book, config.order_limit, config.stop_loss):
            return None
    elif _depth_block(book, config):
        return None
    recent = Decimal(0)
    if previous and previous.market == tick.market and _valid(previous):
        recent = 100 * (tick.last / previous.last - 1)
    # Paper ranking only. A large jump loses its momentum bonus instead of winning by default.
    if recent >= 5 or tick.change_pct >= 40:
        return None
    depth = min(tick.bid * tick.bid_qty, tick.ask * tick.ask_qty)
    return (
        45 * _momentum(recent, Decimal(1)) + 30 * _momentum(tick.change_pct, Decimal(10))
        + 10 * tick.volume / (tick.volume + 1_000_000)
        + 10 * depth / (depth + 10 * config.order_limit)
        + 5 * 5 / (5 + cost.spread_bps)
    )


def shortlist(
    tickers: dict[str, Ticker], pairs: dict[str, Pair], config: ForwardConfig, previous: dict[str, Ticker],
    *, dynamic: bool = False,
) -> list[str]:
    """Rank up to 20 affordable two-sided books for candle analysis, never direct BUYs."""
    return ranked_markets(tickers, pairs, config, previous, dynamic=dynamic)[:_SHORTLIST_SIZE]


def ranked_markets(
    tickers: dict[str, Ticker], pairs: dict[str, Pair], config: ForwardConfig, previous: dict[str, Ticker],
    *, dynamic: bool = False,
) -> list[str]:
    """Apply the same market filters before any limit on the number of candidates."""
    ranked = []
    for name, tick in tickers.items():
        pair = pairs.get(name)
        if not pair or not eligible(pair, config.order_limit) or name != tick.market or not _valid(tick):
            continue
        try:
            score = _priority(tick, previous.get(name), pair.rules, config, dynamic=dynamic)
        except (ValueError, ArithmeticError):
            continue
        if score is not None:
            ranked.append((-score, name))
    return [name for _, name in sorted(ranked)]
