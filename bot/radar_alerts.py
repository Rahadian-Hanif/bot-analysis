"""Bounded Telegram digests of fresh market observations, independent of order events."""

import json
import math
import sqlite3
from datetime import datetime
from zoneinfo import ZoneInfo

from .monitor_store import Alert


_WIB = ZoneInfo("Asia/Jakarta")
_INTERVAL = 5 * 60_000
_QUIET = 15 * 60_000
_MAX_LINES = 5


def _report(now):
    from .market_radar import read_report
    from .research import research_directory

    return read_report(research_directory(), now)


def _number(row, key):
    value = row.get(key)
    if type(value) in (int, float) and -1e20 < value < 1e20 and math.isfinite(value):
        return value
    return None


def _candidate(row, stamp):
    if not isinstance(row, dict) or row.get("observed_ms") != stamp:
        return None
    market, flags = row.get("market"), row.get("flags")
    if (not isinstance(market, str) or not market.endswith("/USDT") or not market[:-5].isalnum()
            or len(market) > 51 or market == "USDT/USDT" or not isinstance(flags, list)):
        return None
    one, five, day = (_number(row, f"change_{period}_pct") for period in ("1m", "5m", "24h"))
    vol1, vol5 = (_number(row, f"volume_{period}_ratio") for period in ("1m", "5m"))
    rise = max(one or 0, five or 0)
    tags, details = [], []
    if "breakout" in flags and (vol5 or 0) >= 2:
        tags.append("breakout")
        details.append("breakout 5m")
    if "momentum" in flags and rise >= 1:
        tags.append("momentum")
    if "volume" in flags and max(vol1 or 0, vol5 or 0) >= 2 and (rise >= .5 or tags):
        tags.append("volume")
    if "gainer" in flags and (day or 0) >= 5:
        tags.append("gainer")
    if not tags:
        return None
    if "momentum" in tags:
        details.append("momentum")
    if "gainer" in tags:
        details.append(f"10 teratas 24j {day:+.2f}%")
    if one is not None:
        details.append(f"1m {one:+.2f}%")
    if five is not None:
        details.append(f"5m {five:+.2f}%")
    if "volume" in tags or "breakout" in tags:
        for span, ratio in (("1m", vol1), ("5m", vol5)):
            if (ratio or 0) >= 2:
                details.append(f"vol {span} {ratio:.1f}×")
    if row.get("admitted") is True:
        details.append("lolos scanner")
    priority = (0 if "breakout" in tags else 1 if "momentum" in tags and "volume" in tags else
                2 if "gainer" in tags else 3 if "momentum" in tags else 4)
    score = day if priority == 2 else rise
    return (priority, -score, market), tags, market + " · " + " · ".join(details).replace(".", ",")


def radar_alerts(connection: sqlite3.Connection, now: int) -> list[Alert]:
    """Persist deduplication in the same monitor transaction as the outbox insert."""
    report = _report(now)
    if not isinstance(report, dict) or report.get("status") != "running":
        return []
    stamp, rows = report.get("observed_ms"), report.get("signals")
    if type(stamp) is not int or stamp <= 0 or not 0 <= now - stamp <= 25_000 or not isinstance(rows, list):
        return []
    cursor = connection.execute(
        "SELECT observed_ms,last_batch_ms,announced FROM radar_alert_cursor WHERE id=1"
    ).fetchone()
    if cursor and stamp <= cursor[0]:
        return []
    last = cursor[1] if cursor else 0
    announced = {key: seen for key, seen in (json.loads(cursor[2]) if cursor else {}).items()
                 if stamp - seen < _QUIET}
    candidates = sorted(c for row in rows if (c := _candidate(row, stamp)))
    ready = not last or now - last >= _INTERVAL
    lines = {}
    for (_, _, market), tags, line in candidates:
        keys = [f"{market}:{tag}" for tag in tags]
        if ready and any(key not in announced for key in keys):
            lines.setdefault(market, line)
        # Persistent flags stay quiet even if a symbol moves up the ranking.
        # A new flag during cooldown may be announced if it is still current.
        for key in keys:
            if ready or key in announced:
                announced[key] = stamp
    result = []
    if lines:
        clock = datetime.fromtimestamp(stamp / 1000, _WIB).strftime("%H.%M")
        message = [f"Radar USDT · {clock} WIB", *list(lines.values())[:_MAX_LINES]]
        if len(lines) > _MAX_LINES:
            message.append(f"{len(lines) - _MAX_LINES} pair lainnya di dashboard.")
        message.append("Pantauan pasar saja. Konfirmasi transaksi dikirim terpisah.")
        result.append(Alert(f"radar:{stamp}", "\n".join(message)))
        last = now
    connection.execute(
        """INSERT INTO radar_alert_cursor VALUES(1,?,?,?)
           ON CONFLICT(id) DO UPDATE SET observed_ms=excluded.observed_ms,
              last_batch_ms=excluded.last_batch_ms, announced=excluded.announced""",
        (stamp, last, json.dumps(announced, separators=(",", ":"))),
    )
    return result
