import html
import io
import json
import unittest
from contextlib import redirect_stdout

import test_intranet
from test_feedback_store import (PROJECT, SERVER, cli_main, make_record, make_report,
                                 FeedbackStore)


class DashboardTests(unittest.TestCase):
    request = test_intranet.IntranetTests.request

    def setUp(self):
        test_intranet.IntranetTests.setUp(self)
        self.db = self.root / "feedback.sqlite3"
        with FeedbackStore(self.db) as store:
            store.register_run(make_record())
            store.register_run(make_record(make_report(run_id="clean", findings=())))
            store.register_run(make_record(make_report(run_id="other", project="other")))

    def test_exact_cli_parity(self):
        before = self.db.read_bytes()
        status, page = self.request("/quality", {"username": "alice"})
        self.assertEqual(status, "200")
        self.assertEqual(before, self.db.read_bytes())
        data = json.loads(html.unescape(page.split("<pre>")[1].split("</pre>")[0]))
        out = io.StringIO()
        with redirect_stdout(out):
            self.assertEqual(cli_main(["feedback", "stats", "--config", str(self.config),
                                       "--server", SERVER, "--project", PROJECT]), 0)
        self.assertEqual(data, json.loads(out.getvalue()))
        self.assertEqual(data["run_metrics"]["attributed_runs"], 2)
        self.assertEqual(data["page_metrics"]["findings"], 1)
        self.assertIn(make_record().run_id, page)
        for private in ["alice", "app.py", "synthetic defect", "qwen"]:
            self.assertNotIn(private, page)

    def test_checks(self):
        self.assertNotIn(make_record().run_id, self.request("/quality")[1])
        data = dict(username="alice")
        self.assertNotIn(make_record().run_id, self.request("/quality", dict(data, pr="8"))[1])
        for change in [dict(project="other"), dict(pr="-1"), dict(offset="1000001")]:
            self.assertEqual(self.request("/quality", dict(data, **change))[0], "403")
        self.matches = []
        self.assertEqual(self.request("/quality", data), ("403", ""))
