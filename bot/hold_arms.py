"""BTC paper arms with a common execution engine and independent balances."""

from collections.abc import Callable

from .adaptive_strategy import Arm, advance
from .forward_paper import ForwardConfig
from .hold_model import HOLD_MINUTES
from .live_exchange import MarketSnapshot


VARIANTS = tuple(
    (minutes, trend, ai)
    for minutes in HOLD_MINUTES
    for trend in ("strict", "dynamic")
    for ai in (False, True)
)


def advance_variant(
    state: Arm, variant: tuple[int, str, bool], config: ForwardConfig, market: MarketSnapshot,
    observed: int, signal_ms: int | None, signal: str, trend_block: str | None, assessment: dict | None,
) -> dict | None:
    """Only a new upward crossing can be unblocked. SELLs never depend on a model."""
    if variant not in VARIANTS:
        raise ValueError("Unknown BTC paper variant.")
    return execute_variant(state, variant, config, market, observed, signal_ms, signal, trend_block, assessment)


def execute_variant(
    state: Arm, variant: tuple[int, str, bool], config: ForwardConfig, market: MarketSnapshot,
    observed: int, signal_ms: int | None, signal: str, trend_block: str | None, assessment: dict | None,
    *, exit_policy: Callable[[str], str | None] | None = None,
) -> dict | None:
    """Apply the shared entry gates to a variant validated by its own paper trial."""
    minutes, trend, ai = variant
    if signal_ms is None or not assessment or assessment.get("signal_ms") != signal_ms:
        assessment = None
    recovery = (
        trend == "dynamic" and trend_block == "trend_down" and signal == "HOLD"
        and assessment is not None and assessment.get("recovering") is True
    )
    if recovery:
        signal, trend_block = "BUY", None

    score = None
    rejection = None
    if ai and (signal == "BUY" or trend_block):
        if assessment:
            score = assessment.get("horizons", {}).get(str(minutes))
        if not score:
            rejection = "Skor volatilitas untuk sinyal ini belum tersedia."
        elif score.get("admitted") is not True:
            rejection = score.get("reason") or "Sinyal belum lolos filter volatilitas."

    # Keep the standard pilot's time, crossover and protective exits. Never send
    # the volatility assessment to the separate adaptive trailing-exit algorithm.
    name = f"{minutes}-{trend}-{'ai' if ai else 'plain'}"
    event = advance(
        state, name, config, market, observed, signal_ms, signal, trend_block, None,
        max_hold_minutes=minutes, entry_rejection=rejection, exit_policy=exit_policy,
    )
    if event is None:
        return None
    event.update(hold_minutes=minutes, trend=trend, ai=ai, neighbors=0)
    if event["action"] in {"BUY", "SKIP"} and score:
        event.update(probability=score.get("probability"), estimated_net_usdt=score.get("expected_net_usdt"),
                     neighbors=score.get("neighbors", 0))
    if event["action"] == "SKIP":
        event.setdefault("block", "trend" if trend_block else "risk")
    elif event["action"] == "BUY":
        if recovery:
            event["reason"] = "SMA 9/21 naik dan tren 15 menit mulai pulih."
        if ai:
            event["reason"] += " Lolos filter volatilitas."
    return event
