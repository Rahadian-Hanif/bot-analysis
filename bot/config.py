import os
import re
import time
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation


MAX_SLOW_MA = 998
INTERVAL_MS = {
    "1m": 60_000,
    "5m": 300_000,
    "15m": 900_000,
    "30m": 1_800_000,
    "1h": 3_600_000,
    "4h": 14_400_000,
    "1d": 86_400_000,
}


def database_path() -> str:
    return os.getenv("DB_PATH", "data/bot.db")


def is_recent(close_time: int, interval: str, grace_seconds: int = 0) -> bool:
    age = time.time_ns() // 1_000_000 - close_time
    return 0 <= age <= INTERVAL_MS[interval] + grace_seconds * 1000


def configured_poll_seconds(interval: str) -> int:
    seconds = int(os.getenv("POLL_SECONDS", "30"))
    maximum = min(300, INTERVAL_MS[interval] // 2000)
    if not 5 <= seconds <= maximum:
        raise ValueError(f"POLL_SECONDS must be between 5 and {maximum} for {interval}")
    return seconds


def decimal_setting(name: str, default: str, *, allow_zero: bool = False) -> Decimal:
    try:
        value = Decimal(os.getenv(name, default))
    except InvalidOperation as exc:
        raise ValueError(f"{name} must be a number") from exc
    if not value.is_finite() or value < 0 or (value == 0 and not allow_zero):
        raise ValueError(f"{name} must be {'non-negative' if allow_zero else 'positive'}")
    return value


@dataclass(frozen=True)
class Settings:
    symbol: str
    interval: str
    initial_quote: Decimal
    trade_quote: Decimal
    max_position_quote: Decimal
    max_daily_loss_quote: Decimal
    stop_loss: Decimal
    fee_rate: Decimal
    slippage: Decimal
    poll_seconds: int
    fast_ma: int
    slow_ma: int
    intrabar_stop_mode: str = "shadow"
    live_fee_rate: Decimal = Decimal("0.004044")
    live_max_entry_rise_bps: Decimal = Decimal("120")

    @classmethod
    def from_env(cls) -> "Settings":
        symbol = os.getenv("BOT_SYMBOL", "BTC/USDT").strip().upper()
        if len(symbol) > 50 or not re.fullmatch(r"[A-Z0-9]+/[A-Z0-9]+", symbol):
            raise ValueError("BOT_SYMBOL must use BASE/QUOTE format")
        interval = os.getenv("BOT_INTERVAL", "15m")
        if interval not in INTERVAL_MS:
            raise ValueError(f"BOT_INTERVAL must be one of {', '.join(INTERVAL_MS)}")

        fast_ma = int(os.getenv("FAST_MA", "9"))
        slow_ma = int(os.getenv("SLOW_MA", "21"))
        if not 1 <= fast_ma < slow_ma <= MAX_SLOW_MA:
            raise ValueError(f"Require 1 <= FAST_MA < SLOW_MA <= {MAX_SLOW_MA}")

        stop_loss = decimal_setting("STOP_LOSS_PCT", "3") / 100
        fee_rate = decimal_setting("FEE_BPS", "40.44", allow_zero=True) / 10_000
        slippage = decimal_setting("SLIPPAGE_BPS", "10", allow_zero=True) / 10_000
        if max(stop_loss, fee_rate, slippage) >= 1:
            raise ValueError("Stop loss, fee, and slippage must each be below 100%")
        intrabar_stop_mode = os.getenv("LIVE_INTRABAR_STOP_MODE", "shadow").strip()
        if intrabar_stop_mode not in {"shadow", "active"}:
            raise ValueError("LIVE_INTRABAR_STOP_MODE must be shadow or active")
        live_fee_rate = decimal_setting("LIVE_FEE_BPS", "40.44", allow_zero=True) / 10_000
        if live_fee_rate >= 1:
            raise ValueError("LIVE_FEE_BPS must be below 10000")

        return cls(
            symbol=symbol,
            interval=interval,
            initial_quote=decimal_setting("PAPER_INITIAL_QUOTE", "1000"),
            trade_quote=decimal_setting("TRADE_QUOTE", "100"),
            max_position_quote=decimal_setting("MAX_POSITION_QUOTE", "250"),
            max_daily_loss_quote=decimal_setting("MAX_DAILY_LOSS_QUOTE", "30"),
            stop_loss=stop_loss,
            fee_rate=fee_rate,
            slippage=slippage,
            poll_seconds=configured_poll_seconds(interval),
            fast_ma=fast_ma,
            slow_ma=slow_ma,
            intrabar_stop_mode=intrabar_stop_mode,
            live_fee_rate=live_fee_rate,
            live_max_entry_rise_bps=decimal_setting("LIVE_MAX_ENTRY_RISE_BPS", "120"),
        )
