import os
import unittest
from unittest.mock import patch
from uuid import uuid4

import psycopg
from psycopg import sql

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
        cls.dsn = dsn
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

    def test_provisioned_auth_runs_with_dml_grants_only(self) -> None:
        name = f"ci_auth_{uuid4().hex}"
        role = sql.Identifier(name)
        username = f"{name}_admin"
        password = "least-privilege-ci-password"
        self.store.initialize(username, password)
        grants = (
            "USAGE ON SCHEMA bot_analysis_auth",
            "SELECT ON TABLE bot_analysis_auth.users",
            "SELECT, INSERT, DELETE ON TABLE bot_analysis_auth.sessions",
            "SELECT, INSERT, UPDATE, DELETE ON TABLE bot_analysis_auth.login_limits",
        )
        with psycopg.connect(self.dsn) as connection:
            connection.execute(sql.SQL("CREATE ROLE {} NOLOGIN").format(role))
            for grant in grants:
                connection.execute(sql.SQL("GRANT " + grant + " TO {}").format(role))

        def connect_as_role() -> psycopg.Connection:
            connection = psycopg.connect(self.dsn)
            try:
                connection.execute(sql.SQL("SET ROLE {}").format(role))
            except psycopg.Error:
                connection.close()
                raise
            return connection

        try:
            with connect_as_role() as connection:
                self.assertEqual(connection.execute("""
                    SELECT has_database_privilege(current_database(), 'CREATE'),
                           has_schema_privilege('bot_analysis_auth', 'CREATE'),
                           has_table_privilege('bot_analysis_auth.users', 'INSERT')
                """).fetchone(), (False, False, False))

            runtime = AuthStore(self.dsn)
            with patch.object(runtime, "_connect", side_effect=connect_as_role):
                runtime.initialize(username, "")
                failed = runtime.login(username, "wrong-ci-password", name)
                self.assertIsNone(failed.token)
                login = runtime.login(username, password, name)
                self.assertIsNotNone(login.token)
                self.assertEqual(runtime.verify_session(login.token), username)
                runtime.logout(login.token)
                self.assertIsNone(runtime.verify_session(login.token))
        finally:
            with psycopg.connect(self.dsn) as connection:
                for grant in reversed(grants):
                    connection.execute(sql.SQL("REVOKE " + grant + " FROM {}").format(role))
                connection.execute(sql.SQL("DROP ROLE {}").format(role))
