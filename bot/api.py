import asyncio
import logging
import sqlite3
from contextlib import asynccontextmanager
from dataclasses import dataclass
from decimal import InvalidOperation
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
from .auth import SESSION_TTL_SECONDS, AuthSettings, client_key, normalize_username, validate_origin
from .auth_store import AuthStore
from .config import Settings, database_path, is_recent
from .evaluate import dashboard_evaluation
from .order_market import MarketRulesError
from .order_preview import preview_spot_order
from .store import read_decisions, read_status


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
    yield


app = FastAPI(title="Tokocrypto Paper Trading Bot", lifespan=lifespan)
app.mount("/static", StaticFiles(directory=app_dir / "static"), name="static")


def get_auth(request: Request) -> DashboardAuth:
    return request.app.state.dashboard_auth


Auth = Annotated[DashboardAuth, Depends(get_auth)]


def require_login(request: Request, auth: Auth) -> None:
    if auth.authenticated_user(request) is None:
        raise HTTPException(401, "Silakan masuk untuk membuka dashboard.")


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
