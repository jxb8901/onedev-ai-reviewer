import unittest

from oar.web_service import create_app


class HealthTests(unittest.TestCase):
    def call(self, app, **changes):
        env = dict(REMOTE_ADDR="127.0.0.1", REQUEST_METHOD="GET",
                   PATH_INFO="/healthz")
        env.update(changes)
        statuses = []
        body = app(env, lambda status, headers: statuses.append(status))
        return statuses[0][:3], b"".join(body)

    def test_lifecycle(self):
        self.assertEqual(self.call(create_app()), ("404", b""))
        app = create_app(enabled=True, origin="https://example.invalid")
        self.assertEqual(self.call(app), ("200", b"ok\n"))
        for field, value, code in [
                ("QUERY_STRING", "secret", "404"), ("REQUEST_METHOD", "POST", "404"),
                ("REMOTE_ADDR", "192.0.2.1", "404"), ("CONTENT_LENGTH", "-1", "400"),
                ("CONTENT_LENGTH", "9000", "413"), ("CONTENT_LENGTH", "1", "400"),
                ("HTTP_TRANSFER_ENCODING", "chunked", "400")]:
            self.assertEqual(self.call(app, **{field: value}), (code, b""))
        self.assertEqual(self.call(create_app()), ("404", b""))

    def test_configuration(self):
        for origin in [None, "http://example.invalid", "https://x@y", "https://x/a"]:
            with self.assertRaises(ValueError):
                create_app(enabled=True, origin=origin)
        with self.assertRaises(ValueError):
            create_app(bind="0.0.0.0")
