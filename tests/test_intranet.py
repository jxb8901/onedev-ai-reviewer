import io
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock
from urllib.parse import urlencode

from oar.intranet import Audience
from oar.web_service import create_app
from test_feedback_store import PROJECT, SERVER, base_config


class IntranetTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.config = self.root / "config.json"
        self.config.write_text(json.dumps(base_config(allowlist={PROJECT: [11]})))
        self.settings = dict(origin="https://example.invalid", project=PROJECT,
                             network_verified=True, audience_safe=True,
                             mode="trusted-intranet", cli_config=str(self.config),
                             version="16.5.8", server=SERVER, account_contract=dict(
                                 server=SERVER, version="16.5.8", verified=True,
                                 project=PROJECT, lookup_path="/~api/synthetic"))
        self.audience = Audience(self.settings)
        self.user = dict(name="alice", active=True, project=PROJECT, canRead=True, id=11)
        self.audience.opener = Mock()
        self.matches = [self.user]

        def lookup(url, timeout):
            response = io.BytesIO(json.dumps(self.matches).encode())
            response.getcode = lambda: 200
            response.geturl = lambda: url
            return response
        self.audience.opener.open.side_effect = lookup
        self.app = create_app(enabled=True, origin=self.settings["origin"], audience=self.audience)

    def request(self, path="/", data=None, **changes):
        body = urlencode(data or {}).encode()
        env = dict(HTTP_HOST="example.invalid", REMOTE_ADDR="127.0.0.1",
                   REQUEST_METHOD="POST" if data else "GET", PATH_INFO=path,
                   CONTENT_TYPE="application/x-www-form-urlencoded",
                   HTTP_ORIGIN=self.settings["origin"], CONTENT_LENGTH=str(len(body)))
        env["wsgi.input"] = io.BytesIO(body)
        env.update(changes)
        result = []
        content = self.app(env, lambda status, headers: result.append(status))
        return result[0][:3], b"".join(content).decode()

    def test_claim_is_not_authentication(self):
        self.assertEqual(self.request()[0], "200")
        self.audience.opener.open.assert_not_called()
        self.assertIn("未驗證", self.request(data={"username": "alice"})[1])
        for change in [dict(active=False), dict(id=12), dict(canRead=False),
                       dict(project="other"), dict(name="ALICE"), dict(id=True)]:
            self.matches = [dict(self.user, **change)]
            self.assertEqual(self.request(data={"username": "alice"}), ("403", ""))
        self.matches = [self.user, self.user]
        self.assertFalse(self.audience.eligible("alice"))
        self.audience.opener.open.side_effect = OSError("private")
        self.assertFalse(self.audience.eligible("alice"))
        self.assertEqual(list(self.root.iterdir()), [self.config])

    def test_scope_and_origin(self):
        for change in [dict(version="other"), dict(audience_safe=False), dict(project="other")]:
            with self.assertRaises(ValueError):
                Audience(dict(self.settings, **change))
        self.assertEqual(self.request(data={"username": "alice"}, HTTP_ORIGIN="foreign")[0], "403")
        self.assertEqual(self.request(data={"username": "alice"}, HTTP_HOST="foreign")[0], "404")
        self.audience.opener.open.assert_not_called()
