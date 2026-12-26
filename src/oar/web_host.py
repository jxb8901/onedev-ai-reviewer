"""Optional single-request-at-a-time intranet host. Never imported by CLI."""
import argparse
import io
import json
import sys
import time
from wsgiref.simple_server import WSGIRequestHandler, WSGIServer, make_server

from .web_service import create_app


class _Server(WSGIServer):
    request_queue_size = 4

    def handle_error(self, request, client_address):
        # Do not print request paths, body, headers or tracebacks.
        sys.stderr.write("feedback request failed\n")


class _Quiet(WSGIRequestHandler):
    timeout = 5

    def log_message(self, *args):
        pass

    def get_stderr(self):
        return io.StringIO()


def limited(app, clock=time.monotonic):
    """Global fixed-window guard, single-threaded host only."""
    window = [clock(), 0]

    def serve(env, respond):
        now = clock()
        if now - window[0] >= 60:
            window[:] = [now, 0]
        if window[1] >= 60:
            respond("429 Too Many Requests", [("Content-Length", "0"), ("Retry-After", "60")])
            return [b""]
        window[1] += 1
        return app(env, respond)
    return serve


def build(settings, port=8765):
    if not isinstance(settings, dict):
        raise ValueError("invalid settings")
    if settings.get("enabled", False) is False:
        return None
    settings = settings.copy()
    hook = settings.pop("webhook", None)
    server = _build(settings, port)
    if hook is not None:
        try:
            from .webhook import with_hook
            # Keep the original UI guard and bound all ingress, including hints.
            server.set_app(limited(with_hook(server.get_app(), settings, hook)))
        except Exception:
            server.server_close()
            raise
    return server


def _build(settings, port):
    if (settings.get("enabled") is not True or settings.get("mode") != "trusted-intranet"
            or settings.get("network_verified") is not True
            or settings.get("audience_safe") is not True
            or not isinstance(settings.get("project"), str)
            or not settings["project"].strip()
            or set(settings) - {"enabled", "mode", "network_verified", "audience_safe",
                                "project", "origin"}):
        raise ValueError("scope is not approved")
    app = create_app(enabled=True, origin=settings.get("origin"))
    return make_server("127.0.0.1", port, limited(app),
                       server_class=_Server, handler_class=_Quiet)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--config", required=True)
    args = parser.parse_args()
    try:
        with open(args.config, "rb") as source:
            raw = source.read(65537)
        if len(raw) > 65536:
            raise ValueError("oversize")
        server = build(json.loads(raw.decode("utf-8")))
        if server is not None:
            with server:
                server.serve_forever()
        return 0
    except KeyboardInterrupt:
        return 0
    except Exception:
        sys.stderr.write("feedback service unavailable\n")
        return 2


if __name__ == "__main__":
    sys.exit(main())
