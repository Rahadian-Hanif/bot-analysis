import logging
import sqlite3

from fastapi import FastAPI, HTTPException, Query

from .config import configured_poll_seconds, database_path, is_recent
from .store import read_decisions, read_status


logger = logging.getLogger(__name__)
app = FastAPI(title="Tokocrypto Paper Trading Bot")


def current_status() -> dict:
    try:
        status = read_status(database_path())
    except sqlite3.Error as exc:
        logger.warning("Bot state unavailable: %s", exc)
        raise HTTPException(503, "Bot state unavailable") from exc

    latest = status["latest_decision"]
    interval = status["interval"]
    try:
        grace = configured_poll_seconds(interval) + 20  # Allow for both market requests.
    except (KeyError, ValueError) as exc:
        logger.error("Cannot determine bot readiness: %s", exc)
        raise HTTPException(503, "Bot configuration invalid") from exc
    ready = latest is not None and is_recent(latest["candle_close"], interval, grace_seconds=grace)
    return {"mode": "paper", "ready": ready, **status}


@app.get("/healthz")
def health() -> dict:
    return {"status": "ok"}


@app.get("/readyz")
def readiness() -> dict:
    if not current_status()["ready"]:
        raise HTTPException(503, "Waiting for a recent closed candle decision")
    return {"status": "ready"}


@app.get("/api/status")
def status() -> dict:
    return current_status()


@app.get("/api/decisions")
def decisions(limit: int = Query(default=50, ge=1, le=500)) -> dict:
    try:
        return {"decisions": read_decisions(database_path(), limit)}
    except sqlite3.Error as exc:
        logger.warning("Decision history unavailable: %s", exc)
        raise HTTPException(503, "Decision history unavailable") from exc
