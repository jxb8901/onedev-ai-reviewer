"""Shared urllib.request HTTP transport and per-service TLS (OAR-29).

OneDev and the LLM gateway each build an independent SSL context from
trusted configuration. Verification is on by default. Custom CA files are
supported. Explicit ``verify=False`` and an optional OpenSSL security level
are allowed only when the operator opts in; doctor/logs warn. There is no
automatic TLS downgrade, no global OpenSSL policy mutation, and no
credential forwarding across origins (redirects are rejected).

Stdlib only: ``urllib``, ``ssl``, ``json``.
"""

import json
import math
import socket
import ssl
import urllib.error
import urllib.parse
import urllib.request
from typing import Any, Callable, Dict, Mapping, MutableMapping, Optional, Sequence, Tuple

from oar.compat import dataclass

# Bound reads so error pages / huge payloads cannot exhaust memory.
DEFAULT_MAX_RESPONSE_BYTES = 2 * 1024 * 1024
DEFAULT_MAX_ERROR_BODY_BYTES = 4096


class HttpError(Exception):
    """HTTP/transport failure with allowlisted diagnostics (ADR-008)."""

    def __init__(
        self,
        message,  # type: str
        stage="http",  # type: str
        http_status=None,  # type: Optional[int]
        method=None,  # type: Optional[str]
        url_path=None,  # type: Optional[str]
        cause=None,  # type: Optional[BaseException]
    ):
        # type: (...) -> None
        super(HttpError, self).__init__(message)
        self.stage = stage
        self.http_status = http_status
        self.method = method
        self.url_path = url_path
        if cause is not None:
            self.__cause__ = cause

    def public_dict(self):
        # type: () -> Dict[str, Any]
        return {
            "error": self.__class__.__name__,
            "stage": self.stage,
            "http_status": self.http_status,
            "method": self.method,
            "url_path": self.url_path,
            "cause_type": (
                type(self.__cause__).__name__
                if getattr(self, "__cause__", None)
                else None
            ),
        }


class HttpRedirectError(HttpError):
    """HTTP redirect rejected so Authorization never leaves the origin."""


class HttpTimeoutError(HttpError):
    """Request timed out."""


class TlsConfigError(ValueError):
    """Invalid or conflicting TLS settings."""


@dataclass(frozen=True)
class TlsSettings(object):
    """Independent TLS settings for one outbound service."""

    verify: bool = True
    ca_file: Optional[str] = None
    security_level: Optional[int] = None

    def warns_insecure(self):
        # type: () -> bool
        return (not self.verify) or (self.security_level is not None)

    def warning_messages(self, service):
        # type: (str) -> Tuple[str, ...]
        messages = []
        if not self.verify:
            messages.append(
                "{0}: TLS verification disabled (verify=false); "
                "approved exception only — credentials and responses are "
                "exposed to MITM risk".format(service)
            )
        if self.security_level is not None:
            messages.append(
                "{0}: OpenSSL security level explicitly set to {1}; "
                "no global policy change is applied".format(
                    service, self.security_level
                )
            )
        return tuple(messages)


def validate_tls_settings(verify=True, ca_file=None, security_level=None):
    # type: (Any, Any, Any) -> TlsSettings
    """Validate and return TLS settings; reject conflicting combinations."""
    if not isinstance(verify, bool):
        raise TlsConfigError("verify must be a boolean")
    if ca_file is not None:
        if not isinstance(ca_file, str) or not ca_file.strip():
            raise TlsConfigError("ca_file must be a non-empty path string or null")
        if any(ord(c) < 0x20 for c in ca_file):
            raise TlsConfigError("ca_file must not contain control characters")
        if len(ca_file) > 4096:
            raise TlsConfigError("ca_file path is too long")
    if security_level is not None:
        if (
            isinstance(security_level, bool)
            or not isinstance(security_level, int)
            or not 0 <= security_level <= 5
        ):
            raise TlsConfigError(
                "security_level must be an integer in 0..5 or null"
            )
    if ca_file is not None and not verify:
        raise TlsConfigError(
            "ca_file cannot be combined with verify=false; "
            "enable verification or omit ca_file"
        )
    return TlsSettings(
        verify=verify, ca_file=ca_file, security_level=security_level
    )


def parse_tls_settings(raw, where):
    # type: (Any, str) -> TlsSettings
    """Parse a TLS object from trusted config; reject conflicts."""
    if raw is None:
        return TlsSettings()
    if not isinstance(raw, dict):
        raise TlsConfigError("{0}: must be an object".format(where))
    allowed = frozenset({"verify", "ca_file", "security_level"})
    unknown = sorted(set(raw) - allowed)
    if unknown:
        raise TlsConfigError(
            "{0}: unknown key(s): {1}".format(where, ", ".join(unknown))
        )
    try:
        return validate_tls_settings(
            verify=raw.get("verify", True),
            ca_file=raw.get("ca_file"),
            security_level=raw.get("security_level"),
        )
    except TlsConfigError as exc:
        raise TlsConfigError("{0}: {1}".format(where, exc)) from exc


def build_ssl_context(settings):
    # type: (TlsSettings) -> ssl.SSLContext
    """Build an SSLContext for one service. Never mutates global policy."""
    if settings.verify:
        context = ssl.create_default_context()
        if settings.ca_file:
            context.load_verify_locations(cafile=settings.ca_file)
    else:
        # Explicit operator opt-out only; never the default.
        context = ssl._create_unverified_context()  # noqa: SLF001
    if settings.security_level is not None:
        # Per-context cipher string only. Avoid SSLContext.set_security_level
        # (not portable on 3.6.8 / all OpenSSL 1.1.1k builds) and never
        # change process-wide OpenSSL policy.
        try:
            context.set_ciphers(
                "DEFAULT:@SECLEVEL={0}".format(settings.security_level)
            )
        except ssl.SSLError as exc:
            raise TlsConfigError(
                "OpenSSL rejected security_level={0}".format(
                    settings.security_level
                )
            ) from exc
    return context


class RejectRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Never follow redirects: Authorization must not leave the request URL."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        # Returning None keeps the original HTTPError (3xx) for the caller.
        return None


UrlOpener = Callable[[urllib.request.Request, Optional[float]], Any]


def build_opener(settings):
    # type: (TlsSettings) -> UrlOpener
    """Return an opener bound to an independent SSL context for one service."""
    context = build_ssl_context(settings)
    https_handler = urllib.request.HTTPSHandler(context=context)
    opener = urllib.request.build_opener(https_handler, RejectRedirectHandler)

    def open_url(request, timeout=None):
        # type: (urllib.request.Request, Optional[float]) -> Any
        return opener.open(request, timeout=timeout)

    return open_url


def normalize_base_url(base_url):
    # type: (str) -> str
    return base_url.rstrip("/")


def join_url(base_url, path):
    # type: (str, str) -> str
    """Join base + path without collapsing host."""
    base = normalize_base_url(base_url)
    if not path:
        return base
    if not path.startswith("/"):
        path = "/" + path
    return base + path


def join_openai_chat_url(endpoint):
    # type: (str) -> str
    """Resolve chat/completions URL from a full endpoint or API base.

    Accepts either a complete ``.../chat/completions`` URL or a base such as
    ``https://host/v1``. Never inserts a duplicate ``/v1`` segment.
    """
    if not isinstance(endpoint, str) or not endpoint.strip():
        raise ValueError("endpoint must be a non-empty string")
    cleaned = endpoint.strip()
    parsed = urllib.parse.urlparse(cleaned)
    if parsed.scheme != "https" or not parsed.netloc:
        raise ValueError("endpoint must be an https URL")
    if parsed.username or parsed.password or "@" in parsed.netloc:
        raise ValueError("endpoint must not contain credentials")
    if parsed.query or parsed.fragment or "?" in cleaned or "#" in cleaned:
        raise ValueError("endpoint must not contain query or fragment")
    path = parsed.path.rstrip("/")
    lower = path.lower()
    if lower.endswith("/chat/completions"):
        return urllib.parse.urlunparse(
            (parsed.scheme, parsed.netloc, path, "", "", "")
        )
    if path.endswith("/"):
        path = path.rstrip("/")
    new_path = path + "/chat/completions"
    return urllib.parse.urlunparse(
        (parsed.scheme, parsed.netloc, new_path, "", "", "")
    )


def redact_secrets(text, secrets):
    # type: (str, Sequence[str]) -> str
    redacted = text
    for secret in secrets:
        if secret:
            redacted = redacted.replace(secret, "***")
    return redacted


def read_bounded(stream, limit, http_status=None, method=None, url_path=None):
    # type: (Any, int, Optional[int], Optional[str], Optional[str]) -> bytes
    chunks = []
    total = 0
    while True:
        chunk = stream.read(min(65536, limit - total + 1))
        if not chunk:
            break
        total += len(chunk)
        if total > limit:
            raise HttpError(
                "Response exceeded {0} bytes".format(limit),
                stage="http_read",
                http_status=http_status,
                method=method,
                url_path=url_path,
            )
        chunks.append(chunk)
    return b"".join(chunks)


@dataclass(frozen=True)
class HttpResult(object):
    """Successful HTTP exchange: status preserved with body/payload."""

    status: int
    body: Any


def is_timeout_exception(exc):
    # type: (BaseException) -> bool
    if isinstance(exc, TimeoutError):
        return True
    # Python 3.6: socket.timeout is distinct from TimeoutError.
    if isinstance(exc, socket.timeout):
        return True
    if isinstance(exc, urllib.error.URLError):
        reason = exc.reason
        if isinstance(reason, (TimeoutError, socket.timeout)):
            return True
        return "timed out" in str(reason).lower()
    return False


def request_json(
    method,  # type: str
    url,  # type: str
    opener,  # type: UrlOpener
    headers=None,  # type: Optional[Mapping[str, str]]
    body=None,  # type: Any
    timeout_s=30.0,  # type: float
    max_response_bytes=DEFAULT_MAX_RESPONSE_BYTES,  # type: int
    expect_json=True,  # type: bool
    allow_empty=False,  # type: bool
    stage="http",  # type: str
):
    # type: (...) -> HttpResult
    """JSON request via a shared opener.

    ``headers`` must already include any Authorization value. Redirects are
    rejected. Error bodies are never copied into public messages. Returns
    :class:`HttpResult` so callers preserve the actual HTTP status.
    """
    if (
        isinstance(timeout_s, bool)
        or not isinstance(timeout_s, (int, float))
        or not math.isfinite(float(timeout_s))
        or float(timeout_s) <= 0
    ):
        raise ValueError("timeout_s must be a finite positive number")
    if (
        not isinstance(max_response_bytes, int)
        or isinstance(max_response_bytes, bool)
        or max_response_bytes <= 0
    ):
        raise ValueError("max_response_bytes must be a positive int")

    hdrs = {}  # type: MutableMapping[str, str]
    if headers:
        hdrs.update(dict(headers))
    data = None  # type: Optional[bytes]
    if body is not None:
        data = json.dumps(body).encode("utf-8")
        hdrs.setdefault("Content-Type", "application/json")

    request = urllib.request.Request(
        url, data=data, headers=hdrs, method=method.upper()
    )
    parsed = urllib.parse.urlparse(url)
    url_path = parsed.path or "/"
    method_u = method.upper()
    try:
        response = opener(request, float(timeout_s))
        try:
            status = getattr(response, "status", None) or response.getcode()
            status = int(status)
            if status in (301, 302, 303, 307, 308):
                raise HttpRedirectError(
                    "HTTP redirect rejected for {0} {1}".format(
                        method_u, url_path
                    ),
                    stage=stage,
                    http_status=status,
                    method=method_u,
                    url_path=url_path,
                )
            raw = read_bounded(
                response,
                max_response_bytes,
                http_status=status,
                method=method_u,
                url_path=url_path,
            )
        finally:
            close = getattr(response, "close", None)
            if callable(close):
                try:
                    close()
                except Exception:
                    pass
    except HttpError:
        raise
    except urllib.error.HTTPError as exc:
        status = int(exc.code)
        try:
            if status in (301, 302, 303, 307, 308):
                raise HttpRedirectError(
                    "HTTP redirect rejected for {0} {1}".format(
                        method_u, url_path
                    ),
                    stage=stage,
                    http_status=status,
                    method=method_u,
                    url_path=url_path,
                    cause=exc,
                )
            try:
                if exc.fp is not None:
                    read_bounded(
                        exc.fp,
                        DEFAULT_MAX_ERROR_BODY_BYTES,
                        http_status=status,
                        method=method_u,
                        url_path=url_path,
                    )
            except HttpError:
                # Bound exceeded or read failed: still preserve status below.
                pass
            except Exception:
                pass
            raise HttpError(
                "HTTP {0} for {1} {2}".format(status, method_u, url_path),
                stage=stage,
                http_status=status,
                method=method_u,
                url_path=url_path,
                cause=exc,
            )
        finally:
            close = getattr(exc, "close", None)
            if callable(close):
                try:
                    close()
                except Exception:
                    pass
    except urllib.error.URLError as exc:
        if is_timeout_exception(exc):
            raise HttpTimeoutError(
                "HTTP request timed out for {0} {1}".format(
                    method_u, url_path
                ),
                stage=stage,
                method=method_u,
                url_path=url_path,
                cause=exc,
            )
        raise HttpError(
            "HTTP transport failed for {0} {1}".format(method_u, url_path),
            stage=stage,
            method=method_u,
            url_path=url_path,
            cause=exc,
        ) from exc
    except Exception as exc:
        if is_timeout_exception(exc):
            raise HttpTimeoutError(
                "HTTP request timed out for {0} {1}".format(
                    method_u, url_path
                ),
                stage=stage,
                method=method_u,
                url_path=url_path,
                cause=exc,
            )
        raise HttpError(
            "HTTP transport failed for {0} {1}".format(method_u, url_path),
            stage=stage,
            method=method_u,
            url_path=url_path,
            cause=exc,
        ) from exc

    if not 200 <= int(status) < 300:
        raise HttpError(
            "HTTP {0} for {1} {2}".format(status, method_u, url_path),
            stage=stage,
            http_status=int(status),
            method=method_u,
            url_path=url_path,
        )

    if not raw:
        if allow_empty:
            return HttpResult(status=int(status), body=None)
        raise HttpError(
            "Empty HTTP response for {0} {1}".format(method_u, url_path),
            stage=stage,
            http_status=int(status),
            method=method_u,
            url_path=url_path,
        )

    if not expect_json:
        return HttpResult(status=int(status), body=raw)

    try:
        return HttpResult(
            status=int(status), body=json.loads(raw.decode("utf-8"))
        )
    except (UnicodeDecodeError, ValueError) as exc:
        raise HttpError(
            "HTTP response is not valid JSON for {0} {1}".format(
                method_u, url_path
            ),
            stage=stage,
            http_status=int(status),
            method=method_u,
            url_path=url_path,
            cause=exc,
        ) from exc
