"""OneDev REST client (OAR-02).

Provisional against public OneDev 16.5.8 Community source and public API
help. Endpoint shapes and response fields are **not** verified against an
internal 16.5.8 instance until ``oar onedev-probe`` is run there. Do not
treat this module as a verified contract.

Stdlib only: ``urllib``, ``json``, ``ssl``, ``base64``.
"""

from __future__ import annotations

import base64
import json
import ssl
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Mapping, MutableMapping, Sequence
from dataclasses import dataclass
from typing import Any, Callable
from urllib.request import Request

# Public help / 16.5.8 source: API prefix is ``/~api`` (since OneDev 7.8.0).
API_PREFIX = "/~api"

# 16.5.8 VersionResource is ``GET /~api/version/server``. Public 17.x help
# documents ``GET /~api/server/version`` instead — probe records which works.
VERSION_PATH_16_5 = "/version/server"
VERSION_PATH_17 = "/server/version"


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


@dataclass(frozen=True)
class OneDevClientConfig:
    """Trusted connection settings (never taken from PR content)."""

    base_url: str
    credentials: OneDevCredentials
    timeout_s: float = 30.0
    verify_tls: bool = True
    user_agent: str = "oar-onedev-client/0.1"

    def __post_init__(self) -> None:
        if not self.base_url:
            raise ValueError("OneDev base_url must be non-empty")
        if self.timeout_s <= 0:
            raise ValueError("timeout_s must be positive")


class OneDevError(Exception):
    """OneDev client failure with diagnostics (ADR-008)."""

    def __init__(
        self,
        message: str,
        *,
        stage: str,
        http_status: int | None = None,
        method: str | None = None,
        path: str | None = None,
        cause: BaseException | None = None,
    ) -> None:
        super().__init__(message)
        self.stage = stage
        self.http_status = http_status
        self.method = method
        self.path = path
        self.__cause__ = cause

    def public_dict(self) -> dict[str, Any]:
        """Safe diagnostic fields (no credentials, bodies, or raw prompts)."""
        return {
            "error": self.__class__.__name__,
            "message": str(self),
            "stage": self.stage,
            "http_status": self.http_status,
            "method": self.method,
            "path": self.path,
            "cause_type": type(self.__cause__).__name__ if self.__cause__ else None,
        }


class OneDevAuthError(OneDevError):
    """Authentication or authorization failure (HTTP 401/403)."""


class OneDevNotFoundError(OneDevError):
    """Resource not found or inaccessible (HTTP 404)."""


class OneDevTimeoutError(OneDevError):
    """Request timed out."""


def redact_secrets(text: str, secrets: Sequence[str]) -> str:
    """Replace known secret substrings in diagnostic text."""
    redacted = text
    for secret in secrets:
        if secret:
            redacted = redacted.replace(secret, "***")
    return redacted


def _normalize_base_url(base_url: str) -> str:
    return base_url.rstrip("/")


def _join_api(base_url: str, path: str) -> str:
    if not path.startswith("/"):
        path = "/" + path
    return _normalize_base_url(base_url) + API_PREFIX + path


UrlOpener = Callable[[Request, float | None], Any]


def _default_opener(verify_tls: bool) -> UrlOpener:
    context: ssl.SSLContext | None
    if verify_tls:
        context = ssl.create_default_context()
    else:
        context = ssl._create_unverified_context()  # noqa: SLF001 — explicit opt-out

    def open_url(request: Request, timeout: float | None) -> Any:
        return urllib.request.urlopen(request, timeout=timeout, context=context)

    return open_url


class OneDevClient:
    """Minimal OneDev REST client for probe and later review orchestration."""

    def __init__(
        self,
        config: OneDevClientConfig,
        *,
        opener: UrlOpener | None = None,
    ) -> None:
        self._config = config
        self._opener = opener or _default_opener(config.verify_tls)
        self._secrets = (config.credentials.token, config.credentials.username)

    @property
    def config(self) -> OneDevClientConfig:
        return self._config

    def _auth_header(self) -> str:
        raw = f"{self._config.credentials.username}:{self._config.credentials.token}"
        encoded = base64.b64encode(raw.encode("utf-8")).decode("ascii")
        return f"Basic {encoded}"

    def request(
        self,
        method: str,
        path: str,
        *,
        query: Mapping[str, str | int] | None = None,
        body: Any | None = None,
        expect_json: bool = True,
        stage: str = "onedev_http",
    ) -> Any:
        """Perform an authenticated JSON request under ``/~api``.

        ``path`` is API-relative (for example ``/pulls/1``), not a full URL.
        """
        url = _join_api(self._config.base_url, path)
        if query:
            # OneDev query strings often need raw query DSL; encode values.
            pairs = [
                (str(k), str(v)) for k, v in query.items() if v is not None
            ]
            url = url + "?" + urllib.parse.urlencode(pairs, doseq=True)

        headers: MutableMapping[str, str] = {
            "Accept": "application/json, text/plain;q=0.9,*/*;q=0.8",
            "User-Agent": self._config.user_agent,
            "Authorization": self._auth_header(),
        }
        data: bytes | None = None
        if body is not None:
            data = json.dumps(body).encode("utf-8")
            headers["Content-Type"] = "application/json"

        request = Request(url, data=data, headers=headers, method=method.upper())
        try:
            with self._opener(request, self._config.timeout_s) as response:
                status = getattr(response, "status", None) or response.getcode()
                raw = response.read()
        except urllib.error.HTTPError as exc:
            err_body = ""
            try:
                err_body = exc.read().decode("utf-8", errors="replace")
            except Exception:  # noqa: BLE001 — best-effort diagnostics only
                err_body = ""
            message = redact_secrets(
                f"OneDev HTTP {exc.code} for {method.upper()} {path}"
                + (f": {err_body.strip()}" if err_body.strip() else ""),
                self._secrets,
            )
            if exc.code in (401, 403):
                raise OneDevAuthError(
                    message,
                    stage=stage,
                    http_status=exc.code,
                    method=method.upper(),
                    path=path,
                    cause=exc,
                ) from exc
            if exc.code == 404:
                raise OneDevNotFoundError(
                    message,
                    stage=stage,
                    http_status=exc.code,
                    method=method.upper(),
                    path=path,
                    cause=exc,
                ) from exc
            raise OneDevError(
                message,
                stage=stage,
                http_status=exc.code,
                method=method.upper(),
                path=path,
                cause=exc,
            ) from exc
        except TimeoutError as exc:
            raise OneDevTimeoutError(
                f"OneDev request timed out for {method.upper()} {path}",
                stage=stage,
                method=method.upper(),
                path=path,
                cause=exc,
            ) from exc
        except urllib.error.URLError as exc:
            reason = exc.reason
            if isinstance(reason, TimeoutError) or (
                isinstance(reason, OSError) and "timed out" in str(reason).lower()
            ):
                raise OneDevTimeoutError(
                    f"OneDev request timed out for {method.upper()} {path}",
                    stage=stage,
                    method=method.upper(),
                    path=path,
                    cause=exc,
                ) from exc
            raise OneDevError(
                redact_secrets(
                    f"OneDev transport error for {method.upper()} {path}: {exc}",
                    self._secrets,
                ),
                stage=stage,
                method=method.upper(),
                path=path,
                cause=exc,
            ) from exc

        if not expect_json:
            return raw.decode("utf-8", errors="replace")

        if not raw:
            return None
        try:
            text = raw.decode("utf-8")
            # Version endpoints may return a JSON string or bare text.
            try:
                return json.loads(text)
            except json.JSONDecodeError:
                stripped = text.strip()
                if stripped.startswith('"') and stripped.endswith('"'):
                    raise
                return stripped
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise OneDevError(
                f"OneDev response was not valid JSON for {method.upper()} {path}",
                stage=stage,
                http_status=int(status) if status is not None else None,
                method=method.upper(),
                path=path,
                cause=exc,
            ) from exc

    # --- Server -----------------------------------------------------------

    def get_server_version(self) -> str:
        """Return server version string (16.5.8 path)."""
        value = self.request(
            "GET", VERSION_PATH_16_5, stage="onedev_server_version"
        )
        if isinstance(value, str):
            return value
        raise OneDevError(
            "Unexpected server version payload type",
            stage="onedev_server_version",
            path=VERSION_PATH_16_5,
        )

    def probe_version_endpoints(self) -> dict[str, Any]:
        """Try 16.5.8 and 17.x version paths; record outcomes without failing."""
        results: dict[str, Any] = {}
        for label, path in (
            ("16.5.x", VERSION_PATH_16_5),
            ("17.x", VERSION_PATH_17),
        ):
            try:
                value = self.request("GET", path, stage="onedev_version_probe")
                results[label] = {
                    "path": path,
                    "ok": True,
                    "http_status": 200,
                    "value_type": type(value).__name__,
                    "value": value if isinstance(value, str) else None,
                }
            except OneDevError as exc:
                results[label] = {
                    "path": path,
                    "ok": False,
                    **exc.public_dict(),
                }
        return results

    # --- Projects ---------------------------------------------------------

    def get_project_id(self, project_path: str) -> int:
        encoded = urllib.parse.quote(project_path, safe="/")
        value = self.request(
            "GET",
            f"/projects/ids/{encoded}",
            stage="onedev_project_id",
        )
        if isinstance(value, int):
            return value
        if isinstance(value, str) and value.isdigit():
            return int(value)
        raise OneDevError(
            "Unexpected project id payload",
            stage="onedev_project_id",
            path=f"/projects/ids/{project_path}",
        )

    def get_project(self, project_id: int) -> dict[str, Any]:
        value = self.request(
            "GET", f"/projects/{project_id}", stage="onedev_project"
        )
        if not isinstance(value, dict):
            raise OneDevError(
                "Unexpected project payload",
                stage="onedev_project",
                path=f"/projects/{project_id}",
            )
        return value

    # --- Pull requests ----------------------------------------------------

    def query_pull_requests(
        self,
        query: str,
        *,
        offset: int = 0,
        count: int = 100,
    ) -> list[dict[str, Any]]:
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
        return value

    def find_pull_request_by_number(
        self, project_path: str, number: int
    ) -> dict[str, Any]:
        """Resolve UI PR number to internal id via Number query.

        Query form from 16.5.8 help: ``"Number" is "path/to/project#100"``.
        """
        query = f'"Number" is "{project_path}#{number}"'
        rows = self.query_pull_requests(query, offset=0, count=10)
        if not rows:
            raise OneDevNotFoundError(
                f"No pull request matched {project_path}#{number}",
                stage="onedev_pr_resolve",
                http_status=404,
                method="GET",
                path="/pulls",
            )
        if len(rows) > 1:
            raise OneDevError(
                f"Ambiguous pull request query for {project_path}#{number}",
                stage="onedev_pr_resolve",
                path="/pulls",
            )
        row = rows[0]
        if not isinstance(row, dict):
            raise OneDevError(
                "Unexpected pull request row type",
                stage="onedev_pr_resolve",
                path="/pulls",
            )
        return row

    def get_pull_request(self, request_id: int) -> dict[str, Any]:
        value = self.request(
            "GET", f"/pulls/{request_id}", stage="onedev_pr_get"
        )
        if not isinstance(value, dict):
            raise OneDevError(
                "Unexpected pull request payload",
                stage="onedev_pr_get",
                path=f"/pulls/{request_id}",
            )
        return value

    def get_pull_request_updates(self, request_id: int) -> list[dict[str, Any]]:
        value = self.request(
            "GET", f"/pulls/{request_id}/updates", stage="onedev_pr_updates"
        )
        if not isinstance(value, list):
            raise OneDevError(
                "Unexpected pull request updates payload",
                stage="onedev_pr_updates",
                path=f"/pulls/{request_id}/updates",
            )
        return value

    def get_merge_preview(self, request_id: int) -> dict[str, Any] | None:
        value = self.request(
            "GET",
            f"/pulls/{request_id}/merge-preview",
            stage="onedev_pr_merge_preview",
        )
        if value is None:
            return None
        if not isinstance(value, dict):
            raise OneDevError(
                "Unexpected merge preview payload",
                stage="onedev_pr_merge_preview",
                path=f"/pulls/{request_id}/merge-preview",
            )
        return value

    def get_pull_request_comments(self, request_id: int) -> list[dict[str, Any]]:
        value = self.request(
            "GET", f"/pulls/{request_id}/comments", stage="onedev_pr_comments"
        )
        if not isinstance(value, list):
            raise OneDevError(
                "Unexpected comments payload",
                stage="onedev_pr_comments",
                path=f"/pulls/{request_id}/comments",
            )
        return value

    def get_fixed_issue_ids(self, request_id: int) -> list[int]:
        value = self.request(
            "GET",
            f"/pulls/{request_id}/fixed-issue-ids",
            stage="onedev_pr_fixed_issues",
        )
        if not isinstance(value, list):
            raise OneDevError(
                "Unexpected fixed-issue-ids payload",
                stage="onedev_pr_fixed_issues",
                path=f"/pulls/{request_id}/fixed-issue-ids",
            )
        return [int(x) for x in value]

    def create_pull_request_comment(
        self,
        request_id: int,
        content: str,
        *,
        user_id: int | None = None,
    ) -> int:
        """Create a PR comment; returns new comment id.

        Body shape is provisional (public help uses requestId/content/userId).
        """
        body: dict[str, Any] = {"requestId": request_id, "content": content}
        if user_id is not None:
            body["userId"] = user_id
        value = self.request(
            "POST",
            "/pull-request-comments",
            body=body,
            stage="onedev_pr_comment_create",
        )
        if isinstance(value, int):
            return value
        if isinstance(value, str) and value.isdigit():
            return int(value)
        raise OneDevError(
            "Unexpected create-comment payload",
            stage="onedev_pr_comment_create",
            path="/pull-request-comments",
        )

    def update_pull_request_comment(self, comment_id: int, content: str) -> None:
        """Update comment content (16.5.8: POST body is a JSON string)."""
        self.request(
            "POST",
            f"/pull-request-comments/{comment_id}",
            body=content,
            stage="onedev_pr_comment_update",
        )

    def get_pull_request_comment(self, comment_id: int) -> dict[str, Any]:
        value = self.request(
            "GET",
            f"/pull-request-comments/{comment_id}",
            stage="onedev_pr_comment_get",
        )
        if not isinstance(value, dict):
            raise OneDevError(
                "Unexpected comment payload",
                stage="onedev_pr_comment_get",
                path=f"/pull-request-comments/{comment_id}",
            )
        return value

    # --- Issues (linked / fixed) ------------------------------------------

    def get_issue(self, issue_id: int) -> dict[str, Any]:
        value = self.request("GET", f"/issues/{issue_id}", stage="onedev_issue")
        if not isinstance(value, dict):
            raise OneDevError(
                "Unexpected issue payload",
                stage="onedev_issue",
                path=f"/issues/{issue_id}",
            )
        return value

    def get_issue_pull_requests(self, issue_id: int) -> list[Any]:
        value = self.request(
            "GET", f"/issues/{issue_id}/pulls", stage="onedev_issue_pulls"
        )
        if not isinstance(value, list):
            raise OneDevError(
                "Unexpected issue pulls payload",
                stage="onedev_issue_pulls",
                path=f"/issues/{issue_id}/pulls",
            )
        return value

    def get_issue_links(self, issue_id: int) -> list[Any]:
        value = self.request(
            "GET", f"/issues/{issue_id}/links", stage="onedev_issue_links"
        )
        if not isinstance(value, list):
            raise OneDevError(
                "Unexpected issue links payload",
                stage="onedev_issue_links",
                path=f"/issues/{issue_id}/links",
            )
        return value


def extract_commit_identity(pr: Mapping[str, Any], updates: Sequence[Mapping[str, Any]]) -> dict[str, str | None]:
    """Map provisional fields to source / target / merge-base SHAs.

    From 16.5.8 source:
    - merge base: PR ``baseCommitHash``
    - source tip: latest update ``headCommitHash``
    - target tip: latest update ``targetHeadCommitHash``
    """
    base = pr.get("baseCommitHash")
    source = None
    target = None
    if updates:
        latest = updates[-1]
        source = latest.get("headCommitHash")
        target = latest.get("targetHeadCommitHash")
    return {
        "merge_base_sha": str(base) if base else None,
        "source_sha": str(source) if source else None,
        "target_sha": str(target) if target else None,
    }


def sanitize_keys_only(payload: Any, *, max_depth: int = 4) -> Any:
    """Return structure with keys and value types only (no enterprise text)."""

    def walk(node: Any, depth: int) -> Any:
        if depth <= 0:
            return type(node).__name__
        if isinstance(node, dict):
            return {str(k): walk(v, depth - 1) for k, v in node.items()}
        if isinstance(node, list):
            if not node:
                return []
            return [walk(node[0], depth - 1), f"...({len(node)} items)"]
        if isinstance(node, (str, int, float, bool)) or node is None:
            return type(node).__name__
        return type(node).__name__

    return walk(payload, max_depth)
