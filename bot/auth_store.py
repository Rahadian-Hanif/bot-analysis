"""Dashboard accounts, sessions and login throttling in PostgreSQL."""

import hashlib
import logging
import re
import secrets
import time
from dataclasses import dataclass, field
from threading import BoundedSemaphore

import psycopg
from argon2 import PasswordHasher
from argon2.exceptions import VerifyMismatchError
from argon2.low_level import Type


logger = logging.getLogger(__name__)
_MAX_FAILURES = 5
_WINDOW_SECONDS = 60
_TOKEN_FORMAT = re.compile(r"[A-Za-z0-9_-]{43}")
_SCHEMA_LOCK = int.from_bytes(
    hashlib.sha256(b"bot_analysis_auth:init").digest()[:8], "big", signed=True
)
_SCHEMA_READY = """
    SELECT pg_catalog.to_regclass('bot_analysis_auth.users') IS NOT NULL
       AND pg_catalog.to_regclass('bot_analysis_auth.sessions') IS NOT NULL
       AND pg_catalog.to_regclass('bot_analysis_auth.login_limits') IS NOT NULL
       AND pg_catalog.to_regclass('bot_analysis_auth.sessions_expires_idx') IS NOT NULL
       AND pg_catalog.to_regclass('bot_analysis_auth.login_limits_expires_idx') IS NOT NULL
"""
_SCHEMA = (
    "CREATE SCHEMA IF NOT EXISTS bot_analysis_auth",
    """
    CREATE TABLE IF NOT EXISTS bot_analysis_auth.users (
        username TEXT PRIMARY KEY,
        password_hash TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS bot_analysis_auth.sessions (
        token_digest BYTEA PRIMARY KEY,
        username TEXT NOT NULL REFERENCES bot_analysis_auth.users(username) ON DELETE CASCADE,
        expires_at TIMESTAMPTZ NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS bot_analysis_auth.login_limits (
        client_digest BYTEA PRIMARY KEY,
        failures INTEGER NOT NULL CHECK (failures > 0),
        expires_at TIMESTAMPTZ NOT NULL
    )
    """,
    """
    CREATE INDEX IF NOT EXISTS sessions_expires_idx
        ON bot_analysis_auth.sessions (expires_at)
    """,
    """
    CREATE INDEX IF NOT EXISTS login_limits_expires_idx
        ON bot_analysis_auth.login_limits (expires_at)
    """,
)


@dataclass(frozen=True)
class LoginResult:
    token: str | None = field(default=None, repr=False)
    retry_after: int | None = None


class AuthStore:
    def __init__(self, dsn: str, session_ttl: int = 28_800) -> None:
        if session_ttl <= 0:
            raise ValueError("Session duration must be positive")
        self._dsn = dsn
        self._session_ttl = session_ttl
        self._hasher = PasswordHasher(time_cost=2, memory_cost=19_456, parallelism=1, type=Type.ID)
        self._dummy_hash = self._hasher.hash(secrets.token_urlsafe(32))
        self._login_slots = BoundedSemaphore(2)
        self._cleanup_after = 0.0

    def _connect(self) -> psycopg.Connection:
        return psycopg.connect(
            self._dsn,
            connect_timeout=5,
            options="-c statement_timeout=5000 -c lock_timeout=3000",
            application_name="bot-analysis-auth",
        )

    def initialize(self, admin_username: str, admin_password: str) -> None:
        username = admin_username.strip().casefold()
        with self._connect() as connection:
            connection.execute("SELECT pg_catalog.pg_advisory_xact_lock(%s::bigint)", (_SCHEMA_LOCK,))
            # Run DDL only for bootstrap or repair, so a provisioned runtime role needs no CREATE grants.
            if not connection.execute(_SCHEMA_READY).fetchone()[0]:
                for statement in _SCHEMA:
                    connection.execute(statement)
            existing = connection.execute(
                "SELECT 1 FROM bot_analysis_auth.users WHERE username = %s", (username,)
            ).fetchone()
            if existing is None:
                if not admin_password:
                    raise ValueError("An initial password is required to create the dashboard administrator")
                connection.execute(
                    "INSERT INTO bot_analysis_auth.users (username, password_hash) VALUES (%s, %s)",
                    (username, self._hasher.hash(admin_password)),
                )

    def login(self, username: str, password: str, client_key: str) -> LoginResult:
        if not self._login_slots.acquire(timeout=1):
            return LoginResult(retry_after=1)
        try:
            result = self._authenticate(username.strip().casefold(), password, client_key)
            self._prune_expired()
            return result
        finally:
            self._login_slots.release()

    def _authenticate(self, username: str, password: str, client_key: str) -> LoginResult:
        client_digest = hashlib.sha256(f"bot_analysis_auth:login:{client_key}".encode()).digest()
        lock_id = int.from_bytes(client_digest[:8], "big", signed=True)
        with self._connect() as connection:
            # Serialize the lock check and password result for this client across API processes.
            connection.execute("SELECT pg_catalog.pg_advisory_xact_lock(%s::bigint)", (lock_id,))
            blocked = connection.execute(
                """
                SELECT CEIL(EXTRACT(EPOCH FROM expires_at - statement_timestamp()))::INT
                FROM bot_analysis_auth.login_limits
                WHERE client_digest = %s AND failures >= %s AND expires_at > statement_timestamp()
                """,
                (client_digest, _MAX_FAILURES),
            ).fetchone()
            if blocked is not None:
                return LoginResult(retry_after=blocked[0])

            user = connection.execute(
                "SELECT password_hash FROM bot_analysis_auth.users WHERE username = %s", (username,)
            ).fetchone()
            try:
                verified = self._hasher.verify(user[0] if user else self._dummy_hash, password)
            except VerifyMismatchError:
                verified = False

            if verified and user is not None:
                token = secrets.token_urlsafe(32)
                connection.execute(
                    "DELETE FROM bot_analysis_auth.login_limits WHERE client_digest = %s", (client_digest,)
                )
                connection.execute(
                    """
                    INSERT INTO bot_analysis_auth.sessions (token_digest, username, expires_at)
                    VALUES (%s, %s, statement_timestamp() + %s * INTERVAL '1 second')
                    """,
                    (hashlib.sha256(token.encode("ascii")).digest(), username, self._session_ttl),
                )
                return LoginResult(token=token)

            failures = connection.execute(
                """
                INSERT INTO bot_analysis_auth.login_limits AS limits (client_digest, failures, expires_at)
                VALUES (%s, 1, statement_timestamp() + %s * INTERVAL '1 second')
                ON CONFLICT (client_digest) DO UPDATE SET
                    failures = CASE WHEN limits.expires_at <= statement_timestamp()
                        THEN 1 ELSE limits.failures + 1 END,
                    expires_at = CASE WHEN limits.expires_at <= statement_timestamp()
                        OR limits.failures + 1 >= %s THEN EXCLUDED.expires_at ELSE limits.expires_at END
                RETURNING failures
                """,
                (client_digest, _WINDOW_SECONDS, _MAX_FAILURES),
            ).fetchone()[0]
            return LoginResult(retry_after=_WINDOW_SECONDS if failures >= _MAX_FAILURES else None)

    def verify_session(self, token: str) -> str | None:
        if not _TOKEN_FORMAT.fullmatch(token):
            return None
        with self._connect() as connection:
            session = connection.execute(
                """
                SELECT username FROM bot_analysis_auth.sessions
                WHERE token_digest = %s AND expires_at > statement_timestamp()
                """,
                (hashlib.sha256(token.encode("ascii")).digest(),),
            ).fetchone()
        return session[0] if session is not None else None

    def logout(self, token: str) -> None:
        if not _TOKEN_FORMAT.fullmatch(token):
            return
        with self._connect() as connection:
            connection.execute(
                "DELETE FROM bot_analysis_auth.sessions WHERE token_digest = %s",
                (hashlib.sha256(token.encode("ascii")).digest(),),
            )

    def _prune_expired(self) -> None:
        now = time.monotonic()
        if now < self._cleanup_after:
            return
        self._cleanup_after = now + _WINDOW_SECONDS
        try:
            with self._connect() as connection:
                connection.execute("DELETE FROM bot_analysis_auth.sessions WHERE expires_at <= statement_timestamp()")
                connection.execute("DELETE FROM bot_analysis_auth.login_limits WHERE expires_at <= statement_timestamp()")
        except psycopg.Error:
            logger.warning("Could not prune expired dashboard authentication records")
