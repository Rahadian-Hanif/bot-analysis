import os
import unittest
from uuid import uuid4

import psycopg

from bot.auth_store import AuthStore


class PostgresAuthTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        dsn = os.environ.get("TEST_AUTH_DSN")
        if not dsn:
            raise unittest.SkipTest("TEST_AUTH_DSN is required for PostgreSQL integration tests")
        with psycopg.connect(dsn, connect_timeout=5) as connection:
            current_database = connection.execute("SELECT current_database()").fetchone()[0]
        if current_database != "bot_analysis_ci":
            raise RuntimeError("PostgreSQL integration tests require the bot_analysis_ci database")
        cls.store = AuthStore(dsn)

    def test_login_throttle_session_and_idempotent_admin_seed(self) -> None:
        username = f"ci_admin_{uuid4().hex}"
        password = "initial-ci-password-only"
        blocked_client = f"{username}/blocked"
        other_client = f"{username}/other"
        self.store.initialize(username, password)

        for _ in range(4):
            result = self.store.login(username, "wrong-ci-password", blocked_client)
            self.assertIsNone(result.token)
            self.assertIsNone(result.retry_after)
        fifth_failure = self.store.login(username, "wrong-ci-password", blocked_client)
        self.assertIsNone(fifth_failure.token)
        self.assertEqual(fifth_failure.retry_after, 60)

        blocked = self.store.login(username, password, blocked_client)
        self.assertIsNone(blocked.token)
        self.assertIsNotNone(blocked.retry_after)
        self.assertGreaterEqual(blocked.retry_after, 1)
        self.assertLessEqual(blocked.retry_after, 60)

        self.store.initialize(username, "replacement-ci-password-only")
        login = self.store.login(username, password, other_client)
        self.assertIsNotNone(login.token)
        self.assertIsNone(login.retry_after)
        self.assertEqual(self.store.verify_session(login.token), username)
        self.store.logout(login.token)
        self.assertIsNone(self.store.verify_session(login.token))
