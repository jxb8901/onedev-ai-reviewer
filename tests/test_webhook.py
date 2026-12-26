import hashlib
import hmac
import json
import unittest
from unittest.mock import Mock

from oar.webhook import Hint, HintGate


class SyntheticAdapter:
    """Fixture only. No OneDev wire format is assumed."""
    def signature(self, body):
        return hmac.new(b"synthetic", body, hashlib.sha256).digest()

    def decode(self, body):
        return Hint(**json.loads(body.decode("utf-8")))


class HintTests(unittest.TestCase):
    def setUp(self):
        self.adapter = SyntheticAdapter()
        self.now = 1
        self.sync = Mock(return_value=True)
        self.gate = HintGate(adapter=self.adapter, clock=lambda: self.now,
                             targets={("fixed", "project", 7): self.sync},
                             ignored_actors=(42,))

    def send(self, **changes):
        data = dict(server="fixed", project="project", pr=7, kind="edited", actor=11)
        data.update(changes)
        raw = json.dumps(data).encode()
        return self.gate.receive(raw, self.adapter.signature(raw))

    def test_rejection(self):
        self.assertEqual(HintGate().receive(b"x", b"y"), "disabled")
        for raw in (b"{", b"x" * 8193):
            self.assertEqual(self.gate.receive(raw, self.adapter.signature(raw)), "rejected")
        self.assertEqual(self.gate.receive(b"{}", b"invalid"), "rejected")
        for change in [dict(pr=True), dict(pr=8), dict(project="other"),
                       dict(server="foreign"), dict(url="https://other.invalid")]:
            self.assertEqual(self.send(**change), "rejected")
        self.assertEqual(self.send(actor=42), "ignored")
        self.assertEqual(self.send(kind="other"), "ignored")
        self.sync.assert_not_called()

    def test_retry_duplicate_and_order(self):
        self.sync.side_effect = [OSError("private"), True, True]
        self.assertEqual(self.send(), "retry")
        self.assertEqual(self.send(), "busy")
        self.now += 2
        self.assertEqual(self.send(), "synced")
        self.assertEqual(self.send(), "duplicate")
        self.now += 2
        self.assertEqual(self.send(kind="created"), "synced")
        self.assertEqual(self.sync.call_count, 3)
        self.sync.assert_called_with()

    def test_single_flight(self):
        def during_sync():
            self.assertEqual(self.send(), "busy")
            return True
        self.sync.side_effect = during_sync
        self.assertEqual(self.send(), "synced")


class FixtureContract:
    header = "HTTP_X_OAR_SIGNATURE"
    """Only for verified raw SHA256 HMAC hex and the documented flat body."""
    def __init__(self, secret):
        self._secret = secret

    def signature(self, raw):
        return hmac.new(self._secret, raw, hashlib.sha256).hexdigest().encode("ascii")

    def decode(self, raw):
        def unique(pairs):
            if len(dict(pairs)) != len(pairs):
                raise ValueError("duplicate key")
            return dict(pairs)
        return Hint(**json.loads(raw.decode("utf-8"), object_pairs_hook=unique))


class RouteTests(unittest.TestCase):
    def test_authoritative_read_and_restart(self):
        import os
        import io
        import tempfile
        from pathlib import Path
        from unittest.mock import patch
        from oar.webhook import with_hook
        from test_feedback_store import (FeedbackStore, make_record, row,
                                         SERVER, PROJECT, base_config)
        key = "synthetic" * 5
        settings = dict(project=PROJECT, origin="https://example.invalid")
        client = Mock()
        client.read_server_version.return_value = "16.5.8"
        client.get_project_id.return_value = 9
        client.find_pull_request_by_number.return_value = {"id": 70}
        record = make_record()
        fid = record.findings[0].finding_id
        text = "/oar-feedback {} {} confirmed".format(record.run_id, fid)
        raw = json.dumps(dict(server=SERVER, project=PROJECT, pr=7,
                              kind="edited", actor=22)).encode()
        signature = hmac.new(key.encode(), raw, hashlib.sha256).hexdigest()

        def send(app, sig=signature):
            env = dict(REQUEST_METHOD="POST", PATH_INFO="/webhook", HTTP_HOST="example.invalid",
                       REMOTE_ADDR="127.0.0.1", CONTENT_LENGTH=str(len(raw)),
                       CONTENT_TYPE="application/json", HTTP_X_OAR_SIGNATURE=sig)
            env["wsgi.input"] = io.BytesIO(raw)
            out = []
            app(env, lambda status, headers: out.append(status))
            return out[0][:3]

        with tempfile.TemporaryDirectory() as tmp, patch.dict(
                os.environ, OAR_ONEDEV_URL=SERVER, OAR_WEBHOOK_SECRET=key), patch(
                    "oar.live_review.build_onedev_client", return_value=client):
            config = Path(tmp) / "config.json"
            contract = dict(server=SERVER, version="16.5.8")
            config.write_text(json.dumps(base_config(allowlist={PROJECT: [11]},
                                                     verified_contract=contract)))
            hook = dict(contract, enabled=True, verified=True, project=PROJECT,
                        format="flat-hmac-sha256-hex-v1", cli_config=str(config),
                        prs=[7], ignored_actors=[99])
            with self.assertRaises(ValueError):
                with_hook(None, settings, dict(hook, verified=False))
            with self.assertRaises(ValueError):
                with_hook(None, settings, hook)
            adapter = patch("oar.webhook.deployed_adapter", return_value=FixtureContract(key.encode()))
            adapter.start()
            self.addCleanup(adapter.stop)
            app = with_hook(None, settings, hook)
            db = Path(tmp) / "feedback.sqlite3"
            with FeedbackStore(db) as store:
                store.register_run(record)
                self.assertEqual(send(app, "invalid"), "403")
                client.read_server_version.assert_not_called()
                client.get_pull_request_comments_page.return_value = [row(1, 22, text)]
                self.assertEqual(send(app), "204")
                self.assertEqual(store.state_for(record.run_id, fid).status, "unreviewed")
                client.get_pull_request_comments_page.return_value = [row(2, 11, text)]
                self.assertEqual(send(with_hook(None, settings, hook)), "204")
                self.assertEqual(store.state_for(record.run_id, fid).status, "confirmed")
                client.read_server_version.return_value = "wrong"
                self.assertEqual(send(with_hook(None, settings, hook)), "503")
                self.assertEqual(store.state_for(record.run_id, fid).status, "confirmed")
                client.read_server_version.return_value = "16.5.8"
                client.get_pull_request_comments_page.return_value = []
                self.assertEqual(send(with_hook(None, settings, hook)), "204")
                self.assertEqual(store.state_for(record.run_id, fid).status, "unreviewed")
