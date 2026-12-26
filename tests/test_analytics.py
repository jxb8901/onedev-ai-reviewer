import io
import json
from contextlib import redirect_stdout

from oar.analytics import quality_page, _metrics
from oar.feedback import FeedbackState
from test_feedback_store import (PROJECT, SERVER, StoreTestCase, base_config,
                                 cli_main, make_record, make_report, parse_config)


class AnalyticsTests(StoreTestCase):
    def setUp(self):
        super().setUp()
        self.raw = base_config(store_path=str(self.path), allowlist={PROJECT: [11, 12]})
        self.cfg = parse_config(self.raw, source="test")

    def test_entrypoint_and_privacy(self):
        self.ingest([self.comment(1, 11, "confirmed")])
        expected = quality_page(self.cfg, SERVER, PROJECT)
        config = self.path.parent / "config.json"
        config.write_text(json.dumps(self.raw))
        out = io.StringIO()
        with redirect_stdout(out):
            self.assertEqual(cli_main(["feedback", "stats", "--config", str(config),
                                       "--project", PROJECT, "--server", SERVER]), 0)
        self.assertEqual(json.loads(out.getvalue()), expected)
        self.assertEqual(expected["page_metrics"]["precision"]["value"], 1)
        for private in ("app.py", "qwen", self.run_id, self.finding_id, "synthetic"):
            self.assertNotIn(private, out.getvalue())

    def test_invalid_and_missing(self):
        for project, limit in [("elsewhere", 1), (PROJECT, 51)]:
            with self.assertRaises(ValueError):
                quality_page(self.cfg, SERVER, project, limit=limit)
        other = quality_page(self.cfg, "https://other.invalid", PROJECT)
        self.assertEqual(other["page_metrics"]["findings"], 0)
        self.assertIsNone(other["page_metrics"]["precision"]["value"])

    def test_paging_and_unreviewed(self):
        self.store.register_run(make_record(make_report(run_id="another", actual_model="other")))
        page = quality_page(self.cfg, SERVER, PROJECT, limit=1)
        self.assertEqual(page["next_offset"], 1)
        self.assertEqual(page, quality_page(self.cfg, SERVER, PROJECT, limit=1))
        last = quality_page(self.cfg, SERVER, PROJECT, offset=1, limit=1)
        self.assertNotEqual(page["groups"], last["groups"])
        self.assertIsNone(last["next_offset"])
        self.assertIsNone(last["page_metrics"]["precision"]["value"])

    def test_conflict_and_revocation(self):
        for kind in ("false-positive", "revoked"):
            self.ingest([self.comment(1, 11, "confirmed"),
                         self.comment(2 if kind == "false-positive" else 3, 12 if kind == "false-positive" else 11,
                                      kind + "\nReason: synthetic")])
            result = quality_page(self.cfg, SERVER, PROJECT)["page_metrics"]
            self.assertEqual(result["coverage"]["value"], 0)
            self.assertIsNone(result["precision"]["value"])

    def test_denominators(self):
        items = [(FeedbackState(status=s), "major") for s in
                 ("accepted-risk", "confirmed", "false-positive", "partial", "revoked")]
        items.append((FeedbackState(status="severity", severity="P1"), "P1"))
        result = _metrics(items)
        self.assertEqual(result["precision"]["value"], 2 / 3)
        self.assertEqual(result["fdp"]["value"], 1 / 3)
        self.assertEqual(result["coverage"]["value"], 5 / 6)
        self.assertEqual(result["severity_accuracy"]["value"], 1)
        self.assertIsNone(result["known_defect_recall"])

    def test_real_severity_unmapped(self):
        self.ingest([self.comment(1, 11, "severity P1\nReason: synthetic")])
        result = quality_page(self.cfg, SERVER, PROJECT)["page_metrics"]
        self.assertEqual(result["severity_incomparable"], 1)
        self.assertEqual(result["severity_reason"], "unmapped-scale")
        self.assertEqual(result["severity_accuracy"]["denominator"], 0)
        self.assertIsNone(result["severity_accuracy"]["value"])

    def test_one_run_two_pages(self):
        from oar.feedback_store import register_report_run
        from oar.telemetry import TelemetrySnapshot
        from oar.reviewer import Finding
        from test_feedback_store import FINDING
        second = Finding(id="F2", path="other.py", line=2, message="synthetic",
                         evidence="synthetic", severity="minor")
        report = make_report(run_id="metrics", findings=(FINDING, second),
                             duration_ms=45, telemetry=TelemetrySnapshot(
                                 llm_calls=2, reported_complete=True, reported_total_tokens=123))
        self.assertEqual(register_report_run(self.store, report), "registered")
        pages = [quality_page(self.cfg, SERVER, PROJECT, limit=1, offset=i)["run_metrics"]
                 for i in range(3)]
        self.assertEqual([p["tokens"] for p in pages if p["tokens"] is not None], [123])
        self.assertEqual(sum(p["latency_samples"] for p in pages), 1)
        total = quality_page(self.cfg, SERVER, PROJECT)["run_metrics"]
        self.assertEqual(total["latency_ms"], 45)
        self.assertEqual(total["attributed_runs"], 2)
        self.assertEqual(total["token_samples"], 1)
        self.assertIsNone(total["cost"])

        empty = make_report(run_id="clean", findings=(), duration_ms=12,
                            telemetry=TelemetrySnapshot(llm_calls=1, reported_complete=True,
                                                        reported_total_tokens=9))
        self.assertEqual(register_report_run(self.store, empty), "registered")
        pages = [quality_page(self.cfg, SERVER, PROJECT, limit=1, offset=i)
                 for i in range(3)]
        self.assertEqual(sum(p["run_metrics"]["attributed_runs"] for p in pages), 3)
        self.assertEqual(sum(p["run_metrics"]["tokens"] or 0 for p in pages), 132)
        self.assertEqual(sum(p["run_metrics"]["latency_ms"] or 0 for p in pages), 57)
        self.assertEqual(sum(p["page_metrics"]["findings"] for p in pages), 3)
        self.assertIsNone(pages[-1]["next_run_offset"])
