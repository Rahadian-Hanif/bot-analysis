"""Compare independent DOGE and PEPE paper BUYs over a fresh 30-day period."""

import asyncio
import logging
import sqlite3
import time
from dataclasses import asdict, dataclass
from decimal import Decimal
from pathlib import Path
from statistics import median

import httpx

from .breakeven_report import _break_even_bps, _cached_bars
from .buy_horizon_audit import audit_buy_horizons
from .config import Settings
from .order_market import MarketRulesError, fetch_market_rules
from .research import research_directory
from .training_market import TrainingBar, load_training_bars
from .training_strategy import BPS, HOUR_MS
from .two_hour_paper import _read_json, _write_json


_TRIAL_FILE = "meme-paper-trial.json"
_REPORT_FILE = "meme-paper-report.json"
_DEPTH_URL = "https://www.tokocrypto.site/api/v3/depth"
_MARKETS = ("DOGE/USDT", "PEPE/USDT")
_HORIZONS_MINUTES = (15, 45)
_DURATION_MS = 30 * 24 * HOUR_MS
_WARMUP_MS = 6 * HOUR_MS
_FINALIZATION_DELAY_MS = 20_000
_RETRY_SECONDS = 60
_SPREAD_SAMPLES = 5
_SPREAD_SAMPLE_INTERVAL_SECONDS = 5
_VERSION = 1
logger = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class _Market:
    market: str
    spread_bps: Decimal
    minimum_notional_usdt: Decimal | None


@dataclass(frozen=True, slots=True)
class _Trial:
    frozen_ms: int
    start_ms: int
    end_ms: int
    order_limit_usdt: Decimal
    fee_bps: Decimal
    slippage_bps: Decimal
    spread_samples: int
    markets: tuple[_Market, ...]

    @property
    def final_coverage_ms(self) -> int:
        # Finalized bars for every last-hour BUY, including its 45-minute checkpoint.
        return self.end_ms + HOUR_MS


def _now_ms() -> int:
    return time.time_ns() // 1_000_000


def read_meme_paper_report(directory: Path | None = None) -> dict | None:
    directory = directory if directory is not None else research_directory()
    report = _read_json(directory / _REPORT_FILE)
    if report is not None and (
        report.get("mode") != "paper" or report.get("status") not in {"waiting", "running", "settling", "complete"}
        or not isinstance(report.get("markets"), list)
    ):
        raise ValueError("Invalid DOGE and PEPE paper report")
    return report


async def _spread_bps(client: httpx.AsyncClient, market: str) -> Decimal:
    response = await client.get(
        _DEPTH_URL, params={"symbol": market.replace("/", ""), "limit": 5}, headers={"Cache-Control": "no-cache"},
    )
    response.raise_for_status()
    payload = response.json(parse_float=Decimal)
    book = payload.get("data", payload) if isinstance(payload, dict) else {}
    try:
        bid = Decimal(book["bids"][0][0])
        ask = Decimal(book["asks"][0][0])
    except (IndexError, KeyError, TypeError, ArithmeticError):
        raise ValueError("Incomplete public order book for paper spread.") from None
    if not bid.is_finite() or not ask.is_finite() or not 0 < bid <= ask:
        raise ValueError("Invalid public bid or ask for paper spread.")
    return (ask - bid) * 2 * BPS / (ask + bid)


async def _load_trial(client: httpx.AsyncClient, directory: Path) -> _Trial:
    path = directory / _TRIAL_FILE
    stored = await asyncio.to_thread(_read_json, path)
    if stored is not None:
        return _Trial(
            stored["frozen_ms"], stored["start_ms"], stored["end_ms"],
            Decimal(stored["order_limit_usdt"]), Decimal(stored["fee_bps"]), Decimal(stored["slippage_bps"]),
            stored["spread_samples"], tuple(_Market(
                row["market"], Decimal(row["spread_bps"]),
                Decimal(row["minimum_notional_usdt"]) if row["minimum_notional_usdt"] is not None else None,
            ) for row in stored["markets"]),
        )

    budget = Decimal(8)
    rules = await asyncio.gather(*(fetch_market_rules(client, market) for market in _MARKETS))
    if any(rule.min_notional is not None and rule.min_notional > budget for rule in rules):
        raise ValueError("The paper BUY budget is below the exchange minimum.")
    snapshots = []
    for index in range(_SPREAD_SAMPLES):
        snapshots.append(await asyncio.gather(*(_spread_bps(client, market) for market in _MARKETS)))
        if index + 1 < _SPREAD_SAMPLES:
            await asyncio.sleep(_SPREAD_SAMPLE_INTERVAL_SECONDS)

    markets = tuple(
        _Market(market, median(spreads), rule.min_notional)
        for market, spreads, rule in zip(_MARKETS, zip(*snapshots), rules, strict=True)
    )
    frozen = _now_ms()
    start = (frozen // HOUR_MS + 1) * HOUR_MS
    trial = _Trial(frozen, start, start + _DURATION_MS, budget, Decimal("40.44"), Decimal(10),
                   _SPREAD_SAMPLES, markets)
    await asyncio.to_thread(_write_json, path, {"schema_version": _VERSION, **asdict(trial)})
    return trial


def _cache_path(directory: Path, market: str) -> Path:
    return directory / f"meme-paper-{market.lower().replace('/', '-')}-bars.db"


async def _get_bars(
    client: httpx.AsyncClient, directory: Path, market: str, start_ms: int, last_end_ms: int, target_ms: int,
) -> list[TrainingBar]:
    path = _cache_path(directory, market)
    warmup_start = start_ms - _WARMUP_MS
    fetch_start = last_end_ms if last_end_ms > start_ms else warmup_start
    fresh = await load_training_bars(client, path, fetch_start, target_ms, symbol=market.replace("/", ""))
    if fetch_start == warmup_start:
        return fresh
    history = await asyncio.to_thread(_cached_bars, path, warmup_start, fetch_start)
    return history + fresh


def _market_result(trial: _Trial, market: _Market, bars: list[TrainingBar], target_ms: int) -> dict:
    adjustment = (trial.slippage_bps + market.spread_bps / 2) / BPS
    fee = trial.fee_bps / BPS
    if bars:
        budget = trial.order_limit_usdt
        settings = Settings(
            symbol=market.market, interval="15m", initial_quote=budget, trade_quote=budget,
            max_position_quote=budget, max_daily_loss_quote=budget, stop_loss=Decimal("0.03"),
            fee_rate=fee, slippage=adjustment, poll_seconds=30, fast_ma=9, slow_ma=21,
        )
        result = audit_buy_horizons(
            bars, settings, trial.start_ms, target_ms, horizons_minutes=_HORIZONS_MINUTES,
            entry_end_ms=min(trial.end_ms, target_ms), matched_signals=True,
        )
    else:
        result = {"buy_signals": 0, "horizons": [{
            "minutes": minutes, "eligible_signals": 0, "breakeven_count": 0, "breakeven_pct": None,
            "median_net_bps": None, "median_net_usdt": None,
        } for minutes in _HORIZONS_MINUTES]}
    return {**asdict(market), "break_even_bps": _break_even_bps(fee, adjustment), **result}


async def refresh_meme_paper(
    client: httpx.AsyncClient, directory: Path, trial: _Trial, previous: dict | None, *, now_ms: int,
) -> dict:
    available = (now_ms - _FINALIZATION_DELAY_MS) // HOUR_MS * HOUR_MS
    target = max(trial.start_ms, min(trial.final_coverage_ms, available))
    last_end = trial.start_ms
    if previous is not None:
        if (previous["frozen_ms"], previous["start_ms"], previous["end_ms"]) != (
            trial.frozen_ms, trial.start_ms, trial.end_ms,
        ):
            raise ValueError("The report does not match the frozen DOGE and PEPE trial.")
        last_end = previous["observed_until_ms"]
        if target <= last_end:
            return previous

    bars_by_market = [[] for _ in trial.markets]
    if target > trial.start_ms:
        bars_by_market = await asyncio.gather(*(
            _get_bars(client, directory, market.market, trial.start_ms, last_end, target) for market in trial.markets
        ))
    markets = await asyncio.gather(*(
        asyncio.to_thread(_market_result, trial, market, bars, target)
        for market, bars in zip(trial.markets, bars_by_market, strict=True)
    ))
    if target == trial.start_ms:
        status = "waiting"
    elif target < trial.end_ms:
        status = "running"
    else:
        status = "complete" if target == trial.final_coverage_ms else "settling"
    report = {
        "schema_version": _VERSION, "mode": "paper", "status": status, "interval": "15m",
        "generated_ms": now_ms, "frozen_ms": trial.frozen_ms, "start_ms": trial.start_ms, "end_ms": trial.end_ms,
        "observed_until_ms": target, "order_limit_usdt": trial.order_limit_usdt, "fee_bps": trial.fee_bps,
        "slippage_bps": trial.slippage_bps, "spread_samples": trial.spread_samples, "markets": markets,
    }
    await asyncio.to_thread(_write_json, directory / _REPORT_FILE, report)
    return report


async def run() -> None:
    directory = research_directory()
    directory.mkdir(parents=True, exist_ok=True)
    async with httpx.AsyncClient(timeout=12, trust_env=False, follow_redirects=False) as client:
        while True:
            try:
                trial = await _load_trial(client, directory)
            except (OSError, ArithmeticError, ValueError, httpx.HTTPError, MarketRulesError) as error:
                logger.warning("DOGE and PEPE paper initialization postponed (%s)", type(error).__name__)
                await asyncio.sleep(_RETRY_SECONDS)
            else:
                break
        report = await asyncio.to_thread(read_meme_paper_report, directory)
        logger.info("Loaded frozen DOGE and PEPE paper trial")
        while True:
            try:
                report = await refresh_meme_paper(client, directory, trial, report, now_ms=_now_ms())
            except (OSError, sqlite3.Error, ArithmeticError, ValueError, httpx.HTTPError) as error:
                logger.warning("DOGE and PEPE paper update postponed (%s)", type(error).__name__)
                await asyncio.sleep(_RETRY_SECONDS)
                continue
            if report["status"] == "complete":
                break
            next_hour = report["observed_until_ms"] + HOUR_MS + _FINALIZATION_DELAY_MS
            await asyncio.sleep(max(1, (next_hour - _now_ms()) / 1_000))
    logger.info("DOGE and PEPE paper trial completed")
    await asyncio.Event().wait()


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    logging.getLogger("httpx").setLevel(logging.WARNING)
    asyncio.run(run())
