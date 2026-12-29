import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path

from bot.deploy_health import check


class DeploymentHealth(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "live.db"
        self.report = dict(last_observed_ms=100_002, status="partial", coverage={"ready": 1})
        with closing(sqlite3.connect(self.path)) as db:
            db.executescript("""
                CREATE TABLE live_state(id, heartbeat_ms, activity_state, enabled);
                INSERT INTO live_state VALUES(1,100001,'waiting',1);
            """)

    def probe(self, now=101_000):
        return check(self.path, 100_000, now, 90_000, lambda: self.report)

    def test_new_heartbeat_and_scanner_with_ready_pairs(self):
        self.assertIsNone(self.probe())
        self.assertIsNotNone(self.probe(126_000))
        self.report["last_observed_ms"] = 99_999
        self.assertIsNotNone(self.probe())
        self.report.update(last_observed_ms=100_002, coverage={"ready": 0})
        self.assertIsNotNone(self.probe())
        self.report = None
        self.assertIsNotNone(self.probe())

    def test_unhealthy_or_predeploy_worker_fails_even_with_fresh_scanner(self):
        for stamp, state in ((100000, "waiting"), (102000, "waiting"), (100001, "offline"),
                             (100001, "error"), (None, "waiting"), (100001, "paused")):
            with self.subTest(stamp=stamp, state=state), closing(sqlite3.connect(self.path)) as db:
                db.execute("UPDATE live_state SET heartbeat_ms=?, activity_state=?", (stamp, state))
                db.commit()
                self.assertIsNotNone(self.probe())

    def test_reads_missing_db_without_creating_it(self):
        other = self.path.with_name("absent.db")
        with self.assertRaises(sqlite3.OperationalError):
            check(other, 0, 5000, 90000, None)
        self.assertFalse(other.exists())

    def test_non_multi_has_no_scanner_dependency_and_preserves_disabled_status(self):
        with closing(sqlite3.connect(self.path)) as db:
            db.execute("UPDATE live_state SET enabled=0, activity_state='paused'")
            db.commit()
        self.assertIsNone(check(self.path, 100000, 101000, 90000, None))
        self.assertIsNotNone(check(self.path, 100000, 200000, 90000, None))
