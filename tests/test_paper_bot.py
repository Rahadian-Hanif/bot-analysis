import os
import sqlite3
import tempfile
import time
import unittest
from contextlib import closing
from dataclasses import replace
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path
from unittest.mock import Mock, patch

import httpx

from bot.account import AccountConnectionError
from bot.api import DashboardAuth, app, get_auth
from bot.auth import AuthSettings
from bot.auth_store import AuthStore, LoginResult
from bot.config import INTERVAL_MS, Settings
from bot.live_store import LiveStore
from bot.market import Candle, MarketDataError, fetch_candles
from bot.store import PaperState, initialize, load_state, read_decisions
from bot.strategy import decide
from bot.worker import process_latest_candle


def settings() -> Settings:
    with patch.dict(os.environ, clear=True):
        return replace(Settings.from_env(), fast_ma=1, slow_ma=2)


def latest_candles(last_close: str = "110") -> list[Candle]:
    width = INTERVAL_MS["15m"]
    boundary = time.time_ns() // 1_000_000 // width * width
    return [
        Candle(boundary - width * offset, boundary - width * (offset - 1) - 1, Decimal(price))
        for offset, price in zip((3, 2, 1), ("110", "100", last_close))
    ]


class MarketTests(unittest.IsolatedAsyncioTestCase):
    async def test_feed_excludes_incomplete_candle(self):
        candles = latest_candles()
        current = candles[-1].close_time + 1

        def handler(request):
            if request.url.path.endswith("/time"):
                return httpx.Response(200, json={"code": 0, "timestamp": current + 10})
            self.assertEqual(request.url.params["symbol"], "BTCUSDT")
            rows = [[item.open_time, 0, 0, 0, str(item.close), 0, item.close_time] for item in candles]
            rows.append([current, 0, 0, 0, "115", 0, current + INTERVAL_MS["15m"] - 1])
            return httpx.Response(200, json=rows)

        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            self.assertEqual(await fetch_candles(client, "BTC/USDT", "15m", 3), candles)


class RiskTests(unittest.TestCase):
    def test_daily_loss_liquidates_and_blocks_reentry(self):
        config = replace(settings(), max_daily_loss_quote=Decimal(10))
        candle = latest_candles("85")[-1]
        day = datetime.fromtimestamp(candle.close_time / 1000, timezone.utc).date().isoformat()
        state = PaperState(Decimal(900), Decimal(1), Decimal(100), None, day, Decimal(1000))
        stopped = decide(state, candle, [Decimal(100), Decimal(100), candle.close], config)
        self.assertEqual((stopped.action, stopped.reason), ("SELL", "daily_loss_limit"))
        continued = decide(
            stopped.state, replace(candle, close=Decimal(110)),
            [Decimal(110), Decimal(100), Decimal(110)], config,
        )
        self.assertEqual((continued.signal, continued.action, continued.reason), ("BUY", "HOLD", "daily_loss_limit"))

    def test_position_budget_includes_buy_fee(self):
        config = replace(settings(), trade_quote=Decimal(200), max_position_quote=Decimal(60))
        candles = latest_candles()
        state = PaperState(Decimal(1000), Decimal(0), Decimal(0), None, None, None)
        result = decide(state, candles[-1], [item.close for item in candles], config)
        self.assertEqual(result.action, "BUY")
        self.assertEqual(result.state.cash, Decimal(940))
        self.assertEqual(result.state.entry_cost, Decimal(60))
        self.assertGreater(result.fee, Decimal(0))
        self.assertLess(result.equity, Decimal(1000))


class StoreMigrationTests(unittest.TestCase):
    def test_old_decision_survives_adding_ma_columns(self):
        config = settings()
        with tempfile.TemporaryDirectory() as directory:
            path = str(Path(directory) / "legacy.db")
            with closing(sqlite3.connect(path)) as connection, connection:
                connection.executescript("""
                    CREATE TABLE decisions (
                        candle_open INTEGER PRIMARY KEY, candle_close INTEGER, price TEXT,
                        signal TEXT, action TEXT, reason TEXT, equity TEXT,
                        fill_price TEXT, fill_quantity TEXT, fee TEXT
                    );
                    INSERT INTO decisions VALUES (
                        1, 2, '110', 'HOLD', 'HOLD', 'no_crossover', '1000', NULL, NULL, NULL
                    );
                """)
            original = read_decisions(path, 1)
            self.assertEqual(original[0]["action"], "HOLD")
            self.assertIsNone(original[0]["fast_ma_value"])
            initialize(path, config.initial_quote, config.symbol, config.interval)
            self.assertEqual(read_decisions(path, 1), original)


class DashboardAuthTests(unittest.IsolatedAsyncioTestCase):
    async def test_live_settings_require_login_origin_and_current_revision(self):
        session_store = Mock(spec=AuthStore)
        session_store.verify_session.return_value = "admin"
        auth = DashboardAuth(AuthSettings("", "admin", "", True, "https://bot.test", False), session_store)
        with tempfile.TemporaryDirectory() as directory:
            live_path = str(Path(directory) / "live.db")
            LiveStore(live_path).initialize()
            with (
                patch.dict(os.environ, {"LIVE_DB_PATH": live_path}, clear=True),
                patch.dict(app.dependency_overrides, {get_auth: lambda: auth}),
            ):
                transport = httpx.ASGITransport(app=app)
                async with httpx.AsyncClient(transport=transport, base_url="https://bot.test") as client:
                    path = "/api/trading/live"
                    self.assertEqual((await client.get(path)).status_code, 401)
                    self.assertEqual((await client.get(path + "/decisions")).status_code, 401)
                    self.assertEqual((await client.get(path + "/evaluation")).status_code, 401)
                    self.assertEqual((await client.get(path + "/execution")).status_code, 401)
                    self.assertEqual((await client.get(path + "/settings-history")).status_code, 401)
                    settings = {"enabled": True, "order_limit_usdt": "8", "revision": 0}
                    self.assertEqual((await client.put(path, json=settings)).status_code, 401)
                    client.cookies.set(auth.settings.cookie_name, "test-session")
                    state = (await client.get(path)).json()
                    self.assertFalse(state["enabled"])
                    self.assertFalse(state["buy_paused"])
                    self.assertEqual(state["order_limit_usdt"], "8")
                    self.assertEqual(state["max_daily_loss_usdt"], "30")
                    self.assertIsNone(state["max_daily_buy_orders"])
                    self.assertEqual(state["daily_buy_orders"], 0)
                    decisions = await client.get(path + "/decisions")
                    self.assertEqual(decisions.status_code, 200)
                    self.assertEqual(decisions.json()["decisions"], [])
                    self.assertEqual((await client.get(path + "/execution")).json()["orders"], [])
                    self.assertEqual((await client.get(path + "/settings-history")).json(), {"changes": []})
                    denied = await client.put(path, json=settings, headers={"Origin": "https://other.test"})
                    self.assertEqual(denied.status_code, 403)
                    origin = {"Origin": "https://bot.test"}
                    invalid = await client.put(path, json={**settings, "max_daily_loss_usdt": "0"}, headers=origin)
                    self.assertEqual(invalid.status_code, 422)
                    enabled = await client.put(path, json={**settings, "max_daily_loss_usdt": "1.25", "max_daily_buy_orders": 2}, headers=origin)
                    self.assertEqual(enabled.status_code, 200)
                    self.assertTrue(enabled.json()["enabled"])
                    self.assertEqual(enabled.json()["max_daily_loss_usdt"], "1.25")
                    self.assertEqual(enabled.json()["max_daily_buy_orders"], 2)

                    session_store.verify_session.reset_mock()
                    buy_pause = await client.put(
                        path, json={**settings, "revision": enabled.json()["revision"], "buy_paused": True, "actor": "forged"},
                        headers=origin,
                    )
                    self.assertEqual(buy_pause.status_code, 200)
                    session_store.verify_session.assert_called_once_with("test-session")
                    self.assertTrue(buy_pause.json()["enabled"])
                    self.assertTrue(buy_pause.json()["buy_paused"])
                    self.assertEqual(buy_pause.json()["max_daily_loss_usdt"], "1.25")
                    self.assertEqual(buy_pause.json()["max_daily_buy_orders"], 2)
                    changes = (await client.get(path + "/settings-history")).json()["changes"]
                    self.assertEqual(len(changes), 2)
                    self.assertEqual(changes[0]["actor"], "admin")
                    self.assertEqual(changes[0]["revision"], buy_pause.json()["revision"])
                    self.assertFalse(changes[0]["before"]["buy_paused"])
                    self.assertTrue(changes[0]["after"]["buy_paused"])
                    self.assertEqual(changes[0]["after"]["max_daily_loss_usdt"], "1.25")

                    settings["enabled"] = False
                    stale = await client.put(path, json=settings, headers=origin)
                    self.assertEqual(stale.status_code, 409)
                    settings["revision"] = buy_pause.json()["revision"]
                    paused = await client.put(path, json=settings, headers=origin)
                    self.assertEqual(paused.status_code, 200)
                    self.assertFalse(paused.json()["enabled"])
                    self.assertTrue(paused.json()["buy_paused"])
                    self.assertEqual(paused.json()["max_daily_loss_usdt"], "1.25")
                    self.assertEqual(paused.json()["max_daily_buy_orders"], 2)
                    cleared = await client.put(
                        path,
                        json={**settings, "revision": paused.json()["revision"], "max_daily_buy_orders": None},
                        headers=origin,
                    )
                    self.assertEqual(cleared.status_code, 200)
                    self.assertIsNone(cleared.json()["max_daily_buy_orders"])
                    self.assertEqual(cleared.json()["max_daily_loss_usdt"], "1.25")

    async def test_dashboard_session_and_login_limit(self):
        store = Mock(spec=AuthStore)
        config = AuthSettings("", "admin", "", True, "https://bot.test", True)
        auth = DashboardAuth(config, store)
        with patch.dict(app.dependency_overrides, {get_auth: lambda: auth}):
            transport = httpx.ASGITransport(app=app)
            async with httpx.AsyncClient(transport=transport, base_url="https://bot.test") as client:
                self.assertEqual((await client.get("/")).headers["location"], "/login")
                self.assertEqual((await client.get("/login")).status_code, 200)
                self.assertEqual((await client.get("/static/index.html")).status_code, 404)
                self.assertEqual((await client.get("/api/status")).status_code, 401)
                self.assertEqual((await client.get("/api/evaluation")).status_code, 401)
                self.assertEqual((await client.get("/api/evaluation/signals")).status_code, 401)
                self.assertEqual((await client.get("/api/evaluation/history")).status_code, 401)
                self.assertEqual((await client.get("/api/tokocrypto/account")).status_code, 401)
                self.assertEqual((await client.get("/api/tokocrypto/order-preview")).status_code, 401)

                payload = {"username": " Admin ", "password": "test-password"}
                denied = await client.post("/api/auth/login", json=payload, headers={"Origin": "https://other.test"})
                self.assertEqual(denied.status_code, 403)
                store.login.assert_not_called()

                invalid = await client.post("/api/auth/login", json={"password": "private-input"})
                self.assertEqual(invalid.status_code, 422)
                self.assertNotIn("private-input", invalid.text)

                store.login.return_value = LoginResult(token=None, retry_after=60)
                blocked = await client.post("/api/auth/login", json=payload, headers={
                    "origin": "https://bot.test", "x-real-ip": "172.64.1.2", "cf-connecting-ip": "192.0.2.5",
                })
                self.assertEqual(blocked.status_code, 429)
                self.assertEqual(blocked.headers["retry-after"], "60")
                store.login.assert_called_with("admin", "test-password", "192.0.2.5")

                store.login.return_value = LoginResult(token="test-session", retry_after=None)
                store.verify_session.return_value = "admin"
                accepted = await client.post("/api/auth/login", json=payload, headers={
                    "x-real-ip": "198.51.100.5", "cf-connecting-ip": "192.0.2.5",
                })
                store.login.assert_called_with("admin", "test-password", "198.51.100.5")
                self.assertEqual(accepted.status_code, 204)
                for attr in ("__Host-bot-analysis=", "HttpOnly", "Secure", "SameSite=strict"):
                    self.assertIn(attr, accepted.headers["set-cookie"])
                page = await client.get("/")
                self.assertEqual(page.status_code, 200)
                self.assertEqual(page.headers["cache-control"], "no-store")
                self.assertEqual((await client.post("/api/auth/logout")).status_code, 204)
                store.logout.assert_called_once_with("test-session")
                self.assertEqual((await client.get("/api/decisions")).status_code, 401)


class WorkerTests(unittest.IsolatedAsyncioTestCase):
    async def test_worker_rejects_gaps_and_persists_one_fill_across_restarts(self):
        config = settings()
        with tempfile.TemporaryDirectory() as directory:
            path = str(Path(directory) / "bot.db")
            initialize(path, config.initial_quote, config.symbol, config.interval)
            candles = latest_candles()
            with patch("bot.worker.is_recent", return_value=True):
                with patch("bot.worker.fetch_candles", return_value=[candles[0], candles[0], candles[2]]):
                    with self.assertRaises(MarketDataError):
                        await process_latest_candle(None, path, config)
                with patch("bot.worker.fetch_candles", return_value=candles):
                    await process_latest_candle(None, path, config)
                    initialize(path, Decimal(9999), config.symbol, config.interval)
                    await process_latest_candle(None, path, config)

            self.assertEqual(load_state(path).cash, Decimal(900))
            auth_store = Mock(spec=AuthStore)
            auth_store.verify_session.return_value = "admin"
            auth = DashboardAuth(AuthSettings("", "admin", "", False, "", False), auth_store)
            with patch.dict(os.environ, {"DB_PATH": path}, clear=True), patch.dict(
                app.dependency_overrides, {get_auth: lambda: auth},
            ):
                transport = httpx.ASGITransport(app=app)
                async with httpx.AsyncClient(transport=transport, base_url="http://bot.test") as client:
                    client.cookies.set(auth.settings.cookie_name, "test-session")
                    self.assertEqual((await client.get("/")).status_code, 200)
                    self.assertEqual((await client.get("/static/dashboard.js")).status_code, 200)
                    self.assertEqual((await client.get("/healthz")).status_code, 200)
                    status = (await client.get("/api/status")).json()
                    self.assertEqual(status["mode"], "paper")
                    self.assertEqual(status["risk"]["max_daily_loss_quote"], "30")
                    history = (await client.get("/api/decisions?limit=5")).json()["decisions"]
                    evaluation = await client.get("/api/evaluation")
                    self.assertEqual(evaluation.status_code, 200)
                    self.assertEqual(evaluation.json()["progress"]["contiguous_candles"], 1)
                    self.assertIsNone(evaluation.json()["report"])
                    signals = await client.get("/api/evaluation/signals")
                    self.assertEqual(signals.status_code, 200)
                    self.assertEqual(signals.headers["Cache-Control"], "no-store")
                    self.assertEqual(signals.json()["horizons"], [1, 3, 6])
                    account = await client.get("/api/tokocrypto/account")
                    self.assertEqual(account.status_code, 200)
                    self.assertEqual(account.json()["status"], "not_configured")
                    self.assertEqual(account.headers["cache-control"], "no-store")
                    with patch("bot.api.spot_account", side_effect=AccountConnectionError("Koneksi gagal.")):
                        account = await client.get("/api/tokocrypto/account")
                    self.assertEqual(account.status_code, 424)
                    self.assertEqual(account.json()["detail"], "Koneksi gagal.")
                self.assertEqual(len(history), 1)
                self.assertEqual(history[0]["action"], "BUY")
                self.assertEqual(history[0]["fast_ma_value"], "110")
                self.assertEqual(history[0]["slow_ma_value"], "105")
