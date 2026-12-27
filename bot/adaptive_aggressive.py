"""Paired paper test: current combined scanner versus an extra risk-adjusted burst entry."""

import asyncio
import logging
from copy import deepcopy
from decimal import Decimal

import httpx

from . import adaptive_aggressive_store as store, multi_signals, settled_risk
from .adaptive_aggressive_feed import PaperFeed
from .adaptive_aggressive_portfolio import _quote, step
from .full_feed import Public
from .horizon_rules import safe_size
from .live_entry_cost import estimate_entry_cost
from .quote_paper import _now_ms
from .research import research_directory
from .training_strategy import BAR_MS


logger = logging.getLogger(__name__)
_CLOSE_ONLY = 240 * 60_000


def _reference(config, state, arm, report, books, candles, now):
    """Apply the existing strategy to this arm's paper history, not account balances."""
    row = multi_signals.pick(report, now, cooldowns=state[arm]["cooldowns"])
    if not row:
        return []
    market = row["market"]
    book = books.get(market)
    if (market not in candles or not candles[market] or candles[market][-1].close_time != row["signal_ms"]
            or not _quote(book, now, row["signal_ms"] + 1)):
        return []
    ceiling = Decimal(120)
    if row.get("adaptive_cost") is True:
        ceiling = min(Decimal(135), Decimal(str(row["allowed_bps"])))
    cost = estimate_entry_cost(bid=book.bid, ask=book.ask, fee_rate=config.fee_rate,
                               slippage=config.slippage, max_rise_bps=ceiling)
    if not cost.within_limit:
        return []
    cap = min(config.order_limit, Decimal(row["order_limit_usdt"]))
    current = dict(row, spread_bps=float((book.ask / book.bid - 1) * 10_000))
    risk = settled_risk.assess(state["history"][arm], current, cap, now)
    if risk["level"] == "high":
        return []
    return [dict(market=market, signal_ms=row["signal_ms"], trigger=row["trigger"],
                 risk=risk["level"], budget=risk["cap_usdt"], reason=row["reason"],
                 minutes=row["horizon_minutes"], estimate=row["estimated_net_usdt"], wins=row["wins"])]


def _apply_tier(history, row, features, book, config, now):
    """A pair's own paper losses may veto or shrink even a strong model signal."""
    budget = Decimal(row["budget"])
    # The shared support rule uses a 25-example scale, the burst model uses 15.
    support = dict(row, horizon_minutes=row["minutes"], wins=row["wins"] * 25 // row["neighbors"],
                   volatility_bps=features["volatility_pct"] * 100,
                   spread_bps=float((book.ask / book.bid - 1) * 10_000))
    tier = settled_risk.assess(history, support, budget, now)
    cap = min(budget, Decimal(tier["cap_usdt"]))
    if tier["level"] == "high" or not safe_size(book, cap, config.stop_loss):
        row.update(admitted=False, risk="high", budget="0", score=0.,
                   reason=tier["reason"] if tier["level"] == "high" else "Lot tidak cukup pada batas risiko.")
    elif tier["level"] == "medium":
        ratio = float(cap / budget)
        row.update(risk="medium", budget=str(cap), score=row["score"] * ratio, estimate=row["estimate"] * ratio)


def _decide(state, config, signal, patterns, model, books, now):
    """Score once on the first current post-close book, even while a wallet is occupied."""
    decisions = []
    for market, x in patterns.items():
        if market in state["seen"] or x["signal_ms"] != signal:
            continue
        book = books.get(market)
        if not _quote(book, now, signal + 1):
            continue
        row = model.predict(x, book, config)
        row.update(market=market, signal_ms=signal, trigger="Adaptive Aggressive",
                   bid=str(book.bid), ask=str(book.ask), volume_ratio=x["volume_ratio"],
                   momentum_5_pct=x["momentum_5_pct"], accel_5_pp=x["accel_5_pp"])
        if row["admitted"]:
            _apply_tier(state["history"]["aggressive"], row, x, book, config, now)
        decisions.append(row)
        state["seen"][market] = True
        state["patterns"] += 1
        state["qualified"] += int(row["admitted"])
    decisions.sort(key=lambda v: (-v["score"], -v["volume_ratio"], v["market"]))
    latest = state["latest"]
    if decisions and (not latest or latest["signal_ms"] != signal or not latest["admitted"]
                      or decisions[0]["score"] > latest["score"]):
        state["latest"] = decisions[0]
    return decisions


def advance(previous, config, *, now, signal, total, ready, books, candles, patterns, model, report, feed_issue):
    state = deepcopy(previous)
    if signal != state["signal_ms"]:
        state.update(signal_ms=signal, seen={})
    state.update(observed_ms=now, total=total, ready=ready, trained=model.trained if model else 0,
                 note=feed_issue)
    decisions = []
    candidates = {arm: [] for arm in store.ARMS}
    if now >= config.ends_ms and not any(state[a]["position"] for a in store.ARMS):
        state["note"] = None
    elif now >= config.ends_ms - _CLOSE_ONLY:
        state["note"] = "Hanya memantau SELL menjelang akhir uji."
    elif not model or model.trained < 15 or (now - signal <= 60_000 and model.cutoff != signal):
        state["note"] = "Menunggu riwayat AI yang sudah terukur. Kedua strategi menunda BUY."
    elif config.started_ms <= signal + 1 and 0 < now - signal <= 60_000 and not feed_issue:
        stamp = (report or {}).get("last_observed_ms", 0)
        coverage = (report or {}).get("coverage") or {}
        if (not ready or not report or report.get("mode") != "combined"
                or report.get("status") not in ("running", "partial")
                or not report["started_ms"] <= signal < now < report["ends_ms"] - multi_signals.HOLD_MS
                or not signal < stamp <= now or now - stamp > 25_000 or coverage.get("reason")
                or not coverage.get("ready") or not signal < (coverage.get("ticker_ms") or 0) <= stamp):
            state["note"] = "Menunggu pembanding pada candle yang sama. Kedua strategi menunda BUY."
        else:
            if state.get("paired_ms") != signal + 1:
                state.update(paired_ms=signal + 1, paired=state.get("paired", 0) + 1)
            decisions = _decide(state, config, signal, patterns, model, books, now)
            for arm in store.ARMS:
                candidates[arm] = _reference(config, state, arm, report, books, candles, now)
            # The challenger retains ordinary admissions but prefers a qualified burst.
            candidates["aggressive"] = [v for v in decisions if v["admitted"]] + candidates["aggressive"]
    for arm in store.ARMS:
        wallet = state[arm]
        step(wallet, now, config, books, candles, candidates[arm], aggressive=arm == "aggressive")
        if wallet["sells"] > previous[arm]["sells"]:
            state["history"][arm].append(wallet["last"])
            state["history"][arm] = [t for t in state["history"][arm]
                                     if now - t["closed_ms"] < 7 * 86_400_000]
    return state, decisions


async def run():
    config, state = store.initialize(_now_ms())
    async with httpx.AsyncClient(timeout=6, trust_env=False, follow_redirects=False) as client:
        source = PaperFeed(Public(client), config, research_directory())
        stream = asyncio.create_task(source.feed.stream.run())
        try:
            while state["observed_ms"] < config.ends_ms or any(state[a]["position"] for a in store.ARMS):
                if stream.done():
                    await stream
                    raise RuntimeError("Paper stream stopped")
                try:
                    packet = await source.snapshot(state)
                    if packet["now"] > state["observed_ms"]:
                        updated, decisions = advance(state, config, **packet)
                        await asyncio.to_thread(store.save, state, updated, decisions)
                        state = updated
                except (OSError, ArithmeticError, KeyError, TypeError, ValueError, httpx.HTTPError) as error:
                    logger.warning("Paper observation delayed (%s)", type(error).__name__)
                await asyncio.sleep(3 if _now_ms() % BAR_MS < 60_000 or
                                    any(state[a]["position"] for a in store.ARMS) else 8)
        finally:
            stream.cancel()
            await asyncio.gather(stream, return_exceptions=True)
    await asyncio.Event().wait()


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    logging.getLogger("httpx").setLevel(logging.WARNING)
    asyncio.run(run())
