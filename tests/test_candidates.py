import json
from datetime import datetime, timedelta, timezone

from oar.candidates import collect
from test_feedback_store import PROJECT, SERVER, StoreTestCase, base_config, cli_main


class CandidateTests(StoreTestCase):
    def setUp(self):
        super().setUp()
        self.ingest([self.comment(1, 11, "confirmed")])

    def reconcile(self, **changes):
        args = dict(server=SERVER, project=PROJECT, pr_number=7, run_id=self.run_id,
                    finding_id=self.finding_id, rule="GEN-001", actors=("11",))
        args.update(changes)
        return collect(self.store, **args)

    def history(self):
        return [r[0] for r in self.store._conn.execute(
            "SELECT decision FROM candidate_history_v1 ORDER BY sequence")]

    def test_dedup_revocation_retention(self):
        self.assertEqual(self.reconcile(), "collected")
        self.assertEqual(self.reconcile(), "unchanged")
        self.ingest([self.comment(1, 11, "confirmed"),
                     self.comment(2, 11, "revoked\nReason: withdrawn")])
        self.assertEqual(self.reconcile(), "withdrawn")
        self.assertEqual(self.history(), ["confirmed", "withdrawn:revoked"])
        self.store.prune_expired(1, now=datetime.now(timezone.utc) + timedelta(days=3))
        self.assertEqual(self.history(), [])

    def test_isolation(self):
        for key, value in dict(project="other", pr_number=99, rule="other").items():
            with self.assertRaises(ValueError):
                self.reconcile(**{key: value})
        self.assertEqual(self.reconcile(actors=()), "ineligible")
        self.assertEqual(self.reconcile(), "collected")
        self.assertEqual(self.reconcile(actors=()), "withdrawn")

    def test_cli(self):
        root = self.path.parent / "skills"
        root.mkdir()
        sentinel = root / "SKILL.md"
        sentinel.write_text("original")
        config = self.path.parent / "config.json"
        raw = base_config(store_path=str(self.path), allowlist={PROJECT: [11]})
        raw["skills"] = {"roots": [str(root)]}
        config.write_text(json.dumps(raw))
        self.assertEqual(cli_main(["feedback", "candidate", "--config", str(config),
                                   "--server", SERVER, "--project", PROJECT,
                                   "--pr-number", "7", "--run-id", self.run_id,
                                   "--finding-id", self.finding_id, "--rule", "GEN-001"]), 0)
        self.assertEqual(self.history(), ["confirmed"])
        self.assertEqual(list(root.iterdir()), [sentinel])
        self.assertEqual(sentinel.read_text(), "original")
