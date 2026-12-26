import html
import unittest

import test_intranet
from test_feedback_store import make_record, make_report, FeedbackStore
from oar.publisher import render_markdown
from oar.inline_comments import render_inline_comment
from oar.feedback import parse_feedback


class FormTests(unittest.TestCase):
    request = test_intranet.IntranetTests.request

    def setUp(self):
        test_intranet.IntranetTests.setUp(self)
        self.record = make_record()
        self.run = self.record.run_id
        self.fid = self.record.findings[0].finding_id
        self.path = "/feedback/{}/{}".format(self.run, self.fid)
        with FeedbackStore(self.root / "feedback.sqlite3") as store:
            store.register_run(self.record)

    def test_links(self):
        report = make_report(feedback_origin=self.settings["origin"], coverage="complete",
                             request_id="req", finish_reason="stop")
        summary = render_markdown(report)
        inline = render_inline_comment(report.findings[0], report, finding_index=1)
        self.assertIn(self.path, summary)
        self.assertIn(self.path, inline)
        self.assertIn("/feedback/" + self.run + "/missed", summary)
        self.assertNotIn("/feedback/", render_markdown(make_report(coverage="complete", request_id="req",
                                                               finish_reason="stop")))

    def test_manual_only(self):
        def tree():
            return {p.name: p.read_bytes() for p in self.root.iterdir()}
        before = tree()
        self.assertEqual(self.request(self.path)[0], "200")
        self.factory.assert_not_called()
        for kind in ["confirmed", "false-positive", "accepted-risk", "partial",
                     "severity", "revoked", "missed"]:
            data = dict(username="alice", kind=kind, reason="<script>synthetic</script>")
            path = self.path
            if kind == "missed":
                path = path.replace(self.fid, "missed")
                data.update(path="app.py:3", evidence="synthetic")
            elif kind == "severity":
                data["severity"] = "P1"
            status, page = self.request(path, data)
            self.assertEqual(status, "200", kind)
            self.assertNotIn("<script>", page)
            self.assertIn(self.settings["server"] + "/group/name/~pulls/7", page)
            text = html.unescape(page.split("readonly>")[1].split("</textarea>")[0])
            self.assertEqual(parse_feedback(text).kind, kind)
        self.assertEqual(before, tree())

    def test_reject(self):
        data = dict(username="alice", kind="confirmed")
        self.assertEqual(self.request(self.path, data, HTTP_ORIGIN="foreign")[0], "403")
        self.assertEqual(self.request(self.path, dict(data, actor="12"))[0], "403")
        self.assertEqual(self.request(self.path, dict(data, kind="revoked"))[0], "403")
        self.assertEqual(self.request(self.path.replace(self.fid, "F" + "0" * 16), data)[0], "403")

    def test_offline_link_gate(self):
        import json
        from unittest.mock import patch
        from oar.config import load_config
        from oar.intranet import link_origin
        from test_feedback_store import base_config, SERVER, PROJECT
        host = self.root / "host.json"
        settings = dict(self.settings, enabled=True)
        links = dict(enabled=True, verified=True, project=PROJECT, server=SERVER,
                     version="16.5.8", origin=settings["origin"], service_config=str(host))
        def lookup(changes, request=links):
            host.write_text(json.dumps(dict(settings, **changes)))
            self.config.write_text(json.dumps(base_config(
                allowlist={PROJECT: [11]}, web_links=request,
                verified_contract=dict(server=SERVER, version="16.5.8"))))
            return link_origin(load_config(str(self.config)), SERVER, PROJECT)
        self.assertEqual(lookup({}), "")
        with patch("oar.intranet.permission_adapter", return_value=object()):
            self.assertEqual(lookup({}), settings["origin"])
            for change in [dict(enabled=False), dict(project="other"), dict(version="other"),
                           dict(server="https://other.invalid"), dict(audience_safe=False),
                           dict(network_verified=False), dict(origin="https://other.invalid")]:
                self.assertEqual(lookup(change), "")
            self.assertEqual(lookup({}, dict(links, enabled=False)), "")
            for origin in ["https://x..y", "https://x:0", "https://x:65536", "https://x/a"]:
                self.assertEqual(lookup(dict(origin=origin), dict(links, origin=origin)), "")
        self.factory.assert_not_called()
