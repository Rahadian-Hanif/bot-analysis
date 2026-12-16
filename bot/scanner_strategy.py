"""Rank fresh USDT books and run a single shared paper balance across all assets."""

import json
from dataclasses import dataclass, field, replace
from decimal import Decimal

from .adaptive_model import assess, load_estimator
from .adaptive_strategy import Arm, advance
from .forward_paper import ForwardConfig, _MAX_SIGNAL_AGE_MS
from .live_exchange import MarketSnapshot
from .live_worker import FEE_RESERVE, _size
from .market import Candle
from .scalping_paper import _expected_close
from .scanner_activity import measure
from .scanner_feed import MARKETS


BTC = "BTC/USDT"
ZERO = Decimal(0)


def _fresh(book: MarketSnapshot, now: int) -> bool:
    return (
        book.quote_expires_ms is not None and book.quote_expires_ms > now
        and book.ask.is_finite() and book.bid.is_finite() and 0 < book.bid <= book.ask
        and all(q is not None and q.is_finite() and q >= 0 for q in (book.bid_quantity, book.ask_quantity))
    )


def _depth_block(book: MarketSnapshot, config: ForwardConfig) -> str | None:
    buy = _size(config.order_limit / (book.ask * (1 + FEE_RESERVE)), book.ask, book)
    sell = _size(buy * (1 - config.fee_rate) / (1 + FEE_RESERVE), book.bid, book)
    if not buy or not sell:
        return "Ukuran order di luar batas pasar."
    if book.ask_quantity < buy or book.bid_quantity < sell:
        return "Volume bid atau ask belum cukup."
    return None


def _rank(row: dict) -> tuple:
    """Prefer executable candidates, then forecast, probability, depth and tighter spread."""
    return (
        not row["admitted"], row["status"] != "ready",
        -row["estimated_net_usdt"] if row.get("estimated_net_usdt") is not None else float("inf"),
        -(row.get("probability") or 0),
        -min(row.get("bid_volume_usdt", 0), row.get("ask_volume_usdt", 0)),
        row.get("spread_bps", 0), row["market"],
    )


class Scanner:
    def __init__(self, config: ForwardConfig, models: dict[str, dict]):
        self.config = config
        self.models = models
        self.estimators = {
            name: load_estimator(model) for name, model in models.items() if model["status"] == "ready"
        }

    def scan(
        self, books: dict[str, MarketSnapshot], candles: dict[str, list[Candle]], now: int,
        *, markets: tuple[str, ...] = MARKETS,
    ) -> tuple[dict[str, MarketSnapshot], list[dict]]:
        fresh = {name: b for name, b in books.items() if name in markets and _fresh(b, now)}
        rows = []
        for name in markets:
            model = self.models[name]
            row = {
                "market": name, "samples": model["samples"], "signal": None, "admitted": False,
                "status": "no_quote", "reason": "Menunggu bid dan ask baru.",
            }
            rows.append(row)
            if name not in fresh:
                continue
            book = fresh[name]
            row.update(
                bid=str(book.bid), ask=str(book.ask), spread_bps=float(10000 * (book.ask / book.bid - 1)),
                bid_volume_usdt=float(book.bid_quantity * book.bid), ask_volume_usdt=float(book.ask_quantity * book.ask),
                status="no_candles", reason="Menunggu candle 5 menit yang lengkap.",
            )
            history = candles.get(name)
            if not history or history[-1].close_time != _expected_close(now, "5m"):
                continue
            try:
                score = assess(model, history, self.config, book, scanner_estimator=self.estimators.get(name))
            except (ValueError, ArithmeticError):
                continue
            row.update(score, status=model["status"])
            if score["signal_ms"] < self.config.started_ms or now - score["signal_ms"] > _MAX_SIGNAL_AGE_MS:
                if score["signal"] == "BUY" and score["admitted"]:
                    row["reason"] = "Sinyal BUY sudah lewat."
                row.update(signal="HOLD", admitted=False)
            # The BTC control uses the original adaptive admission policy. The
            # multi-market selector additionally checks both sides' depth.
            row["adaptive_admitted"] = row["admitted"]
            if row["admitted"]:
                block = _depth_block(book, self.config)
                if block:
                    row.update(admitted=False, reason=block)
        return fresh, sorted(rows, key=_rank)

    def scan_pair(
        self, books: dict[str, MarketSnapshot], candles: dict[str, list[Candle]], now: int,
    ) -> tuple[dict[str, MarketSnapshot], list[dict], list[dict]]:
        """Share the original scan. Only re-evaluate HOLD on a fresh upward breakout."""
        fresh, rows = self.scan(books, candles, now)
        enhanced = []
        for original in rows:
            name = original["market"]
            history = candles.get(name, []) if original.get("signal_ms") is not None else []
            row = dict(original, **measure(history), early=False)
            enhanced.append(row)
            if row["status"] != "ready" or row["signal"] != "HOLD" or not row["spike"]:
                continue
            if history[-1].close <= history[-2].high:
                row["reason"] = "Lonjakan tanpa penutupan di atas harga tertinggi candle sebelumnya."
                continue
            if now - row["signal_ms"] > _MAX_SIGNAL_AGE_MS or row["signal_ms"] < self.config.started_ms:
                row["reason"] = "Sinyal lonjakan sudah lewat."
                continue
            book = fresh[name]
            score = assess(
                self.models[name], history, self.config, book,
                scanner_estimator=self.estimators[name], breakout=True,
            )
            row.update(score, early=True)
            if row["admitted"]:
                block = _depth_block(book, self.config)
                row.update(admitted=not block, reason=block or "Lonjakan volume dan volatilitas lolos filter AI.")
            if not row["admitted"]:
                row["reason"] = "Lonjakan. " + row["reason"]
        return fresh, rows, sorted(enhanced, key=_rank)


def _execute(
    arm: Arm, name: str, row: dict, config: ForwardConfig, book: MarketSnapshot,
    now: int, other_value: Decimal = ZERO, other_risk_pnl: Decimal = ZERO,
) -> dict | None:
    signal = row["signal"] or "HOLD"
    block = "trend_down" if signal == "BUY" and not row["trend_up"] else None
    assessment = row if row.get("signal_ms") is not None else None
    if name == "btc" and assessment and row["adaptive_admitted"] != row["admitted"]:
        assessment = dict(row, admitted=row["adaptive_admitted"], reason="Filter AI Adaptive BTC lolos.")
    event = advance(
        arm, "adaptive", config, book, now, row.get("signal_ms"), signal, block, assessment,
        other_value=other_value, other_risk_pnl=other_risk_pnl,
    )
    if event:
        event.update(arm=name, market=row["market"])
        if event["action"] == "BUY":
            event["fee_asset"] = row["market"].split("/")[0]
    return event


@dataclass(slots=True)
class Holding:
    quantity: Decimal = ZERO
    cost: Decimal = ZERO
    bid: Decimal = ZERO


@dataclass(slots=True)
class Portfolio:
    arm: Arm = field(default_factory=Arm)
    open_market: str | None = None
    holdings: dict[str, Holding] = field(default_factory=dict)
    seen: dict[str, int] = field(default_factory=dict)

    @classmethod
    def decode(cls, payload: str) -> "Portfolio":
        data = json.loads(payload)
        data["arm"] = Arm.decode(json.dumps(data["arm"]))
        data["holdings"] = {
            symbol: Holding(**{key: Decimal(value) for key, value in lot.items()})
            for symbol, lot in data["holdings"].items()
        }
        return cls(**data)

    def report(self) -> dict:
        report = self.arm.report()
        report.pop("btc")
        report["skipped_buys"] = self.arm.buy_signals - self.arm.portfolio.buys
        return dict(report, open_market=self.open_market)

    def step(
        self, config: ForwardConfig, books: dict[str, MarketSnapshot], rows: list[dict], now: int,
    ) -> list[dict]:
        for name, lot in self.holdings.items():
            if name in books:
                lot.bid = books[name].bid
        candidates = []
        for row in rows:
            if row["signal"] != "BUY":
                continue
            if row["signal_ms"] <= self.seen.get(row["market"], 0):
                if row["admitted"]:
                    row.update(admitted=False, reason="Sinyal sudah dinilai pada candle ini.")
                continue
            candidates.append(row)
        signal_count = self.arm.buy_signals + len(candidates)
        for row in candidates:
            self.seen[row["market"]] = row["signal_ms"]

        # Never open a second position or spend against stale residual valuations.
        occupied = self.open_market
        missing = not self.holdings.keys() <= books.keys()
        selected = next((row for row in candidates if row["admitted"]), None)
        if occupied or missing:
            selected = None
        active = occupied or (selected["market"] if selected else None)
        events = []
        for row in candidates:
            if row is selected or row["market"] == occupied:
                continue
            reason = row["reason"]
            if row["admitted"]:
                if occupied:
                    reason = "Masih memegang posisi " + occupied + "."
                elif missing:
                    reason = "Menunggu harga sisa aset."
                else:
                    reason = "Peringkat lebih tinggi pada " + selected["market"] + "."
            events.append({
                "arm": "scanner", "market": row["market"], "action": "SKIP", "reason": reason,
                "signal_ms": row["signal_ms"], "observed_ms": now, "probability": row.get("probability"),
                "estimated_net_usdt": row.get("estimated_net_usdt"), "assessment": row,
            })
        if occupied and occupied not in books:
            self.arm.buy_signals = signal_count
            return events
        # Even without an order, mark all residual holdings and check the daily loss.
        if active is None:
            active = next(iter(books))
        target = next(row for row in rows if row["market"] == active)
        if not occupied and not selected:
            target = dict(target, signal="HOLD", signal_ms=None)
        lot = self.holdings.get(active, Holding())
        others = [value for name, value in self.holdings.items() if name != active]
        other_value = sum((v.bid * v.quantity * (1 - config.fee_rate) for v in others), ZERO)
        other_risk = sum((v.bid * v.quantity * (1 - FEE_RESERVE) - v.cost for v in others), ZERO)
        # The existing executor works on one base asset. Restore only that
        # coin's lot, keeping cash, realized P&L, drawdown and limits global.
        self.arm.portfolio = replace(self.arm.portfolio, btc=lot.quantity, cost=lot.cost)
        event = _execute(self.arm, "scanner", target, config, books[active], now, other_value, other_risk)
        self.arm.buy_signals = signal_count
        portfolio = self.arm.portfolio
        if portfolio.btc:
            self.holdings[active] = Holding(portfolio.btc, portfolio.cost, books[active].bid)
        else:
            self.holdings.pop(active, None)
        self.open_market = active if self.arm.opened_ms is not None else None
        if event:
            events.append(event)
        return events


def benchmark(arm: Arm, config: ForwardConfig, book: MarketSnapshot, row: dict, now: int) -> dict | None:
    return _execute(arm, "btc", row, config, book, now)
