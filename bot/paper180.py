"""Forward-only comparison of the existing multi-horizon strategy with a 180m option."""

from dataclasses import dataclass, replace
from decimal import Decimal
from math import isfinite

from .breakeven_model import MoveEstimator
from .horizon_model import decode_horizons, forecasts, train_horizons
from .horizon_paper import HorizonPaper, _Wallet
from .multi_hold import Hold, MINUTE
from .scalping_paper import _expected_close
from .scanner_strategy import _rank
from .training_market import TrainingBar


_PAPER = (180,)


def train_180(bars: list[TrainingBar], cutoff_ms: int) -> dict:
    return train_horizons(bars, cutoff_ms, horizons=_PAPER)


def decode_180(payload: dict, cutoff_ms: int) -> dict[int, MoveEstimator]:
    return decode_horizons(payload, cutoff_ms, horizons=_PAPER)


def rank_180(rows, models, candles, config, books, *, now: int | None = None) -> list[dict]:
    """Compare the extra forecast on the exact same shortlist, quotes and effective order sizes."""
    ranked = []
    for original in rows:
        row = original.copy()
        ranked.append(row)
        name = row["market"]
        if (row.get("signal") != "BUY" or row.get("status") != "ready" or row.get("tracking_only")
                or not row.get("forecasts") or name not in books or not candles.get(name)
                or candles[name][-1].close_time != row["signal_ms"]):
            continue
        try:
            limit = Decimal(row["order_limit_usdt"])
            if not limit.is_finite() or not 0 < limit <= min(Decimal(8), config.order_limit):
                continue
            score, = forecasts(models.get(name, {}), candles[name], replace(config, order_limit=limit),
                               books[name], horizons=_PAPER)
        except (ArithmeticError, TypeError, ValueError, KeyError):
            # An unavailable experimental model never displaces an existing admission.
            continue
        # The trial stops before ends_ms. Keep the shorter option if the three-hour
        # deadline cannot be observed, even when the signal candle itself still fits.
        if now is not None and now + 180 * MINUTE >= config.ends_ms:
            score.update(admitted=False, reason="Sisa waktu uji tidak cukup.")
        row["forecasts"] = [*original["forecasts"], score]
        if not score["admitted"]:
            continue
        # The existing policy prefers a passing 15m forecast, then the largest expected net.
        if row.get("admitted") and (row["horizon_minutes"] == 15
                                    or row["estimated_net_usdt"] >= score["estimated_net_usdt"]):
            continue
        row.update(score, horizon_minutes=180)
    return sorted(ranked, key=_rank)


@dataclass(slots=True)
class _Wallet180(_Wallet):
    buys_180: int = 0
    extensions_180: int = 0

    def _select(self, config, now, rows, coverage):
        # The live picker deliberately rejects 180. Evaluate it only in this paper wallet.
        existing = _Wallet._select(self, config, now, rows, coverage)
        close = _expected_close(now, "5m")
        if (coverage.get("reason") or not coverage.get("ready") or not coverage.get("ticker_ms")
                or not close < coverage["ticker_ms"] <= now or not 0 < now - close <= MINUTE
                or close < config.started_ms or now + 180 * MINUTE >= config.ends_ms):
            return existing
        for row in rows:
            if row is existing:
                return existing
            if (row.get("horizon_minutes") == 180 and row.get("status") == "ready"
                    and row.get("signal_ms") == close and row.get("signal") == "BUY"
                    and row.get("admitted") is True and not row.get("tracking_only")
                    and row.get("trend_up") is True and row.get("regime") == "bullish"
                    and row.get("volatility_ok") is True and row.get("neighbors") == 25
                    and type(row.get("probability")) in (float, int) and .12 <= row["probability"] <= 1
                    and type(row.get("estimated_net_usdt")) in (float, int)
                    and isfinite(row["estimated_net_usdt"]) and row["estimated_net_usdt"] > 0):
                return row
        return None

    def _next_minutes(self, plan: Hold, opened: int) -> int | None:
        # Earlier signals keep their original maximum. Every extension must still pass
        # the parent wallet's quote, risk, trend, profitability and checkpoint checks.
        if (self.horizon_minutes == 180 and plan.minutes == 120 and plan.pilot_end_ms
                and opened + 180 * MINUTE < plan.pilot_end_ms):
            return 180
        return plan.next_minutes(opened)

    def advance(self, *args, **kwargs):
        events = _Wallet.advance(self, *args, **kwargs)
        for event in events:
            if event["action"] == "BUY" and event["horizon_minutes"] == 180:
                self.buys_180 += 1
            if event["action"] == "EXTEND" and event["hold_minutes"] == 180:
                self.extensions_180 += 1
        return events

    def report(self):
        return dict(_Wallet.report(self), buys_180=self.buys_180, extensions_180=self.extensions_180)


class Paper180(HorizonPaper):
    """Separate frozen period and wallets. Both arms run the multi-horizon risk policy."""

    _filename = "paper-180.db"
    _policies = {"candidate": (_Wallet180, True), "baseline": (_Wallet, True)}

    def report(self, now: int) -> dict | None:
        report = super().report(now)
        if report:
            report["arms"]["baseline"].update(buys_180=0, extensions_180=0)
            coverage = report["coverage"]
            if report["status"] == "running" and coverage.get("model180_ready", 0) < coverage.get("shortlisted", 0):
                report["status"] = "partial"
        return report
