import asyncio
import logging
import os
import re
import sqlite3
import time
from contextlib import asynccontextmanager
from dataclasses import asdict, dataclass
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Annotated

import httpx
from fastapi import Depends, FastAPI, HTTPException, Query, Request, Response
from fastapi.exception_handlers import request_validation_exception_handler
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from psycopg import Error as PostgresError
from pydantic import BaseModel, Field, SecretStr

from .account import AccountConnectionError, spot_account
from .adaptive_paper import read_adaptive_replay, read_adaptive_report
from .aggressive_paper import read_aggressive_paper_report
from .auth import SESSION_TTL_SECONDS, AuthSettings, client_key, normalize_username, validate_origin
from .auth_store import AuthStore
from .breakeven_report import read_breakeven_report
from .buy_diagnostics import database as diagnostics_database, read_report as read_diagnostics
from .config import Settings, database_path, is_recent
from .evaluate import dashboard_evaluation
from .execution_stress_report import read_stress_report
from .exit_trial import read_exit_report
from .forward_paper import ForwardStore
from .hold_trial import read_hold_report
from .live_evaluation import live_evaluation
from .live_execution import execution_report
from .live_insights import read_insights
from .live_journal import JournalFill, position_journal
from .live_learning_paper import read_live_learning_report
from .live_pnl_attribution import attribution_report
from .live_reconciliation_source import load_reconciliation
from .live_shadow import read_shadow_report
from .live_store import LiveSettingsConflict, LiveStore, live_database_path
from .live_watch import read_watch_report
from .live_watch_risk import effective_limits
from .loss_exit import read_loss_exit_report
from .market_scanner import read_scanner_report
from .full_scanner import read_full_report
from .horizon_paper import HorizonPaper
from .paper180 import Paper180
from .meme_paper import read_meme_paper_report
from .order_market import MarketRulesError
from .order_preview import preview_spot_order
from .policy_paper import read_policy_report
from .quote_paper import read_quote_paper_report
from .research import research_dashboard, research_directory
from .scalping_ai import read_scalping_ai_report
from .scalping_paper import read_scalping_paper_report
from .sell_timing import read_sell_timing_report
from .signal_quality import signal_quality
from .store import read_decisions, read_status
from .timed_exit_paper import read_timed_exit_paper_report
from .training import read_training_report
from .training_observer import observation_summary
from .two_hour_paper import read_two_hour_report


logger = logging.getLogger(__name__)
app_dir = Path(__file__).parent


@dataclass(frozen=True)
class DashboardAuth:
    settings: AuthSettings
    store: AuthStore

    def session_token(self, request: Request) -> str | None:
        return request.cookies.get(self.settings.cookie_name)

    def authenticated_user(self, request: Request) -> str | None:
        token = self.session_token(request)
        return self.store.verify_session(token) if token else None


def initialize_dashboard_auth() -> DashboardAuth:
    settings = AuthSettings.from_env()
    store = AuthStore(settings.dsn, session_ttl=SESSION_TTL_SECONDS)
    store.initialize(settings.admin_username, settings.admin_password)
    return DashboardAuth(settings, store)


@asynccontextmanager
async def lifespan(app: FastAPI):
    # Signed exchange requests carry short-lived authentication data in the URL.
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("httpcore").setLevel(logging.WARNING)
    app.state.dashboard_auth = await asyncio.to_thread(initialize_dashboard_auth)
    await asyncio.to_thread(LiveStore(live_database_path()).initialize)
    yield


app = FastAPI(title="Tokocrypto Paper Trading Bot", lifespan=lifespan)
app.mount("/static", StaticFiles(directory=app_dir / "static"), name="static")


def get_auth(request: Request) -> DashboardAuth:
    return request.app.state.dashboard_auth


Auth = Annotated[DashboardAuth, Depends(get_auth)]


def require_login(request: Request, auth: Auth) -> str:
    username = auth.authenticated_user(request)
    if username is None:
        raise HTTPException(401, "Silakan masuk untuk membuka dashboard.")
    return username


AuthenticatedUser = Annotated[str, Depends(require_login)]


class Credentials(BaseModel):
    username: str = Field(max_length=64)
    password: SecretStr = Field(max_length=1024)


@app.middleware("http")
async def private_response_headers(request: Request, call_next):
    response = await call_next(request)
    if request.url.path in {"/", "/login"} or request.url.path.startswith("/api/"):
        response.headers["Cache-Control"] = "no-store"
    return response


@app.exception_handler(PostgresError)
async def authentication_unavailable(_request: Request, exc: PostgresError) -> JSONResponse:
    logger.error("Dashboard authentication database unavailable: %s", type(exc).__name__)
    return JSONResponse({"detail": "Layanan login sementara tidak tersedia."}, status_code=503)


@app.exception_handler(RequestValidationError)
async def invalid_request(request: Request, exc: RequestValidationError) -> JSONResponse:
    if request.url.path == "/api/auth/login":
        return JSONResponse({"detail": "Format permintaan login tidak valid."}, status_code=422)
    return await request_validation_exception_handler(request, exc)


@app.get("/", include_in_schema=False)
def dashboard(request: Request, auth: Auth) -> Response:
    if auth.authenticated_user(request) is None:
        return RedirectResponse("/login", status_code=303)
    return FileResponse(app_dir / "templates" / "index.html")


@app.get("/login", include_in_schema=False)
def login_page(request: Request, auth: Auth) -> Response:
    if auth.authenticated_user(request) is not None:
        return RedirectResponse("/", status_code=303)
    return FileResponse(app_dir / "templates" / "login.html")


@app.post("/api/auth/login", status_code=204)
def login(credentials: Credentials, request: Request, auth: Auth) -> Response:
    validate_origin(request, auth.settings)
    result = auth.store.login(
        normalize_username(credentials.username), credentials.password.get_secret_value(),
        client_key(request, auth.settings.trust_proxy),
    )
    if result.retry_after is not None:
        raise HTTPException(429, "Terlalu banyak percobaan login.", headers={"Retry-After": str(result.retry_after)})
    if result.token is None:
        raise HTTPException(401, "Nama pengguna atau kata sandi salah.")

    response = Response(status_code=204)
    response.set_cookie(
        auth.settings.cookie_name, result.token, max_age=SESSION_TTL_SECONDS,
        httponly=True, secure=auth.settings.cookie_secure, samesite="strict", path="/",
    )
    return response


@app.post("/api/auth/logout", status_code=204)
def logout(request: Request, auth: Auth) -> Response:
    validate_origin(request, auth.settings)
    token = auth.session_token(request)
    if token:
        auth.store.logout(token)
    response = Response(status_code=204)
    response.delete_cookie(
        auth.settings.cookie_name, httponly=True, secure=auth.settings.cookie_secure,
        samesite="strict", path="/",
    )
    return response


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


@app.get("/api/status", dependencies=[Depends(require_login)])
def status() -> dict:
    return current_status()


@app.get("/api/decisions", dependencies=[Depends(require_login)])
def decisions(limit: int = Query(default=50, ge=1, le=500)) -> dict:
    try:
        return {"decisions": read_decisions(database_path(), limit)}
    except sqlite3.Error as exc:
        logger.warning("Decision history unavailable: %s", exc)
        raise HTTPException(503, "Decision history unavailable") from exc


@app.get("/api/evaluation", dependencies=[Depends(require_login)])
def evaluation() -> dict:
    try:
        return dashboard_evaluation(Settings.from_env(), database_path())
    except (sqlite3.Error, ValueError, InvalidOperation) as exc:
        logger.warning("Strategy evaluation unavailable: %s", exc)
        raise HTTPException(503, "Evaluasi strategi sementara tidak tersedia.") from exc


@app.get("/api/evaluation/signals", dependencies=[Depends(require_login)])
def evaluation_signals() -> dict:
    try:
        return signal_quality(database_path(), LiveStore(live_database_path()))
    except (sqlite3.Error, ValueError, ArithmeticError):
        raise HTTPException(503, "Evaluasi kualitas sinyal sementara tidak tersedia.") from None


@app.get("/api/evaluation/history", dependencies=[Depends(require_login)])
def evaluation_history() -> dict:
    try:
        return research_dashboard()
    except (OSError, ValueError):
        raise HTTPException(503, "Laporan backtest historis sementara tidak tersedia.") from None


@app.get("/api/research/buy-filter", dependencies=[Depends(require_login)])
def buy_filter_report() -> dict:
    try:
        return {"report": read_training_report(), "quotes": observation_summary()}
    except (OSError, sqlite3.Error, ValueError):
        raise HTTPException(503, "Laporan uji penyaring BUY sementara tidak tersedia.") from None


@app.get("/api/research/buy-filter/dataset", dependencies=[Depends(require_login)])
def download_buy_filter_dataset() -> FileResponse:
    try:
        report = read_training_report()
        dataset = report.get("dataset") if report is not None else None
        filename = dataset.get("csv") if isinstance(dataset, dict) else None
        if not isinstance(filename, str) or not re.fullmatch(r"buy-filter-dataset-[0-9]+\.csv", filename):
            raise HTTPException(404, "Dataset uji penyaring BUY belum tersedia.")
        directory = research_directory().resolve()
        path = directory / filename
        if path.is_symlink() or not path.is_file():
            raise HTTPException(404, "Dataset uji penyaring BUY belum tersedia.")
    except (OSError, ValueError):
        raise HTTPException(503, "Dataset uji penyaring BUY sementara tidak tersedia.") from None
    return FileResponse(path, filename=filename, media_type="text/csv")


@app.get("/api/research/buy-filter/forward", dependencies=[Depends(require_login)])
def forward_buy_filter_report() -> dict:
    try:
        return {"report": ForwardStore(research_directory() / "forward-paper.db").report()}
    except (OSError, sqlite3.Error, ValueError, InvalidOperation):
        raise HTTPException(503, "Laporan paper paralel sementara tidak tersedia.") from None


@app.get("/api/research/buy-filter/stress", dependencies=[Depends(require_login)])
def execution_stress_report() -> dict:
    try:
        return {"report": read_stress_report()}
    except (OSError, ValueError):
        raise HTTPException(503, "Laporan uji ketahanan eksekusi sementara tidak tersedia.") from None


@app.get("/api/research/break-even-filter", dependencies=[Depends(require_login)])
def break_even_filter_report() -> dict:
    try:
        return {"report": read_breakeven_report()}
    except (OSError, ValueError):
        raise HTTPException(503, "Laporan penyaring biaya impas sementara tidak tersedia.") from None


@app.get("/api/research/two-hour-paper", dependencies=[Depends(require_login)])
def two_hour_paper_report() -> dict:
    try:
        return {"report": read_two_hour_report()}
    except (OSError, ValueError):
        raise HTTPException(503, "Laporan paper horizon 2 jam sementara tidak tersedia.") from None


@app.get("/api/research/policy-paper", dependencies=[Depends(require_login)])
def policy_paper_report() -> dict:
    try:
        return {"report": read_policy_report()}
    except (OSError, ValueError):
        raise HTTPException(503, "Laporan paper peluang impas sementara tidak tersedia.") from None


@app.get("/api/research/meme-paper", dependencies=[Depends(require_login)])
def meme_paper_report() -> dict:
    try:
        return {"report": read_meme_paper_report()}
    except (OSError, ValueError):
        raise HTTPException(503, "Laporan paper DOGE dan PEPE sementara tidak tersedia.") from None


@app.get("/api/research/quote-paper", dependencies=[Depends(require_login)])
def quote_paper_report() -> dict:
    try:
        return {"report": read_quote_paper_report()}
    except (OSError, ValueError, sqlite3.Error):
        raise HTTPException(503, "Laporan paper bid/ask BTC sementara tidak tersedia.") from None


@app.get("/api/research/timed-exit-paper", dependencies=[Depends(require_login)])
def timed_exit_paper_report() -> dict:
    try:
        return {"report": read_timed_exit_paper_report()}
    except (OSError, ValueError, sqlite3.Error, ArithmeticError):
        raise HTTPException(503, "Laporan uji batas waktu keluar BTC sementara tidak tersedia.") from None


@app.get("/api/research/live-learning-paper", dependencies=[Depends(require_login)])
def live_learning_paper_report() -> dict:
    try:
        return {"report": read_live_learning_report()}
    except (OSError, sqlite3.Error, ValueError, ArithmeticError):
        raise HTTPException(503, "Laporan uji paper dari SELL live BTC sementara tidak tersedia.") from None


@app.get("/api/research/scalping-paper", dependencies=[Depends(require_login)])
def scalping_paper_report() -> dict:
    try:
        return {"report": read_scalping_paper_report()}
    except (OSError, sqlite3.Error, ValueError, ArithmeticError):
        raise HTTPException(503, "Laporan uji scalping BTC sementara tidak tersedia.") from None


@app.get("/api/research/scalping-ai", dependencies=[Depends(require_login)])
def scalping_ai_report() -> dict:
    try:
        return {"report": read_scalping_ai_report()}
    except (OSError, sqlite3.Error, ValueError, ArithmeticError):
        raise HTTPException(503, "Laporan model scalping BTC sementara tidak tersedia.") from None


@app.get("/api/research/full-scanner", dependencies=[Depends(require_login)])
def full_scanner_report() -> dict | None:
    try:
        report = read_full_report()
        if report is not None:
            now = time.time_ns() // 1_000_000
            report["horizons"] = HorizonPaper(research_directory()).report(now)
            try:
                report["paper180"] = Paper180(research_directory()).report(now)
            except (OSError, sqlite3.Error, ValueError, ArithmeticError, KeyError, TypeError):
                report["paper180"] = None
        return report
    except (OSError, sqlite3.Error, ValueError, ArithmeticError):
        raise HTTPException(503, "Laporan Full Market Scanner sementara tidak tersedia.") from None


@app.get("/api/research/market-scanner", dependencies=[Depends(require_login)])
def market_scanner_report() -> dict:
    try:
        return {"report": read_scanner_report()}
    except (OSError, sqlite3.Error, ValueError, ArithmeticError):
        raise HTTPException(503, "Laporan AI Market Scanner sementara tidak tersedia.") from None


@app.get("/api/research/loss-exit", dependencies=[Depends(require_login)])
def loss_exit_report() -> dict:
    try:
        return {"report": read_loss_exit_report()}
    except (OSError, sqlite3.Error, ValueError, ArithmeticError):
        raise HTTPException(503, "Laporan Exit BTC 30 dan 45 menit sementara tidak tersedia.") from None


@app.get("/api/research/exit-trial", dependencies=[Depends(require_login)])
def exit_trial_report() -> dict:
    try:
        return {"report": read_exit_report()}
    except (OSError, sqlite3.Error, ValueError, ArithmeticError):
        raise HTTPException(503, "Laporan Adaptive SELL dan Shadow BUY sementara tidak tersedia.") from None


@app.get("/api/research/hold-trial", dependencies=[Depends(require_login)])
def hold_trial_report() -> dict:
    try:
        return {"report": read_hold_report()}
    except (OSError, sqlite3.Error, ValueError, ArithmeticError):
        raise HTTPException(503, "Laporan durasi dan filter BTC sementara tidak tersedia.") from None


@app.get("/api/research/adaptive-paper", dependencies=[Depends(require_login)])
def adaptive_paper_report() -> dict:
    try:
        return {"report": read_adaptive_report()}
    except (OSError, sqlite3.Error, ValueError, ArithmeticError):
        raise HTTPException(503, "Laporan AI Adaptive Scalping sementara tidak tersedia.") from None


@app.get("/api/research/adaptive-paper/replay/{trade_id}", dependencies=[Depends(require_login)])
def adaptive_paper_replay(trade_id: int) -> dict:
    if not 0 < trade_id < 2**63:
        raise HTTPException(404, "Posisi paper tidak ditemukan.")
    try:
        quotes = read_adaptive_replay(trade_id)
    except (OSError, sqlite3.Error, ValueError, ArithmeticError):
        raise HTTPException(503, "Riwayat posisi paper sementara tidak tersedia.") from None
    if not quotes:
        raise HTTPException(404, "Posisi paper tidak ditemukan.")
    return {"quotes": quotes}


@app.get("/api/research/aggressive-paper", dependencies=[Depends(require_login)])
def aggressive_paper_report() -> dict:
    try:
        return {"report": read_aggressive_paper_report()}
    except (OSError, sqlite3.Error, ValueError, ArithmeticError):
        raise HTTPException(503, "Laporan perbandingan varian agresif sementara tidak tersedia.") from None


@asynccontextmanager
async def tokocrypto_client():
    try:
        async with (
            asyncio.timeout(12),
            httpx.AsyncClient(timeout=10.0, follow_redirects=False, trust_env=False) as client,
        ):
            yield client
    except TimeoutError:
        raise HTTPException(424, "Tokocrypto sedang tidak dapat dihubungi. Coba lagi nanti.") from None
    except (AccountConnectionError, MarketRulesError) as exc:
        raise HTTPException(424, str(exc)) from None


@app.get("/api/tokocrypto/account", dependencies=[Depends(require_login)])
async def tokocrypto_account() -> dict:
    async with tokocrypto_client() as client:
        return await spot_account(client)


@app.get("/api/tokocrypto/order-preview", dependencies=[Depends(require_login)])
async def tokocrypto_order_preview() -> dict:
    try:
        settings = Settings.from_env()
        state = await asyncio.to_thread(read_status, database_path())
    except (ValueError, sqlite3.Error):
        raise HTTPException(503, "Keputusan paper sementara tidak tersedia.") from None
    async with tokocrypto_client() as client:
        return await preview_spot_order(client, state, settings)


class LiveSettingsUpdate(BaseModel):
    enabled: bool
    buy_paused: bool | None = Field(default=None, strict=True)
    order_limit_usdt: str = Field(pattern=r"^[0-9]{1,8}(?:\.[0-9]{1,8})?$")
    revision: int = Field(ge=0, lt=2**63)
    max_daily_loss_usdt: str | None = Field(default=None, pattern=r"^[0-9]{1,8}(?:\.[0-9]{1,8})?$")
    max_daily_buy_orders: int | None = Field(default=None, strict=True, ge=0, le=99_999_999)


def _multi_pilot() -> bool:
    return os.getenv("LIVE_MULTI_PILOT", "off").strip().lower() == "on"


def _public_live_status(store: LiveStore, settings: Settings) -> dict:
    multi_enabled = _multi_pilot()
    state = store.snapshot(multi=True) if multi_enabled else store.snapshot()
    stop = store.stop_status()
    orders = [
        {key: format(value, "f") if isinstance(value, Decimal) else value for key, value in asdict(order).items()}
        for order in store.recent_orders()
    ]
    result = {
        "enabled": state.enabled,
        "buy_paused": state.buy_paused,
        "effective_limits": effective_limits(state, settings),
        "order_limit_usdt": format(state.order_limit, "f"),
        "revision": state.revision,
        "activity_state": state.activity_state,
        "activity_message": state.activity_message,
        "heartbeat_ms": state.heartbeat_ms,
        "position_btc": format(state.quantity, "f"),
        "entry_cost_usdt": format(state.entry_cost, "f"),
        "realized_pnl_usdt": format(state.realized_pnl, "f"),
        "daily_halted": state.daily_halted,
        "pending": store.pending_order() is not None,
        "max_daily_loss_usdt": format(state.daily_loss_limit(settings.max_daily_loss_quote), "f"),
        "max_daily_buy_orders": state.max_daily_buy_orders,
        "daily_buy_orders": store.daily_buy_orders(time.time_ns() // 1_000_000),
        "stop_loss_pct": format(settings.stop_loss * 100, "f"),
        "intrabar_stop": {
            "mode": stop.mode,
            "status": stop.status,
            "message": stop.message,
            "checked_ms": stop.checked_ms,
            "bid": format(stop.bid, "f") if stop.bid is not None else None,
            "trigger_price": format(stop.trigger_price, "f") if stop.trigger_price is not None else None,
        } if stop is not None else None,
        "orders": orders,
    }
    if multi_enabled:
        from .live_multi import limits
        from .multi_ledger import Ledger
        from .multi_signals import display

        now = time.time_ns() // 1_000_000
        order_cap, loss_cap, quota = limits(state, settings)
        result["effective_limits"] = dict(pilot=True, order_limit_usdt=format(order_cap, "f"),
                                          max_daily_loss_usdt=format(loss_cap, "f"), max_daily_buy_orders=quota)
        multi = Ledger(store.path).report(now)
        multi.update(display(research_directory(), now, cooldowns=multi["cooldowns"]))
        from . import buy_selection, dahono, profit_live
        if buy_selection.enabled():
            try:
                multi["selection"] = buy_selection.report(store, now)
            except (sqlite3.Error, ValueError, KeyError, TypeError):
                multi["selection"] = None
        if profit_live.enabled():
            try:
                multi["profit"] = profit_live.report(store, now)
            except (sqlite3.Error, OSError, ValueError, KeyError, TypeError):
                multi["profit"] = {"status": "waiting"}
        if dahono.enabled():
            multi["dahono"] = dahono.report(store, now)
        from . import live_turbo
        if live_turbo.enabled():
            from contextlib import closing
            with closing(store._connect(read_only=True)) as db:
                db.execute("BEGIN")
                multi["turbo"] = live_turbo.dashboard(db, research_directory(), now, multi["cooldowns"])
            multi["strategies"].extend(dict(id=k, label=v, role=r) for k, v, r in live_turbo.RULES)
        result.update(multi=multi, daily_buy_orders=multi["daily_buys"], daily_halted=multi["halted"],
                      pending=result["pending"] or multi["pending"])
    return result


@app.get("/api/trading/live", dependencies=[Depends(require_login)])
def live_trading_status() -> dict:
    try:
        return _public_live_status(LiveStore(live_database_path()), Settings.from_env())
    except (sqlite3.Error, ValueError):
        raise HTTPException(503, "Status trading live sementara tidak tersedia.") from None


@app.get("/api/trading/live/diagnostics", dependencies=[Depends(require_login)])
def live_buy_diagnostics(response: Response) -> dict:
    response.headers["Cache-Control"] = "private, no-store"
    return read_diagnostics(diagnostics_database(), time.time_ns() // 1_000_000)


@app.get("/api/trading/live/radar", dependencies=[Depends(require_login)])
def live_market_radar(response: Response) -> dict:
    from .combined_strategy import enabled, radar_enabled
    from .market_radar import read_report
    from .research import research_directory

    response.headers["Cache-Control"] = "private, no-store"
    if not enabled() or not radar_enabled():
        return {"status": "waiting"}
    return read_report(research_directory(), time.time_ns() // 1_000_000)


@app.get("/api/trading/live/continuation", dependencies=[Depends(require_login)])
def live_continuation(response: Response) -> dict:
    from .continuation import enabled
    from .continuation_report import read_report
    from .research import research_directory

    response.headers["Cache-Control"] = "private, no-store"
    if not enabled():
        return {"status": "off"}
    return read_report(research_directory(), time.time_ns() // 1_000_000)


@app.get("/api/paper/adaptive-aggressive", dependencies=[Depends(require_login)])
def adaptive_aggressive_report(response: Response) -> dict:
    from .adaptive_aggressive_store import read_report

    response.headers["Cache-Control"] = "private, no-store"
    return read_report(time.time_ns() // 1_000_000)


@app.get("/api/trading/live/early-momentum", dependencies=[Depends(require_login)])
def live_early_momentum(response: Response) -> dict:
    from . import early_momentum, early_report
    from .continuation_report import read_report
    from .research import research_directory

    response.headers["Cache-Control"] = "private, no-store"
    if not early_momentum.enabled():
        return {"status": "off"}
    return read_report(research_directory(), time.time_ns() // 1_000_000, early_report.FILE)


@app.get("/api/trading/live/sell-evaluation", dependencies=[Depends(require_login)])
def live_sell_evaluation(response: Response) -> dict:
    from .sell_evaluation import report

    response.headers["Cache-Control"] = "private, no-store"
    return report(diagnostics_database(), live_database_path(), time.time_ns() // 1_000_000)


@app.get("/api/trading/live/surge", dependencies=[Depends(require_login)])
def live_surge_report(response: Response) -> dict:
    from .surge_report import report
    from .research import research_directory

    response.headers["Cache-Control"] = "private, no-store"
    try:
        return report(research_directory(), diagnostics_database(), time.time_ns() // 1_000_000)
    except (OSError, sqlite3.Error, ValueError, ArithmeticError, KeyError, TypeError):
        return {"status": "unavailable"}


@app.get("/api/trading/live/risk", dependencies=[Depends(require_login)])
def live_multi_risk(response: Response) -> dict:
    from .multi_risk import report

    response.headers["Cache-Control"] = "private, no-store"
    try:
        return report(LiveStore(live_database_path()), Settings.from_env(), time.time_ns() // 1_000_000)
    except (OSError, sqlite3.Error, ValueError, ArithmeticError):
        return {"status": "unavailable"}


@app.get("/api/trading/live/reconciliation", dependencies=[Depends(require_login)])
async def live_trading_reconciliation(verify_order: bool = False) -> dict:
    try:
        async with httpx.AsyncClient(timeout=6, follow_redirects=False, trust_env=False) as client:
            return await load_reconciliation(client, LiveStore(live_database_path()), verify_order=verify_order)
    except (OSError, sqlite3.Error, ValueError, ArithmeticError):
        raise HTTPException(503, "Catatan rekonsiliasi live sementara tidak tersedia.") from None


@app.get("/api/trading/live/journal", dependencies=[Depends(require_login)])
def live_trading_journal(limit: Annotated[int, Query(ge=1, le=100)] = 20) -> dict:
    try:
        state, fills = LiveStore(live_database_path()).journal_snapshot()
        return position_journal(
            state, (JournalFill(*fill) for fill in fills), now_ms=time.time_ns() // 1_000_000, limit=limit,
        )
    except (OSError, sqlite3.Error, ValueError, ArithmeticError):
        raise HTTPException(503, "Jurnal posisi live sementara tidak tersedia.") from None


@app.get("/api/trading/live/pnl-attribution", dependencies=[Depends(require_login)])
def live_pnl_attribution(limit: Annotated[int, Query(ge=1, le=100)] = 20) -> dict:
    try:
        state, fills, entry_spreads = LiveStore(live_database_path()).fill_history_snapshot()
        return attribution_report(
            state, (JournalFill(*fill) for fill in fills), entry_spreads=entry_spreads,
            now_ms=time.time_ns() // 1_000_000, limit=limit,
        )
    except (OSError, sqlite3.Error, ValueError, ArithmeticError):
        raise HTTPException(503, "Analisis P&L live sementara tidak tersedia.") from None


@app.get("/api/trading/live/sell-timing", dependencies=[Depends(require_login)])
def live_sell_timing() -> dict | None:
    try:
        return read_sell_timing_report()
    except (OSError, sqlite3.Error, ValueError, ArithmeticError):
        raise HTTPException(503, "Audit waktu jual BTC sementara tidak tersedia.") from None


@app.get("/api/trading/live/insights", dependencies=[Depends(require_login)])
def live_insights_report() -> dict:
    try:
        return read_insights()
    except (OSError, sqlite3.Error, ValueError, ArithmeticError):
        raise HTTPException(503, "Ringkasan ekuitas dan kondisi pasar belum tersedia.") from None


@app.get("/api/trading/live/watch", dependencies=[Depends(require_login)])
def live_watch_report() -> dict:
    try:
        return read_watch_report(LiveStore(live_database_path()), Settings.from_env())
    except (OSError, sqlite3.Error, ValueError, ArithmeticError):
        raise HTTPException(503, "Pemantauan pilot BTC sementara tidak tersedia.") from None


@app.get("/api/trading/live/shadow", dependencies=[Depends(require_login)])
def live_shadow() -> dict:
    try:
        return {"report": read_shadow_report()}
    except (OSError, sqlite3.Error, ValueError, ArithmeticError):
        raise HTTPException(503, "Pengamatan SELL dan risiko BTC sementara tidak tersedia.") from None


@app.get("/api/trading/live/decisions", dependencies=[Depends(require_login)])
def live_trading_decisions(limit: int = Query(default=20, ge=1, le=100)) -> dict:
    try:
        store = LiveStore(live_database_path())
        settings = Settings.from_env()
        decisions = []
        for decision in store.recent_decisions(limit):
            values = asdict(decision)
            if values["entry_cost"] is not None:
                values["entry_cost"] = {key: format(value, "f") for key, value in values["entry_cost"].items()}
            decisions.append(values)
        return {
            "decisions": decisions,
            "cost_policy": {
                "fee_bps": format(settings.live_fee_rate * 10_000, "f"),
                "slippage_bps": format(settings.slippage * 10_000, "f"),
                "max_rise_bps": format(settings.live_max_entry_rise_bps, "f"),
            },
        }
    except (sqlite3.Error, ValueError, ArithmeticError):
        raise HTTPException(503, "Catatan keputusan live sementara tidak tersedia.") from None


@app.get("/api/trading/live/evaluation", dependencies=[Depends(require_login)])
def live_trading_evaluation() -> dict:
    try:
        return live_evaluation(LiveStore(live_database_path()), database_path())
    except (sqlite3.Error, ValueError, ArithmeticError):
        raise HTTPException(503, "Evaluasi live sementara tidak tersedia.") from None


@app.get("/api/trading/live/execution", dependencies=[Depends(require_login)])
def live_trading_execution(limit: int = Query(default=30, ge=1, le=100)) -> dict:
    try:
        return execution_report(LiveStore(live_database_path()), limit=limit)
    except (sqlite3.Error, ValueError, ArithmeticError):
        raise HTTPException(503, "Laporan eksekusi sementara tidak tersedia.") from None


@app.get("/api/trading/live/settings-history", dependencies=[Depends(require_login)])
def live_settings_history(limit: int = Query(default=30, ge=1, le=100)) -> dict:
    try:
        store = LiveStore(live_database_path())
        changes = []
        for change in store.settings_history(limit):
            row = asdict(change)
            for side in ("before", "after"):
                row[side] = {
                    key: format(value, "f") if isinstance(value, Decimal) else value
                    for key, value in row[side].items()
                }
            changes.append(row)
        return {"changes": changes}
    except (sqlite3.Error, ValueError, ArithmeticError):
        raise HTTPException(503, "Riwayat pengaturan sementara tidak tersedia.") from None


@app.put("/api/trading/live")
def update_live_settings(body: LiveSettingsUpdate, request: Request, auth: Auth, actor: AuthenticatedUser) -> dict:
    validate_origin(request, auth.settings)
    limit = Decimal(body.order_limit_usdt)
    if limit <= 0:
        raise HTTPException(422, "Batas pembelian harus lebih besar dari nol.")
    risk = {}
    if "max_daily_loss_usdt" in body.model_fields_set:
        if body.max_daily_loss_usdt is None or Decimal(body.max_daily_loss_usdt) <= 0:
            raise HTTPException(422, "Batas rugi harian harus lebih besar dari nol.")
        risk["max_daily_loss"] = Decimal(body.max_daily_loss_usdt)
    if "max_daily_buy_orders" in body.model_fields_set:
        risk["max_daily_buy_orders"] = body.max_daily_buy_orders
    try:
        settings = Settings.from_env()
        if body.enabled and settings.symbol != "BTC/USDT":
            raise HTTPException(422, "Trading live tersedia untuk pasangan BTC/USDT.")
        if body.enabled and limit > settings.max_position_quote:
            maximum = format(settings.max_position_quote, "f")
            raise HTTPException(422, f"Batas pembelian melebihi maksimum posisi {maximum} USDT.")
        store = LiveStore(live_database_path())
        store.set_settings(
            body.enabled, limit, time.time_ns() // 1_000_000, expected_revision=body.revision,
            buy_paused=body.buy_paused, actor=actor, multi=_multi_pilot(), **risk,
        )
        return _public_live_status(store, settings)
    except LiveSettingsConflict:
        raise HTTPException(409, "Pengaturan sudah berubah. Segarkan lalu coba lagi.") from None
    except (sqlite3.Error, ValueError):
        raise HTTPException(503, "Pengaturan trading live sementara tidak tersedia.") from None
