"""Observe trading activity and deliver durable Telegram alerts."""

import asyncio
import logging
import math
import os
import sqlite3
import time
from dataclasses import replace
from datetime import datetime, timezone
from decimal import InvalidOperation
from uuid import uuid4

import httpx

from .config import INTERVAL_MS, Settings, database_path
from .evaluate import evaluation_progress
from .live_store import LiveOrder, LiveState, LiveStore, live_database_path
from .monitor_health import WorkerHealth, read_worker_health
from .monitor_store import (
    Alert,
    LiveHealthWatch,
    LiveOrderCursor,
    MonitorState,
    enqueue_notification,
    initialize_monitor,
    mark_delivered,
    monitor_database_path,
    next_notification,
    notification_exists,
    observation_transaction,
    postpone_notification,
    read_live_health_watch,
    read_live_order_cursor,
    read_live_stop_cursor,
    read_monitor_state,
    write_live_health_watch,
    write_live_order_cursor,
    write_live_stop_cursor,
    write_monitor_state,
)
from .multi_alerts import multi_alerts
from .radar_alerts import radar_alerts
from .store import read_new_decisions, read_status
from .telegram import TelegramDeliveryError, TelegramNotifier


logger = logging.getLogger(__name__)
_OBSERVATION_SECONDS = 30
_OUTBOX_POLL_SECONDS = 5
_LIVE_PENDING_GRACE_MS = 2 * _OBSERVATION_SECONDS * 1000
_LIVE_INITIAL_LOOKBACK_MS = 10 * 60 * 1000
_MAX_TELEGRAM_RETRY_SECONDS = 365 * 24 * 60 * 60


def _now_ms() -> int:
    return time.time_ns() // 1_000_000


def _market(settings: Settings) -> str:
    return f"{settings.symbol} ({settings.interval})"


def _multi_enabled() -> bool:
    return os.getenv("LIVE_MULTI_PILOT", "off").strip().lower() == "on"


def _read_worker(path: str, settings: Settings) -> tuple[dict | None, WorkerHealth | None, str | None]:
    try:
        status = read_status(path)
    except sqlite3.Error:
        return None, None, "Database paper trading belum dapat dibaca."
    if (status["symbol"], status["interval"]) != (settings.symbol, settings.interval):
        return None, None, "Pasangan atau interval di database berbeda dari konfigurasi worker."

    try:
        health = read_worker_health(path)
    except sqlite3.Error:
        return status, None, "Status worker belum dapat dibaca."
    if health is None:
        return status, None, "Worker belum mengirim heartbeat."
    return status, health, None


def _outage_reason(
    state: MonitorState,
    latest: dict | None,
    health: WorkerHealth | None,
    source_problem: str | None,
    now: int,
    settings: Settings,
) -> str | None:
    grace = max(90, 3 * settings.poll_seconds) * 1000
    if health is not None:
        if health.consecutive_failures >= 3:
            detail = f" ({health.last_error})" if health.last_error else ""
            return f"Polling pasar gagal {health.consecutive_failures} kali berturut-turut{detail}."
        if now > max(health.updated_at, health.retry_at or 0) + grace:
            return "Heartbeat worker terlambat."

    if (
        source_problem is not None and state.source_unavailable_since is not None
        and now - state.source_unavailable_since >= grace
    ):
        return source_problem

    if now - state.first_observed_at < grace:
        return None
    if latest is None:
        if health is not None and now - health.started_at >= grace:
            return "Belum ada candle tertutup yang tercatat."
    elif now - latest["candle_close"] > INTERVAL_MS[settings.interval] + grace:
        return "Candle tertutup terbaru terlambat tercatat."
    return None


def _worker_alerts(
    state: MonitorState,
    status: dict | None,
    health: WorkerHealth | None,
    source_problem: str | None,
    now: int,
    settings: Settings,
    *,
    live_enabled: bool = False,
) -> tuple[MonitorState, list[Alert]]:
    alerts = []
    market = _market(settings)
    if health is not None and health.instance_id != state.worker_instance_id:
        if state.worker_instance_id is not None:
            alerts.append(Alert(f"worker-restarted:{health.instance_id}", f"Worker paper {market} dimulai ulang."))
        state = replace(state, worker_instance_id=health.instance_id)

    unavailable_since = state.source_unavailable_since
    if source_problem is None:
        unavailable_since = None
    elif unavailable_since is None:
        unavailable_since = now
    state = replace(state, source_unavailable_since=unavailable_since)

    latest = status["latest_decision"] if status is not None else None
    reason = _outage_reason(state, latest, health, source_problem, now, settings)
    if reason is not None and state.outage_id is None:
        outage_id = uuid4().hex
        state = replace(state, outage_id=outage_id)
        message = f"Pemantauan paper {market} mendeteksi gangguan.\n{reason}"
        if live_enabled:
            message += "\nWorker live memakai sinyal candle dari worker paper ini."
        alerts.append(Alert(f"outage:{outage_id}", message))
    elif (
        reason is None and state.outage_id is not None and latest is not None
        and health is not None and health.consecutive_failures == 0 and health.last_success_at is not None
    ):
        alerts.append(Alert(f"recovery:{state.outage_id}", f"Worker paper {market} kembali menerima data pasar."))
        state = replace(state, outage_id=None)
    return state, alerts


def _risk_alert(settings: Settings, decision: dict) -> Alert | None:
    reason = decision["reason"]
    if reason not in ("stop_loss", "daily_loss_limit"):
        return None

    market = _market(settings)
    scope = f"{settings.symbol}:{settings.interval}"
    quote = settings.symbol.split("/")[1]
    equity = f"Ekuitas paper {decision['equity']} {quote}."
    if reason == "stop_loss":
        return Alert(
            f"stop-loss:{scope}:{decision['candle_open']}",
            f"Stop loss menutup posisi paper {market}.\n{equity}",
        )

    day = datetime.fromtimestamp(decision["candle_close"] / 1000, timezone.utc).date().isoformat()
    return Alert(
        f"daily-loss-limit:{scope}:{day}",
        f"Batas rugi harian paper {market} tercapai untuk {day} UTC.\n{equity}",
    )


def _new_risk_alerts(
    paper_path: str, settings: Settings, state: MonitorState, status: dict,
) -> tuple[MonitorState, list[Alert]]:
    if not state.cursor_initialized:
        return replace(state, cursor_initialized=True, last_candle_open=status["last_candle_open"]), []
    if state.last_candle_open == status["last_candle_open"]:
        return state, []

    try:
        decisions = read_new_decisions(paper_path, state.last_candle_open)
    except sqlite3.Error as exc:
        logger.warning("Gagal membaca keputusan paper (%s).", type(exc).__name__)
        return state, []

    alerts = []
    for decision in decisions:
        alert = _risk_alert(settings, decision)
        if alert is not None:
            alerts.append(alert)
    if decisions:
        state = replace(state, last_candle_open=decisions[-1]["candle_open"])
    return state, alerts


def _evaluation_alert(
    connection: sqlite3.Connection, paper_path: str, settings: Settings,
) -> Alert | None:
    key = f"evaluation:{settings.symbol}:{settings.interval}:{settings.fast_ma}:{settings.slow_ma}"
    if notification_exists(connection, key):
        return None
    try:
        progress = evaluation_progress(settings, paper_path)
    except (sqlite3.Error, ValueError, InvalidOperation) as exc:
        logger.warning("Gagal membaca progres evaluasi (%s).", type(exc).__name__)
        return None
    if progress["contiguous_candles"] < progress["required_candles"]:
        return None
    return Alert(
        key,
        f"Evaluasi strategi paper {_market(settings)} siap di dashboard.\n"
        f"Tercatat {progress['contiguous_candles']} candle berurutan dari minimum "
        f"{progress['required_candles']} untuk MA {settings.fast_ma}/{settings.slow_ma}.",
    )


def _live_order_alert(order: LiveOrder) -> Alert:
    subject = f"Order live {order.side} BTC/USDT"
    reference = f"ID order: {order.order_id}" if order.order_id else f"Referensi: {order.client_id}"
    if order.stop_trigger_price is not None:
        subject = "Order SELL stop-loss intrakandle BTC/USDT"
        reference = f"{reference}\nAmbang stop-loss {order.stop_trigger_price:f} USDT/BTC."
    key = f"live-order:{order.client_id}:{'pending' if order.status == 'pending' else 'terminal'}"
    if order.status == "pending":
        return Alert(key, f"{subject} belum terkonfirmasi sepenuhnya. Bot menunggu konfirmasi Tokocrypto.\n{reference}")
    if order.fee_accounting_pending and order.executed_qty:
        return Alert(
            f"live-order:{order.client_id}:fees-pending",
            f"{subject} terkonfirmasi ({order.executed_qty:f} BTC). Rekonsiliasi biaya belum selesai.\n{reference}",
        )
    if order.status == "closed_without_record":
        return Alert(
            key,
            f"Catatan {subject} ditutup di bot. Dua pemeriksaan riwayat Tokocrypto tidak menemukan order atau transaksi terkait.\n{reference}",
        )

    if order.executed_qty:
        fill = f"{order.executed_qty:f}"
        if order.executed_qty == order.quantity:
            result = f"terisi penuh ({fill} BTC)"
        else:
            result = f"terisi sebagian ({fill} dari {order.quantity:f} BTC)"
    else:
        result = {
            "rejected": "ditolak",
            "canceled": "dibatalkan tanpa terisi",
            "expired": "kedaluwarsa tanpa terisi",
        }[order.status]
    return Alert(key, f"{subject} {result}.\n{reference}")


def _new_live_order_alerts(connection: sqlite3.Connection, live_path: str, now: int) -> list[Alert]:
    saved_cursor = read_live_order_cursor(connection)
    cursor = saved_cursor or LiveOrderCursor(now - _LIVE_INITIAL_LOOKBACK_MS)
    try:
        orders = LiveStore(live_path).orders_after(
            cursor.last_candle_close, initial_created_since=cursor.initial_created_since,
        )
    except (sqlite3.Error, ValueError, InvalidOperation) as exc:
        logger.debug("Riwayat live belum dapat dibaca (%s).", type(exc).__name__)
        return []

    alerts = []
    waiting_for_fees = False
    for order in orders:
        if order.status == "pending":
            # The oldest pending order can predate the initial lookback. Keep it visible after settlement.
            if cursor.last_candle_close is None and order.created_ms < cursor.initial_created_since:
                cursor = replace(cursor, initial_created_since=order.created_ms)
            if now - order.created_ms >= _LIVE_PENDING_GRACE_MS:
                alerts.append(_live_order_alert(order))
            break
        alerts.append(_live_order_alert(order))
        if order.fee_accounting_pending:
            waiting_for_fees = True
            if cursor.last_candle_close is None and order.created_ms < cursor.initial_created_since:
                cursor = replace(cursor, initial_created_since=order.created_ms)
        if not waiting_for_fees:
            cursor = replace(cursor, last_candle_close=order.candle_close)

    if cursor != saved_cursor:
        write_live_order_cursor(connection, cursor)
    return alerts


def _new_live_stop_alerts(connection: sqlite3.Connection, live_path: str) -> list[Alert]:
    cursor = read_live_stop_cursor(connection)
    try:
        events = LiveStore(live_path).stop_events_after(cursor)
    except (sqlite3.Error, ValueError, InvalidOperation) as exc:
        logger.debug("Riwayat stop-loss intrakandle belum dapat dibaca (%s).", type(exc).__name__)
        return []

    alerts = []
    for event in events:
        mode = "pantau" if event.mode == "shadow" else "eksekusi"
        status = "terpicu" if event.status == "triggered" else "tertunda"
        lines = [f"Stop-loss intrakandle BTC/USDT {status} (mode {mode}).", event.message]
        if event.bid is not None:
            lines.append(f"Bid {event.bid:f} USDT/BTC.")
        if event.trigger_price is not None:
            lines.append(f"Ambang stop-loss {event.trigger_price:f} USDT/BTC.")
        alerts.append(Alert(f"live-stop:{event.event_id}", "\n".join(lines)))

    if events:
        write_live_stop_cursor(connection, events[-1].event_id)
    return alerts


def _read_live_worker(path: str) -> LiveState | None:
    try:
        return LiveStore(path).snapshot()
    except (sqlite3.Error, ValueError, InvalidOperation) as exc:
        logger.debug("Status worker live belum dapat dibaca (%s).", type(exc).__name__)
        return None


def _live_issue(
    live: LiveState | None, paper: dict | None, now: int, settings: Settings,
) -> tuple[str | None, str, int]:
    grace = max(90, 3 * settings.poll_seconds) * 1000
    observation = _OBSERVATION_SECONDS * 1000
    if live is None:
        return "source", "Status worker live tidak dapat dibaca.", grace
    if now - live.enabled_since_ms >= grace:
        heartbeat = live.heartbeat_ms
        if heartbeat is None:
            return "heartbeat", "Worker live belum mengirim heartbeat.", observation
        if live.activity_state == "offline" or now - max(heartbeat, live.enabled_since_ms) > grace:
            return "heartbeat", "Heartbeat worker live berhenti atau terlambat.", observation
    # The multi-coin worker uses the Full Market Scanner, independent of BTC paper.
    if not _multi_enabled() and now - live.enabled_since_ms >= grace:
        latest = paper["latest_decision"] if paper is not None else None
        if latest is None:
            return "candles", "Worker live belum mendapat data candle tertutup dari worker paper.", observation
        if now - latest["candle_close"] > INTERVAL_MS[settings.interval] + grace:
            return "candles", "Candle tertutup terbaru terlambat. Worker live menunggu sinyal baru.", observation
    if live.activity_state == "error":
        delay = max(2 * _OBSERVATION_SECONDS, 2 * settings.poll_seconds) * 1000
        return "errors", "Worker live terus melaporkan kendala API atau operasional. Lihat status Trading Live.", delay
    return None, "", observation


def _live_health_alerts(
    connection: sqlite3.Connection, live: LiveState | None, paper: dict | None, now: int, settings: Settings,
    *, paper_outage: bool,
) -> list[Alert]:
    saved = read_live_health_watch(connection)
    if live is not None and not live.enabled:
        if saved is not None:
            write_live_health_watch(connection, None)
        return []
    if live is None and saved is None:
        return []

    enabled_since = live.enabled_since_ms if live is not None else saved.enabled_since_ms
    if saved is not None and saved.enabled_since_ms == enabled_since:
        watch = saved
    else:
        watch = LiveHealthWatch(enabled_since, now)
    reason, details, delay = _live_issue(live, paper, now, settings)
    if reason != watch.condition:
        watch = replace(watch, condition=reason, condition_since_ms=now)

    alerts = []
    if now - watch.condition_since_ms >= delay:
        scope = "multi-koin" if _multi_enabled() else _market(settings)
        if reason is None and watch.outage_id is not None:
            alerts.append(Alert(
                f"live-health:recovery:{watch.outage_id}",
                f"Worker live {scope} pulih. Heartbeat dan status worker kembali sehat.",
            ))
            watch = replace(watch, outage_id=None)
        elif reason is not None and watch.outage_id is None and not (reason == "candles" and paper_outage):
            outage_id = uuid4().hex
            watch = replace(watch, outage_id=outage_id)
            alerts.append(Alert(
                f"live-health:outage:{outage_id}",
                f"Pemantauan worker live {scope} mendeteksi gangguan.\n{details}",
            ))

    if saved != watch:
        write_live_health_watch(connection, watch)
    return alerts


def observe(
    paper_path: str, monitor_path: str, settings: Settings, now: int, *, live_path: str | None = None
) -> list[Alert]:
    with observation_transaction(monitor_path) as connection:
        state = read_monitor_state(connection, now)
        status, health, source_problem = _read_worker(paper_path, settings)
        live_path = live_path or live_database_path()
        live = _read_live_worker(live_path)
        state, alerts = _worker_alerts(
            state, status, health, source_problem, now, settings,
            live_enabled=bool(live and live.enabled and not _multi_enabled()),
        )
        if status is not None:
            state, risk_alerts = _new_risk_alerts(paper_path, settings, state, status)
            alerts.extend(risk_alerts)
            if status["latest_decision"] is not None:
                evaluation_alert = _evaluation_alert(connection, paper_path, settings)
                if evaluation_alert is not None:
                    alerts.append(evaluation_alert)

        alerts.extend(_new_live_stop_alerts(connection, live_path))
        alerts.extend(_new_live_order_alerts(connection, live_path, now))
        if _multi_enabled():
            try:
                alerts.extend(multi_alerts(connection, live_path, now))
            except (sqlite3.Error, ValueError, ArithmeticError, LookupError, TypeError) as exc:
                logger.warning("Notifikasi multi-koin ditunda (%s).", type(exc).__name__)
        alerts.extend(_live_health_alerts(connection, live, status, now, settings, paper_outage=state.outage_id is not None))

        if _multi_enabled() and os.getenv("LIVE_MARKET_RADAR", "off").strip().lower() == "on":
            try:
                alerts.extend(radar_alerts(connection, now))
            except (OSError, sqlite3.Error, ValueError, ArithmeticError, LookupError, TypeError) as exc:
                logger.warning("Ringkasan radar pasar ditunda (%s).", type(exc).__name__)

        queued_alerts = [alert for alert in alerts if enqueue_notification(connection, alert)]
        write_monitor_state(connection, state)
    return queued_alerts


async def _watch(paper_path: str, monitor_path: str, settings: Settings) -> None:
    while True:
        try:
            alerts = await asyncio.to_thread(observe, paper_path, monitor_path, settings, _now_ms())
        except sqlite3.Error as exc:
            logger.warning("Pemantauan SQLite gagal (%s).", type(exc).__name__)
        else:
            for alert in alerts:
                logger.info("Notifikasi dicatat. %s", alert.message.replace("\n", " "))
        await asyncio.sleep(_OBSERVATION_SECONDS)


async def _deliver(monitor_path: str, notifier: TelegramNotifier) -> None:
    async with httpx.AsyncClient(timeout=10.0, trust_env=False) as client:
        while True:
            try:
                notification = await asyncio.to_thread(next_notification, monitor_path, _now_ms())
                if notification is not None:
                    try:
                        await notifier.deliver(client, notification.message)
                    except TelegramDeliveryError as exc:
                        backoff = min(30 * 2 ** min(notification.attempts, 7), 3600)
                        retry_after = min(exc.retry_after or 0, _MAX_TELEGRAM_RETRY_SECONDS)
                        delay = max(backoff, retry_after)
                        now = _now_ms()
                        retry_at = now + math.ceil(delay * 1000)
                        pause_until = now + math.ceil(retry_after * 1000) if retry_after else 0
                        await asyncio.to_thread(postpone_notification, monitor_path, notification.id, retry_at,
                                                pause_until)
                        logger.warning("Pengiriman Telegram gagal. Dicoba lagi dalam %.0f detik.", delay)
                    else:
                        await asyncio.to_thread(mark_delivered, monitor_path, notification.id, _now_ms())
                        continue
            except sqlite3.Error as exc:
                logger.warning("Gagal memperbarui antrean notifikasi (%s).", type(exc).__name__)
            await asyncio.sleep(_OUTBOX_POLL_SECONDS)


async def run() -> None:
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("httpcore").setLevel(logging.WARNING)
    settings = Settings.from_env()
    paper_path = database_path()
    monitor_path = monitor_database_path(paper_path)
    await asyncio.to_thread(initialize_monitor, monitor_path)
    logger.info("Memulai pemantauan paper %s dan order live %s.", _market(settings),
                "multi-koin" if _multi_enabled() else settings.symbol)

    notifier = TelegramNotifier.from_env()
    if notifier is None:
        logger.info("Telegram belum aktif. Notifikasi disimpan di antrean dan log.")
        await _watch(paper_path, monitor_path, settings)
    else:
        logger.info("Pengiriman Telegram aktif.")
        await asyncio.gather(_watch(paper_path, monitor_path, settings), _deliver(monitor_path, notifier))


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    asyncio.run(run())
