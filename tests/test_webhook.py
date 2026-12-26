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
