"""Run matched current and aggressive paper strategies on public order books."""

import asyncio
import logging
import sqlite3
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from decimal import Decimal
from itertools import pairwise
from pathlib import Path

import httpx

from .aggressive_paper_filters import FilterSpec, decode_filter_specs, freeze_filter_specs
from .aggressive_paper_market import MARKETS, PaperMarkets
from .aggressive_paper_store import AggressivePaperStore, ArmObservation
from .config import INTERVAL_MS
from .forward_features import public_buy_features
from .forward_paper import ForwardConfig, _MAX_SIGNAL_AGE_MS
from .live_exchange import VenueError, _backoff
from .live_worker import JAKARTA
from .market import Candle, MarketDataError, fetch_candles
from .policy_paper import _read_json, _write_json
from .research import research_directory
from .strategy import Analysis, analyze
from .training_strategy import BPS


_TRIAL_FILE = "aggressive-paper-trial.json"
_STORE_FILE = "aggressive-paper.db"
_BTC = "BTC/USDT"
_FAST = "5m"
_NORMAL = "15m"
_PERIOD_MS = 10 * 86_400_000
_PERIOD_COUNT = 3
_POLL_SECONDS = 15
_QUOTE_GRACE_MS = 3 * _POLL_SECONDS * 1_000
_MIN_COVERAGE = 0.90
_NEEDED_CANDLES = 22
_SOURCE_TIMEOUT = 4
logger = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class _Rule:
    interval: str = _NORMAL
    signal_kind: str = "crossover"
    shorter_sma: bool = False
    exit_policy: str = "none"
    hold_minutes: int = 0


@dataclass(frozen=True, slots=True)
class _Experiment:
    id: str
    label: str
    market: str
    current_rule: str
    aggressive_rule: str
    current: _Rule = _Rule()
    aggressive: _Rule = _Rule()


def _meme_experiments() -> tuple[_Experiment, ...]:
    return tuple(
        _Experiment(
            f"{market.split('/')[0].lower()}-{hold}", f"Horizon {hold} menit", market,
            f"SMA 9/21 15m · keluar setelah {hold} menit",
            f"SMA 9/21 5m · keluar setelah {hold} menit",
            _Rule(signal_kind="buy_only", exit_policy="time", hold_minutes=hold),
            _Rule(_FAST, "buy_only", exit_policy="time", hold_minutes=hold),
        )
        for market in MARKETS[1:] for hold in (15, 45)
    )


_EXPERIMENTS = (
    _Experiment("sma", "SMA 9/21 utama", _BTC, "Crossover SMA 9/21 15m", "Crossover SMA 9/21 5m",
                aggressive=_Rule(_FAST)),
    _Experiment("forward", "Penyaring BUY forward", _BTC, "Ambang skor BUY tersimpan", "Ambang skor dikurangi 10 poin persentase"),
    _Experiment("two-hour", "Penyaring BUY horizon 2 jam", _BTC, "Perkiraan gerak mencapai impas", "Ambang gerak dikurangi 15 bps"),
    _Experiment("policy", "Penyaring peluang impas", _BTC, "Ambang peluang impas dan estimasi laba positif", "Ambang peluang impas lebih rendah"),
    _Experiment("quote", "Penyaring BUY bid/ask", _BTC, "Ambang peluang impas dan estimasi laba positif", "Estimasi laba hingga −0,01 USDT dapat masuk"),
    _Experiment("live-learning", "Penyaring belajar dari SELL live", _BTC, "Ambang transaksi serupa yang untung", "Ambang transaksi serupa yang untung lebih rendah"),
    _Experiment("timed-45", "Exit BTC 45 menit", _BTC, "Keluar saat masih rugi pada 45 menit", "Keluar saat masih rugi pada 30 menit",
                _Rule(exit_policy="loss", hold_minutes=45), _Rule(exit_policy="loss", hold_minutes=30)),
    _Experiment("timed-90", "Exit BTC 90 menit", _BTC, "Keluar saat masih rugi pada 90 menit", "Keluar saat masih rugi pada 60 menit",
                _Rule(exit_policy="loss", hold_minutes=90), _Rule(exit_policy="loss", hold_minutes=60)),
    _Experiment("scalping", "Scalping BTC", _BTC, "SMA 9/21 5m · tren 15m · pegang 15 menit",
                "SMA 5/13 5m · tren 15m · pegang 15 menit",
                _Rule(_FAST, "trend", exit_policy="time", hold_minutes=15),
                _Rule(_FAST, "trend", True, "time", 15)),
    *_meme_experiments(),
)
_FILTER_IDS = frozenset(("forward", "two-hour", "policy", "quote", "live-learning"))


def _now_ms() -> int:
    return time.time_ns() // 1_000_000


def _expected_close(now: int, interval: str) -> int:
    width = INTERVAL_MS[interval]
    return now // width * width - 1


@dataclass(frozen=True, slots=True)
class _Frame:
    close_ms: int
    standard: Analysis
    quicker: Analysis


def _frame(candles: list[Candle], interval: str, expected: int) -> _Frame | None:
    closed = [item for item in candles if item.close_time <= expected][-_NEEDED_CANDLES:]
    if len(closed) != _NEEDED_CANDLES or closed[-1].close_time != expected:
        return None
    width = INTERVAL_MS[interval]
    first = expected + 1 - len(closed) * width
    if any(
        row.open_time != first + i * width or row.close_time != row.open_time + width - 1
        for i, row in enumerate(closed)
    ):
        raise MarketDataError("Paper comparison needs consecutive finalized candles.")
    closes = [item.close for item in closed]
    return _Frame(expected, analyze(closes, 9, 21), analyze(closes, 5, 13))


@dataclass(slots=True)
class _SignalFeed:
    confirmed: dict[str, _Frame] = field(default_factory=dict)
    feature_ms: int | None = None
    features: tuple[float, ...] | None = None

    async def refresh(self, client: httpx.AsyncClient, market: str, now: int) -> None:
        tasks = []
        for interval in (_NORMAL, _FAST):
            expected = _expected_close(now, interval)
            latest = self.confirmed.get(interval)
            if latest is None or latest.close_ms < expected:
                tasks.append(self._read(client, market, interval, expected))
        if tasks:
            delay = max(await asyncio.gather(*tasks))
            if delay:
                raise VenueError("Public candles are throttled.", retry_after=delay)

    async def _read(self, client: httpx.AsyncClient, market: str, interval: str, expected: int) -> int:
        try:
            candles = await asyncio.wait_for(fetch_candles(client, market, interval, _NEEDED_CANDLES + 1),
                                             timeout=_SOURCE_TIMEOUT)
            result = _frame(candles, interval, expected)
        except (MarketDataError, httpx.HTTPError, TimeoutError) as error:
            return (_backoff(error.response) or 0) if isinstance(error, httpx.HTTPStatusError) else 0
        if result is not None:
            self.confirmed[interval] = result
        return 0

    def observation(self, rule: _Rule, observed: int, starts: int, *, admitted: bool = True) -> ArmObservation:
        options = {"exit_policy": rule.exit_policy, "hold_minutes": rule.hold_minutes}
        frame = self.confirmed.get(rule.interval)
        if (
            frame is None or frame.close_ms < starts or frame.close_ms != _expected_close(observed, rule.interval)
            or observed - frame.close_ms > _MAX_SIGNAL_AGE_MS
        ):
            return ArmObservation(**options)
        signal = (frame.quicker if rule.shorter_sma else frame.standard).signal
        if signal == "BUY" and rule.signal_kind == "trend":
            trend = self.confirmed.get(_NORMAL)
            required = _expected_close(frame.close_ms + 1, _NORMAL)
            if trend is None or trend.close_ms != required:
                return ArmObservation(**options)
            admitted = trend.standard.fast_ma_value > trend.standard.slow_ma_value
        if signal == "SELL" and rule.signal_kind == "buy_only":
            signal = "HOLD"
        return ArmObservation(frame.close_ms, signal, admitted, **options)

    async def refresh_features(
        self, client: httpx.AsyncClient, filters: dict[str, FilterSpec], starts: int, now: int,
    ) -> None:
        observation = self.observation(_Rule(), now, starts)
        if observation.signal != "BUY" or observation.signal_ms == self.feature_ms:
            return
        settings = next((spec.settings for spec in filters.values() if spec.status == "ready" and spec.settings), None)
        if settings is None:
            return
        try:
            self.features = await asyncio.wait_for(
                public_buy_features(client, observation.signal_ms, settings), timeout=_SOURCE_TIMEOUT,
            )
        except (ValueError, ArithmeticError, httpx.HTTPError, TimeoutError) as error:
            retry = _backoff(error.response) if isinstance(error, httpx.HTTPStatusError) else None
            if retry:
                raise VenueError("Public BUY features are throttled.", retry_after=retry) from None
            self.features = None
        self.feature_ms = observation.signal_ms


def _config(trial: dict, starts: int, ends: int) -> ForwardConfig:
    return ForwardConfig(
        started_ms=starts, ends_ms=ends, model_generated_ms=trial["frozen_ms"],
        fee_rate=Decimal(trial["fee_bps"]) / BPS, order_limit=Decimal(trial["order_limit_usdt"]),
        stop_loss=Decimal(trial["stop_loss_pct"]) / 100, max_daily_loss=Decimal(trial["max_daily_loss_usdt"]),
        max_position=Decimal(trial["max_position_usdt"]), max_rise_bps=Decimal(trial["max_rise_bps"]),
        cutoff=0.0, model=None, slippage=Decimal(trial["slippage_bps"]) / BPS,
    )


def _freeze_trial(directory: Path) -> dict:
    path = directory / _TRIAL_FILE
    saved = _read_json(path)
    if saved is not None:
        return saved
    now = _now_ms()
    width = INTERVAL_MS[_FAST]
    starts = (now // width + 1) * width
    local_end = datetime.fromtimestamp((starts + _PERIOD_MS) / 1000, JAKARTA)
    first_midnight = local_end.replace(hour=0, minute=0, second=0, microsecond=0)
    if local_end != first_midnight:
        first_midnight += timedelta(days=1)
    first_end = int(first_midnight.timestamp()) * 1_000
    trial = {
        "frozen_ms": now, "bounds_ms": [starts, *(first_end + index * _PERIOD_MS for index in range(_PERIOD_COUNT))],
        "order_limit_usdt": "8", "max_daily_loss_usdt": "1", "fee_bps": "40.44",
        "stop_loss_pct": "3", "max_position_usdt": "250", "max_rise_bps": "120", "slippage_bps": "10",
    }
    _config(trial, starts, first_end)
    _write_json(path, trial)
    return trial


def _filter_path(directory: Path, starts: int) -> Path:
    return directory / f"aggressive-paper-filters-{starts}.json"


def _filters(directory: Path, starts: int) -> dict[str, FilterSpec]:
    path = _filter_path(directory, starts)
    saved = _read_json(path)
    if saved is None:
        snapshots = freeze_filter_specs(directory, cutoff_ms=starts)
        decoded = decode_filter_specs(snapshots)
        display = {
            name: {"status": spec.status, "current_rule": spec.current_rule, "aggressive_rule": spec.aggressive_rule}
            for name, spec in decoded.items()
        }
        _write_json(path, {"specs": snapshots, "display": display})
        return decoded
    return decode_filter_specs(saved["specs"])


def _observe_pairs(
    market: str, feed: _SignalFeed, filters: dict[str, FilterSpec], observed: int, starts: int,
) -> dict[str, tuple[ArmObservation, ArmObservation]]:
    pairs = {}
    for experiment in _EXPERIMENTS:
        if experiment.market != market:
            continue
        spec = filters.get(experiment.id)
        if experiment.id in _FILTER_IDS and (spec is None or spec.status != "ready"):
            continue
        current = feed.observation(experiment.current, observed, starts)
        aggressive = feed.observation(experiment.aggressive, observed, starts)
        if spec is not None and current.signal == "BUY":
            features = feed.features if feed.feature_ms == current.signal_ms else None
            current_allowed, aggressive_allowed = spec.admit(features)
            current, aggressive = (
                ArmObservation(current.signal_ms, current.signal, current_allowed),
                ArmObservation(aggressive.signal_ms, aggressive.signal, aggressive_allowed),
            )
        pairs[experiment.id] = current, aggressive
    return pairs


async def _observe_market(
    client: httpx.AsyncClient, market: str, feed: _SignalFeed, books: PaperMarkets,
    filters: dict[str, FilterSpec], store: AggressivePaperStore, config: ForwardConfig,
) -> int:
    try:
        await feed.refresh(client, market, _now_ms())
        if market == _BTC:
            await feed.refresh_features(client, filters, config.started_ms, _now_ms())
        quote = await books.quote(client, market)
        observed = _now_ms()
        if quote.quote_expires_ms is None or observed >= quote.quote_expires_ms or observed >= config.ends_ms:
            return 0
        pairs = _observe_pairs(market, feed, filters, observed, config.started_ms)
        await asyncio.to_thread(store.observe, config, quote, observed, pairs)
    except VenueError as error:
        logger.warning("Paired paper market %s delayed (%s)", market, type(error).__name__)
        return error.retry_after or 0
    except (OSError, sqlite3.Error, ValueError, ArithmeticError, httpx.HTTPError) as error:
        logger.warning("Paired paper market %s skipped (%s)", market, type(error).__name__)
    return 0


def _row_status(row: dict | None, now: int, starts: int, ends: int) -> str:
    if row is None:
        return "waiting" if now < ends else "no_data"
    stale = min(now, ends) - row["last_observed_ms"] > _QUOTE_GRACE_MS
    if now < ends:
        return "stale" if stale else "running"
    required = (ends - starts) / (_POLL_SECONDS * 1_000) * _MIN_COVERAGE
    return "incomplete" if stale or row["quote_samples"] < required else "complete"


def read_aggressive_paper_report(directory: Path | None = None, *, now_ms: int | None = None) -> dict | None:
    directory = directory if directory is not None else research_directory()
    trial = _read_json(directory / _TRIAL_FILE)
    if trial is None:
        return None
    now = _now_ms() if now_ms is None else now_ms
    data = AggressivePaperStore(directory / _STORE_FILE).report()
    first, *_, end = trial["bounds_ms"]
    periods = []
    for starts, ends in pairwise(trial["bounds_ms"]):
        saved = _read_json(_filter_path(directory, starts))
        filter_specs = saved["display"] if saved else {}
        series = []
        for experiment in _EXPERIMENTS:
            row = data.get(starts, {}).get(experiment.id)
            spec = filter_specs.get(experiment.id)
            status = spec["status"] if spec and spec["status"] != "ready" else _row_status(row, now, starts, ends)
            series.append({
                "id": experiment.id, "label": experiment.label, "market": experiment.market, "status": status,
                "current_rule": spec["current_rule"] if spec else experiment.current_rule,
                "aggressive_rule": spec["aggressive_rule"] if spec else experiment.aggressive_rule,
                "last_observed_ms": row["last_observed_ms"] if row else None,
                "quote_samples": row["quote_samples"] if row else 0, "arms": row["arms"] if row else None,
            })
        if now < starts:
            status = "waiting"
        elif now < ends:
            status = "running" if data.get(starts) else "waiting"
        elif not data.get(starts):
            status = "no_data"
        else:
            status = "complete" if all(item["status"] == "complete" for item in series) else "incomplete"
        periods.append({"starts_ms": starts, "ends_ms": ends, "status": status, "experiments": series})
    return {
        "mode": "paper", "status": "complete" if now >= end else "running" if data else "waiting",
        "started_ms": first, "ends_ms": end, "order_limit_usdt": trial["order_limit_usdt"],
        "max_daily_loss_usdt": trial["max_daily_loss_usdt"], "fee_bps": trial["fee_bps"],
        "quote_interval_seconds": _POLL_SECONDS, "periods": periods,
    }


async def run() -> None:
    directory = research_directory()
    directory.mkdir(parents=True, exist_ok=True)
    trial = await asyncio.to_thread(_freeze_trial, directory)
    store = AggressivePaperStore(directory / _STORE_FILE)
    await asyncio.to_thread(store.initialize)
    books = PaperMarkets()
    feeds = {market: _SignalFeed() for market in MARKETS}
    logger.info("Loaded %d paired paper experiments", len(_EXPERIMENTS))
    async with httpx.AsyncClient(timeout=8, trust_env=False, follow_redirects=False) as client:
        for starts, ends in pairwise(trial["bounds_ms"]):
            now = _now_ms()
            if now >= ends:
                continue
            # The first fit can be collected at startup. Later fits freeze only when their periods begin.
            if starts != trial["bounds_ms"][0] and now < starts:
                await asyncio.sleep((starts - now) / 1_000)
            filters = await asyncio.to_thread(_filters, directory, starts)
            await asyncio.sleep(max(0, (starts - _now_ms()) / 1_000))
            config = _config(trial, starts, ends)
            while _now_ms() < ends:
                started = time.monotonic()
                retry = max(await asyncio.gather(*(
                    _observe_market(client, market, feed, books, filters, store, config) for market, feed in feeds.items()
                )))
                remaining = _POLL_SECONDS - (time.monotonic() - started)
                sleep = max(0, min(remaining, (ends - _now_ms()) / 1_000), retry)
                await asyncio.sleep(sleep)
    logger.info("Paired aggressive paper comparison completed")
    await asyncio.Event().wait()


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    logging.getLogger("httpx").setLevel(logging.WARNING)
    asyncio.run(run())
