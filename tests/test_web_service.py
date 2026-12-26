import unittest

from oar.web_service import create_app


class HealthTests(unittest.TestCase):
    def call(self, app, **changes):
        env = dict(REMOTE_ADDR="127.0.0.1", REQUEST_METHOD="GET",
                   PATH_INFO="/healthz", HTTP_HOST="example.invalid")
        env.update(changes)
        statuses = []
        body = app(env, lambda status, headers: statuses.append(status))
        return statuses[0][:3], b"".join(body)

    def test_lifecycle(self):
        self.assertEqual(self.call(create_app()), ("404", b""))
        app = create_app(enabled=True, origin="https://example.invalid")
        self.assertEqual(self.call(app), ("200", b"ok\n"))
        for field, value, code in [
                ("HTTP_HOST", "foreign.invalid", "404"),
                ("QUERY_STRING", "secret", "404"), ("REQUEST_METHOD", "POST", "404"),
                ("REMOTE_ADDR", "192.0.2.1", "404"), ("CONTENT_LENGTH", "-1", "400"),
                ("CONTENT_LENGTH", "9000", "413"), ("CONTENT_LENGTH", "1", "400"),
                ("HTTP_TRANSFER_ENCODING", "chunked", "400")]:
            self.assertEqual(self.call(app, **{field: value}), (code, b""))
        self.assertEqual(self.call(create_app()), ("404", b""))

    def test_configuration(self):
        for origin in [None, "http://example.invalid", "https://x@y", "https://x/a",
                       "https://x..y", "https://host:0", "https://host:65536"]:
            with self.assertRaises(ValueError):
                create_app(enabled=True, origin=origin)
        with self.assertRaises(ValueError):
            create_app(bind="0.0.0.0")

    def test_loopback_lifecycle(self):
        # Ephemeral test harness only. No production host or deployment.
        import io
        from http.client import HTTPConnection
        from threading import Thread
        from wsgiref.simple_server import WSGIRequestHandler, make_server
        from wsgiref.validate import validator

        errors = io.StringIO()

        class QuietHandler(WSGIRequestHandler):
            def log_message(self, *args):
                pass

            def get_stderr(self):
                return errors

        for enabled, expected in [(False, 404), (True, 200), (False, 404)]:
            app = create_app(enabled=enabled, origin="https://example.invalid")
            with make_server("127.0.0.1", 0, validator(app),
                             handler_class=QuietHandler) as server:
                server.timeout = 3
                thread = Thread(target=server.handle_request)
                thread.start()
                client = HTTPConnection("127.0.0.1", server.server_port, timeout=3)
                try:
                    client.request("GET", "/healthz", headers={
                        "Host": "example.invalid", "Authorization": "Bearer synthetic"})
                    response = client.getresponse()
                    self.assertEqual(response.status, expected)
                    self.assertEqual(response.read(), b"ok\n" if enabled else b"")
                    self.assertEqual(response.getheader("Cache-Control"), "no-store")
                finally:
                    client.close()
                    thread.join(5)
                self.assertFalse(thread.is_alive())
        self.assertEqual(errors.getvalue(), "")

    def test_host_scope_and_limits(self):
        from oar.web_host import build, limited
        self.assertIsNone(build({}))
        settings = dict(enabled=True, mode="trusted-intranet", project="group/name",
                        origin="https://example.invalid", network_verified=True,
                        audience_safe=True)
        for key in settings:
            if key != "enabled":
                with self.assertRaises(ValueError):
                    build(dict(settings, **{key: None}), port=0)
        for _ in range(2):
            with build(settings, port=0) as host:
                self.assertEqual(host.server_address[0], "127.0.0.1")
        now = [0]
        app = limited(create_app(), clock=lambda: now[0])
        for _ in range(60):
            self.assertEqual(self.call(app)[0], "404")
        self.assertEqual(self.call(app)[0], "429")
        now[0] = 60
        self.assertEqual(self.call(app)[0], "404")
