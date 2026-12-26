import io
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch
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
                                 project=PROJECT))
        self.matches = [11]
        with patch("oar.intranet.permission_adapter",
                   return_value=lambda c, p, u, n: self.matches == [u]):
            self.audience = Audience(self.settings)
        self.client = Mock()
        self.client.read_server_version.return_value = "16.5.8"
        self.client.get_project_id.return_value = 9
        self.client.request.return_value = 11
        env = patch.dict("os.environ", OAR_ONEDEV_URL=SERVER)
        env.start()
        self.addCleanup(env.stop)
        factory = patch("oar.live_review.build_onedev_client", return_value=self.client)
        self.factory = factory.start()
        self.addCleanup(factory.stop)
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
        self.factory.assert_not_called()
        self.assertIn("未驗證", self.request(data={"username": "alice"})[1])
        self.client.request.assert_called_once_with("GET", "/users/ids/alice",
                                                    stage="onedev_account_id")
        for matches in ([], [11, 11], [12]):
            self.matches = matches
            self.assertFalse(self.audience.eligible("alice"))
        self.matches = [11]
        self.client.read_server_version.return_value = "other"
        self.assertFalse(self.audience.eligible("alice"))
        self.client.read_server_version.return_value = "16.5.8"
        self.client.request.return_value = 12
        self.assertFalse(self.audience.eligible("alice"))
        self.client.request.side_effect = OSError("private")
        self.assertFalse(self.audience.eligible("alice"))
        with self.assertRaises(ValueError):
            Audience(self.settings)
        self.assertFalse(self.audience.eligible(".."))
        with patch.dict("os.environ", OAR_ONEDEV_URL="https://foreign.invalid"):
            self.factory.reset_mock()
            self.assertFalse(self.audience.eligible("alice"))
            self.factory.assert_not_called()
        self.assertEqual(list(self.root.iterdir()), [self.config])

    def test_scope_and_origin(self):
        for change in [dict(version="other"), dict(audience_safe=False), dict(project="other")]:
            with self.assertRaises(ValueError):
                Audience(dict(self.settings, **change))
        self.assertEqual(self.request(data={"username": "alice"}, HTTP_ORIGIN="foreign")[0], "403")
        self.assertEqual(self.request(data={"username": "alice"}, HTTP_HOST="foreign")[0], "404")
        self.factory.assert_not_called()
