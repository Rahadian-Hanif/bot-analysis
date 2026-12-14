"""Freeze current BTC filter policies and their more permissive paper variants."""

import sqlite3
from collections.abc import Callable
from dataclasses import asdict, dataclass, replace
from decimal import Decimal
from math import isfinite
from pathlib import Path
from statistics import mean

from .breakeven_model import MoveEstimator
from .breakeven_report import _break_even_bps
from .config import Settings
from .forward_paper import ForwardStore, _settings as forward_settings
from .live_learning_paper import (
    _TRIAL_FILE as _LEARNING_TRIAL, _config as learning_config, _decode_model,
)
from .policy_paper import _TRIAL_FILE as _POLICY_TRIAL, _read_json, _settings as decode_settings
from .quote_paper import _TRIAL_FILE as _QUOTE_TRIAL
from .training_model import BuyScore
from .training_strategy import BPS, FEATURE_NAMES
from .two_hour_evaluation import HORIZON_MINUTES
from .two_hour_paper import _TRIAL_FILE as _TWO_HOUR_TRIAL


_FILTER_IDS = ("forward", "two-hour", "policy", "quote", "live-learning")
_ZERO = Decimal(0)
_PROBABILITY_RELAX_PCT = Decimal(10)
_MOVE_RELAX_BPS = Decimal(15)
_QUOTE_MIN_EXPECTED_USDT = Decimal("-0.01")
_UNAVAILABLE = {"status": "model_unavailable"}
_FILTER_LABELS = {
    "forward": ("Skor BUY historis", "Skor BUY diturunkan 10 poin persentase"),
    "two-hour": ("Estimasi kenaikan untuk impas", "Estimasi kenaikan diturunkan 15 bps"),
    "policy": ("Peluang impas dan estimasi laba positif", "Peluang impas diturunkan 10 poin persentase"),
    "quote": ("Peluang impas dan estimasi laba positif", "Toleransi estimasi rugi hingga 0,01 USDT"),
    "live-learning": ("Peluang untung dan estimasi laba positif", "Peluang untung diturunkan 10 poin persentase"),
}


def _settings_payload(settings: Settings) -> dict:
    return {key: str(value) if isinstance(value, Decimal) else value for key, value in asdict(settings).items()}


def _range_number(value: object, *, maximum: Decimal | None = None) -> Decimal:
    number = Decimal(str(value))
    if not number.is_finite() or number < 0 or maximum is not None and number > maximum:
        raise ValueError("The frozen entry filter has an invalid threshold.")
    return number


def _verify_settings(settings: Settings) -> Settings:
    if (settings.symbol, settings.interval, settings.fast_ma, settings.slow_ma) != ("BTC/USDT", "15m", 9, 21):
        raise ValueError("The BTC filter requires its original SMA 9/21 signal.")
    return settings


def _snapshot(
    kind: str, settings: Settings, threshold: Decimal, model: dict, model_cutoff_ms: int,
) -> dict:
    return {
        "status": "ready",
        "kind": kind,
        "settings": _settings_payload(_verify_settings(settings)),
        "threshold": str(threshold),
        "model": model,
        "model_cutoff_ms": model_cutoff_ms,
    }


def _validate_cutoff(model_cutoff_ms: object, cutoff_ms: int) -> int:
    if type(model_cutoff_ms) is not int or not 0 < model_cutoff_ms <= cutoff_ms:
        raise ValueError("The saved model must predate the fresh comparison.")
    return model_cutoff_ms


def _forward(directory: Path, cutoff_ms: int) -> dict | None:
    config = ForwardStore(directory / "forward-paper.db").configuration()
    if config is None or config.model is None:
        return None
    fit_ms = _validate_cutoff(config.model_generated_ms, cutoff_ms)
    return _snapshot(
        "logistic", forward_settings(config), _range_number(config.cutoff, maximum=Decimal(1)) * 100,
        asdict(config.model), fit_ms,
    )


def _two_hour(directory: Path, cutoff_ms: int) -> dict | None:
    source = _read_json(directory / _TWO_HOUR_TRIAL)
    if source is None:
        return None
    fit_ms = _validate_cutoff(source["fit_end_ms"], cutoff_ms)
    if any(row["signal_ms"] + 1 + HORIZON_MINUTES * 60_000 >= fit_ms for row in source["model"]["normalized_examples"]):
        raise ValueError("The two-hour model contains an outcome beyond its documented fit cutoff.")
    settings = decode_settings(source["settings"])
    threshold = _range_number(_break_even_bps(settings.fee_rate, settings.slippage))
    # The original decision threshold includes its simulated spread. The new
    # simulator has an observed spread, so do not carry that surcharge into risk.
    settings = replace(settings, slippage=_range_number(source["slippage_bps"]) / BPS)
    return _snapshot("two-hour", settings, threshold, source["model"], fit_ms)


def _policy_snapshot(source: dict, cutoff_ms: int, *, quote: bool = False, daily_limit: Decimal | None = None) -> dict:
    fit_ms = _validate_cutoff(source["frozen_ms"], cutoff_ms)
    training_end = _validate_cutoff(source["fit_end_ms"], fit_ms)
    if any(row["signal_ms"] >= training_end for row in source["model"]["normalized_examples"]):
        raise ValueError("The policy model contains examples beyond its historical cutoff.")
    settings = decode_settings(source["settings"])
    settings = replace(
        settings,
        slippage=_range_number(source["slippage_bps"]) / BPS,
        max_daily_loss_quote=settings.max_daily_loss_quote if daily_limit is None else daily_limit,
    )
    return _snapshot(
        "quote" if quote else "break-even", settings, _range_number(source["min_breakeven_pct"], maximum=Decimal(100)),
        source["model"], fit_ms,
    )


def _policy(directory: Path, cutoff_ms: int) -> dict | None:
    source = _read_json(directory / _POLICY_TRIAL)
    return None if source is None else _policy_snapshot(source, cutoff_ms)


def _quote(directory: Path, cutoff_ms: int) -> dict | None:
    source = _read_json(directory / _QUOTE_TRIAL)
    if source is None:
        return None
    _validate_cutoff(source["frozen_ms"], cutoff_ms)
    return _policy_snapshot(source["policy"], cutoff_ms, quote=True, daily_limit=_range_number(source["max_daily_loss_usdt"]))


def freeze_learning_filter(directory: Path, *, cutoff_ms: int) -> dict:
    """Read the original experiment's latest causally usable fit, without fitting or writing there."""
    trial = _read_json(directory / _LEARNING_TRIAL)
    if trial is None:
        return _UNAVAILABLE.copy()
    starts = max((value for value in trial["bounds_ms"][:-1] if value <= cutoff_ms), default=None)
    if starts is None:
        return {"status": "insufficient_samples"}
    fit = _read_json(directory / f"live-learning-fit-{starts}.json")
    if fit is None:
        return {"status": "insufficient_samples"}
    training = fit["training"]
    if training["state"] != "ready" or fit["model"] is None:
        return {
            "status": "insufficient_samples" if training["state"] == "insufficient_samples" else "model_unavailable",
            "examples": training["examples"],
        }
    ends = trial["bounds_ms"][trial["bounds_ms"].index(starts) + 1]
    config = learning_config(trial, starts, ends)
    fit_ms = _validate_cutoff(training["cutoff_ms"], cutoff_ms)
    if fit_ms != config.model_generated_ms:
        raise ValueError("The active live-outcome fit does not match its frozen cutoff.")
    return _snapshot(
        "profitable", forward_settings(config), _range_number(trial["min_profit_pct"], maximum=Decimal(100)),
        fit["model"], fit_ms,
    )


def freeze_filter_specs(directory: Path, *, cutoff_ms: int) -> dict[str, dict]:
    """Collect JSON-safe policy snapshots without modifying any existing trial."""
    loaders: tuple[Callable[[Path, int], dict | None], ...] = (_forward, _two_hour, _policy, _quote)
    specs: dict[str, dict] = {}
    for name, loader in zip(_FILTER_IDS, loaders):
        try:
            specs[name] = loader(directory, cutoff_ms) or _UNAVAILABLE.copy()
        except (OSError, sqlite3.Error, ArithmeticError, KeyError, TypeError, ValueError):
            specs[name] = _UNAVAILABLE.copy()
    try:
        specs["live-learning"] = freeze_learning_filter(directory, cutoff_ms=cutoff_ms)
    except (OSError, ArithmeticError, KeyError, TypeError, ValueError):
        specs["live-learning"] = _UNAVAILABLE.copy()
    return specs


@dataclass(frozen=True, slots=True)
class FilterSpec:
    status: str
    current_rule: str
    aggressive_rule: str
    settings: Settings | None = None
    kind: str | None = None
    threshold: Decimal = _ZERO
    relaxed_threshold: Decimal = _ZERO
    model: BuyScore | MoveEstimator | None = None
    model_cutoff_ms: int | None = None

    def admit(self, features: tuple[float, ...] | None) -> tuple[bool, bool]:
        """Return BUY eligibility for both arms on the same causal feature vector."""
        if self.model is None or features is None:
            return False, False
        if isinstance(self.model, BuyScore):
            value = Decimal(str(self.model.score(features))) * 100
        elif self.kind == "two-hour":
            value = self.model.estimate(features)
        else:
            rows = self.model.nearest_examples(features)
            expected_bps = mean(row.move_bps for row in rows)
            passing = (
                sum(row.move_bps >= 0 for row in rows) if self.kind in {"break-even", "quote"}
                else sum(row.move_bps > 0 for row in rows)
            )
            value = Decimal(100) * passing / len(rows)
            if self.kind == "quote":
                expected = expected_bps * self.settings.trade_quote / BPS
                hit_gate = value >= self.threshold
                return hit_gate and expected > 0, hit_gate and expected >= _QUOTE_MIN_EXPECTED_USDT
            if expected_bps <= 0:
                return False, False
        return value >= self.threshold, value >= self.relaxed_threshold


def _validate_model(model: BuyScore | MoveEstimator, cutoff_ms: int) -> None:
    length = len(FEATURE_NAMES)
    if isinstance(model, BuyScore):
        vectors = (model.means, model.scales, model.weights)
        if not isfinite(model.intercept):
            raise ValueError("The model intercept must be finite.")
    else:
        vectors = (model.centers, model.scales)
        rows = model.normalized_examples
        if (
            type(model.neighbors) is not int or not 1 <= model.neighbors <= len(rows)
            or len({row.signal_ms for row in rows}) != len(rows)
            or any(
                type(row.signal_ms) is not int or not 0 < row.signal_ms < cutoff_ms or len(row.features) != length
                or not row.move_bps.is_finite() or not all(isfinite(value) for value in row.features)
                for row in rows
            )
        ):
            raise ValueError("The frozen analogs must be complete, distinct, and from before the cutoff.")
    if (
        any(len(vector) != length or not all(isfinite(value) for value in vector) for vector in vectors)
        or any(scale <= 0 for scale in model.scales)
    ):
        raise ValueError("The model must use fixed finite features with positive scales.")


def _decode_filter(name: str, source: dict) -> FilterSpec:
    status = source["status"]
    if status != "ready":
        return FilterSpec(status, *_FILTER_LABELS[name])
    kind = source["kind"]
    settings = _verify_settings(decode_settings(source["settings"]))
    raw = source["model"]
    cutoff_ms = source["model_cutoff_ms"]
    if kind == "logistic":
        model = BuyScore(tuple(raw["means"]), tuple(raw["scales"]), tuple(raw["weights"]), raw["intercept"])
    elif kind in {"two-hour", "break-even", "quote", "profitable"}:
        model = _decode_model(raw)
    else:
        raise ValueError("Unknown paper BUY filter.")
    _validate_model(model, cutoff_ms)
    threshold = _range_number(source["threshold"], maximum=None if kind == "two-hour" else Decimal(100))
    relaxed = threshold if kind == "quote" else max(
        _ZERO, threshold - (_MOVE_RELAX_BPS if kind == "two-hour" else _PROBABILITY_RELAX_PCT),
    )
    current_amount, aggressive_amount = format(threshold.normalize(), "f"), format(relaxed.normalize(), "f")
    if kind == "two-hour":
        current_rule = f"Estimasi kenaikan minimal {current_amount} bps"
        aggressive_rule = f"Estimasi kenaikan minimal {aggressive_amount} bps"
    elif kind == "logistic":
        current_rule = f"Skor BUY minimal {current_amount}%"
        aggressive_rule = f"Skor BUY minimal {aggressive_amount}%"
    else:
        term = "untung" if kind == "profitable" else "impas atau untung"
        current_rule = f"Minimal {current_amount}% contoh {term} dan estimasi laba positif"
        expected_rule = "estimasi rugi maksimal 0,01 USDT" if kind == "quote" else "estimasi laba positif"
        aggressive_rule = f"Minimal {aggressive_amount}% contoh {term} dan {expected_rule}"
    return FilterSpec(
        "ready", current_rule, aggressive_rule,
        settings, kind, threshold, relaxed, model, cutoff_ms,
    )


def decode_filter_specs(specs: dict[str, dict]) -> dict[str, FilterSpec]:
    decoded = {}
    for name in _FILTER_IDS:
        try:
            decoded[name] = _decode_filter(name, specs.get(name, _UNAVAILABLE))
        except (ArithmeticError, KeyError, TypeError, ValueError):
            decoded[name] = FilterSpec("model_unavailable", *_FILTER_LABELS[name])
    return decoded
