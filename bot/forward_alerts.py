"""Deliver Telegram alerts for outages observed during the forward paper run."""

import asyncio
import logging
import sqlite3
from dataclasses import replace
from uuid import uuid4

from .forward_outages import initialize_outages, record_health_segment
from .forward_paper import ForwardStore
from .monitor import _OBSERVATION_SECONDS, _deliver, _now_ms
from .monitor_store import (
    Alert,
    enqueue_notification,
    initialize_monitor,
    observation_transaction,
    read_monitor_state,
    write_monitor_state,
)
from .research import research_directory
from .telegram import TelegramNotifier


logger = logging.getLogger(__name__)
_STALE_REASONS = {
    "worker": "Heartbeat worker terlambat.",
    "candles": "Candle 15 menit tertutup belum diperbarui.",
    "quotes": "Kutipan bid/ask belum diperbarui.",
}


def observe(health: dict | None, monitor_path: str, now: int) -> Alert | None:
    status = health.get("status") if health else None
    with observation_transaction(monitor_path) as connection:
        record_health_segment(connection, status, now, max_gap_ms=2 * _OBSERVATION_SECONDS * 1_000)
        if status not in ("stale", "healthy"):
            return None
        state = read_monitor_state(connection, now)
        if status == "stale" and state.outage_id is None:
            outage_id = uuid4().hex
            components = health.get("stale_components", [])
            details = [_STALE_REASONS[component] for component in _STALE_REASONS if component in components]
            alert = Alert(
                f"forward-paper:outage:{outage_id}",
                "\n".join(["Uji paper BTC/USDT mendeteksi gangguan data.", *details]),
            )
        elif status == "healthy" and state.outage_id is not None:
            outage_id = None
            alert = Alert(
                f"forward-paper:recovery:{state.outage_id}",
                "Uji paper BTC/USDT pulih. Heartbeat, candle 15 menit, dan kutipan bid/ask kembali diperbarui.",
            )
        else:
            return None

        queued = enqueue_notification(connection, alert)
        write_monitor_state(connection, replace(state, outage_id=outage_id))
        return alert if queued else None


async def _watch(store: ForwardStore, monitor_path: str) -> None:
    while True:
        try:
            health = await asyncio.to_thread(store.health)
        except (OSError, sqlite3.Error, ValueError) as error:
            health = None
            logger.warning("Pemantauan uji paper gagal membaca status (%s).", type(error).__name__)
        try:
            alert = await asyncio.to_thread(observe, health, monitor_path, _now_ms())
        except sqlite3.Error as error:
            logger.warning("Notifikasi uji paper tidak dapat dicatat (%s).", type(error).__name__)
        else:
            if alert is not None:
                logger.info("Notifikasi dicatat. %s", alert.message.replace("\n", " "))
        await asyncio.sleep(_OBSERVATION_SECONDS)


async def run() -> None:
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("httpcore").setLevel(logging.WARNING)
    root = research_directory()
    store = ForwardStore(root / "forward-paper.db")
    monitor_path = str(root / "forward-alerts.db")
    await asyncio.to_thread(initialize_monitor, monitor_path)
    await asyncio.to_thread(initialize_outages, monitor_path)
    notifier = TelegramNotifier.from_env()
    if notifier is None:
        logger.info("Telegram uji paper belum aktif. Notifikasi disimpan di antrean dan log.")
        await _watch(store, monitor_path)
    else:
        logger.info("Pengiriman Telegram uji paper aktif.")
        await asyncio.gather(_watch(store, monitor_path), _deliver(monitor_path, notifier))


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    asyncio.run(run())
