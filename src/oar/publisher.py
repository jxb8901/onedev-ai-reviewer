"""PR summary publisher and model attribution (OAR-09, #10).

Renders one completed advisory review (:class:`oar.reviewer.ReviewReport`,
on main since OAR-07) as bounded, escaped Markdown and publishes it as a
single PR comment through an *injected* transport. This module contains
no live transport of its own and makes no live OneDev claim: the OneDev
comment endpoint shape in ``docs/onedev-api.md`` /
``oar.clients.onedev.OneDevClient.create_pull_request_comment`` is
provisional and unverified against an internal 16.5.8 instance.
:class:`OneDevCommentTransport` only adapts that client's documented
shape; tests use :class:`MockTransport` exclusively.

Safety contract:

- Advisory only. The rendered comment states it is not a formal
  approval and does not merge anything; humans decide and merge.
- Only a ``COMPLETED`` report with complete coverage and a determined
  verdict is publishable. ``STALE`` / ``INCOMPLETE`` / ``FAILED``
  reports are refused by :meth:`CommentPublisher.publish` (no write is
  attempted) and by :func:`render_markdown` unless the caller
  explicitly asks for a clearly labelled non-current rendering, which
  never presents the verdict as current.
- Attribution is never fabricated: a missing actual model, run ID, or
  malformed source/target SHA refuses publication instead of guessing.
- Every report-derived field is treated as untrusted (model output,
  aliases, paths): known secrets are redacted, control characters are
  neutralised, and Markdown/HTML constructs (headings, tables, links,
  images, code fences, mentions, autolinks) are escaped. Evidence is
  placed in a renderer-owned code fence so original code stays intact
  while fence breakout is prevented. Finding locations may include a
  renderer-owned same-origin navigation link only after the path/line
  is verified against the review diff; model-supplied URLs are ignored.
- The comment is size-bounded with an explicit truncation marker;
  omitted optional rows/sections and findings counts are listed;
  truncation is never silent.
- Retry ambiguity: publishing makes exactly one transport attempt and
  never silently retries. A timeout, 5xx, connection failure, unknown
  transport error, or malformed receipt after the request may have
  been sent is surfaced as :class:`AmbiguousPublishError` (outcome
  unknown -- the comment may or may not exist). Definite rejections
  (e.g. HTTP 4xx other than 408) are :class:`DefinitePublishError`.
  Every comment body carries an idempotency marker (run ID + source /
  target SHAs + digest) so a human can search existing comments for
  that marker before any manual re-publish and avoid duplicates.
"""


import hashlib
import re
import string
from oar.compat import dataclass, field
from oar.compat import Protocol
from typing import Any, Callable, Dict, List, Mapping, Optional, Sequence, Tuple, Union

from oar.diagnostics import ExecutionStatus, redact_secrets
from oar.llm import RESPONSE_MODES, SUCCESS_FINISH_REASONS
from oar.result import (
    MAX_COVERAGE_LIMITATIONS,
    Coverage,
    Severity,
    ValidationError,
    parse_severity,
)
from oar.feedback import (
    FeedbackError,
    ensure_identity_block,
    identity_for_report,
    render_identity_block,
    feedback_link,
    visible_text,
)
from oar.reviewer import PublishReceipt, ReviewReport, Verdict

__all__ = [
    "AmbiguousPublishError",
    "CommentPublisher",
    "CommentTransport",
    "DefinitePublishError",
    "MockTransport",
    "OneDevCommentTransport",
    "PublishError",
    "PublishRefusedError",
    "TransportError",
    "PartialPublishError",
    "escape_bilingual_markdown",
    "escape_markdown",
    "escape_review_prose",
    "render_evidence_markdown",
    "idempotency_marker",
    "render_markdown",
    "render_finding_location",
]

# OneDev's real comment size limit is unverified; stay well below
# common limits and always mark truncation explicitly.
DEFAULT_MAX_CHARS = 12000
MIN_MAX_CHARS = 1000
DEFAULT_MAX_FINDINGS = 50
DEFAULT_MAX_SUGGESTIONS = 20
MAX_SUMMARY_CHARS = 2000
MAX_FINDING_TEXT_CHARS = 1000
MAX_FIELD_CHARS = 256
MAX_PATH_CHARS = 512
MAX_RECEIPT_ID_CHARS = 256

_SHA_RE = re.compile(r"[0-9a-f]{40}|[0-9a-f]{64}")
_CONTROL_RE = re.compile(r"[\x00-\x1f\x7f-\x9f\u2028\u2029]")
# Evidence keeps tab/newline so original code layout survives fencing.
_EVIDENCE_CONTROL_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f-\x9f\u2028\u2029]")
_FENCE_RUN_RE = re.compile(r"`+")
# Characters that can start/alter Markdown or HTML structure, plus
# '@' (mentions), ':' (autolink scheme / emoji), '.' (www. autolinks,
# ordered lists) and '&' (HTML entities).
_ESCAPE_RE = re.compile(r"([\\`*_{}\[\]()#+\-.!|<>@~:&])")
_MARKER_SAFE_RE = re.compile(r"[^A-Za-z0-9._-]+")

# Canonical severities are OAR-08 (oar.result.Severity); legacy OAR-07
# engine names map onto them instead of duplicating a validator.
_LEGACY_SEVERITY = {
    "critical": Severity.REQUIRED,
    "major": Severity.WARNING,
    "minor": Severity.SUGGESTION,
    "info": Severity.INFO,
}
_SEVERITIES = tuple(sev.value for sev in Severity)
_PUBLISHABLE_VERDICTS = frozenset(
    {
        Verdict.NO_FINDINGS,
        Verdict.CHANGES_SUGGESTED,
        Verdict.CHANGES_REQUIRED,
    }
)


def _canonical_severity(value: object) -> Optional[Severity]:
    if isinstance(value, Severity):
        return value
    if isinstance(value, str) and value in _LEGACY_SEVERITY:
        return _LEGACY_SEVERITY[value]
    try:
        return parse_severity(value, field_path="finding.severity")
    except ValidationError:
        return None



class PublishError(Exception):
    """Publication failure; ``ambiguous`` means outcome is unknown."""

    ambiguous = False

    def __init__(self, message: str, *, marker: str = "") -> None:
        super().__init__(message)
        self.marker = marker


class PublishRefusedError(PublishError):
    """Refused before any write (stale/incomplete/invalid report)."""


class DefinitePublishError(PublishError):
    """The comment was definitely not created (e.g. HTTP 4xx)."""


class AmbiguousPublishError(PublishError):
    """Outcome unknown: the comment may already exist. Do not retry
    blindly; search for the idempotency marker first."""

    ambiguous = True


class PartialPublishError(PublishError):
    """Summary and/or some inline comments were written; stop and reconcile.

    Already-created comments are never deleted or retried blindly.
    """

    def __init__(
        self,
        message: str,
        *,
        marker: str = "",
        summary_receipt_id: str = "",
        inline_receipts: Sequence[Any] = (),
        inline_counts: Any = None,
        stale: bool = False,
        ambiguous: bool = False,
    ) -> None:
        super().__init__(message, marker=marker)
        self.summary_receipt_id = summary_receipt_id
        self.inline_receipts = tuple(inline_receipts)
        self.inline_counts = inline_counts
        self.stale = stale
        self.ambiguous = ambiguous


class TransportError(Exception):
    """Transports raise this to declare definite vs ambiguous failure."""

    def __init__(
        self,
        message: str,
        *,
        ambiguous: bool = True,
        http_status: Optional[int] = None,
    ) -> None:
        super().__init__(message)
        self.ambiguous = ambiguous
        self.http_status = http_status


class CommentTransport(Protocol):
    """Injected comment transport seam.

    Implementations create exactly one comment for ``project`` /
    ``pr_number`` with ``body`` and return a receipt/comment id.
    They must raise on failure (ideally :class:`TransportError`) and
    must not retry internally: retry policy belongs to the caller,
    who can check the idempotency marker first.
    """

    def post_comment(
        self,
        *,
        project: str,
        pr_number: int,
        body: str,
        user_id: Optional[int] = None,
    ) -> Union[str, int]:
        ...


@dataclass
class MockTransport:
    """Offline transport for tests/dry runs; records every call."""

    error: Optional[Exception] = None
    receipt_id: object = None
    calls: List[Dict[str, Any]] = field(default_factory=list)

    def post_comment(
        self,
        *,
        project: str,
        pr_number: int,
        body: str,
        user_id: Optional[int] = None,
    ) -> object:
        self.calls.append(
            {
                "project": project,
                "pr_number": pr_number,
                "body": body,
                "user_id": user_id,
            }
        )
        if self.error is not None:
            raise self.error
        return (
            self.receipt_id
            if self.receipt_id is not None
            else f"mock-comment-{len(self.calls)}"
        )


class OneDevCommentTransport:
    """Adapt the OneDev client comment create shape (16.5.8 write path).

    ``client`` is duck-typed: anything with
    ``create_pull_request_comment(request_id, content, user_id=...) -> int``.
    OneDev's internal request id differs from the PR number, so the
    caller must inject ``resolve_request_id(project, pr_number)``.

    Authenticated ``userId`` must already be resolved by the review
    engine (via ``GET /users/me``) **before** the final freshness
    check; this transport only POSTs ``requestId`` / ``userId`` /
    ``content`` with no further identity network reads. No manual
    userId config, persistent cache, dry-run identity lookup, or blind
    retry.
    """

    def __init__(
        self,
        client: Any,
        resolve_request_id: Callable[[str, int], int],
    ) -> None:
        self._client = client
        self._resolve = resolve_request_id

    def post_comment(
        self,
        *,
        project: str,
        pr_number: int,
        body: str,
        user_id: Optional[int] = None,
    ) -> object:
        # Resolution failures happen before any write: definite.
        try:
            request_id = self._resolve(project, pr_number)
        except Exception as exc:
            raise TransportError(
                f"could not resolve OneDev request id ({type(exc).__name__})",
                ambiguous=False,
            ) from exc
        if (
            isinstance(request_id, bool)
            or not isinstance(request_id, int)
            or request_id <= 0
        ):
            raise TransportError(
                "resolved OneDev request id is malformed", ambiguous=False
            )
        if (
            isinstance(user_id, bool)
            or not isinstance(user_id, int)
            or user_id <= 0
        ):
            raise TransportError(
                "authenticated OneDev user id is required and must be "
                "a positive integer (resolve via GET /users/me before "
                "the final freshness check)",
                ambiguous=False,
            )
        # Client errors propagate; CommentPublisher classifies them by
        # http_status / timeout type (OneDevError carries http_status,
        # OneDevTimeoutError is a timeout).
        # Return the original value: CommentPublisher validates its
        # type/value (bool/0/object are malformed, never stringified).
        return self._client.create_pull_request_comment(
            request_id, body, user_id=user_id
        )


def _field_truncated_marker() -> str:
    from oar.locale import markdown_catalog

    return str(markdown_catalog()["field_truncated_marker"])


def escape_markdown(
    value: object,
    *,
    known_secrets: Sequence[str] = (),
    max_chars: int = MAX_FIELD_CHARS,
) -> str:
    """Escape untrusted text for safe inline Markdown rendering.

    Redacts known secrets (and credential-shaped patterns via OAR-06),
    collapses all whitespace/control characters to single spaces (so
    no heading/list/fence can start at a line boundary), then
    backslash-escapes every structural character. Output is bounded;
    over-long input is cut with an explicit truncated marker.
    """
    text = value if isinstance(value, str) else ""
    text = redact_secrets(text, list(known_secrets))
    text = _CONTROL_RE.sub(" ", text)
    text = " ".join(text.split())
    if len(text) > max_chars:
        marker = " " + _field_truncated_marker()
        keep = max(0, max_chars - len(marker))
        text = text[:keep].rstrip() + marker
    return _ESCAPE_RE.sub(r"\\\1", text)


def escape_review_prose(
    value: object,
    *,
    known_secrets: Sequence[str] = (),
    max_chars: int = MAX_FIELD_CHARS,
) -> str:
    """Normalize multiline prose and escape Markdown structure.

    Newlines are collapsed inside a paragraph so untrusted text cannot
    open headings, lists or fences at a line boundary. Blank-line
    paragraph breaks from the model are preserved as renderer-owned
    paragraph breaks after each paragraph is escaped independently.
    """
    text = value if isinstance(value, str) else ""
    if not text:
        return ""
    text = redact_secrets(text, list(known_secrets))
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    raw_paragraphs = re.split(r"\n[ \t]*\n+", text)
    escaped = []  # type: List[str]
    for paragraph in raw_paragraphs:
        part = escape_markdown(
            paragraph, known_secrets=(), max_chars=max_chars
        )
        if part:
            escaped.append(part)
    if not escaped:
        return ""
    combined = "\n\n".join(escaped)
    if len(combined) <= max_chars:
        return combined
    marker = " " + _field_truncated_marker()
    keep = max(0, max_chars - len(marker))
    return combined[:keep].rstrip() + marker


def escape_bilingual_markdown(
    value: object,
    *,
    known_secrets: Sequence[str] = (),
    max_chars: int = MAX_FIELD_CHARS,
) -> str:
    """Compatibility wrapper: Chinese-only prose escaping (#57).

    Previous bilingual first-newline splitting is no longer applied.
    """
    return escape_review_prose(
        value, known_secrets=known_secrets, max_chars=max_chars
    )


def render_evidence_markdown(
    value: object,
    *,
    known_secrets: Sequence[str] = (),
    max_chars: int = MAX_FIELD_CHARS,
) -> str:
    """Render original evidence inside a renderer-owned code fence.

    Secrets are redacted and control characters other than tab/newline
    are stripped. Code, identifiers and punctuation stay unchanged.
    Fence length exceeds any backtick run in the evidence so the block
    cannot be closed by untrusted content.
    """
    text = value if isinstance(value, str) else ""
    if not text:
        return ""
    text = redact_secrets(text, list(known_secrets))
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    text = _EVIDENCE_CONTROL_RE.sub(" ", text)
    truncated = False
    if len(text) > max_chars:
        marker = " " + _field_truncated_marker()
        keep = max(0, max_chars - len(marker))
        text = text[:keep].rstrip() + marker
        truncated = True
    longest = 0
    for match in _FENCE_RUN_RE.finditer(text):
        longest = max(longest, len(match.group(0)))
    fence = "`" * max(3, longest + 1)
    body = text if text.endswith("\n") else text + "\n"
    rendered = fence + "\n" + body + fence
    if truncated and _field_truncated_marker() not in rendered:
        rendered = rendered + " " + _field_truncated_marker()
    return rendered


def _marker_component(value: object) -> str:
    text = value if isinstance(value, str) else ""
    cleaned = _MARKER_SAFE_RE.sub("-", text)
    cleaned = re.sub(r"-+", "-", cleaned).strip("-.")[:128].rstrip("-.")
    return cleaned or "unknown"


def idempotency_marker(report: ReviewReport) -> str:
    """One safe, stable duplicate-detection marker.

    The run ID is never embedded raw (it could carry a known secret,
    and exception markers have no redaction context): only its digest
    appears. Legitimate source/target SHAs are preserved. Components
    contain no ``--`` and no ``<``/``>``, so the marker is always a
    valid HTML comment body and cannot break out of it. The same
    marker is used in the body, the visible line, and exceptions.
    """
    run = getattr(report, "run_id", "")
    run = run if isinstance(run, str) else ""
    source = _marker_component(getattr(report, "source_sha", ""))
    target = _marker_component(getattr(report, "target_sha", ""))
    digest = hashlib.sha256(
        f"{run}\0{source}\0{target}".encode("utf-8", "replace")
    ).hexdigest()[:16]
    return (
        f"oar-review:v1 source={source} "
        f"target={target} digest={digest}"
    )


def _status_of(report: ReviewReport) -> Optional[ExecutionStatus]:
    status = getattr(report, "status", None)
    if isinstance(status, ExecutionStatus):
        return status
    value = getattr(status, "value", status)
    try:
        return ExecutionStatus(str(value))
    except ValueError:
        return None


def _check_publishable(report: ReviewReport) -> None:
    status = _status_of(report)
    if status is not ExecutionStatus.COMPLETED:
        raise PublishRefusedError(
            "refusing to publish a non-completed review as current "
            f"(status={status.value if status else 'unknown'}); "
            "stale/incomplete/failed results are never published "
            "as a current verdict",
            marker=idempotency_marker(report),
        )
    coverage = getattr(report, "coverage", "")
    # Canonical OAR-08 coverage object or the OAR-07 string form.
    coverage_ok = (
        not coverage.implies_incomplete()
        if isinstance(coverage, Coverage)
        else coverage == "complete"
    )
    if not coverage_ok:
        raise PublishRefusedError(
            "refusing to publish: review coverage is not complete",
            marker=idempotency_marker(report),
        )
    for finding in tuple(getattr(report, "findings", ()) or ()):
        if _canonical_severity(getattr(finding, "severity", None)) is None:
            raise PublishRefusedError(
                "refusing to publish: finding severity is not a "
                "canonical OAR-08 severity",
                marker=idempotency_marker(report),
            )
    verdict = getattr(report, "verdict", None)
    if verdict not in _PUBLISHABLE_VERDICTS:
        raise PublishRefusedError(
            "refusing to publish: verdict is undetermined",
            marker=idempotency_marker(report),
        )
    # Attribution consistent with OAR-07: requested alias, actual
    # model, request ID, mock/simulated/live mode, successful finish.
    for name in ("run_id", "requested_model", "actual_model", "request_id"):
        value = getattr(report, name, "")
        if not isinstance(value, str) or not value.strip():
            raise PublishRefusedError(
                f"refusing to publish: {name} attribution is missing "
                "and will not be fabricated",
                marker=idempotency_marker(report),
            )
    if getattr(report, "mode", "") not in RESPONSE_MODES:
        raise PublishRefusedError(
            "refusing to publish: mode attribution is not mock/simulated/live",
            marker=idempotency_marker(report),
        )
    if getattr(report, "finish_reason", "") not in SUCCESS_FINISH_REASONS:
        raise PublishRefusedError(
            "refusing to publish: finish_reason is not a successful finish",
            marker=idempotency_marker(report),
        )
    for name in ("source_sha", "target_sha", "merge_base_sha"):
        value = getattr(report, name, "")
        if not isinstance(value, str) or _SHA_RE.fullmatch(value) is None:
            raise PublishRefusedError(
                f"refusing to publish: {name} is not a full commit id",
                marker=idempotency_marker(report),
            )
    pr_number = getattr(report, "pr_number", None)
    if (
        isinstance(pr_number, bool)
        or not isinstance(pr_number, int)
        or pr_number <= 0
        or not isinstance(getattr(report, "project", None), str)
        or not report.project.strip()
    ):
        raise PublishRefusedError(
            "refusing to publish: project/PR identity is malformed",
            marker=idempotency_marker(report),
        )


def _token_display(usage: object, name: str, unavailable: str) -> str:
    value = getattr(usage, name, None)
    if isinstance(value, int) and not isinstance(value, bool) and value >= 0:
        return str(value)
    return unavailable


def _elapsed_display(report: ReviewReport, catalog: Mapping[str, object]) -> str:
    unavailable = str(catalog["unavailable"])
    value = getattr(report, "duration_ms", None)
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        return unavailable
    seconds = "{0:.3f}".format(value / 1000.0)
    return str(catalog["elapsed_seconds"]).format(seconds=seconds)


def _coverage_limitation_count(report: ReviewReport) -> int:
    """Bounded count of coverage limitations, never their text (#75).

    Limitations may arrive on the report (``coverage_limitations``)
    or on a canonical ``Coverage`` object (``coverage.limitations``);
    both describe the same set, so take the larger valid count
    rather than double-counting. Only non-empty strings in a
    tuple/list count, and the result is capped at the schema bound
    so a malformed report cannot inflate the published indication.
    """
    counts = []
    for raw in (
        getattr(report, "coverage_limitations", ()),
        getattr(getattr(report, "coverage", None), "limitations", ()),
    ):
        if isinstance(raw, (tuple, list)):
            counts.append(
                sum(
                    1
                    for item in raw
                    if isinstance(item, str) and item.strip()
                )
            )
    if not counts:
        return 0
    return min(max(counts), MAX_COVERAGE_LIMITATIONS)


def render_finding_location(
    finding: object,
    report: ReviewReport,
    *,
    known_secrets: Sequence[str] = (),
    navigation_base_url: str = "",
    allow_http: bool = False,
) -> str:
    """Render one finding location from verified diff evidence.

    Model-supplied URLs are ignored. A clickable link is emitted only
    when the finding maps onto actual hunk lines and a trusted OneDev
    base URL can form a same-origin blob URL from encoded values.
    Otherwise the finding is kept with a plain path/line and a reason.
    """
    from oar.anchors import (
        build_blob_url,
        locate_finding,
        navigation_reason_label,
        parse_unified_diff,
    )
    from oar.locale import markdown_catalog

    catalog = markdown_catalog()
    secrets = tuple(s for s in known_secrets if isinstance(s, str) and s)
    raw_path = getattr(finding, "path", "")
    path_text = raw_path if isinstance(raw_path, str) else ""
    line_no = getattr(finding, "line", None)
    start_line = getattr(finding, "start_line", None)
    end_line = getattr(finding, "end_line", None)
    if start_line is None:
        start_line = line_no
    diff_text = getattr(report, "diff", "")
    diff_text = diff_text if isinstance(diff_text, str) else ""
    files = parse_unified_diff(diff_text)
    anchor = locate_finding(
        path=path_text,
        line=line_no if isinstance(line_no, int) and not isinstance(line_no, bool) else None,
        start_line=(
            start_line
            if isinstance(start_line, int) and not isinstance(start_line, bool)
            else None
        ),
        end_line=(
            end_line
            if isinstance(end_line, int) and not isinstance(end_line, bool)
            else None
        ),
        # Production evidence as supplied: empty/whitespace is
        # invalid supplied evidence (file-only fallback), and a
        # missing/non-string value becomes "" -- never None, which
        # locate_finding reserves for legacy internal callers.
        evidence=(
            getattr(finding, "evidence", "")
            if isinstance(getattr(finding, "evidence", ""), str)
            else ""
        ),
        diff_text=diff_text,
        source_sha=getattr(report, "source_sha", "") or "",
        merge_base_sha=getattr(report, "merge_base_sha", "") or "",
        diff_files=files,
    )
    display_path = anchor.display_path or path_text
    plain_path = escape_markdown(
        display_path, known_secrets=secrets, max_chars=MAX_PATH_CHARS
    ) or str(catalog["unknown_path"])
    # Keep the historical ``path:line`` presentation: escape the path,
    # then append the verified line/range without treating ':' as prose.
    if (
        isinstance(anchor.start_line, int)
        and not isinstance(anchor.start_line, bool)
        and anchor.start_line > 0
    ):
        if (
            isinstance(anchor.end_line, int)
            and not isinstance(anchor.end_line, bool)
            and anchor.end_line > anchor.start_line
        ):
            plain = "{0}:{1}-{2}".format(
                plain_path, anchor.start_line, anchor.end_line
            )
        else:
            plain = "{0}:{1}".format(plain_path, anchor.start_line)
    else:
        # #76: never re-display an unverified model line. File-only
        # and unanchored findings show the verified path only.
        plain = plain_path
    url, reason = build_blob_url(
        base_url=navigation_base_url,
        project=getattr(report, "project", "") or "",
        anchor=anchor,
        diff_files=files,
        allow_http=allow_http,
    )
    if url:
        # Renderer-owned destination: never interpolate model text into
        # the URL. Link text is the escaped verified path/line. The
        # live OneDev host contract is unverified, so the summary
        # labels the source-derived link rather than presenting it as
        # a confirmed navigation contract.
        link = "[{0}]({1})".format(plain, url)
        rendered = str(catalog["location_unverified_link"]).format(link=link)
        if anchor.reason:
            # File-only fallback: state why no line could be verified.
            label = navigation_reason_label(anchor.reason)
            if label:
                rendered += "（{0}）".format(
                    escape_markdown(label, known_secrets=(), max_chars=64)
                )
        return rendered
    label = navigation_reason_label(reason or anchor.reason)
    if not label:
        return plain
    return str(catalog["location_unlinked"]).format(
        location=plain,
        reason=escape_markdown(label, known_secrets=(), max_chars=64),
    )


_TEMPLATE_PLACEHOLDERS = frozenset(
    {
        "heading",
        "advisory",
        "verdict",
        "coverage",
        "metrics",
        "summary",
        "findings",
        "suggestions",
        "identity",
        "marker",
    }
)
MAX_TEMPLATE_CHARS = 20000


def _render_custom_template(
    template,
    *,
    identity,
    marker,
    footer,
    mandatory_lines,
    chrome_blocks,
    advisory_line,
    verdict_line,
    coverage_line,
    metrics_line,
    summary_section,
    findings_header,
    blocks,
    suggestions_header,
    suggestion_blocks,
    max_chars,
):
    """Render a trusted finite-placeholder template (#80).

    Section values are already escaped renderer output. Unknown
    placeholders, format specs and conversions are rejected. The
    advisory notice and (for a non-current preview) the non-current
    banner are renderer-owned chrome: any chrome block not visibly
    present is prepended, so a minimal template cannot omit them or
    hide them in an HTML comment. The identity block and idempotency
    marker are likewise appended when not visibly present, and the
    size bound fails closed rather than truncating mandatory chrome.
    """
    if not isinstance(template, str) or len(template) > MAX_TEMPLATE_CHARS:
        raise PublishRefusedError(
            "refusing to render: custom template is oversized", marker=marker
        )
    if _CONTROL_RE.search(template.replace("\n", "").replace("\t", "")):
        raise PublishRefusedError(
            "refusing to render: custom template contains controls",
            marker=marker,
        )
    try:
        parsed = list(string.Formatter().parse(template))
    except ValueError:
        raise PublishRefusedError(
            "refusing to render: custom template is malformed", marker=marker
        )
    for _literal, field_name, format_spec, conversion in parsed:
        if field_name is None:
            continue
        if (
            field_name not in _TEMPLATE_PLACEHOLDERS
            or format_spec
            or conversion is not None
        ):
            raise PublishRefusedError(
                "refusing to render: custom template placeholder is not "
                "allowed",
                marker=marker,
            )

    def section(lines):
        return "\n".join(lines).strip("\n")

    values = {
        "heading": mandatory_lines[0] if mandatory_lines else "",
        "advisory": advisory_line,
        "verdict": verdict_line,
        "coverage": coverage_line,
        "metrics": metrics_line,
        "summary": section(summary_section),
        "findings": section(findings_header + [line for block in blocks for line in block]),
        "suggestions": section(
            suggestions_header
            + [line for block in suggestion_blocks for line in block]
        ),
        "identity": render_identity_block(identity),
        "marker": section(footer),
    }
    text = template.format(**values)
    visible = visible_text(text)
    missing_chrome = [block for block in chrome_blocks if block not in visible]
    if missing_chrome:
        text = "\n\n".join(missing_chrome) + "\n\n" + text.lstrip("\n")
    try:
        text = ensure_identity_block(text, identity, max_chars=max_chars)
    except FeedbackError as exc:
        raise PublishRefusedError(
            "refusing to render: {0}".format(exc), marker=marker
        )
    # The footer's visible marker line carries the escaped marker;
    # either that line or the raw marker must be visible (the HTML
    # comment copy alone does not count).
    visible = visible_text(text)
    if marker not in visible and footer[-2] not in visible:
        text = text.rstrip("\n") + "\n" + "\n".join(footer) + "\n"
    if not text.endswith("\n"):
        text += "\n"
    if len(text) > max_chars:
        raise PublishRefusedError(
            "refusing to render: custom template output exceeds the "
            "size bound",
            marker=marker,
        )
    return text


def render_markdown(
    report: ReviewReport,
    *,
    known_secrets: Sequence[str] = (),
    max_chars: int = DEFAULT_MAX_CHARS,
    max_findings: int = DEFAULT_MAX_FINDINGS,
    allow_noncurrent: bool = False,
    navigation_base_url: str = "",
    allow_http: bool = False,
    summary_template: Optional[str] = None,
) -> str:
    """Render the advisory comment body for ``report``.

    Raises :class:`PublishRefusedError` for stale/incomplete/failed
    reports unless ``allow_noncurrent=True``, which renders a banner
    stating the result is not current and labels the verdict as the
    verdict at review time only. The result never exceeds
    ``max_chars``; any truncation is explicitly marked with counts.

    Built-in headings, advisory notice, and verdict/severity labels use
    the fixed Traditional Chinese catalog (#57). Canonical schema enums,
    paths, SHAs and the publication marker stay unchanged. The visible
    comment keeps a compact model/token/elapsed line instead of a
    metadata table. The public feedback run ID (#80) is mandatory
    chrome and every finding block carries its public finding ID;
    the raw internal run nonce and request identity stay in
    diagnostics. ``summary_template`` is a trusted custom template
    with finite placeholders ({heading} {advisory} {verdict}
    {coverage} {metrics} {summary} {findings} {suggestions}
    {identity} {marker}); the advisory notice, the non-current
    banner (when ``allow_noncurrent``), the identity block and the
    marker are renderer-owned chrome, restored whenever the template
    omits them or hides them in an HTML comment, so a custom
    template can never drop the advisory/non-current warnings or
    the feedback address.
    """
    if (
        isinstance(max_chars, bool)
        or not isinstance(max_chars, int)
        or max_chars < MIN_MAX_CHARS
    ):
        raise ValueError(f"max_chars must be an integer >= {MIN_MAX_CHARS}")
    if (
        isinstance(max_findings, bool)
        or not isinstance(max_findings, int)
        or max_findings < 0
    ):
        raise ValueError("max_findings must be a non-negative integer")
    from oar.locale import (
        markdown_catalog,
        severity_label,
        verdict_label as localized_verdict,
    )

    catalog = markdown_catalog()
    not_recorded = str(catalog["not_recorded"])
    unavailable = str(catalog["unavailable"])
    summary_label = str(catalog["section_summary"])

    status = _status_of(report)
    current = status is ExecutionStatus.COMPLETED
    if not current and not allow_noncurrent:
        _check_publishable(report)  # raises with the precise reason
    if current:
        _check_publishable(report)

    secrets = tuple(s for s in known_secrets if isinstance(s, str) and s)

    def esc(value: object, limit: int = MAX_FIELD_CHARS) -> str:
        return escape_markdown(value, known_secrets=secrets, max_chars=limit)

    def esc_prose(value: object, limit: int) -> str:
        return escape_review_prose(
            value, known_secrets=secrets, max_chars=limit
        )

    findings = tuple(getattr(report, "findings", ()) or ())
    marker = idempotency_marker(report)
    try:
        identity = identity_for_report(report)
    except FeedbackError as exc:
        raise PublishRefusedError(
            "refusing to publish: feedback identity cannot be derived "
            "({0})".format(exc.code),
            marker=marker,
        )
    verdict = getattr(report, "verdict", Verdict.UNDETERMINED)
    verdict_text = localized_verdict(verdict)

    coverage_complete = (
        isinstance(report.coverage, Coverage)
        and not report.coverage.implies_incomplete()
    ) or (
        isinstance(report.coverage, str) and report.coverage == "complete"
    )
    if coverage_complete:
        # Diff coverage only; the label says so explicitly (#75).
        coverage_display = str(catalog["coverage_complete"])
    elif isinstance(report.coverage, str) and report.coverage:
        coverage_display = (
            str(catalog["coverage_incomplete"])
            if report.coverage == "incomplete"
            else esc(report.coverage)
        )
    else:
        coverage_display = str(catalog["coverage_incomplete"])
    limitation_count = _coverage_limitation_count(report)
    if limitation_count:
        # Bounded safe indication only: a count, never limitation
        # text (which may name sensitive missing context). The
        # coverage line is mandatory, so truncation cannot drop it.
        coverage_display += str(
            catalog["coverage_limitations_note"]
        ).format(count=limitation_count)

    usage = getattr(report, "usage", None)
    metrics_line = str(catalog["metrics_line"]).format(
        model=esc(report.actual_model) or not_recorded,
        prompt=_token_display(usage, "prompt_tokens", unavailable),
        completion=_token_display(usage, "completion_tokens", unavailable),
        total=_token_display(usage, "total_tokens", unavailable),
        elapsed=_elapsed_display(report, catalog),
    )

    advisory_line = str(catalog["advisory_notice"])
    # Renderer-owned chrome a custom template can never omit: the
    # advisory notice always, plus the non-current banner for an
    # allow_noncurrent preview.
    chrome_blocks: List[str] = []
    mandatory_lines: List[str] = []
    if current:
        mandatory_lines.append(str(catalog["heading_current"]))
    else:
        not_current_block = "\n\n".join(
            [
                str(catalog["heading_not_current"]),
                str(catalog["not_current_body"]).format(
                    status=esc(status.value if status else "unknown")
                ),
            ]
        )
        chrome_blocks.append(not_current_block)
        mandatory_lines.extend(not_current_block.split("\n"))
    chrome_blocks.append(advisory_line)
    mandatory_lines.append("")
    mandatory_lines.append(advisory_line)
    mandatory_lines.append("")
    verdict_line = str(
        catalog["verdict_current"] if current else catalog["verdict_not_current"]
    ).format(label=verdict_text)
    mandatory_lines.append(verdict_line)
    mandatory_lines.append("")
    coverage_line = str(catalog["coverage_line"]).format(label=coverage_display)
    mandatory_lines.append(coverage_line)
    mandatory_lines.append("")
    mandatory_lines.append(metrics_line)
    mandatory_lines.append("")
    mandatory_lines.append(
        str(catalog["run_id_label"]).format(id=identity.run_id)
    )
    mandatory_lines.append("")
    mandatory_lines.append(
        str(catalog["feedback_hint"]).format(run_id=identity.run_id)
    )
    missed_link = feedback_link(report, identity.run_id) if current else ""
    if missed_link:
        mandatory_lines.extend(["", missed_link])
        chrome_blocks.append(missed_link)
    if not current and getattr(report, "error_stage", ""):
        mandatory_lines.append("")
        mandatory_lines.append(
            str(catalog["error_stage_line"]).format(
                stage=esc(report.error_stage)
            )
        )

    summary = esc_prose(report.summary, MAX_SUMMARY_CHARS)
    summary_section = [
        "",
        str(catalog["summary_heading"]),
        "",
        summary or str(catalog["no_summary"]),
    ]
    findings_header = [
        "",
        str(catalog["findings_heading"]).format(count=len(findings)),
        "",
    ]

    # Each finding is one independent numbered block with blank lines
    # before/after. Canonical OAR-08 field names (summary/start_line)
    # and legacy OAR-07 names (message/line) both render.
    blocks: List[List[str]] = []
    for index, finding in enumerate(findings[:max_findings], start=1):
        sev = _canonical_severity(getattr(finding, "severity", None))
        severity = (
            severity_label(sev.value)
            if sev is not None
            else str(catalog["unknown_severity"])
        )
        location = render_finding_location(
            finding,
            report,
            known_secrets=secrets,
            navigation_base_url=navigation_base_url,
            allow_http=allow_http,
        )
        message = esc_prose(
            getattr(finding, "message", "") or getattr(finding, "summary", ""),
            MAX_FINDING_TEXT_CHARS,
        )
        evidence = render_evidence_markdown(
            getattr(finding, "evidence", ""),
            known_secrets=secrets,
            max_chars=MAX_FINDING_TEXT_CHARS,
        )
        block = [
            "",
            str(catalog["finding_heading"]).format(index=index),
            "",
        ]
        link = feedback_link(report, identity.run_id, identity.finding_ids[index - 1])
        if current and link:
            block.extend([link, ""])
        # Public feedback finding ID (#80), not the internal id.
        block.extend(
            [
                str(catalog["finding_id_label"]).format(
                    id="`{0}`".format(identity.finding_ids[index - 1])
                ),
                "",
            ]
        )
        block.extend(
            [
                str(catalog["severity_label"]).format(label=severity),
                "",
                str(catalog["location_label"]).format(location=location),
                "",
            ]
        )
        cited = tuple(getattr(finding, "rule_ids", ()) or ())
        if cited:
            rendered_rules = ", ".join(
                esc(rule_id, 64) for rule_id in cited if isinstance(rule_id, str)
            )
            if rendered_rules:
                block.extend(
                    [
                        str(catalog["rule_refs_label"]).format(
                            rules=rendered_rules
                        ),
                        "",
                    ]
                )
        # #88 verified related-source citations: rendered as
        # rationale support only.  Location above and any inline
        # anchor remain derived solely from changed-diff evidence.
        source_refs = tuple(getattr(finding, "source_refs", ()) or ())
        rendered_refs = []
        for ref in source_refs[:8]:
            if isinstance(ref, dict):
                get = ref.get
            else:
                get = lambda key, _ref=ref: getattr(_ref, key, None)
            side = get("side")
            commit_sha = get("commit_sha")
            ref_path = get("path")
            ref_start = get("start_line")
            ref_end = get("end_line")
            digest = get("content_digest")
            if (
                side in ("old", "new")
                and isinstance(commit_sha, str)
                and isinstance(ref_path, str)
                and isinstance(ref_start, int)
                and not isinstance(ref_start, bool)
                and isinstance(ref_end, int)
                and not isinstance(ref_end, bool)
                and isinstance(digest, str)
            ):
                rendered_refs.append(
                    "`{0}:{1}:{2}-{3}@{4} {5}`".format(
                        esc(side, 8),
                        esc(ref_path, 512),
                        ref_start,
                        ref_end,
                        esc(commit_sha, 64),
                        esc(digest, 96),
                    )
                )
        if rendered_refs:
            block.extend(
                [
                    str(catalog["source_refs_label"]).format(
                        refs=", ".join(rendered_refs)
                    ),
                    "",
                ]
            )
        block.extend(
            [
                str(catalog["evidence_label"]),
                "",
            ]
        )
        if evidence:
            block.extend(evidence.split("\n"))
        else:
            block.append(not_recorded)
        block.extend(
            [
                "",
                str(catalog["recommendation_label"]),
                "",
                message or not_recorded,
                "",
            ]
        )
        blocks.append(block)
    if not findings:
        blocks = [[str(catalog["no_findings"])]]

    suggestions = tuple(getattr(report, "knowledge_suggestions", ()) or ())
    suggestion_blocks: List[List[str]] = []
    suggestions_header: List[str] = []
    if suggestions:
        suggestions_header = [
            "",
            str(catalog["suggestions_heading"]).format(count=len(suggestions)),
            "",
            str(catalog["suggestions_notice"]),
            "",
        ]
        action_labels = catalog.get("suggestion_actions") or {}
        for index, suggestion in enumerate(
            suggestions[:DEFAULT_MAX_SUGGESTIONS], start=1
        ):
            action = getattr(suggestion, "action", "")
            action_label = action
            if isinstance(action_labels, dict):
                action_label = str(action_labels.get(action, action))
            related = tuple(getattr(suggestion, "related_findings", ()) or ())
            internal_to_public = {
                getattr(item, "id", ""): identity.finding_ids[pos]
                for pos, item in enumerate(findings)
                if isinstance(getattr(item, "id", ""), str)
                and getattr(item, "id", "")
            }
            related_text = (
                ", ".join(
                    esc(internal_to_public.get(item, item), 128)
                    for item in related
                    if isinstance(item, str)
                )
                or str(catalog["findings_none"])
            )
            block = [
                "",
                str(catalog["suggestion_heading"]).format(
                    index=index,
                    id=esc(getattr(suggestion, "id", ""), 128) or not_recorded,
                ),
                "",
                str(catalog["suggestion_action_label"]).format(
                    label=esc(action_label, 64)
                ),
                "",
                str(catalog["suggestion_target_label"]).format(
                    target=esc(getattr(suggestion, "target", ""), 129)
                    or not_recorded
                ),
                "",
                str(catalog["suggestion_related_label"]).format(
                    findings=related_text
                ),
                "",
            ]
            cited = tuple(getattr(suggestion, "rule_ids", ()) or ())
            rendered_rules = ", ".join(
                esc(rule_id, 64) for rule_id in cited if isinstance(rule_id, str)
            )
            if rendered_rules:
                block.extend(
                    [
                        str(catalog["suggestion_rules_label"]).format(
                            rules=rendered_rules
                        ),
                        "",
                    ]
                )
            block.extend(
                [
                    str(catalog["suggestion_title_label"]).format(
                        title=esc_prose(
                            getattr(suggestion, "title", ""), 256
                        )
                        or not_recorded
                    ),
                    "",
                    str(catalog["suggestion_content_label"]),
                    "",
                ]
            )
            content = render_evidence_markdown(
                getattr(suggestion, "proposed_content", ""),
                known_secrets=secrets,
                max_chars=8000,
            )
            if content:
                block.extend(content.split("\n"))
            else:
                block.append(not_recorded)
            block.extend(
                [
                    "",
                    str(catalog["suggestion_rationale_label"]),
                    "",
                    esc_prose(getattr(suggestion, "rationale", ""), 2000)
                    or not_recorded,
                    "",
                ]
            )
            suggestion_blocks.append(block)

    footer = [
        "",
        "---",
        str(catalog["footer_generated"]),
        str(catalog["footer_marker"]).format(marker=esc(marker)),
        f"<!-- {marker} -->",
    ]

    if summary_template is not None:
        return _render_custom_template(
            summary_template,
            identity=identity,
            marker=marker,
            footer=footer,
            mandatory_lines=mandatory_lines,
            chrome_blocks=chrome_blocks,
            advisory_line=advisory_line,
            verdict_line=verdict_line,
            coverage_line=coverage_line,
            metrics_line=metrics_line,
            summary_section=summary_section,
            findings_header=findings_header,
            blocks=blocks,
            suggestions_header=suggestions_header,
            suggestion_blocks=suggestion_blocks,
            max_chars=max_chars,
        )

    def omitted_names(
        *, has_summary: bool, suggestions_shown: int = 0
    ) -> List[str]:
        names = []  # type: List[str]
        if not has_summary:
            names.append(summary_label)
        if suggestions and suggestions_shown < len(suggestions):
            names.append(str(catalog["section_suggestions"]))
        return names

    def truncation_lines(
        shown: int, omitted: List[str], suggestions_shown: int = 0
    ) -> List[str]:
        findings_cut = shown < len(findings)
        suggestions_cut = bool(suggestions) and suggestions_shown < len(suggestions)
        if not omitted and not findings_cut and not suggestions_cut:
            return []
        bits: List[str] = []
        if findings_cut:
            bits.append(
                str(catalog["truncation_showing_findings"]).format(
                    shown=shown, total=len(findings)
                )
            )
        if omitted:
            bits.append(
                str(catalog["truncation_sections_omitted"]).format(
                    names=", ".join(omitted)
                )
            )
        return [
            "",
            str(catalog["truncation_note"]).format(
                bits="; ".join(bits), max_chars=max_chars
            ),
        ]

    def assemble(
        sections: List[List[str]],
        shown: int,
        omitted: List[str],
        *,
        reserve_note: bool = False,
        suggestions_shown: int = 0,
    ) -> str:
        parts = list(mandatory_lines)
        for section in sections:
            parts = parts + section
        note = truncation_lines(shown, omitted, suggestions_shown)
        if reserve_note and not note:
            note = truncation_lines(
                min(shown, max(0, len(findings) - 1)) if findings else 0,
                omitted or [summary_label],
                suggestions_shown,
            )
        parts = parts + note
        return "\n".join(parts + footer) + "\n"

    blocks_shown = len(findings[:max_findings]) if findings else 0
    suggestions_shown_full = min(len(suggestions), DEFAULT_MAX_SUGGESTIONS)
    full_sections = [summary_section, findings_header] + blocks
    if suggestion_blocks:
        full_sections = full_sections + [suggestions_header] + suggestion_blocks
    full = assemble(
        full_sections,
        blocks_shown,
        [],
        suggestions_shown=suggestions_shown_full,
    )
    if len(full) <= max_chars:
        return full

    minimum = assemble([findings_header], 0, [summary_label], reserve_note=True)
    if len(minimum) > max_chars:
        raise PublishRefusedError(
            "refusing to render: mandatory review content and marker "
            f"do not fit in {max_chars} chars",
            marker=marker,
        )
    sections: List[List[str]] = []
    has_summary = False
    trial = assemble(
        [summary_section, findings_header],
        0,
        omitted_names(has_summary=True),
        reserve_note=True,
    )
    if len(trial) <= max_chars:
        sections.append(summary_section)
        has_summary = True
    sections.append(findings_header)
    shown = 0
    for block in blocks:
        is_finding = bool(findings)
        next_shown = shown + (1 if is_finding else 0)
        trial = assemble(
            sections + [block],
            next_shown,
            omitted_names(has_summary=has_summary),
            reserve_note=True,
        )
        if len(trial) > max_chars:
            break
        sections.append(block)
        if is_finding:
            shown += 1
    suggestions_shown = 0
    if suggestion_blocks and shown >= (len(findings[:max_findings]) if findings else 0):
        trial = assemble(
            sections + [suggestions_header],
            shown,
            omitted_names(has_summary=has_summary, suggestions_shown=0),
            reserve_note=True,
            suggestions_shown=0,
        )
        if len(trial) <= max_chars:
            sections.append(suggestions_header)
            for block in suggestion_blocks:
                next_shown = suggestions_shown + 1
                trial = assemble(
                    sections + [block],
                    shown,
                    omitted_names(
                        has_summary=has_summary, suggestions_shown=next_shown
                    ),
                    reserve_note=True,
                    suggestions_shown=next_shown,
                )
                if len(trial) > max_chars:
                    break
                sections.append(block)
                suggestions_shown = next_shown
    omitted = omitted_names(
        has_summary=has_summary, suggestions_shown=suggestions_shown
    )
    text = assemble(
        sections, shown, omitted, suggestions_shown=suggestions_shown
    )
    assert len(text) <= max_chars
    # Truncation is never silent once phase 2 runs.
    assert "[已截斷：" in text
    return text


def _classify(exc: Exception) -> bool:
    """Return True when the transport outcome is ambiguous."""
    if isinstance(exc, TransportError):
        if exc.http_status is not None:
            return _http_ambiguous(exc.http_status)
        return exc.ambiguous
    http_status = getattr(exc, "http_status", None)
    if http_status is not None:
        return _http_ambiguous(http_status)
    name = type(exc).__name__.lower()
    if "timeout" in name or isinstance(exc, (TimeoutError, ConnectionError, OSError)):
        return True
    # Unknown failure after the request may have been sent: unknown.
    return True


# Only these statuses are known definite rejections (request rejected
# before creation). Everything else -- 408/425, 409 (may already
# exist), 3xx, 2xx-as-error, 5xx, and any unknown/out-of-range status
# -- is ambiguous: the comment may already exist.
_DEFINITE_HTTP_STATUSES = frozenset(
    {400, 401, 403, 404, 405, 410, 411, 413, 414, 415, 422, 429, 431, 451}
)


def _http_ambiguous(http_status: object) -> bool:
    if isinstance(http_status, bool) or not isinstance(http_status, int):
        return True
    return http_status not in _DEFINITE_HTTP_STATUSES


class CommentPublisher:
    """Publish one completed report as one comment; never retries.

    ``dry_run=True`` (the default) renders and records the preview but
    performs no transport write, returning a receipt with explicit
    ``published=False`` status; the review engine therefore reports
    ``published=False`` for a dry-run publisher on its publish path.
    """

    def __init__(
        self,
        transport: Optional[CommentTransport] = None,
        *,
        dry_run: bool = True,
        known_secrets: Sequence[str] = (),
        max_chars: int = DEFAULT_MAX_CHARS,
        max_findings: int = DEFAULT_MAX_FINDINGS,
        navigation_base_url: str = "",
        allow_http: bool = False,
        inline_enabled: bool = False,
        inline_max_comments: int = 20,
        onedev_client: Any = None,
        request_id: Optional[int] = None,
        project_id: Optional[int] = None,
        freshness_check: Optional[Callable[[ReviewReport], None]] = None,
        identity_check: Optional[Callable[[], Any]] = None,
        verified_contract: Any = None,
        inline_server: str = "",
        summary_template: Optional[str] = None,
    ) -> None:
        if not dry_run and transport is None:
            raise ValueError(
                "a transport is required when dry_run=False; "
                "there is no built-in live transport"
            )
        self._transport = transport
        self._dry_run = dry_run
        self._known_secrets = tuple(
            s for s in known_secrets if isinstance(s, str) and s
        )
        self._max_chars = max_chars
        self._max_findings = max_findings
        self._navigation_base_url = (
            navigation_base_url if isinstance(navigation_base_url, str) else ""
        )
        self._allow_http = bool(allow_http)
        self._inline_enabled = bool(inline_enabled)
        self._inline_max_comments = (
            inline_max_comments
            if isinstance(inline_max_comments, int)
            and not isinstance(inline_max_comments, bool)
            and inline_max_comments > 0
            else 20
        )
        self._onedev_client = onedev_client
        self._request_id = request_id
        self._project_id = project_id
        self._freshness_check = freshness_check
        self._identity_check = identity_check
        self._verified_contract = verified_contract
        self._inline_server = (
            inline_server if isinstance(inline_server, str) else ""
        )
        self._summary_template = summary_template
        self.last_preview: str = ""
        self.last_inline_diagnostic: str = ""
        self.last_inline_receipts: Tuple[Any, ...] = ()
        self.last_inline_counts: Any = None

    @property
    def dry_run(self) -> bool:
        return self._dry_run

    def preview(self, report: ReviewReport) -> str:
        """Render exactly what would be posted; no writes."""
        body = render_markdown(
            report,
            known_secrets=self._known_secrets,
            max_chars=self._max_chars,
            max_findings=self._max_findings,
            navigation_base_url=self._navigation_base_url,
            allow_http=self._allow_http,
            summary_template=self._summary_template,
        )
        self.last_preview = body
        return body

    def publish(
        self, report: ReviewReport, user_id: Optional[int] = None
    ) -> PublishReceipt:
        """Publish once, or raise a classified :class:`PublishError`.

        Refusals happen before any write. Transport failures are
        classified definite vs ambiguous; there is no silent retry in
        either case. Ambiguous failures carry the idempotency marker
        so the caller can check for an existing comment first.

        For OneDev writes, ``user_id`` must already be resolved before
        the final freshness check (engine ordering); dry-run ignores it
        and never performs identity lookup.
        """
        _check_publishable(report)
        marker = idempotency_marker(report)
        body = self.preview(report)
        if self._dry_run:
            # Preview only: explicit published=False so the engine
            # reports published=False despite the nonempty receipt id.
            # Inline comments stay unwritten even when enabled.
            self.last_inline_diagnostic = (
                "inline_comments_dry_run: zero writes"
                if self._inline_enabled
                else ""
            )
            return PublishReceipt(
                receipt_id=f"dry-run:{marker.rsplit('digest=', 1)[-1]}",
                published=False,
                publication_outcome="dry_run",
            )
        assert self._transport is not None
        # Never publish mock/simulated results through the OneDev adapter
        # (issue #33). MockTransport remains available for offline tests.
        mode = getattr(report, "mode", "")
        if mode in ("mock", "simulated") and isinstance(
            self._transport, OneDevCommentTransport
        ):
            raise PublishRefusedError(
                "refusing to publish mock/simulated results to OneDev; "
                "synthetic reviews cannot write to a real pull request",
                marker=marker,
            )
        inline_assessment = None
        inline_plan = None
        if self._inline_enabled:
            from oar.inline_comments import assess_inline_api, build_inline_plan

            if self._freshness_check is None or self._identity_check is None:
                raise PublishRefusedError(
                    "inline publication requires identity and freshness "
                    "rechecks immediately before every write",
                    marker=marker,
                )
            inline_assessment = assess_inline_api(
                self._onedev_client,
                self._request_id or 0,
                verified_contract=self._verified_contract,
                actual_server=self._inline_server,
            )
            self.last_inline_diagnostic = inline_assessment.reason
            if inline_assessment.status == "supported":
                inline_plan = build_inline_plan(
                    report,
                    max_comments=self._inline_max_comments,
                    known_secrets=self._known_secrets,
                )
        self._recheck_before_write(report, user_id, marker=marker)
        try:
            receipt = self._transport.post_comment(
                project=report.project,
                pr_number=report.pr_number,
                body=body,
                user_id=user_id,
            )
        except PublishError:
            raise
        except Exception as exc:
            if _classify(exc):
                raise AmbiguousPublishError(
                    "publication outcome unknown "
                    f"({type(exc).__name__}); the comment may already "
                    "exist -- search for the idempotency marker "
                    "before any manual re-publish, do not retry "
                    "blindly",
                    marker=marker,
                ) from exc
            raise DefinitePublishError(
                "publication was rejected and no comment was created "
                f"({type(exc).__name__})",
                marker=marker,
            ) from exc
        # Validate the original type/value: bool/0/negative/object/
        # float/bytes are malformed, never stringified into validity.
        if isinstance(receipt, bool) or not isinstance(receipt, (str, int)):
            receipt_id = ""
        elif isinstance(receipt, int):
            receipt_id = str(receipt) if receipt > 0 else ""
        else:
            receipt_id = receipt.strip()
        if (
            not receipt_id
            or len(receipt_id) > MAX_RECEIPT_ID_CHARS
            or _CONTROL_RE.search(receipt_id)
        ):
            raise AmbiguousPublishError(
                "transport returned a malformed receipt; publication "
                "outcome unknown -- search for the idempotency "
                "marker before any manual re-publish",
                marker=marker,
            )
        if not self._inline_enabled:
            return PublishReceipt(
                receipt_id=receipt_id,
                publication_outcome="summary_only",
                publication_marker=marker,
            )
        return self._publish_inline_after_summary(
            report,
            marker=marker,
            summary_receipt_id=receipt_id,
            assessment=inline_assessment,
            plan=inline_plan,
            user_id=user_id,
        )

    def _recheck_before_write(self, report, user_id, *, marker):
        # type: (ReviewReport, Optional[int], str) -> None
        """Recheck identity and SHAs immediately before a write."""
        if self._identity_check is not None:
            try:
                current_id = self._identity_check()
            except Exception as exc:
                raise PublishRefusedError(
                    "could not recheck authenticated publisher identity "
                    "immediately before publication",
                    marker=marker,
                ) from exc
            if (
                isinstance(current_id, bool)
                or not isinstance(current_id, int)
                or current_id <= 0
            ):
                raise PublishRefusedError(
                    "authenticated publisher identity is malformed",
                    marker=marker,
                )
            if user_id is not None and current_id != user_id:
                raise PublishRefusedError(
                    "authenticated publisher identity changed before "
                    "publication",
                    marker=marker,
                )
        if self._freshness_check is not None:
            try:
                self._freshness_check(report)
            except Exception as exc:
                err = PublishRefusedError(
                    "source or target SHA moved or could not be rechecked "
                    "immediately before publication",
                    marker=marker,
                )
                err.stale = True  # type: ignore[attr-defined]
                raise err from exc

    def _publish_inline_after_summary(
        self,
        report: ReviewReport,
        *,
        marker: str,
        summary_receipt_id: str,
        assessment: Any,
        plan: Any,
        user_id: Optional[int] = None,
    ) -> PublishReceipt:
        from oar.inline_comments import (
            API_SUPPORTED,
            OUTCOME_COMPLETE,
            OUTCOME_SUMMARY_ONLY,
            InlineItemReceipt,
            count_inline_receipts,
        )

        def _item_receipt(item, outcome, receipt_id="", reason=""):
            return InlineItemReceipt(
                finding_index=item.finding_index,
                finding_id=getattr(item, "finding_id", "") or "",
                outcome=outcome,
                receipt_id=receipt_id,
                reason=reason,
            )

        def _finish_partial(message, receipts, *, stale=False, ambiguous=False):
            counts = count_inline_receipts(plan, receipts)
            self.last_inline_receipts = tuple(receipts)
            self.last_inline_counts = counts
            raise PartialPublishError(
                message,
                marker=marker,
                summary_receipt_id=summary_receipt_id,
                inline_receipts=receipts,
                inline_counts=counts,
                stale=stale,
                ambiguous=ambiguous,
            )

        def _receipt(outcome, detail):
            counts = count_inline_receipts(plan, self.last_inline_receipts)
            self.last_inline_counts = counts
            return PublishReceipt(
                receipt_id=summary_receipt_id,
                published=True,
                publication_outcome=outcome,
                publication_detail=detail,
                publication_marker=marker,
                inline_receipts=tuple(self.last_inline_receipts),
                inline_planned=counts.planned,
                inline_created=counts.created,
                inline_skipped=counts.skipped,
                inline_capped=counts.capped,
                inline_failed=counts.failed,
                inline_unknown=counts.unknown,
                inline_not_attempted=counts.not_attempted,
            )

        if assessment is None or assessment.status != API_SUPPORTED or plan is None:
            detail = (
                assessment.reason
                if assessment is not None
                else "inline_comments_unverified: API was not assessed"
            )
            self.last_inline_diagnostic = detail
            return _receipt(OUTCOME_SUMMARY_ONLY, detail)
        if (
            isinstance(self._project_id, bool)
            or not isinstance(self._project_id, int)
            or self._project_id <= 0
            or isinstance(self._request_id, bool)
            or not isinstance(self._request_id, int)
            or self._request_id <= 0
        ):
            self.last_inline_diagnostic = (
                "inline_comments_unverified: missing project or request id"
            )
            return _receipt(OUTCOME_SUMMARY_ONLY, self.last_inline_diagnostic)
        receipts = []  # type: List[Any]
        merge_base = getattr(report, "merge_base_sha", "") or ""
        source_sha = getattr(report, "source_sha", "") or ""
        for index, item in enumerate(plan.items):
            try:
                self._recheck_before_write(report, user_id, marker=marker)
            except Exception as exc:
                receipts.append(
                    _item_receipt(
                        item,
                        "not_attempted",
                        reason="stale_or_freshness_check_failed",
                    )
                )
                for remaining in plan.items[index + 1 :]:
                    receipts.append(
                        _item_receipt(
                            remaining,
                            "not_attempted",
                            reason="stopped_after_stale_check",
                        )
                    )
                _finish_partial(
                    "inline publication stopped: identity or source/target "
                    "SHA moved or could not be rechecked; already-created "
                    "comments were not deleted",
                    receipts,
                    stale=True,
                )
            try:
                created = self._onedev_client.create_code_comment(
                    project_id=self._project_id,
                    content=item.content,
                    commit_hash=item.commit_hash,
                    path=item.path,
                    from_row=item.from_row,
                    to_row=item.to_row,
                    old_commit_hash=merge_base,
                    new_commit_hash=source_sha,
                    pull_request_id=self._request_id,
                )
            except Exception as exc:
                outcome = "unknown" if _classify(exc) else "failed"
                receipts.append(
                    _item_receipt(item, outcome, reason=type(exc).__name__)
                )
                for remaining in plan.items[index + 1 :]:
                    receipts.append(
                        _item_receipt(
                            remaining,
                            "not_attempted",
                            reason="stopped_after_failure",
                        )
                    )
                _finish_partial(
                    "inline publication stopped after a {0} write; "
                    "already-created comments were not deleted and "
                    "must be reconciled manually using the marker".format(
                        outcome
                    ),
                    receipts,
                    ambiguous=_classify(exc),
                )
            if isinstance(created, bool) or not isinstance(created, int) or created <= 0:
                receipts.append(
                    _item_receipt(item, "unknown", reason="malformed_receipt")
                )
                for remaining in plan.items[index + 1 :]:
                    receipts.append(
                        _item_receipt(
                            remaining,
                            "not_attempted",
                            reason="stopped_after_malformed_receipt",
                        )
                    )
                _finish_partial(
                    "inline publication returned a malformed receipt; "
                    "outcome unknown -- search for the marker before "
                    "any manual re-publish",
                    receipts,
                    ambiguous=True,
                )
            receipts.append(
                _item_receipt(item, "created", receipt_id=str(created))
            )
        self.last_inline_receipts = tuple(receipts)
        return _receipt(OUTCOME_COMPLETE, assessment.reason)

