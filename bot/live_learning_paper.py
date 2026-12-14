"""Compare BUY decisions trained on finalized live SELL outcomes in paper only."""

import asyncio
import logging
import sqlite3
import time
from collections import Counter
from dataclasses import asdict
from decimal import Decimal
from functools import partial
from itertools import pairwise
from pathlib import Path
from statistics import mean

import httpx

from .breakeven_model import AnalogExample, MoveEstimator, fit_move_estimator
from .config import Settings
from .forward_features import public_buy_features
from .forward_health import POLL_SECONDS
from .forward_paper import ForwardConfig, ForwardStore, _settings
from .historical_candles import HistoricalDataError
from .live_exchange import VenueError
from .live_learning_labels import read_live_outcomes
from .live_store import LiveStore, live_database_path
from .policy_paper import _read_json, _write_json
from .quote_paper import _INTERVAL, _MARKET, _QUOTE_GRACE_MS, _TRIAL_FILE as _SOURCE, _now_ms, observe_paper_market
from .research import research_directory
from .training_strategy import BPS, SIGNAL_MS


_TRIAL_FILE = "live-learning-paper-trial.json"
_PERIOD_COUNT = 3
_PERIOD_MS = 10 * 86_400_000
_MAX_EXAMPLES = 60
_MIN_EXAMPLES = 20
_MIN_CLASS_EXAMPLES = 5
_NEIGHBORS = 10
_MIN_PROFIT_PCT = Decimal(60)
_FIT_TIMEOUT_SECONDS = 300
_FEATURE_TIMEOUT_SECONDS = 4
_MIN_COMPLETE_QUOTE_FRACTION = 0.90
logger = logging.getLogger(__name__)


def _config(trial: dict, starts: int, ends: int) -> ForwardConfig:
    risk = trial["risk"]
    cutoff_ms = trial["frozen_ms"] if starts == trial["bounds_ms"][0] else starts
    return ForwardConfig(
        started_ms=starts, ends_ms=ends, model_generated_ms=cutoff_ms,
        fee_rate=Decimal(risk["fee_rate"]), order_limit=Decimal(risk["trade_quote"]),
        stop_loss=Decimal(risk["stop_loss"]), max_daily_loss=Decimal(risk["max_daily_loss_usdt"]),
        max_position=Decimal(risk["max_position_quote"]), max_rise_bps=Decimal(risk["live_max_entry_rise_bps"]),
        cutoff=float(Decimal(trial["min_profit_pct"]) / 100), model=None,
        slippage=Decimal(risk["slippage_bps"]) / BPS,
    )


def _freeze_trial(directory: Path) -> dict:
    path = directory / _TRIAL_FILE
    trial = _read_json(path)
    if trial is not None:
        return trial
    source = _read_json(directory / _SOURCE)
    if source is None:
        raise ValueError("The saved BTC quote paper settings are required.")
    policy = source["policy"]
    settings = policy["settings"]
    if (settings["symbol"], settings["interval"], settings["fast_ma"], settings["slow_ma"]) != (_MARKET, _INTERVAL, 9, 21):
        raise ValueError("Live-outcome learning requires BTC/USDT 15-minute SMA 9/21.")
    frozen = _now_ms()
    starts = (frozen // SIGNAL_MS + 1) * SIGNAL_MS
    trial = {
        "frozen_ms": frozen,
        "bounds_ms": [starts + index * _PERIOD_MS for index in range(_PERIOD_COUNT + 1)],
        "min_examples": _MIN_EXAMPLES,
        "min_class_examples": _MIN_CLASS_EXAMPLES,
        "max_examples": _MAX_EXAMPLES,
        "neighbors": _NEIGHBORS,
        "min_profit_pct": str(_MIN_PROFIT_PCT),
        "risk": {
            **{key: settings[key] for key in ("fee_rate", "trade_quote", "stop_loss", "max_position_quote", "live_max_entry_rise_bps")},
            "max_daily_loss_usdt": source["max_daily_loss_usdt"], "slippage_bps": policy["slippage_bps"],
        },
    }
    _config(trial, starts, starts + _PERIOD_MS)
    _write_json(path, trial)
    return trial


def _paths(directory: Path, starts: int) -> tuple[Path, ForwardStore]:
    return directory / f"live-learning-fit-{starts}.json", ForwardStore(directory / f"live-learning-paper-{starts}.db")


async def _fit(
    client: httpx.AsyncClient, live: LiveStore, settings: Settings, cutoff_ms: int, trial: dict,
) -> dict:
    batch = await asyncio.to_thread(read_live_outcomes, live, cutoff_ms=cutoff_ms)
    excluded = Counter(batch.excluded)
    examples = []
    if batch.ledger_consistent:
        recent = sorted(batch.outcomes, key=lambda row: row.signal_ms)[-trial["max_examples"]:]
        if len(recent) != len(batch.outcomes):
            excluded["outside_sample_limit"] += len(batch.outcomes) - len(recent)
        for row in recent:
            if not row.signal_ms < row.closed_ms < cutoff_ms:
                excluded["outside_cutoff"] += 1
                continue
            try:
                features = await public_buy_features(client, row.signal_ms, settings)
            except HistoricalDataError:
                excluded["feature_fetch_failed"] += 1
                continue
            if features is None:
                excluded["features_missing"] += 1
                continue
            examples.append(AnalogExample(row.signal_ms, features, row.net_return_bps))

    wins = sum(row.move_bps > 0 for row in examples)
    losses = sum(row.move_bps < 0 for row in examples)
    ready = len(examples) >= trial["min_examples"] and min(wins, len(examples) - wins) >= trial["min_class_examples"]
    model = fit_move_estimator(examples, neighbors=trial["neighbors"]) if ready else None
    state = "unavailable"
    if ready:
        state = "ready"
    elif batch.ledger_consistent and not (excluded["feature_fetch_failed"] and not examples):
        state = "insufficient_samples"
    return {
        "training": {
            "state": state, "cutoff_ms": cutoff_ms, "examples": len(examples), "wins": wins, "losses": losses,
            "breakeven": len(examples) - wins - losses, "excluded": dict(excluded),
        },
        "model": asdict(model) if model is not None else None,
    }


async def _freeze_fit(
    client: httpx.AsyncClient, live: LiveStore, path: Path, config: ForwardConfig, trial: dict,
) -> dict:
    frozen = await asyncio.to_thread(_read_json, path)
    if frozen is not None:
        if frozen["training"]["cutoff_ms"] != config.model_generated_ms:
            raise ValueError("The saved live-outcome training cutoff does not match the paper period.")
        return frozen
    try:
        frozen = await asyncio.wait_for(
            _fit(client, live, _settings(config), config.model_generated_ms, trial), timeout=_FIT_TIMEOUT_SECONDS,
        )
        if frozen["training"]["state"] == "unavailable" and frozen["training"]["excluded"].get("feature_fetch_failed"):
            await asyncio.sleep(POLL_SECONDS)
            frozen = await asyncio.wait_for(
                _fit(client, live, _settings(config), config.model_generated_ms, trial), timeout=_FIT_TIMEOUT_SECONDS,
            )
    except (TimeoutError, OSError, ValueError, ArithmeticError, sqlite3.Error, httpx.HTTPError) as error:
        logger.warning("Live-outcome paper training unavailable (%s)", type(error).__name__)
        frozen = {
            "training": {
                "state": "unavailable", "cutoff_ms": config.model_generated_ms,
                "examples": 0, "wins": 0, "losses": 0, "breakeven": 0, "excluded": {"training_unavailable": 1},
            },
            "model": None,
        }
    await asyncio.to_thread(_write_json, path, frozen)
    return frozen


def _decode_model(saved: dict) -> MoveEstimator:
    return MoveEstimator(
        centers=tuple(saved["centers"]), scales=tuple(saved["scales"]), neighbors=saved["neighbors"],
        normalized_examples=tuple(
            AnalogExample(row["signal_ms"], tuple(row["features"]), Decimal(row["move_bps"]))
            for row in saved["normalized_examples"]
        ),
    )


def _score(
    model: MoveEstimator, features: tuple[float, ...] | None,
) -> tuple[float | None, str | None]:
    if features is None:
        return None, None
    nearest = model.nearest_examples(features)
    hit_rate = sum(row.move_bps > 0 for row in nearest) / len(nearest)
    rejection = None
    if mean(row.move_bps for row in nearest) <= 0:
        rejection = "Rata-rata laba bersih transaksi live serupa tidak positif."
    return hit_rate, rejection


def read_live_learning_report(directory: Path | None = None, *, now_ms: int | None = None) -> dict | None:
    directory = directory if directory is not None else research_directory()
    trial = _read_json(directory / _TRIAL_FILE)
    if trial is None:
        return None
    now = _now_ms() if now_ms is None else now_ms
    first, *_, end = trial["bounds_ms"]
    last_observed = None
    periods = []
    for starts, ends in pairwise(trial["bounds_ms"]):
        path, store = _paths(directory, starts)
        fit = _read_json(path)
        training = fit["training"] if fit else None
        ready = training is not None and training["state"] == "ready"
        data = store.report() or {}
        observed = data.get("last_observed_ms")
        if observed is None:
            status = "waiting" if now < ends else "no_data"
        else:
            last_observed = observed
            if min(now, ends) - observed > _QUOTE_GRACE_MS:
                status = "stale" if now < ends else "incomplete"
            elif now >= ends and data["quote_samples"] < (ends - starts) / (1000 * POLL_SECONDS) * _MIN_COMPLETE_QUOTE_FRACTION:
                status = "incomplete"
            else:
                status = "running" if now < ends else "complete"
        periods.append({
            "starts_ms": starts, "ends_ms": ends, "status": status, "training": training,
            "last_observed_ms": observed, "quote_samples": data.get("quote_samples", 0),
            "buy_signals": data.get("buy_signals", 0), "filtered_buys": data.get("filtered_buys", 0),
            "unscored_buys": data.get("unscored_buys", 0),
            "arms": {
                "baseline": data["arms"]["baseline"], "candidate": data["arms"]["candidate"] if ready else None,
            } if observed is not None else None,
            "filtered_outcomes": data.get("filtered_outcomes") if ready else None,
        })
    risk = trial["risk"]
    return {
        "mode": "paper", "status": "complete" if now >= end else "running" if last_observed is not None else "waiting",
        "market": _MARKET, "interval": _INTERVAL, "started_ms": first, "ends_ms": end,
        "order_limit_usdt": risk["trade_quote"], "fee_bps": str(Decimal(risk["fee_rate"]) * BPS),
        "stop_loss_pct": str(Decimal(risk["stop_loss"]) * 100), "max_daily_loss_usdt": risk["max_daily_loss_usdt"],
        "min_examples": trial["min_examples"], "min_class_examples": trial["min_class_examples"],
        "neighbors": trial["neighbors"], "min_profit_pct": trial["min_profit_pct"], "periods": periods,
    }


async def run() -> None:
    directory = research_directory()
    directory.mkdir(parents=True, exist_ok=True)
    trial = await asyncio.to_thread(_freeze_trial, directory)
    live = LiveStore(live_database_path())
    async with httpx.AsyncClient(timeout=10, trust_env=False, follow_redirects=False) as client:
        for starts, ends in pairwise(trial["bounds_ms"]):
            if _now_ms() >= ends:
                continue
            config = _config(trial, starts, ends)
            await asyncio.sleep(max(0, (config.model_generated_ms - _now_ms()) / 1000))
            path, store = _paths(directory, starts)
            fit = await _freeze_fit(client, live, path, config, trial)
            model = _decode_model(fit["model"]) if fit["model"] is not None else None
            score_buy = partial(_score, model) if model is not None else None
            await asyncio.sleep(max(0, (starts - _now_ms()) / 1000))
            if await asyncio.to_thread(store.initialize, config) != config:
                raise ValueError("The live-outcome paper portfolio no longer matches its frozen period.")
            checked = await asyncio.to_thread(store.last_signal_ms) or 0
            settings = _settings(config)
            logger.info("Live-outcome paper training: %s (%d examples)", fit["training"]["state"], fit["training"]["examples"])
            while _now_ms() < ends:
                started = time.monotonic()
                delay = POLL_SECONDS
                try:
                    checked = await observe_paper_market(
                        client, store, config, settings, checked, score_buy, feature_timeout=_FEATURE_TIMEOUT_SECONDS,
                    )
                except VenueError as error:
                    delay = max(delay, error.retry_after or 0)
                    logger.warning("Live-outcome paper quote unavailable (%s)", type(error).__name__)
                except (OSError, ValueError, ArithmeticError, sqlite3.Error, httpx.HTTPError) as error:
                    logger.warning("Live-outcome paper observation postponed (%s)", type(error).__name__)
                await asyncio.sleep(max(0, min(delay - (time.monotonic() - started), (ends - _now_ms()) / 1000)))
    logger.info("Live-outcome paper comparison completed")
    await asyncio.Event().wait()


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    logging.getLogger("httpx").setLevel(logging.WARNING)
    asyncio.run(run())
