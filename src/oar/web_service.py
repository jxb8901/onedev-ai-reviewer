"""Independent WSGI health endpoint. No server or CLI startup hooks."""
import re
from urllib.parse import urlsplit


def create_app(*, enabled=False, origin=None, bind="127.0.0.1", max_bytes=8192, audience=None):
    """Build from trusted service settings. Never infer origin from headers."""
    if type(enabled) is not bool or bind != "127.0.0.1":
        raise ValueError("invalid service configuration")
    if type(max_bytes) is not int or not 1 <= max_bytes <= 65536:
        raise ValueError("invalid body limit")
    if enabled:
        if not isinstance(origin, str) or any(
                ord(c) <= 32 or ord(c) >= 127 for c in origin):
            raise ValueError("expected HTTPS origin")
        url = urlsplit(origin)
        if (not re.fullmatch(r"[a-zA-Z0-9.-]+(?::[0-9]{1,5})?", url.netloc)
                or not url.hostname or len(url.hostname) > 253
                or any(not label or len(label) > 63 or label.startswith("-")
                       or label.endswith("-") for label in url.hostname.split("."))
                or url.scheme != "https"
                or origin != "https://" + url.netloc or url.port == 0
                or any(c in url.netloc for c in "%\\") or url.netloc.endswith(":")):
            raise ValueError("expected HTTPS origin")

    def application(environ, start_response):
        def reply(status, body=b"", media="text/plain"):
            start_response(status, [
                ("Content-Type", media + "; charset=utf-8"),
                ("Content-Length", str(len(body))),
                ("Cache-Control", "no-store"),
                ("X-Content-Type-Options", "nosniff"),
                ("Content-Security-Policy", "default-src 'none'; frame-ancestors 'none'; form-action 'self'; base-uri 'none'"),
            ])
            return [body]

        if (not enabled or environ.get("REMOTE_ADDR") != bind
                or environ.get("HTTP_HOST") != url.netloc):
            return reply("404 Not Found")
        size = environ.get("CONTENT_LENGTH") or "0"
        if (environ.get("HTTP_TRANSFER_ENCODING") or len(size) > 8
                or any(ord(c) > 127 for c in size) or not size.isdecimal()):
            return reply("400 Bad Request")
        if int(size) > max_bytes:
            return reply("413 Payload Too Large")
        if audience is not None and environ.get("PATH_INFO") != "/healthz":
            try:
                page = audience.page(environ, int(size))
                return reply("200 OK", ('<!doctype html><meta charset="utf-8">' +
                                        page).encode("utf-8"), "text/html")
            except Exception:
                return reply("403 Forbidden")
        if (environ.get("PATH_INFO") != "/healthz" or environ.get("QUERY_STRING")
                or environ.get("REQUEST_METHOD") != "GET"):
            return reply("404 Not Found")
        if int(size):
            return reply("400 Bad Request")
        return reply("200 OK", b"ok\n")

    return application
