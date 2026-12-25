"""OneDev REST client (OAR-02).

Provisional against public OneDev 16.5.8 Community source and public API
help. Endpoint shapes and response fields are **not** verified against an
internal 16.5.8 instance until ``oar onedev-probe`` is run there. Do not
treat this module as a verified contract.

Stdlib only: ``urllib``, ``json``, ``ssl``, ``base64``, ``re``.
"""


import base64
import http.client
import json
import math
import re
import ssl
import urllib.error
import urllib.parse
import urllib.request
from oar.compat import dataclass
from typing import Any, Callable, Dict, List, Mapping, MutableMapping, Optional, Sequence, Set, Tuple, Type, Union
from urllib.request import Request

# Public help / 16.5.8 source: API prefix is ``/~api`` (since OneDev 7.8.0).
API_PREFIX = "/~api"

# 16.5.8 VersionResource is ``GET /~api/version/server``. Public 17.x help
# documents ``GET /~api/server/version`` instead — probe records which works.
VERSION_PATH_16_5 = "/version/server"
VERSION_PATH_17 = "/server/version"

# Bound reads so error pages / huge payloads cannot exhaust memory.
MAX_RESPONSE_BYTES = 2 * 1024 * 1024
MAX_ERROR_BODY_BYTES = 4096

# Git object id (sha-1 or sha-256 hex).
_SHA_RE = re.compile(r"^[0-9a-fA-F]{40}([0-9a-fA-F]{24})?$")
_VERSION_RE = re.compile(r"^[0-9]+(\.[0-9]+){1,3}([.-][A-Za-z0-9._+-]+)?$")

# Allowlisted JSON object keys when reporting field shapes (no arbitrary keys).
_SHAPE_KEY_ALLOWLIST = frozenset(
    {
        "id",
        "number",
        "path",
        "name",
        "key",
        "status",
        "baseCommitHash",
        "headCommitHash",
        "targetHeadCommitHash",
        "mergeCommitHash",
        "mergeStrategy",
        "targetProjectId",
        "sourceProjectId",
        "targetBranch",
        "sourceBranch",
        "requestId",
        "userId",
        "date",
        "submitDate",
        "revisionCount",
        "commentCount",
        "workInProgress",
    }
)


@dataclass(frozen=True)
class OneDevCredentials:
    """HTTP Basic credentials: username + password or access token."""

    username: str
    token: str

    def __post_init__(self) -> None:
        if not self.username:
            raise ValueError("OneDev username must be non-empty")
        if not self.token:
            raise ValueError("OneDev token/password must be non-empty")

    def __repr__(self) -> str:
        return (
            f"OneDevCredentials(username={self.username!r}, "
            f"token={'***' if self.token else ''})"
        )


@dataclass(frozen=True)
class OneDevClientConfig:
    """Trusted connection settings (never taken from PR content)."""

    base_url: str
    credentials: OneDevCredentials
    timeout_s: float = 30.0
    verify_tls: bool = True
    ca_file: Optional[str] = None
    tls_security_level: Optional[int] = None
    allow_http: bool = False
    user_agent: str = "oar-onedev-client/0.1"
    max_response_bytes: int = MAX_RESPONSE_BYTES

    def __post_init__(self) -> None:
        if not self.base_url:
            raise ValueError("OneDev base_url must be non-empty")
        if not isinstance(self.timeout_s, (int, float)) or not math.isfinite(
            float(self.timeout_s)
        ) or float(self.timeout_s) <= 0:
            raise ValueError("timeout_s must be a finite positive number")
        if (
            not isinstance(self.max_response_bytes, int)
            or isinstance(self.max_response_bytes, bool)
            or self.max_response_bytes <= 0
        ):
            raise ValueError("max_response_bytes must be a positive int")
        validate_base_url(self.base_url, allow_http=self.allow_http)
        # Validate TLS combination early (independent of LLM TLS).
        from oar.http import TlsConfigError, validate_tls_settings

        try:
            object.__setattr__(
                self,
                "_tls",
                validate_tls_settings(
                    verify=self.verify_tls,
                    ca_file=self.ca_file,
                    security_level=self.tls_security_level,
                ),
            )
        except TlsConfigError as exc:
            raise ValueError("OneDev TLS settings invalid: {0}".format(exc)) from exc

    @property
    def tls(self):
        return self._tls


class OneDevError(Exception):
    """OneDev client failure with diagnostics (ADR-008)."""

    def __init__(
        self,
        message: str,
        *,
        stage: str,
        http_status: Optional[int] = None,
        method: Optional[str] = None,
        path: Optional[str] = None,
        request_url: Optional[str] = None,
        content_type: Optional[str] = None,
        query: Optional[str] = None,
        tls_verify: Optional[bool] = None,
        tls_ca_file: Optional[str] = None,
        tls_security_level: Optional[int] = None,
        cause: Optional[BaseException] = None,
    ) -> None:
        super().__init__(message)
        self.stage = stage
        self.http_status = http_status
        self.method = method
        self.path = path
        self.request_url = request_url
        self.content_type = content_type
        self.query = query
        self.tls_verify = tls_verify
        self.tls_ca_file = tls_ca_file
        self.tls_security_level = tls_security_level
        self.__cause__ = cause

    def public_dict(self) -> Dict[str, Any]:
        """Allowlisted diagnostics only (no bodies, hosts, or secrets)."""
        return {
            "error": self.__class__.__name__,
            "stage": self.stage,
            "http_status": self.http_status,
            "method": self.method,
            "path": self.path,
            "content_type": self.content_type,
            "cause_type": type(self.__cause__).__name__ if self.__cause__ else None,
        }

    def trusted_dict(
        self,
        *,
        secrets_list: Optional[Sequence[str]] = None,
    ) -> Dict[str, Any]:
        """Trusted local diagnostics: exact paths/URL shape, no secrets/bodies."""
        from oar.diagnostics import format_cause_summary, redact_known, trusted_text

        secrets = tuple(secrets_list or ())
        return {
            "error": self.__class__.__name__,
            "stage": self.stage,
            "message": trusted_text(str(self), secrets_list=secrets, limit=4000),
            "http_status": self.http_status,
            "method": self.method,
            "path": self.path,
            "request_url": redact_known(self.request_url or "", secrets_list=secrets),
            "content_type": self.content_type,
            "query": redact_known(self.query or "", secrets_list=secrets),
            "tls_verify": self.tls_verify,
            "tls_ca_file": self.tls_ca_file,
            "tls_security_level": self.tls_security_level,
            "cause_type": type(self.__cause__).__name__ if self.__cause__ else None,
            "cause_summary": format_cause_summary(
                self.__cause__, secrets_list=secrets
            ),
        }


class OneDevAuthError(OneDevError):
    """Authentication or authorization failure (HTTP 401/403)."""


class OneDevNotFoundError(OneDevError):
    """Resource not found or inaccessible (HTTP 404)."""


class OneDevTimeoutError(OneDevError):
    """Request timed out."""


class OneDevRedirectError(OneDevError):
    """HTTP redirect rejected (Authorization must not follow off-origin)."""


def redact_secrets(text: str, secrets: Sequence[str]) -> str:
    """Replace known secret substrings in diagnostic text."""
    redacted = text
    for secret in secrets:
        if secret:
            redacted = redacted.replace(secret, "***")
    return redacted


def validate_base_url(base_url: str, *, allow_http: bool = False) -> urllib.parse.ParseResult:
    """Require absolute http(s) URL; HTTPS by default (no silent downgrade)."""
    parsed = urllib.parse.urlparse(base_url.strip())
    if parsed.scheme not in ("https", "http"):
        raise ValueError("OneDev base_url must use https (or http only if allow_http)")
    if parsed.scheme == "http" and not allow_http:
        raise ValueError(
            "OneDev base_url must be https; pass allow_http=True only for "
            "explicit local/lab testing (no silent TLS downgrade)"
        )
    if not parsed.netloc:
        raise ValueError("OneDev base_url must include a host")
    if parsed.username or parsed.password:
        raise ValueError("OneDev base_url must not embed credentials")
    return parsed


def _normalize_base_url(base_url: str) -> str:
    return base_url.rstrip("/")


def _join_api(base_url: str, path: str) -> str:
    if not path.startswith("/"):
        path = "/" + path
    return _normalize_base_url(base_url) + API_PREFIX + path


def is_git_sha(value: Any) -> bool:
    return isinstance(value, str) and bool(_SHA_RE.fullmatch(value))


def is_version_string(value: Any) -> bool:
    return isinstance(value, str) and bool(_VERSION_RE.fullmatch(value.strip()))


def _looks_like_html(text: str) -> bool:
    stripped = text.lstrip().lower()
    return stripped.startswith("<!doctype") or stripped.startswith("<html") or (
        stripped.startswith("<") and "</" in stripped[:200]
    )


def parse_server_version_payload(
    text: str,
    *,
    stage: str = "onedev_server_version",
    method: str = "GET",
    path: str = VERSION_PATH_16_5,
    http_status: Optional[int] = None,
    content_type: Optional[str] = None,
) -> str:
    """Parse a version-endpoint body: bare text or JSON string only.

    Rejects HTML, empty payloads, malformed text, and unexpected JSON types.
    Non-version APIs must keep the strict JSON path in ``request()``.
    """
    if not isinstance(text, str):
        raise OneDevError(
            "Unexpected or malformed server version payload",
            stage=stage,
            http_status=http_status,
            method=method,
            path=path,
            content_type=content_type,
        )
    stripped = text.strip()
    if not stripped:
        raise OneDevError(
            "Empty version response",
            stage=stage,
            http_status=http_status,
            method=method,
            path=path,
            content_type=content_type,
        )
    if _looks_like_html(stripped):
        raise OneDevError(
            "Version response looked like HTML, not a version string",
            stage=stage,
            http_status=http_status,
            method=method,
            path=path,
            content_type=content_type,
        )

    first = stripped[:1]
    if first in "\"{[":
        try:
            value = json.loads(stripped)
        except json.JSONDecodeError as exc:
            raise OneDevError(
                "Version response was not valid JSON or bare version text",
                stage=stage,
                http_status=http_status,
                method=method,
                path=path,
                content_type=content_type,
                cause=exc,
            ) from exc
        if isinstance(value, str) and is_version_string(value):
            return str(value).strip()
        raise OneDevError(
            "Unexpected or malformed server version payload",
            stage=stage,
            http_status=http_status,
            method=method,
            path=path,
            content_type=content_type,
        )

    # Bare version text (OneDev 16.5.8 VersionResource may return plain text).
    if is_version_string(stripped) and "\n" not in stripped and "\r" not in stripped:
        return stripped.strip()
    raise OneDevError(
        "Unexpected or malformed server version payload",
        stage=stage,
        http_status=http_status,
        method=method,
        path=path,
        content_type=content_type,
    )


def is_target_onedev_version(value: Any) -> bool:
    """True when *value* is a parseable 16.5.x version (goal family 16.5.8).

    Compared locally from the response payload; never rely on which version
    endpoint path succeeded.
    """
    if not is_version_string(value):
        return False
    parts = str(value).strip().split(".")
    return len(parts) >= 2 and parts[0] == "16" and parts[1] == "5"


def parse_onedev_version_tuple(value: Any) -> Optional[Tuple[int, int, int]]:
    """Parse a OneDev version into ``(major, minor, patch)`` or ``None``."""
    if not is_version_string(value):
        return None
    text = str(value).strip()
    core = text.split("-", 1)[0]
    parts = core.split(".")
    nums = []  # type: List[int]
    for part in parts[:3]:
        if not part.isdigit():
            return None
        nums.append(int(part))
    while len(nums) < 3:
        nums.append(0)
    return (nums[0], nums[1], nums[2])


def version_has_code_comment_crud_source(value: Any) -> bool:
    """True when tagged-source evidence places Code Comment CRUD at 16.8.0+.

    This is a local version-family check from upstream tags. It is **not** a
    verified live host contract.
    """
    parsed = parse_onedev_version_tuple(value)
    if parsed is None:
        return False
    return parsed >= (16, 8, 0)


def require_int_id(value: Any, *, stage: str, path: str, field: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        if isinstance(value, str) and value.isdigit():
            return int(value)
        raise OneDevError(
            f"Malformed {field}: expected int id",
            stage=stage,
            path=path,
        )
    if value < 0:
        raise OneDevError(
            f"Malformed {field}: negative id",
            stage=stage,
            path=path,
        )
    return value


def _read_bounded(stream: Any, limit: int) -> bytes:
    chunks: List[bytes] = []
    total = 0
    while True:
        chunk = stream.read(min(65536, limit - total + 1))
        if not chunk:
            break
        total += len(chunk)
        if total > limit:
            raise OneDevError(
                f"Response exceeded {limit} bytes",
                stage="onedev_http_read",
            )
        chunks.append(chunk)
    return b"".join(chunks)


def _response_content_type(response: Any) -> Optional[str]:
    """Best-effort Content-Type from a response or HTTPError."""
    headers = getattr(response, "headers", None)
    if headers is None:
        headers = getattr(response, "hdrs", None)
    if headers is None:
        return None
    getter = getattr(headers, "get", None)
    if not callable(getter):
        return None
    value = getter("Content-Type")
    if value is None:
        value = getter("content-type")
    if value is None:
        return None
    text = str(value).strip()
    return text or None


def format_onedev_diagnostic(
    exc: BaseException,
    *,
    secrets_list: Optional[Sequence[str]] = None,
    debug: bool = False,
) -> str:
    """Concise trusted local OneDev diagnostic lines (redacted).

    Normal output: method/path/status/content-type/TLS/error/cause summary.
    ``debug=True`` appends a full redacted traceback chain.
    """
    from oar.diagnostics import (
        format_cause_chain,
        format_cause_summary,
        redact_known,
        trusted_text,
    )

    secrets = tuple(secrets_list or ())
    lines: List[str] = []
    if isinstance(exc, OneDevError):
        trusted = exc.trusted_dict(secrets_list=secrets)
        lines.append(
            "onedev_error: {0} stage={1}".format(
                trusted.get("error"), trusted.get("stage")
            )
        )
        if trusted.get("method") or trusted.get("path"):
            lines.append(
                "request: {0} {1}".format(
                    trusted.get("method") or "?",
                    trusted.get("path") or "?",
                )
            )
        if trusted.get("request_url"):
            lines.append("url: {0}".format(trusted["request_url"]))
        if trusted.get("query"):
            lines.append("query: {0}".format(trusted["query"]))
        if trusted.get("http_status") is not None:
            lines.append("http_status: {0}".format(trusted["http_status"]))
        if trusted.get("content_type"):
            lines.append("content_type: {0}".format(trusted["content_type"]))
        tls_bits = []
        if trusted.get("tls_verify") is not None:
            tls_bits.append("verify={0}".format(trusted["tls_verify"]))
        if trusted.get("tls_ca_file"):
            tls_bits.append("ca_file={0}".format(trusted["tls_ca_file"]))
        if trusted.get("tls_security_level") is not None:
            tls_bits.append(
                "security_level={0}".format(trusted["tls_security_level"])
            )
        if tls_bits:
            lines.append("tls: {0}".format(" ".join(tls_bits)))
        lines.append("message: {0}".format(trusted.get("message") or ""))
        if trusted.get("cause_summary"):
            lines.append("cause: {0}".format(trusted["cause_summary"]))
    else:
        lines.append(
            "error: {0}".format(
                trusted_text(
                    "{0}: {1}".format(type(exc).__name__, exc),
                    secrets_list=secrets,
                    limit=4000,
                )
            )
        )
        summary = format_cause_summary(exc.__cause__, secrets_list=secrets)
        if summary:
            lines.append("cause: {0}".format(summary))
    if debug:
        chain = format_cause_chain(
            exc, secrets_list=secrets
        )
        if chain:
            lines.append("traceback:")
            lines.append(chain)
    # Final safety pass — never emit Authorization / Basic blobs.
    joined = "\n".join(lines)
    return redact_known(joined, secrets_list=secrets)


UrlOpener = Callable[[Request, Optional[float]], Any]


def _default_opener(verify_tls: bool = True, tls=None) -> UrlOpener:
    """Build an opener with an independent OneDev SSL context (OAR-29)."""
    from oar.http import TlsSettings, build_opener, validate_tls_settings

    if tls is None:
        tls = validate_tls_settings(verify=verify_tls)
    elif not isinstance(tls, TlsSettings):
        raise TypeError("tls must be a TlsSettings instance")
    return build_opener(tls)


class OneDevClient:
    """Minimal OneDev REST client for probe and later review orchestration."""

    def __init__(
        self,
        config: OneDevClientConfig,
        *,
        opener: Optional[UrlOpener] = None,
    ) -> None:
        self._config = config
        self._opener = opener or _default_opener(
            verify_tls=config.verify_tls, tls=config.tls
        )
        from oar.diagnostics import expand_credential_secrets

        self._secrets = expand_credential_secrets(
            username=config.credentials.username,
            token=config.credentials.token,
        )

    @property
    def config(self) -> OneDevClientConfig:
        return self._config

    def _auth_header(self) -> str:
        raw = f"{self._config.credentials.username}:{self._config.credentials.token}"
        encoded = base64.b64encode(raw.encode("utf-8")).decode("ascii")
        return f"Basic {encoded}"

    def _diag_fields(
        self,
        *,
        method: str,
        path: str,
        request_url: str,
        query_value: Optional[str] = None,
        http_status: Optional[int] = None,
        content_type: Optional[str] = None,
        cause: Optional[BaseException] = None,
    ) -> Dict[str, Any]:
        """Common trusted diagnostic fields for OneDev errors."""
        return {
            "http_status": http_status,
            "method": method.upper(),
            "path": path,
            "request_url": request_url,
            "content_type": content_type,
            "query": query_value,
            "tls_verify": self._config.verify_tls,
            "tls_ca_file": self._config.ca_file,
            "tls_security_level": self._config.tls_security_level,
            "cause": cause,
        }

    def request(
        self,
        method: str,
        path: str,
        *,
        query: Optional[Mapping[str, Union[str, int]]] = None,
        body: Optional[Any] = None,
        expect_json: bool = True,
        expect_version: bool = False,
        allow_empty: bool = False,
        stage: str = "onedev_http",
    ) -> Any:
        """Perform an authenticated request under ``/~api``.

        ``path`` is API-relative (for example ``/pulls/1``), not a full URL.
        Redirects are rejected. Error bodies are never copied into messages.

        Default ``expect_json=True`` keeps a strict JSON contract. Version
        endpoints may pass ``expect_version=True`` to accept bare version
        text or a JSON string (see ``parse_server_version_payload``).
        """
        url = _join_api(self._config.base_url, path)
        query_value = None  # type: Optional[str]
        if query:
            pairs = [(str(k), str(v)) for k, v in query.items() if v is not None]
            # Preserve the logical query string for trusted diagnostics.
            if "query" in query and query["query"] is not None:
                query_value = str(query["query"])
            url = url + "?" + urllib.parse.urlencode(pairs, doseq=True)

        headers: MutableMapping[str, str] = {
            "Accept": "application/json",
            "User-Agent": self._config.user_agent,
            "Authorization": self._auth_header(),
        }
        data: Optional[bytes] = None
        if body is not None:
            data = json.dumps(body).encode("utf-8")
            headers["Content-Type"] = "application/json"

        request = Request(url, data=data, headers=headers, method=method.upper())
        content_type = None  # type: Optional[str]
        status = None  # type: Optional[int]
        try:
            with self._opener(request, self._config.timeout_s) as response:
                status = getattr(response, "status", None) or response.getcode()
                content_type = _response_content_type(response)
                if status in (301, 302, 303, 307, 308):
                    raise OneDevRedirectError(
                        f"OneDev redirect rejected for {method.upper()} {path}",
                        stage=stage,
                        **self._diag_fields(
                            method=method,
                            path=path,
                            request_url=url,
                            query_value=query_value,
                            http_status=int(status),
                            content_type=content_type,
                        ),
                    )
                raw = _read_bounded(response, self._config.max_response_bytes)
        except OneDevError:
            raise
        except urllib.error.HTTPError as exc:
            err_ct = _response_content_type(exc)
            # Drain/bound error body then discard — never embed in diagnostics.
            try:
                try:
                    _read_bounded(exc, MAX_ERROR_BODY_BYTES)
                except OneDevError:
                    pass
                except Exception:  # noqa: BLE001
                    pass
            finally:
                try:
                    exc.close()
                except Exception:  # noqa: BLE001
                    pass
            diag = self._diag_fields(
                method=method,
                path=path,
                request_url=url,
                query_value=query_value,
                http_status=exc.code,
                content_type=err_ct,
                cause=exc,
            )
            if exc.code in (301, 302, 303, 307, 308):
                raise OneDevRedirectError(
                    f"OneDev redirect rejected for {method.upper()} {path}",
                    stage=stage,
                    **diag,
                ) from exc
            message = f"OneDev HTTP {exc.code} for {method.upper()} {path}"
            if exc.code in (401, 403):
                raise OneDevAuthError(message, stage=stage, **diag) from exc
            if exc.code == 404:
                raise OneDevNotFoundError(message, stage=stage, **diag) from exc
            raise OneDevError(message, stage=stage, **diag) from exc
        except TimeoutError as exc:
            raise OneDevTimeoutError(
                f"OneDev request timed out for {method.upper()} {path}",
                stage=stage,
                **self._diag_fields(
                    method=method,
                    path=path,
                    request_url=url,
                    query_value=query_value,
                    cause=exc,
                ),
            ) from exc
        except urllib.error.URLError as exc:
            reason = exc.reason
            diag = self._diag_fields(
                method=method,
                path=path,
                request_url=url,
                query_value=query_value,
                cause=exc,
            )
            if isinstance(reason, TimeoutError) or (
                isinstance(reason, OSError) and "timed out" in str(reason).lower()
            ):
                raise OneDevTimeoutError(
                    f"OneDev request timed out for {method.upper()} {path}",
                    stage=stage,
                    **diag,
                ) from exc
            raise OneDevError(
                f"OneDev transport error for {method.upper()} {path}",
                stage=stage,
                **diag,
            ) from exc
        except (http.client.HTTPException, OSError) as exc:
            raise OneDevError(
                f"OneDev HTTP/OS error for {method.upper()} {path}",
                stage=stage,
                **self._diag_fields(
                    method=method,
                    path=path,
                    request_url=url,
                    query_value=query_value,
                    cause=exc,
                ),
            ) from exc

        status_i = int(status) if status is not None else None

        if expect_version:
            if not raw:
                raise OneDevError(
                    "Empty version response",
                    stage=stage,
                    **self._diag_fields(
                        method=method,
                        path=path,
                        request_url=url,
                        query_value=query_value,
                        http_status=status_i,
                        content_type=content_type,
                    ),
                )
            try:
                text = raw.decode("utf-8")
            except UnicodeDecodeError as exc:
                raise OneDevError(
                    "OneDev version response was not UTF-8",
                    stage=stage,
                    **self._diag_fields(
                        method=method,
                        path=path,
                        request_url=url,
                        query_value=query_value,
                        http_status=status_i,
                        content_type=content_type,
                        cause=exc,
                    ),
                ) from exc
            try:
                return parse_server_version_payload(
                    text,
                    stage=stage,
                    method=method.upper(),
                    path=path,
                    http_status=status_i,
                    content_type=content_type,
                )
            except OneDevError as exc:
                # Attach transport diagnostics while preserving parse message.
                if exc.request_url is None:
                    exc.request_url = url
                if exc.query is None:
                    exc.query = query_value
                if exc.tls_verify is None:
                    exc.tls_verify = self._config.verify_tls
                if exc.tls_ca_file is None:
                    exc.tls_ca_file = self._config.ca_file
                if exc.tls_security_level is None:
                    exc.tls_security_level = self._config.tls_security_level
                raise

        if not expect_json:
            return raw.decode("utf-8", errors="replace")

        if not raw:
            if allow_empty:
                return None
            raise OneDevError(
                f"Empty JSON response for {method.upper()} {path}",
                stage=stage,
                **self._diag_fields(
                    method=method,
                    path=path,
                    request_url=url,
                    query_value=query_value,
                    http_status=status_i,
                    content_type=content_type,
                ),
            )

        try:
            text = raw.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise OneDevError(
                f"OneDev response was not UTF-8 for {method.upper()} {path}",
                stage=stage,
                **self._diag_fields(
                    method=method,
                    path=path,
                    request_url=url,
                    query_value=query_value,
                    http_status=status_i,
                    content_type=content_type,
                    cause=exc,
                ),
            ) from exc

        stripped = text.lstrip()
        if stripped[:1] not in "{[\"0123456789-tfn":
            # Reject HTML/plain-text error pages posing as JSON.
            raise OneDevError(
                f"OneDev response was not JSON for {method.upper()} {path}",
                stage=stage,
                **self._diag_fields(
                    method=method,
                    path=path,
                    request_url=url,
                    query_value=query_value,
                    http_status=status_i,
                    content_type=content_type,
                ),
            )
        try:
            return json.loads(text)
        except json.JSONDecodeError as exc:
            raise OneDevError(
                f"OneDev response was not valid JSON for {method.upper()} {path}",
                stage=stage,
                **self._diag_fields(
                    method=method,
                    path=path,
                    request_url=url,
                    query_value=query_value,
                    http_status=status_i,
                    content_type=content_type,
                    cause=exc,
                ),
            ) from exc

    # --- Server -----------------------------------------------------------

    def get_server_version(self) -> str:
        """Return server version string (16.5.8 path).

        Accepts bare version text and JSON string payloads only.
        """
        return self.request(
            "GET",
            VERSION_PATH_16_5,
            expect_version=True,
            stage="onedev_server_version",
        )

    def read_server_version(self) -> str:
        """Read a parseable server version from known version endpoints.

        Tries the 16.5.8 path, then the 17.x help path. Does not claim a
        live contract. Raises the last OneDevError if neither path works.
        """
        last_error = None  # type: Optional[OneDevError]
        for path in (VERSION_PATH_16_5, VERSION_PATH_17):
            try:
                value = self.request(
                    "GET",
                    path,
                    expect_version=True,
                    stage="onedev_server_version",
                )
            except OneDevError as exc:
                last_error = exc
                continue
            if is_version_string(value):
                return str(value).strip()
        if last_error is not None:
            raise last_error
        raise OneDevError(
            "Unable to read a parseable OneDev server version",
            stage="onedev_server_version",
        )

    def probe_version_endpoints(self) -> Dict[str, Any]:
        """Try 16.5.8 and 17.x version paths; record allowlisted outcomes.

        ``matches_target`` compares the actual returned version string to the
        16.5.x goal family locally. Raw version values are never included.
        """
        results: Dict[str, Any] = {}
        for label, path in (
            ("16.5.x", VERSION_PATH_16_5),
            ("17.x", VERSION_PATH_17),
        ):
            try:
                value = self.request(
                    "GET",
                    path,
                    expect_version=True,
                    stage="onedev_version_probe",
                )
                ok = is_version_string(value)
                matches_target = is_target_onedev_version(value)
                results[label] = {
                    "path": path,
                    "ok": ok,
                    "http_status": 200,
                    "value_type": type(value).__name__,
                    "version_shape_ok": ok,
                    "matches_target": matches_target,
                }
                if not ok:
                    results[label]["error"] = "OneDevError"
                    results[label]["stage"] = "onedev_version_probe"
            except OneDevError as exc:
                results[label] = {
                    "path": path,
                    "ok": False,
                    "matches_target": False,
                    **exc.public_dict(),
                }
        return results

    # --- Projects ---------------------------------------------------------

    def get_project_id(self, project_path: str) -> int:
        encoded = urllib.parse.quote(project_path, safe="/")
        path = f"/projects/ids/{encoded}"
        value = self.request("GET", path, stage="onedev_project_id")
        return require_int_id(
            value, stage="onedev_project_id", path="/projects/ids/{path}", field="project_id"
        )

    def get_project(self, project_id: int) -> Dict[str, Any]:
        path = f"/projects/{project_id}"
        value = self.request("GET", path, stage="onedev_project")
        if not isinstance(value, dict):
            raise OneDevError(
                "Unexpected project payload",
                stage="onedev_project",
                path="/projects/{projectId}",
            )
        require_int_id(
            value.get("id"),
            stage="onedev_project",
            path="/projects/{projectId}",
            field="id",
        )
        return value

    # --- Pull requests ----------------------------------------------------

    def query_pull_requests(
        self,
        query: str,
        *,
        offset: int = 0,
        count: int = 100,
    ) -> List[Dict[str, Any]]:
        value = self.request(
            "GET",
            "/pulls",
            query={"query": query, "offset": offset, "count": count},
            stage="onedev_pr_query",
        )
        if not isinstance(value, list):
            raise OneDevError(
                "Unexpected pull request query payload",
                stage="onedev_pr_query",
                path="/pulls",
            )
        rows: List[Dict[str, Any]] = []
        for item in value:
            if not isinstance(item, dict):
                raise OneDevError(
                    "Malformed pull request row",
                    stage="onedev_pr_query",
                    path="/pulls",
                )
            rows.append(item)
        return rows

    def find_pull_request_by_number(
        self,
        project_path: str,
        number: int,
        *,
        expected_project_id: Optional[int] = None,
    ) -> Dict[str, Any]:
        """Resolve UI PR number to internal id via direct PR reference query.

        OneDev 16.5.8 accepts ``group/project#123`` (not
        ``"Number" is "…"``). CLI input remains the UI number; callers must
        use the resolved internal ``id`` for ``/pulls/{id}`` paths — never
        substitute the UI number. No automatic fallback or retries.
        """
        if not isinstance(project_path, str) or not project_path.strip():
            raise OneDevError(
                "project_path must be a non-empty string",
                stage="onedev_pr_resolve",
                path="/pulls",
            )
        if (
            isinstance(number, bool)
            or not isinstance(number, int)
            or number < 0
        ):
            raise OneDevError(
                "PR number must be a non-negative integer",
                stage="onedev_pr_resolve",
                path="/pulls",
            )
        # Direct PR reference syntax (operator-verified on 16.5.8).
        query = "{0}#{1}".format(project_path.strip(), number)
        try:
            rows = self.query_pull_requests(query, offset=0, count=10)
        except OneDevError as exc:
            if exc.query is None:
                exc.query = query
            if exc.stage == "onedev_pr_query":
                # Preserve server stage/status; annotate resolve intent.
                exc.stage = "onedev_pr_resolve"
            raise
        if not rows:
            raise OneDevNotFoundError(
                "No pull request matched {0}".format(query),
                stage="onedev_pr_resolve",
                http_status=404,
                method="GET",
                path="/pulls",
                query=query,
                tls_verify=self._config.verify_tls,
                tls_ca_file=self._config.ca_file,
                tls_security_level=self._config.tls_security_level,
            )
        if len(rows) > 1:
            raise OneDevError(
                "Ambiguous pull request query for {0}".format(query),
                stage="onedev_pr_resolve",
                path="/pulls",
                query=query,
                tls_verify=self._config.verify_tls,
                tls_ca_file=self._config.ca_file,
                tls_security_level=self._config.tls_security_level,
            )
        row = rows[0]
        request_id = require_int_id(
            row.get("id"),
            stage="onedev_pr_resolve",
            path="/pulls",
            field="id",
        )
        row_number = require_int_id(
            row.get("number"),
            stage="onedev_pr_resolve",
            path="/pulls",
            field="number",
        )
        if row_number != number:
            raise OneDevError(
                "Pull request number mismatch after resolve",
                stage="onedev_pr_resolve",
                path="/pulls",
                query=query,
            )
        if expected_project_id is not None:
            target_project_id = require_int_id(
                row.get("targetProjectId"),
                stage="onedev_pr_resolve",
                path="/pulls",
                field="targetProjectId",
            )
            if target_project_id != expected_project_id:
                raise OneDevError(
                    "Pull request target project mismatch after resolve",
                    stage="onedev_pr_resolve",
                    path="/pulls",
                    query=query,
                )
        # Ensure callers always see normalized internal id (≠ UI number).
        row = dict(row)
        row["id"] = request_id
        row["number"] = row_number
        return row

    def get_pull_request(self, request_id: int) -> Dict[str, Any]:
        value = self.request(
            "GET", f"/pulls/{request_id}", stage="onedev_pr_get"
        )
        if not isinstance(value, dict):
            raise OneDevError(
                "Unexpected pull request payload",
                stage="onedev_pr_get",
                path="/pulls/{requestId}",
            )
        got_id = require_int_id(
            value.get("id"),
            stage="onedev_pr_get",
            path="/pulls/{requestId}",
            field="id",
        )
        if got_id != request_id:
            raise OneDevError(
                "Pull request id mismatch",
                stage="onedev_pr_get",
                path="/pulls/{requestId}",
            )
        return value

    def get_pull_request_updates(self, request_id: int) -> List[Dict[str, Any]]:
        value = self.request(
            "GET", f"/pulls/{request_id}/updates", stage="onedev_pr_updates"
        )
        if not isinstance(value, list):
            raise OneDevError(
                "Unexpected pull request updates payload",
                stage="onedev_pr_updates",
                path="/pulls/{requestId}/updates",
            )
        rows: List[Dict[str, Any]] = []
        for item in value:
            if not isinstance(item, dict):
                raise OneDevError(
                    "Malformed pull request update row",
                    stage="onedev_pr_updates",
                    path="/pulls/{requestId}/updates",
                )
            rows.append(item)
        return rows

    def get_merge_preview(self, request_id: int) -> Optional[Dict[str, Any]]:
        value = self.request(
            "GET",
            f"/pulls/{request_id}/merge-preview",
            stage="onedev_pr_merge_preview",
            allow_empty=True,
        )
        if value is None:
            return None
        if not isinstance(value, dict):
            raise OneDevError(
                "Unexpected merge preview payload",
                stage="onedev_pr_merge_preview",
                path="/pulls/{requestId}/merge-preview",
            )
        return value

    def get_pull_request_comments(self, request_id: int) -> List[Dict[str, Any]]:
        value = self.request(
            "GET", f"/pulls/{request_id}/comments", stage="onedev_pr_comments"
        )
        if not isinstance(value, list):
            raise OneDevError(
                "Unexpected comments payload",
                stage="onedev_pr_comments",
                path="/pulls/{requestId}/comments",
            )
        rows: List[Dict[str, Any]] = []
        for item in value:
            if not isinstance(item, dict):
                raise OneDevError(
                    "Malformed comment row",
                    stage="onedev_pr_comments",
                    path="/pulls/{requestId}/comments",
                )
            rows.append(item)
        return rows

    def get_pull_request_comments_page(
        self,
        request_id: int,
        *,
        offset: int = 0,
        count: int = 100,
    ) -> List[Dict[str, Any]]:
        """One bounded page of PR comments for feedback sync (#81).

        Uses ``offset``/``count`` query parameters, mirroring the PR
        query endpoint. This pagination/author contract is provisional
        until a human probe verifies it on the actual 16.5.8 host and
        trusted config records the verified contract; the collector
        validates every row and fails closed on a non-advancing page.
        """
        if (
            isinstance(request_id, bool)
            or not isinstance(request_id, int)
            or request_id <= 0
            or isinstance(offset, bool)
            or not isinstance(offset, int)
            or offset < 0
            or isinstance(count, bool)
            or not isinstance(count, int)
            or count < 1
            or count > 1000
        ):
            raise OneDevError(
                "Malformed comment page request",
                stage="onedev_pr_comments_page",
                path="/pulls/{requestId}/comments",
            )
        value = self.request(
            "GET",
            "/pulls/{0}/comments".format(request_id),
            query={"offset": offset, "count": count},
            stage="onedev_pr_comments_page",
        )
        if not isinstance(value, list):
            raise OneDevError(
                "Unexpected comments payload",
                stage="onedev_pr_comments_page",
                path="/pulls/{requestId}/comments",
            )
        rows = []  # type: List[Dict[str, Any]]
        for item in value:
            if not isinstance(item, dict):
                raise OneDevError(
                    "Malformed comment row",
                    stage="onedev_pr_comments_page",
                    path="/pulls/{requestId}/comments",
                )
            rows.append(item)
        return rows

    def get_fixed_issue_ids(self, request_id: int) -> List[int]:
        value = self.request(
            "GET",
            f"/pulls/{request_id}/fixed-issue-ids",
            stage="onedev_pr_fixed_issues",
        )
        if not isinstance(value, list):
            raise OneDevError(
                "Unexpected fixed-issue-ids payload",
                stage="onedev_pr_fixed_issues",
                path="/pulls/{requestId}/fixed-issue-ids",
            )
        return [
            require_int_id(
                x,
                stage="onedev_pr_fixed_issues",
                path="/pulls/{requestId}/fixed-issue-ids",
                field="issue_id",
            )
            for x in value
        ]

    def get_authenticated_user_id(self) -> int:
        """Resolve the authenticated account id via ``GET /users/me``.

        OneDev 16.5.8 comment create requires a positive ``userId``. Call
        this only on an explicit publish path (never dry-run). Fail closed
        when the payload is missing or the id is not a positive integer.
        """
        value = self.request("GET", "/users/me", stage="onedev_users_me")
        if not isinstance(value, dict):
            raise OneDevError(
                "Unexpected /users/me payload",
                stage="onedev_users_me",
                path="/users/me",
            )
        user_id = require_int_id(
            value.get("id"),
            stage="onedev_users_me",
            path="/users/me",
            field="id",
        )
        if user_id <= 0:
            raise OneDevError(
                "Malformed id: expected positive int id",
                stage="onedev_users_me",
                path="/users/me",
            )
        return user_id

    def create_pull_request_comment(
        self,
        request_id: int,
        content: str,
        *,
        user_id: int,
    ) -> int:
        """Create a PR comment; returns new comment id.

        OneDev 16.5.8 requires ``requestId``, ``userId``, and ``content``.
        ``user_id`` must be a positive integer from
        :meth:`get_authenticated_user_id` (or an equivalent verified
        identity); never invent or cache it across runs.
        """
        if (
            isinstance(user_id, bool)
            or not isinstance(user_id, int)
            or user_id <= 0
        ):
            raise OneDevError(
                "Malformed userId: expected positive int id",
                stage="onedev_pr_comment_create",
                path="/pull-request-comments",
            )
        body: Dict[str, Any] = {
            "requestId": request_id,
            "userId": user_id,
            "content": content,
        }
        value = self.request(
            "POST",
            "/pull-request-comments",
            body=body,
            stage="onedev_pr_comment_create",
        )
        return require_int_id(
            value,
            stage="onedev_pr_comment_create",
            path="/pull-request-comments",
            field="comment_id",
        )

    def update_pull_request_comment(self, comment_id: int, content: str) -> None:
        """Update comment content (16.5.8: POST body is a JSON string)."""
        value = self.request(
            "POST",
            f"/pull-request-comments/{comment_id}",
            body=content,
            stage="onedev_pr_comment_update",
            allow_empty=True,
        )
        # 16.5.8 documents no response body; reject unexpected payloads.
        if value is not None:
            raise OneDevError(
                "Unexpected update-comment payload",
                stage="onedev_pr_comment_update",
                path="/pull-request-comments/{commentId}",
            )

    def get_pull_request_code_comments(self, request_id: int) -> List[Dict[str, Any]]:
        """List PR code comments using the tagged 16.8.0 REST path.

        ``GET /pulls/{requestId}/code-comments``. Not present on tagged
        16.5.8. Live support is unverified until a human probe.
        """
        if (
            isinstance(request_id, bool)
            or not isinstance(request_id, int)
            or request_id <= 0
        ):
            raise OneDevError(
                "Malformed requestId: expected positive int id",
                stage="onedev_pr_code_comments",
                path="/pulls/{requestId}/code-comments",
            )
        value = self.request(
            "GET",
            "/pulls/{0}/code-comments".format(request_id),
            stage="onedev_pr_code_comments",
        )
        if not isinstance(value, list):
            raise OneDevError(
                "Unexpected code comments payload",
                stage="onedev_pr_code_comments",
                path="/pulls/{requestId}/code-comments",
            )
        rows = []  # type: List[Dict[str, Any]]
        for item in value:
            if not isinstance(item, dict):
                raise OneDevError(
                    "Malformed code comment row",
                    stage="onedev_pr_code_comments",
                    path="/pulls/{requestId}/code-comments",
                )
            rows.append(item)
        return rows

    def create_code_comment(
        self,
        *,
        project_id: int,
        content: str,
        commit_hash: str,
        path: str,
        from_row: int,
        to_row: int,
        old_commit_hash: str,
        new_commit_hash: str,
        pull_request_id: int,
        from_column: int = 0,
        to_column: int = -1,
        tab_width: int = 1,
    ) -> int:
        """Create a code comment using the tagged 16.8.0 REST contract.

        ``POST /code-comments`` with ``projectId``, ``content``, ``mark`` and
        ``compareContext``. The authenticated session supplies the user;
        this body does not include ``userId``. Live receipts and UI
        placement remain unverified until a human probe.
        """
        if (
            isinstance(project_id, bool)
            or not isinstance(project_id, int)
            or project_id <= 0
        ):
            raise OneDevError(
                "Malformed projectId: expected positive int id",
                stage="onedev_code_comment_create",
                path="/code-comments",
            )
        if (
            isinstance(pull_request_id, bool)
            or not isinstance(pull_request_id, int)
            or pull_request_id <= 0
        ):
            raise OneDevError(
                "Malformed pullRequestId: expected positive int id",
                stage="onedev_code_comment_create",
                path="/code-comments",
            )
        if not isinstance(content, str) or not content.strip():
            raise OneDevError(
                "Code comment content must be non-empty text",
                stage="onedev_code_comment_create",
                path="/code-comments",
            )
        if not is_git_sha(commit_hash) or not is_git_sha(new_commit_hash):
            raise OneDevError(
                "Code comment commits must be full hashes",
                stage="onedev_code_comment_create",
                path="/code-comments",
            )
        if not (
            is_git_sha(old_commit_hash)
            or old_commit_hash == ("0" * 40)
        ):
            raise OneDevError(
                "compareContext.oldCommitHash must be a full hash",
                stage="onedev_code_comment_create",
                path="/code-comments",
            )
        if not isinstance(path, str) or not path or path.startswith("/") or ".." in path.split("/"):
            raise OneDevError(
                "Code comment path must be a repository-relative path",
                stage="onedev_code_comment_create",
                path="/code-comments",
            )
        for name, number in (
            ("from_row", from_row),
            ("to_row", to_row),
            ("from_column", from_column),
            ("to_column", to_column),
            ("tab_width", tab_width),
        ):
            if isinstance(number, bool) or not isinstance(number, int):
                raise OneDevError(
                    "Malformed {0}: expected int".format(name),
                    stage="onedev_code_comment_create",
                    path="/code-comments",
                )
        if from_row < 0 or to_row < from_row or tab_width <= 0:
            raise OneDevError(
                "Code comment range is invalid",
                stage="onedev_code_comment_create",
                path="/code-comments",
            )
        body = {
            "projectId": project_id,
            "content": content,
            "mark": {
                "commitHash": commit_hash,
                "path": path,
                "range": {
                    "fromRow": from_row,
                    "fromColumn": from_column,
                    "toRow": to_row,
                    "toColumn": to_column,
                    "tabWidth": tab_width,
                },
            },
            "compareContext": {
                "oldCommitHash": old_commit_hash,
                "newCommitHash": new_commit_hash,
                "pullRequestId": pull_request_id,
            },
        }
        value = self.request(
            "POST",
            "/code-comments",
            body=body,
            stage="onedev_code_comment_create",
        )
        return require_int_id(
            value,
            stage="onedev_code_comment_create",
            path="/code-comments",
            field="comment_id",
        )

    def get_code_comment(self, comment_id: int) -> Dict[str, Any]:
        """Read one code comment by id (16.5.8 GET; also present on 16.8.0)."""
        if (
            isinstance(comment_id, bool)
            or not isinstance(comment_id, int)
            or comment_id <= 0
        ):
            raise OneDevError(
                "Malformed commentId: expected positive int id",
                stage="onedev_code_comment_get",
                path="/code-comments/{commentId}",
            )
        value = self.request(
            "GET",
            "/code-comments/{0}".format(comment_id),
            stage="onedev_code_comment_get",
        )
        if not isinstance(value, dict):
            raise OneDevError(
                "Unexpected code comment payload",
                stage="onedev_code_comment_get",
                path="/code-comments/{commentId}",
            )
        got = require_int_id(
            value.get("id"),
            stage="onedev_code_comment_get",
            path="/code-comments/{commentId}",
            field="id",
        )
        if got != comment_id:
            raise OneDevError(
                "Code comment id mismatch",
                stage="onedev_code_comment_get",
                path="/code-comments/{commentId}",
            )
        return value

    def get_pull_request_comment(self, comment_id: int) -> Dict[str, Any]:
        value = self.request(
            "GET",
            f"/pull-request-comments/{comment_id}",
            stage="onedev_pr_comment_get",
        )
        if not isinstance(value, dict):
            raise OneDevError(
                "Unexpected comment payload",
                stage="onedev_pr_comment_get",
                path="/pull-request-comments/{commentId}",
            )
        got = require_int_id(
            value.get("id"),
            stage="onedev_pr_comment_get",
            path="/pull-request-comments/{commentId}",
            field="id",
        )
        if got != comment_id:
            raise OneDevError(
                "Comment id mismatch",
                stage="onedev_pr_comment_get",
                path="/pull-request-comments/{commentId}",
            )
        return value

    # --- Issues (linked / fixed) ------------------------------------------

    def get_issue(self, issue_id: int) -> Dict[str, Any]:
        value = self.request("GET", f"/issues/{issue_id}", stage="onedev_issue")
        if not isinstance(value, dict):
            raise OneDevError(
                "Unexpected issue payload",
                stage="onedev_issue",
                path="/issues/{issueId}",
            )
        return value

    def get_issue_pull_requests(self, issue_id: int) -> List[Any]:
        value = self.request(
            "GET", f"/issues/{issue_id}/pulls", stage="onedev_issue_pulls"
        )
        if not isinstance(value, list):
            raise OneDevError(
                "Unexpected issue pulls payload",
                stage="onedev_issue_pulls",
                path="/issues/{issueId}/pulls",
            )
        return value

    def get_issue_links(self, issue_id: int) -> List[Any]:
        value = self.request(
            "GET", f"/issues/{issue_id}/links", stage="onedev_issue_links"
        )
        if not isinstance(value, list):
            raise OneDevError(
                "Unexpected issue links payload",
                stage="onedev_issue_links",
                path="/issues/{issueId}/links",
            )
        return value


def extract_commit_identity(
    pr: Mapping[str, Any],
    updates: Sequence[Mapping[str, Any]],
    *,
    expected_request_id: Optional[int] = None,
) -> Dict[str, Any]:
    """Extract provisional historical SHA *candidates* from OneDev fields.

    These values are **not** established as the current target HEAD or the
    git merge-base. Downstream review must not treat them as verified
    identity until a live 16.5.8 probe plus git verification.

    Fail closed on missing/duplicate update ids, invalid SHAs, or requestId
    mismatch when the field is present / expected.
    """
    base = pr.get("baseCommitHash")
    if not is_git_sha(base):
        raise OneDevError(
            "Missing or invalid merge-base candidate (baseCommitHash)",
            stage="onedev_commit_identity",
            path="/pulls/{requestId}",
        )
    if not updates:
        raise OneDevError(
            "No pull request updates available for tip candidates",
            stage="onedev_commit_identity",
            path="/pulls/{requestId}/updates",
        )

    seen_ids: Set[int] = set()
    normalized: List[Tuple[int, Mapping[str, Any]]] = []
    for update in updates:
        if not isinstance(update, Mapping):
            raise OneDevError(
                "Malformed pull request update row",
                stage="onedev_commit_identity",
                path="/pulls/{requestId}/updates",
            )
        uid = require_int_id(
            update.get("id"),
            stage="onedev_commit_identity",
            path="/pulls/{requestId}/updates",
            field="id",
        )
        if uid in seen_ids:
            raise OneDevError(
                "Ambiguous pull request updates: duplicate id",
                stage="onedev_commit_identity",
                path="/pulls/{requestId}/updates",
            )
        seen_ids.add(uid)
        if "requestId" in update or expected_request_id is not None:
            rid = require_int_id(
                update.get("requestId"),
                stage="onedev_commit_identity",
                path="/pulls/{requestId}/updates",
                field="requestId",
            )
            if expected_request_id is not None and rid != expected_request_id:
                raise OneDevError(
                    "Update requestId mismatch",
                    stage="onedev_commit_identity",
                    path="/pulls/{requestId}/updates",
                )
        normalized.append((uid, update))

    latest = max(normalized, key=lambda item: item[0])[1]
    source = latest.get("headCommitHash")
    target = latest.get("targetHeadCommitHash")
    if not is_git_sha(source):
        raise OneDevError(
            "Missing or invalid source tip candidate (headCommitHash)",
            stage="onedev_commit_identity",
            path="/pulls/{requestId}/updates",
        )
    if not is_git_sha(target):
        raise OneDevError(
            "Missing or invalid target tip candidate (targetHeadCommitHash)",
            stage="onedev_commit_identity",
            path="/pulls/{requestId}/updates",
        )
    return {
        "status": "provisional_historical_candidates",
        "verified_for_review": False,
        "merge_base_candidate": str(base),
        "source_tip_candidate": str(source),
        "target_tip_at_update_candidate": str(target),
        "semantics": (
            "baseCommitHash and update tip hashes are historical OneDev "
            "fields only; not current target HEAD or git merge-base until "
            "live contract + git verification"
        ),
    }


def sanitize_keys_only(payload: Any, *, max_depth: int = 4) -> Any:
    """Return allowlisted keys with value types only (no enterprise text)."""

    def walk(node: Any, depth: int) -> Any:
        if depth <= 0:
            return type(node).__name__
        if isinstance(node, dict):
            out: Dict[str, Any] = {}
            for key, value in node.items():
                key_s = str(key)
                if key_s in _SHAPE_KEY_ALLOWLIST:
                    out[key_s] = walk(value, depth - 1)
                else:
                    out["<redacted_key>"] = type(value).__name__
            return out
        if isinstance(node, list):
            if not node:
                return []
            return [walk(node[0], depth - 1), f"...({len(node)} items)"]
        if isinstance(node, (str, int, float, bool)) or node is None:
            return type(node).__name__
        return type(node).__name__

    return walk(payload, max_depth)
