"""Independent learning service. The only writable mount is its own evaluation volume."""

import asyncio
import json
import logging
import os
import sqlite3
from contextlib import closing
from decimal import Decimal

import httpx

from . import combined_scan, home_quotes, live_turbo, market_radar, turbo_forecast
from . import profit_evaluation as evaluation
from .aggressive_paper_market import _MAX_BOOK_AGE_MS
from .config import Settings
from .diagnostic_quotes import QuoteFeed
from .full_feed import Public, _next_book
from .horizon_rules import safe_size
from .live_exchange import VenueError
from .missed_features import candle_features
from .profit_live import SCORE_VERSION, directory
from .profit_model import MINUTE, bucket, entry_cost, estimate
from .quote_paper import _now_ms
from .research import research_directory

logger = logging.getLogger(__name__)
ERRORS = (sqlite3.Error, ArithmeticError, TypeError, ValueError, KeyError, OSError, httpx.HTTPError, VenueError)


def publish(name, data):
    target = directory() / name
    tmp = target.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, allow_nan=False, separators=(",", ":")), encoding="utf-8")
    os.replace(tmp, target)


def candidates(now):
    source = research_directory()
    radar = market_radar.read_report(source, now)
    groups = {"1m": [], "5m": []}
    for row in live_turbo.shortlist(radar, now, {}):
        groups["1m"].append((row["market"], row["change_1m_pct"], row["volume_1m_ratio"], 120))
    signal = now // 300_000 * 300_000 - 1
    if now - signal > MINUTE:
        return groups
    report = combined_scan.read_report(source, now)
    if not report or report["status"] not in ("running", "partial"):
        return groups
    groups["scan"] = report
    rows = [r for r in report["markets"] if r.get("signal_ms") == signal and r.get("signal") == "BUY"
            and r.get("status") == "ready" and not r.get("tracking_only")]
    inputs = [dict(id=r["market"], signal=signal, observed=now, market=r["market"], kind=r["kind"]) for r in rows]
    features = candle_features(source, inputs)
    for row in rows:
        x = features.get(row["market"])
        if x and "volume_ratio" in x:
            cap = row["allowed_bps"] if row.get("adaptive_cost") is True else 120
            groups["5m"].append((row["market"], x["momentum_5_pct"], x["volume_ratio"], cap))
    return groups


def observe(start, models, groups, books, settings, now):
    quotes = {"1m": {}, "5m": {}}
    frame = dict(version=SCORE_VERSION, observed=now, fitted=models["5m"]["cutoff"], models=models, quotes=quotes)
    live = evaluation.reviews(start, now-20*MINUTE)
    try:
        decisions = home_quotes.decisions(start, now, settings)
    except ERRORS as error:
        logger.warning("Turbo decision observations delayed: %s", type(error).__name__)
        decisions = []
    with closing(evaluation.connect()) as db, db:
        evaluation.import_reviews(db, live)
        home_quotes.capture(db, decisions)
        evaluation.settle(db, books, now, settings)
        by_name = {name: (kind, *item) for (name, kind), item in books.items()}
        for source, minutes in (("1m", 1), ("5m", 5)):
            width = minutes * MINUTE
            signal = now // width * width - 1
            if signal < start or now - signal > MINUTE:
                continue
            entries = []
            for name, change, volume, cap in groups[source]:
                if name not in by_name:
                    continue
                kind, stamp, book = by_name[name]
                if not signal < stamp <= now < book.quote_expires_ms:
                    continue
                try:
                    friction = entry_cost(book, settings.live_fee_rate, settings.slippage)
                    key = bucket(change, volume, friction["spread"])
                    short = None
                    if source == "1m":
                        forecasts = turbo_forecast.score(frame, signal, now, change, volume, friction["spread"]) or {}
                        score, short = forecasts.get("m5"), forecasts.get("m3")
                    else:
                        score = estimate(models[source], key)
                    quantity = safe_size(book, Decimal(8), settings.stop_loss)
                    if not quantity:
                        continue
                except ERRORS:
                    continue
                quotes[source][name] = dict(**friction, score=score, m3=short, signal=signal, stamp=stamp,
                                            expires=book.quote_expires_ms)
                entry = dict(ask=str(book.ask), ask_volume_usdt=str(book.ask * book.ask_quantity),
                             order_limit_usdt="8", quantity=str(quantity),
                             fee=str(settings.live_fee_rate), slip=str(settings.slippage))
                entries.append(dict(**friction, key=key, market=name, kind=kind, cap=cap,
                                    score=score, m3=short, entry=entry))
            evaluation.capture(db, source, signal, now, entries, scan=groups.get("scan"), frame=frame,
                               max_bps=float(settings.live_max_entry_rise_bps))
    publish("scores.json", frame)


def wanted(now):
    with closing(evaluation.connect()) as db:
        return [r[0] for r in db.execute("""SELECT DISTINCT market FROM samples
            WHERE state='pending' AND kind=3 AND due<=?""", (now,))]


async def run():
    settings = Settings.from_env()
    start = evaluation.initialize(_now_ms(), settings)
    feed = QuoteFeed()
    stream = asyncio.create_task(feed.run())
    models = job = None
    retry = updated = 0
    async with httpx.AsyncClient(timeout=3, trust_env=False, follow_redirects=False) as client:
        api = Public(client)
        while True:
            if stream.done():
                await stream
                raise RuntimeError("Public price stream stopped")
            now = _now_ms()
            try:
                # Subscribe once for all standard listings to avoid churn on a busy minute.
                feed.set_markets({(p.market, p.kind) for p in feed._pairs.values() if p.rules})
                if job and job.done():
                    completed, job = job, None
                    models = completed.result()
                if job is None and now >= retry:
                    retry = now + (300_000 if models else 30_000)
                    job = asyncio.create_task(asyncio.to_thread(evaluation.train, now, settings))
                if models:
                    groups = await asyncio.to_thread(candidates, now)
                    names = set(await asyncio.to_thread(wanted, now))
                    names.update(item[0] for key in ("1m", "5m") for item in groups[key])
                    other = [feed._pairs[n] for n in names if feed.rules(n, 3)]
                    extra = await asyncio.gather(*(_next_book(api, p) for p in other), return_exceptions=True)
                    current = _now_ms()
                    books = feed.books(current)
                    for pair, book in zip(other, extra):
                        if not isinstance(book, BaseException):
                            books[pair.market, 3] = book.quote_expires_ms - _MAX_BOOK_AGE_MS, book
                    if current // MINUTE != now // MINUTE:
                        groups = {"1m": [], "5m": []}
                    await asyncio.to_thread(observe, start, models, groups, books, settings, current)
                    if current >= updated:
                        report = await asyncio.to_thread(evaluation.summary, start, current, models)
                        publish("report.json", report)
                        updated = current + 15_000
            except ERRORS as error:
                logger.warning("Observation delayed: %s", type(error).__name__)
                if not job:
                    retry = min(retry, now+30_000)
            await asyncio.sleep(3)


if __name__ == "__main__":
    asyncio.run(run())
