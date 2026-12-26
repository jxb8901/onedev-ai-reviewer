import json
from unittest.mock import patch

from oar.config import ConfigError, parse_config
from oar.reviewer import Finding, ReviewEngine
from test_feedback_store import (PROJECT, SERVER, StoreTestCase, base_config,
                                 make_record, make_report)
from test_reviewer import RecordingPublisher, StaticShas
from test_rules import (MockLLMClient, SAMPLE_ROOT, SkillKnowledgeProvider,
                        SkillSpec, make_input, result_json)


class ReviewMemoryTests(StoreTestCase):
    def setUp(self):
        super().setUp()
        finding = Finding(severity="major", path="app.py", line=1, id="F1",
                          message="private finding", evidence="private evidence",
                          rule_ids=("syn-bounds",))
        self.record = make_record(make_report(run_id="history", findings=(finding,)))
        self.store.register_run(self.record)
        self.run_id = self.record.run_id
        self.finding_id = self.record.findings[0].finding_id
        self.ingest([self.comment(1, 11, "confirmed")])

    def config(self, prs):
        return parse_config(base_config(store_path=str(self.path),
                                        allowlist={PROJECT: [11]},
                                        memory_prs={PROJECT: prs}), source="test")

    def review(self, prs=(7,), publish=True):
        client = MockLLMClient(content=result_json())
        provider = SkillKnowledgeProvider(
            SkillSpec(roots=(str(SAMPLE_ROOT),), mandatory=("always-on",)))
        engine = ReviewEngine(client, knowledge=provider, server_id=SERVER,
                              memory_config=self.config(list(prs)),
                              publisher=RecordingPublisher(), sha_provider=StaticShas())
        report = engine.run(make_input(pr_number=8), model="mock", publish=publish)
        self.assertEqual(report.published, publish)
        self.assertEqual(len(client.requests), 1)
        return report, json.loads(client.requests[0].messages[-1].content)

    def test_live_scope(self):
        report, payload = self.review()
        item = payload["knowledge"][-1]
        self.assertFalse(item["mandatory"])
        self.assertTrue(item["name"].startswith("memory/"))
        self.assertIn(item["name"], report.knowledge_names)
        self.assertIn("confirmed", item["content"])
        self.assertNotIn("private", item["content"])
        self.assertIn("syn-bounds", report.supplied_rule_ids)
        self.assertEqual(self.review(prs=(9,))[1], self.review(prs=())[1])

    def test_optional_failure_and_dry_run(self):
        with patch("oar.memory.query", side_effect=OSError("private")) as lookup:
            dry, baseline = self.review(publish=False)
            lookup.assert_not_called()
            report, payload = self.review()
            self.assertEqual(lookup.call_count, 1)
            self.assertEqual(payload, baseline)
            self.assertIn("memory:unavailable", report.knowledge_skipped)

    def test_budget(self):
        with patch("oar.reviewer.MAX_KNOWLEDGE_ITEMS",
                   len(self.review(prs=())[1]["knowledge"])):
            report, payload = self.review()
            self.assertIn("memory:budget", report.knowledge_skipped)
            self.assertIn("syn-bounds", report.supplied_rule_ids)
            self.assertFalse(any(k["name"].startswith("memory/") for k in payload["knowledge"]))

    def test_invalid_scope(self):
        for value in [[True], [0], [7] * 65, "all"]:
            with self.assertRaises(ConfigError):
                self.config(value)
