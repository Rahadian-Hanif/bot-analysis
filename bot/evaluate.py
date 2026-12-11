"""Compare nearby moving-average settings against the current paper strategy."""

import argparse
import json
import sqlite3
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation

from .config import INTERVAL_MS, MAX_SLOW_MA, Settings, database_path
from .market import Candle
from .store import PaperState, read_decisions, read_status
from .strategy import decide


_MIN_CANDLES = 100
_MIN_SCORED_PER_PERIOD = 30
_MAX_ROWS = 10_000


@dataclass(frozen=True)
class Metrics:
    return_pct: Decimal
    drawdown_pct: Decimal
    fills: int
    completed_trades: int
    net_quote: Decimal

    def report(self) -> dict:
        return {
            "return_pct": str(self.return_pct),
            "max_drawdown_pct": str(self.drawdown_pct),
            "fills": self.fills,
            "completed_trades": self.completed_trades,
            "net_quote": str(self.net_quote),
        }


def _recent_contiguous_candles(rows: list[dict], interval_ms: int) -> list[Candle]:
    candles = []
    for row in rows:
        opened, closed = row["candle_open"], row["candle_close"]
        if candles and opened + interval_ms != candles[-1].open_time:
            break
        price = Decimal(row["price"])
        if closed != opened + interval_ms - 1 or not price.is_finite() or price <= 0:
            raise ValueError(f"Invalid recorded candle at {opened}")
        candles.append(Candle(opened, closed, price))
    candles.reverse()
    return candles


def _window_candidates(settings: Settings) -> list[tuple[int, int]]:
    fast, slow = settings.fast_ma, settings.slow_ma
    fast_step, slow_step = max(1, fast // 4), max(1, slow // 4)
    return [
        (candidate_fast, candidate_slow)
        for candidate_fast in (fast - fast_step, fast, fast + fast_step)
        for candidate_slow in (slow - slow_step, slow, slow + slow_step)
        if 1 <= candidate_fast < candidate_slow <= MAX_SLOW_MA
    ]


def _replay(candles: list[Candle], start: int, end: int, settings: Settings) -> Metrics:
    initial_cash = settings.initial_quote
    zero = Decimal(0)
    state = PaperState(initial_cash, zero, zero, None, None, None)
    equity = peak = initial_cash
    drawdown = zero
    fills = completed = 0
    prices = [candle.close for candle in candles[:end]]

    for index in range(start, end):
        history = prices[index - settings.slow_ma : index + 1]
        decision = decide(state, candles[index], history, settings)
        state, equity = decision.state, decision.equity
        peak = max(peak, equity)
        drawdown = max(drawdown, (peak - equity) / peak)
        if decision.action in ("BUY", "SELL"):
            fills += 1
        if decision.action == "SELL":
            completed += 1

    return Metrics(
        return_pct=(equity / initial_cash - 1) * 100,
        drawdown_pct=drawdown * 100,
        fills=fills,
        completed_trades=completed,
        net_quote=equity - initial_cash,
    )


def _period(candles: list[Candle], start: int, end: int) -> dict:
    return {
        "first_candle_open_utc": datetime.fromtimestamp(
            candles[start].open_time / 1000, timezone.utc
        ).isoformat(),
        "last_candle_close_utc": datetime.fromtimestamp(
            candles[end - 1].close_time / 1000, timezone.utc
        ).isoformat(),
        "scored_candles": end - start,
    }


def _evaluation_report(
    settings: Settings,
    candles: list[Candle],
    candidates: list[tuple[int, int]],
    warmup: int,
    older_rows_before_gap: int,
) -> dict:
    split = warmup + (len(candles) - warmup) * 7 // 10
    baseline = (settings.fast_ma, settings.slow_ma)
    training = {
        (fast, slow): _replay(
            candles, warmup, split, replace(settings, fast_ma=fast, slow_ma=slow)
        )
        for fast, slow in candidates
    }
    # Prefer higher training return, then lower drawdown, then a smaller parameter change.
    candidate = max(
        candidates,
        key=lambda windows: (
            training[windows].return_pct,
            -training[windows].drawdown_pct,
            -abs(windows[0] - baseline[0]) - abs(windows[1] - baseline[1]),
        ),
    )
    candidate_settings = replace(settings, fast_ma=candidate[0], slow_ma=candidate[1])
    baseline_test = _replay(candles, split, len(candles), settings)
    candidate_test = _replay(candles, split, len(candles), candidate_settings)
    worth_reviewing = (
        candidate != baseline
        and candidate_test.return_pct > baseline_test.return_pct
        and candidate_test.drawdown_pct < baseline_test.drawdown_pct
        and candidate_test.completed_trades > 0
    )

    return {
        "symbol": settings.symbol,
        "interval": settings.interval,
        "starting_quote_per_period": str(settings.initial_quote),
        "contiguous_candles": len(candles),
        "older_rows_before_gap": older_rows_before_gap,
        "training_period": _period(candles, warmup, split),
        "held_out_period": _period(candles, split, len(candles)),
        "candidate_count": len(candidates),
        "baseline": {
            "fast_ma": baseline[0], "slow_ma": baseline[1],
            "training": training[baseline].report(), "held_out": baseline_test.report(),
        },
        "candidate": {
            "fast_ma": candidate[0], "slow_ma": candidate[1],
            "training": training[candidate].report(), "held_out": candidate_test.report(),
        },
        "candidate_worth_reviewing": worth_reviewing,
    }


def _prepare_evaluation(
    settings: Settings, path: str, limit: int,
) -> tuple[list[Candle], list[tuple[int, int]], int, dict[str, int]]:
    status = read_status(path)
    if (status["symbol"], status["interval"]) != (settings.symbol, settings.interval):
        raise ValueError(
            f"Database belongs to {status['symbol']} at {status['interval']}. "
            "BOT_SYMBOL and BOT_INTERVAL must match."
        )

    rows = read_decisions(path, limit)
    candles = _recent_contiguous_candles(rows, INTERVAL_MS[settings.interval])
    candidates = _window_candidates(settings)
    warmup = max(slow for _, slow in candidates)
    minimum = max(_MIN_CANDLES, warmup + 10 * _MIN_SCORED_PER_PERIOD // 3)
    progress = {
        "contiguous_candles": len(candles),
        "required_candles": minimum,
        "older_rows_before_gap": len(rows) - len(candles),
    }
    return candles, candidates, warmup, progress


def evaluation_progress(settings: Settings, path: str, limit: int = 5000) -> dict[str, int]:
    _, _, _, progress = _prepare_evaluation(settings, path, limit)
    return progress


def dashboard_evaluation(settings: Settings, path: str, limit: int = 5000) -> dict:
    candles, candidates, warmup, progress = _prepare_evaluation(settings, path, limit)
    report = None
    if len(candles) >= progress["required_candles"]:
        report = _evaluation_report(settings, candles, candidates, warmup, progress["older_rows_before_gap"])

    return {
        "symbol": settings.symbol,
        "interval": settings.interval,
        "progress": progress,
        "report": report,
    }


def evaluate(settings: Settings, path: str, limit: int) -> dict:
    result = dashboard_evaluation(settings, path, limit)
    if result["report"] is not None:
        return result["report"]

    progress = result["progress"]
    contiguous_candles = progress["contiguous_candles"]
    row_count = contiguous_candles + progress["older_rows_before_gap"]
    raise ValueError(
        f"Need at least {progress['required_candles']} contiguous recorded candles for these windows. "
        f"Found {contiguous_candles} in the latest segment across {row_count} rows."
    )


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--limit", default=5_000, type=int, help="Recent decisions to read")
    args = parser.parse_args()
    if not _MIN_CANDLES <= args.limit <= _MAX_ROWS:
        parser.error(f"--limit must be between {_MIN_CANDLES} and {_MAX_ROWS}")
    try:
        report = evaluate(Settings.from_env(), database_path(), args.limit)
    except (ValueError, InvalidOperation, sqlite3.Error) as exc:
        parser.exit(1, f"Evaluation unavailable. {exc}\n")
    print(json.dumps(report, indent=2))


if __name__ == "__main__":
    main()
