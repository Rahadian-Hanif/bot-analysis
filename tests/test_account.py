import hmac
import os
import unittest
from datetime import datetime, timezone
from unittest.mock import patch

import httpx

from bot.account import AccountConnectionError, spot_account


TEST_CREDENTIALS = {
    "TOKOCRYPTO_API_KEY": "fake-read-key",
    "TOKOCRYPTO_API_SECRET": "fake-read-secret",
}
SERVER_TIME = {"code": 0, "timestamp": 1572265137927}
TIME_PATH = "/open/v1/common/time"
ACCOUNT_PATH = "/open/v1/account/spot"


class SpotAccountTests(unittest.IsolatedAsyncioTestCase):
    async def test_unconfigured_account_skips_requests(self):
        def handler(request):
            self.fail("No HTTP request should be sent without both credentials")

        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            with patch.dict(os.environ, {}, clear=True):
                self.assertEqual(await spot_account(client), {"status": "not_configured", "balances": []})
            with patch.dict(os.environ, {"TOKOCRYPTO_API_KEY": "fake-read-key"}, clear=True):
                self.assertEqual((await spot_account(client))["status"], "not_configured")

    async def test_reads_nonzero_balances_with_signed_get(self):
        requested_paths = []

        def handler(request):
            self.assertEqual(request.method, "GET")
            self.assertEqual(request.url.scheme, "https")
            self.assertEqual(request.url.host, "www.tokocrypto.com")
            self.assertEqual(request.content, b"")
            requested_paths.append(request.url.path)
            if request.url.path == TIME_PATH:
                self.assertNotIn("X-MBX-APIKEY", request.headers)
                self.assertEqual(request.url.query, b"")
                return httpx.Response(200, json=SERVER_TIME)
            self.assertEqual(request.url.path, ACCOUNT_PATH)
            self.assertEqual(request.headers["X-MBX-APIKEY"], "fake-read-key")
            canonical_query = b"timestamp=1572265137927&recvWindow=5000"
            expected_signature = hmac.new(b"fake-read-secret", canonical_query, "sha256").hexdigest()
            self.assertEqual(request.url.query, canonical_query + b"&signature=" + expected_signature.encode())
            return httpx.Response(200, json={
                "code": 0,
                "data": {
                    "canTrade": 1,
                    "accountAssets": [
                        {"asset": "ADA", "free": "272.5550000000000000", "locked": "3.0000000000000000"},
                        {"asset": "BTC", "free": "0.0000", "locked": "0"},
                        {"asset": "IDR", "free": "0", "locked": "1.00"},
                        {"asset": "Token (旧)", "free": "1.001", "locked": "0"},
                        {"asset": "", "free": "0", "locked": "0.00"},
                    ],
                },
            })

        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            with patch.dict(os.environ, TEST_CREDENTIALS, clear=True):
                account = await spot_account(client)

        self.assertEqual(requested_paths, [TIME_PATH, ACCOUNT_PATH])
        self.assertEqual(set(account), {"status", "balances", "updated_at"})
        self.assertEqual(account["status"], "connected")
        self.assertEqual(account["balances"], [
            {"asset": "ADA", "free": "272.5550000000000000", "locked": "3.0000000000000000"},
            {"asset": "IDR", "free": "0", "locked": "1.00"},
            {"asset": "Token (旧)", "free": "1.001", "locked": "0"},
        ])
        self.assertEqual(datetime.fromisoformat(account["updated_at"]).tzinfo, timezone.utc)

    async def test_signed_request_rejection_hides_provider_message(self):
        def handler(request):
            if request.url.path == TIME_PATH:
                return httpx.Response(200, json=SERVER_TIME)
            return httpx.Response(200, json={"code": 1, "msg": f"provider debug {request.url}"})

        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            with patch.dict(os.environ, TEST_CREDENTIALS, clear=True):
                with self.assertRaisesRegex(AccountConnectionError, "Periksa API key") as caught:
                    await spot_account(client)
        self.assertNotIn("provider debug", str(caught.exception))
        self.assertNotIn("signature=", str(caught.exception))

    async def test_signed_timeout_suppresses_request_url(self):
        def handler(request):
            if request.url.path == TIME_PATH:
                return httpx.Response(200, json=SERVER_TIME)
            raise httpx.ReadTimeout(f"Timeout at {request.url}", request=request)

        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            with patch.dict(os.environ, TEST_CREDENTIALS, clear=True):
                with self.assertRaisesRegex(AccountConnectionError, "tidak dapat dihubungi") as caught:
                    await spot_account(client)
        self.assertNotIn("signature=", str(caught.exception))
        self.assertIsNone(caught.exception.__context__)

    async def test_does_not_follow_signed_redirect(self):
        requested_paths = []

        def handler(request):
            requested_paths.append(request.url.path)
            if request.url.path == TIME_PATH:
                return httpx.Response(200, json=SERVER_TIME)
            return httpx.Response(302, headers={"Location": "https://other.example/redirect"})

        transport = httpx.MockTransport(handler)
        async with httpx.AsyncClient(transport=transport, follow_redirects=True) as client:
            with patch.dict(os.environ, TEST_CREDENTIALS, clear=True):
                with self.assertRaisesRegex(AccountConnectionError, "mengalihkan permintaan"):
                    await spot_account(client)
        self.assertEqual(requested_paths, [TIME_PATH, ACCOUNT_PATH])

    async def test_malformed_balance_fails_with_safe_message(self):
        def handler(request):
            if request.url.path == TIME_PATH:
                return httpx.Response(200, json=SERVER_TIME)
            return httpx.Response(200, json={
                "code": 0,
                "data": {"accountAssets": [{"asset": "BTC", "free": "NaN", "locked": "0"}]},
            })

        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            with patch.dict(os.environ, TEST_CREDENTIALS, clear=True):
                with self.assertRaisesRegex(AccountConnectionError, "Format respons") as caught:
                    await spot_account(client)
        self.assertNotIn("NaN", str(caught.exception))
