import logging
import sqlite3
from pathlib import Path

from fastapi import FastAPI, HTTPException, Query
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles

from .config import Settings, database_path, is_recent
from .store import read_decisions, read_status


logger = logging.getLogger(__name__)
app = FastAPI(title="Tokocrypto Paper Trading Bot")
static_dir = Path(__file__).with_name("static")
app.mount("/static", StaticFiles(directory=static_dir), name="static")


@app.get("/", include_in_schema=False)
def dashboard() -> FileResponse:
    return FileResponse(static_dir / "index.html")


def current_status() -> dict:
    try:
        status = read_status(database_path())
    except sqlite3.Error as exc:
        logger.warning("Bot state unavailable: %s", exc)
        raise HTTPException(503, "Bot state unavailable") from exc

    try:
        settings = Settings.from_env()
    except ValueError as exc:
        logger.error("Cannot determine bot readiness: %s", exc)
        raise HTTPException(503, "Bot configuration invalid") from exc

    latest = status["latest_decision"]
    same_market = (status["symbol"], status["interval"]) == (settings.symbol, settings.interval)
    ready = same_market and latest is not None and is_recent(
        latest["candle_close"], settings.interval, grace_seconds=settings.poll_seconds + 20
    )
    risk = {
        "max_daily_loss_quote": str(settings.max_daily_loss_quote),
        "stop_loss_pct": str(settings.stop_loss * 100),
        "max_position_quote": str(settings.max_position_quote),
        "trade_quote": str(settings.trade_quote),
        "fast_ma": settings.fast_ma,
        "slow_ma": settings.slow_ma,
    }
    return {"mode": "paper", "ready": ready, "risk": risk, **status}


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
