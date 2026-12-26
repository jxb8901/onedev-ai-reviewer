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

    def test_explicit_history_scope(self):
        self.assertEqual(self.read(pr_number=9, authorized_prs=(7,))[0].pr_number, 7)
        self.assertEqual(self.read(pr_number=9, authorized_prs=(8,)), ())
        self.assertEqual(self.read(pr_number=9, authorized_prs=()), ())
        self.assertEqual(self.read(project="other", authorized_prs=(7,)), ())
        with self.assertRaises(ValueError):
            self.read(authorized_prs=(True,))

    def test_paging_and_omission(self):
        from oar.memory import query
        def page():
            return query(self.path, server=SERVER, project=PROJECT, pr_number=7,
                         path="app.py", rule="GEN-001", actors=("11",), now=self.now)

        def add(n, start):
            self.store._conn.executemany(
                "INSERT INTO findings VALUES (?, ?, ?, ?)",
                [(self.run_id, "!%04d" % i, '{"path":"other"}', "unused")
                 for i in range(start, start + n)])
        add(250, 0)
        self.assertEqual(page().evidence[0].finding_id, self.finding_id)
        self.assertEqual(page().omission, "")
        add(800, 250)
        self.assertEqual(page().omission, "")
        self.assertEqual(page().evidence[0].finding_id, self.finding_id)
        self.store._conn.execute("UPDATE findings SET canonical_json=? WHERE finding_id=?",
                                 ("x" * 65537, self.finding_id))
        self.assertEqual(page().omission, "filter-budget")

    def test_store_copy_ceiling(self):
        from oar.memory import _copy
        db = self.path.with_name("oversize")
        with db.open("wb") as stream:
            stream.truncate(64 * 1024 * 1024 + 1)
        dest = db.with_name("unused")
        self.assertEqual(_copy(db, dest), "store-budget")
        self.assertFalse(dest.exists())

    def test_byte_budget(self):
        self.store._conn.execute("UPDATE findings SET canonical_json=?", ("x" * 65537,))
        self.assertEqual(self.read(), ())

    def test_no_source_mutation(self):
        from unittest.mock import patch

        def tree():
            return {p.name: p.read_bytes() for p in self.path.parent.iterdir()}
        before = tree()
        self.assertEqual(len(self.read()), 1)
        self.assertEqual(before, tree())
        self.store.close()
        before = tree()
        self.assertEqual(list(before), [self.path.name])
        self.path.parent.chmod(0o500)
        try:
            self.assertEqual(len(self.read()), 1)
            with patch("oar.memory.tempfile.TemporaryDirectory",
                       side_effect=AssertionError("unexpected I/O")):
                self.assertEqual(self.read(dry_run=True), ())
            self.assertEqual(tree(), before)
        finally:
            self.path.parent.chmod(0o700)
