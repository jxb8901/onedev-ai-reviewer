import sqlite3
from datetime import datetime, timedelta, timezone

from test_feedback_store import StoreTestCase, SERVER, PROJECT
from oar.memory import snapshot


class MemoryTests(StoreTestCase):
    def setUp(self):
        super().setUp()
        self.ingest([self.comment(1, 11, "confirmed")])
        self.now = datetime.now(timezone.utc)

    def read(self, **changes):
        args = dict(server=SERVER, project=PROJECT, pr_number=7, path="app.py",
                    rule="GEN-001", actors=("11", "12"), now=self.now)
        args.update(changes)
        return snapshot(self.path, **args)

    def test_snapshot(self):
        before = self.read()
        self.assertEqual(before[0].finding_id, self.finding_id)
        self.assertEqual(before, self.read())
        self.assertEqual(len(before[0].event_ids), 1)
        with self.assertRaises(AttributeError):
            before[0].status = "revoked"
        self.ingest([])
        self.assertEqual(self.read(), ())
        self.assertEqual(before[0].status, "confirmed")

    def test_revoked(self):
        self.ingest([self.comment(1, 11, "confirmed"),
                     self.comment(2, 11, "revoked\nReason: withdrawn")])
        self.assertEqual(self.read(), ())

    def test_scope(self):
        for key, value in dict(server="other", project="other", pr_number=8,
                               path="other", rule="other", actors=("12",),
                               now=self.now + timedelta(days=91)).items():
            self.assertEqual(self.read(**{key: value}), ())
        with self.assertRaises(ValueError):
            self.read(limit=51)

    def test_conflict(self):
        self.ingest([self.comment(1, 11, "confirmed"),
                     self.comment(2, 12, "false-positive\nReason: synthetic")])
        self.assertEqual(self.read(), ())

    def test_concurrent_uncommitted_write(self):
        with self.store._conn:
            self.store._conn.execute("BEGIN")
            self.store._conn.execute("UPDATE review_runs SET project='other'")
            self.assertEqual(len(self.read()), 1)
        self.assertEqual(self.read(), ())

    def test_missing_and_incompatible(self):
        self.path = self.path.with_name("missing")
        self.assertEqual(self.read(), ())
        self.assertFalse(self.path.exists())
        conn = sqlite3.connect(str(self.path))
        self.addCleanup(conn.close)
        for version in (1, 999):
            conn.execute("PRAGMA user_version=%d" % version)
            self.assertEqual(self.read(), ())
            self.assertEqual(conn.execute("PRAGMA user_version").fetchone()[0], version)
