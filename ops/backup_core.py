"""Stream verified core data over SSH. Run as the non-root Compose operator."""
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import zipfile
from contextlib import closing
from pathlib import Path

EXPORT = """
import sqlite3, sys, tempfile, time, zipfile
from contextlib import closing
from pathlib import Path

import psycopg
from bot.auth import AuthSettings
from bot.auth_store import _SCHEMA


def progress(status, remaining, total):
    if time.monotonic() > deadline:
        raise TimeoutError("Snapshot did not converge")
    if remaining:
        time.sleep(.002)


with tempfile.TemporaryDirectory() as tmp, zipfile.ZipFile(
        sys.stdout.buffer, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=3) as archive:
    for relative in ("live/live.db", "data/bot.db", "data/monitor.db", "profit/performance.db"):
        source = Path("/app") / relative
        target = Path(tmp) / source.name
        deadline = time.monotonic() + 45
        with closing(sqlite3.connect(source.as_uri()+"?mode=ro", uri=True, timeout=.15)) as reader:
            reader.execute("PRAGMA query_only=ON")
            with closing(sqlite3.connect(target)) as copy:
                reader.backup(copy, pages=128, progress=progress, sleep=.1)
        archive.write(target, relative)
    with psycopg.connect(AuthSettings.from_env().dsn) as pg:
        pg.execute("SET TRANSACTION READ ONLY")
        pg.execute("SET LOCAL statement_timeout = '5s'")
        with pg.cursor().copy("COPY (SELECT username, password_hash FROM bot_analysis_auth.users ORDER BY username) TO STDOUT") as rows:
            users = b"".join(rows)
        if not users:
            raise ValueError("No dashboard users")
        archive.writestr("users.copy", users)
        archive.writestr("auth.sql", ";\\n".join(_SCHEMA)+";\\n")
"""

TABLES = {"live/live.db": "multi_orders", "data/bot.db": "decisions",
          "data/monitor.db": "notification_outbox", "profit/performance.db": "samples"}


def verify_sqlite(archive, scratch):
    for member, table in TABLES.items():
        target = scratch / Path(member).name
        with target.open("xb") as out, archive.open(member) as data:
            shutil.copyfileobj(data, out)
        with closing(sqlite3.connect(target.as_uri() + "?mode=ro&immutable=1", uri=True)) as db:
            if db.execute("PRAGMA quick_check").fetchall() != [("ok",)]:
                raise ValueError("Bad SQLite snapshot")
            db.execute(f"SELECT 1 FROM {table} LIMIT 1")
            if member == "live/live.db":
                if not db.execute("SELECT revision FROM live_state WHERE id=1").fetchone():
                    raise ValueError("Missing worker settings")
                db.execute("SELECT market FROM multi_state WHERE id=1").fetchone()


def verify_auth(archive, scratch):
    bindir = Path(subprocess.check_output(["pg_config", "--bindir"], text=True).strip())
    data = scratch / "pg"
    ctl = [bindir / "pg_ctl", "-D", data, "-w"]
    # A new cluster with a private socket and no TCP listener. Never use the production DSN.
    pg = [bindir / "psql", "-X", "-w", "-q", "-h", scratch, "-p", "55439",
          "-U", "restore_check", "-d", "postgres", "-v", "ON_ERROR_STOP=1"]
    env = {"PATH": os.defpath, "LC_ALL": "C"}
    subprocess.run([bindir / "initdb", "-D", data, "-U", "restore_check", "--no-locale",
                    "--encoding=UTF8", "--auth-local=trust", "--auth-host=reject", "--no-sync"],
                   env=env, stdout=subprocess.DEVNULL, check=True)
    options = f"-h '' -k {scratch} -p 55439 -c shared_buffers=8MB -c max_connections=8"
    subprocess.run([*ctl, "-l", scratch / "startup.log", "-o", options, "start"],
                   env=env, stdout=subprocess.DEVNULL, check=True)
    try:
        users = archive.read("users.copy")
        subprocess.run([*pg, "-c", archive.read("auth.sql").decode()], env=env, check=True,
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        subprocess.run([*pg, "-c", "COPY bot_analysis_auth.users FROM STDIN"], input=users,
                       env=env, check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        restored = subprocess.check_output(
            [*pg, "-c", "COPY (SELECT username,password_hash FROM bot_analysis_auth.users ORDER BY username) TO STDOUT"],
            env=env)
        if not restored or restored != users:
            raise ValueError("Dashboard restore mismatch")
    finally:
        subprocess.run([*ctl, "stop", "-m", "fast"], env=env, check=True, stdout=subprocess.DEVNULL)


def main():
    if os.geteuid() == 0 or sys.stdout.isatty():
        raise SystemExit("Run as the Compose operator through the encrypted backup client.")
    os.umask(0o077)
    with tempfile.TemporaryDirectory(dir="/tmp", prefix="bot-check-") as directory:
        scratch = Path(directory)
        snapshot = scratch / "core.zip"
        with snapshot.open("xb") as out:
            subprocess.run(["docker", "exec", "-i", "bot-analysis-api-1", "nice", "-n", "10",
                            "python", "-B", "-"], input=EXPORT.encode(), stdout=out,
                           stderr=subprocess.DEVNULL, check=True, timeout=210)
        with zipfile.ZipFile(snapshot) as archive:
            verify_sqlite(archive, scratch)
            verify_auth(archive, scratch)
        with snapshot.open("rb") as data:
            shutil.copyfileobj(data, sys.stdout.buffer)


if __name__ == "__main__":
    main()
