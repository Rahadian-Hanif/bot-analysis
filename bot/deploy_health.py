"""Post-deploy check. Require new data from the active worker and its scanner."""

import os
import sqlite3
import time
from contextlib import closing
from pathlib import Path


def check(path, since, now, grace, scanner):
    with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=.2)) as db:
        row = db.execute("SELECT heartbeat_ms,activity_state,enabled FROM live_state WHERE id=1").fetchone()
    if not row or type(row[0]) is not int or not since < row[0] <= now or now - row[0] > grace:
        return "waiting for a new worker heartbeat"
    if not row[1] or row[1] in ("offline", "error") or (row[2] and row[1] == "paused"):
        return "worker not ready"
    if scanner is None:
        return None
    report = scanner()
    if not report or report.get("status") not in ("running", "partial"):
        return "scanner not ready"
    stamp = report["last_observed_ms"]
    if type(stamp) is not int or not since < stamp <= now or now - stamp > 25_000:
        return "waiting for a new scanner observation"
    ready = report["coverage"].get("ready")
    if type(ready) is not int or ready <= 0:
        return "no scanner markets ready"
    return None


def main():
    from .live_store import live_database_path

    multi = os.getenv("LIVE_MULTI_PILOT", "off").strip().lower() == "on"
    if multi:
        from . import multi_signals
        from .research import research_directory

    def scan():
        if multi_signals.enabled():
            return multi_signals.opportunity_report(research_directory(), now)
        return multi_signals.read_full_report(research_directory(), now_ms=now)

    grace = max(90, 3 * int(os.getenv("POLL_SECONDS", "30"))) * 1000
    since = time.time_ns() // 1_000_000
    deadline = time.monotonic() + 105
    while True:
        now = time.time_ns() // 1_000_000
        try:
            problem = check(Path(live_database_path()), since, now, grace, scan if multi else None)
        except (sqlite3.Error, OSError, ValueError, KeyError, TypeError, ArithmeticError) as error:
            problem = type(error).__name__
        if not problem:
            print("Fresh live worker heartbeat" + (" and scanner data" if multi else ""))
            return
        if time.monotonic() >= deadline:
            raise SystemExit(f"Deployment check failed: {problem}")
        time.sleep(3)


if __name__ == "__main__":
    main()
