"""Opt-in renewal of the USDT scanner's observation window, never a position."""

import os
from dataclasses import replace

from .forward_paper import ForwardConfig

_DAY_MS = 86_400_000
_WINDOW_MS = 10 * _DAY_MS


def continuous() -> bool:
    return os.getenv("LIVE_CONTINUOUS_SCAN", "off").strip().lower() == "on"


def renewal_at(config: ForwardConfig) -> int | None:
    return config.ends_ms - _DAY_MS if continuous() else None


def renewed(config: ForwardConfig, now: int) -> ForwardConfig:
    """Keep the original period identity, cutoff and cadence across downtime."""
    due = renewal_at(config)
    if due is None or now < due:
        return config
    steps = (now - due) // _WINDOW_MS + 1
    return replace(config, ends_ms=config.ends_ms + steps * _WINDOW_MS)
