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
  images, code fences, mentions, autolinks) are escaped.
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
from oar.compat import dataclass, field
from oar.compat import Protocol
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple, Union

from oar.diagnostics import ExecutionStatus, redact_secrets
from oar.llm import RESPONSE_MODES, SUCCESS_FINISH_REASONS
from oar.result import Coverage, Severity, ValidationError, parse_severity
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
    "escape_bilingual_markdown",
    "escape_markdown",
    "idempotency_marker",
    "render_markdown",
]

# OneDev's real comment size limit is unverified; stay well below
# common limits and always mark truncation explicitly.
DEFAULT_MAX_CHARS = 12000
MIN_MAX_CHARS = 1000
DEFAULT_MAX_FINDINGS = 50
MAX_SUMMARY_CHARS = 2000
MAX_FINDING_TEXT_CHARS = 1000
MAX_FIELD_CHARS = 256
MAX_PATH_CHARS = 512
MAX_RECEIPT_ID_CHARS = 256

_SHA_RE = re.compile(r"[0-9a-f]{40}|[0-9a-f]{64}")
_CONTROL_RE = re.compile(r"[\x00-\x1f\x7f-\x9f\u2028\u2029]")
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
    over-long input is cut with an explicit bilingual truncated marker.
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


_BILINGUAL_BREAK = "\n\n"


def escape_bilingual_markdown(
    value: object,
    *,
    known_secrets: Sequence[str] = (),
    max_chars: int = MAX_FIELD_CHARS,
) -> str:
    """Escape bilingual summary/finding text for Markdown.

    The trusted locale instruction asks the model for Traditional
    Chinese, then a newline, then English. ``escape_markdown`` collapses
    newlines for injection safety, so this helper splits on the first
    line break, escapes/redacts each language part independently, and
    rejoins with one renderer-owned paragraph break. No break is
    invented when the model emits a single block. Bounds and escaping
    stay as strong as :func:`escape_markdown`.
    """
    text = value if isinstance(value, str) else ""
    if not text:
        return ""
    parts = re.split(r"\r\n|\n|\r", text, 1)
    if len(parts) == 1:
        return escape_markdown(
            parts[0], known_secrets=known_secrets, max_chars=max_chars
        )
    zh_raw, en_raw = parts[0], parts[1]
    join = _BILINGUAL_BREAK
    # Prefer the full escaped pair when it already fits the field bound.
    # Only allocate/truncate when the combined text exceeds max_chars
    # (avoid needless 50/50 cuts on asymmetric valid pairs).
    zh_full = escape_markdown(
        zh_raw, known_secrets=known_secrets, max_chars=max_chars
    )
    en_full = escape_markdown(
        en_raw, known_secrets=known_secrets, max_chars=max_chars
    )
    if not zh_full:
        return en_full
    if not en_full:
        return zh_full
    combined = zh_full + join + en_full
    if len(combined) <= max_chars:
        return combined
    available = max(0, max_chars - len(join))
    zh_budget = max(1, available // 2)
    en_budget = max(1, available - zh_budget)
    zh_esc = escape_markdown(
        zh_raw, known_secrets=known_secrets, max_chars=zh_budget
    )
    en_esc = escape_markdown(
        en_raw, known_secrets=known_secrets, max_chars=en_budget
    )
    if not zh_esc:
        return en_esc
    if not en_esc:
        return zh_esc
    return zh_esc + join + en_esc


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


def _usage_text(report: ReviewReport) -> str:
    usage = getattr(report, "usage", None)
    parts = []
    for name in ("prompt_tokens", "completion_tokens", "total_tokens"):
        value = getattr(usage, name, None)
        if isinstance(value, int) and not isinstance(value, bool) and value >= 0:
            parts.append(f"{name}={value}")
    return ", ".join(parts)


def render_markdown(
    report: ReviewReport,
    *,
    known_secrets: Sequence[str] = (),
    max_chars: int = DEFAULT_MAX_CHARS,
    max_findings: int = DEFAULT_MAX_FINDINGS,
    allow_noncurrent: bool = False,
) -> str:
    """Render the advisory comment body for ``report``.

    Raises :class:`PublishRefusedError` for stale/incomplete/failed
    reports unless ``allow_noncurrent=True``, which renders a banner
    stating the result is not current and labels the verdict as the
    verdict at review time only. The result never exceeds
    ``max_chars``; any truncation is explicitly marked with counts.

    Built-in headings, advisory notice, and verdict/severity labels use
    the fixed Traditional Chinese + English catalog (#36). Canonical
    schema enums, paths, SHAs and the publication marker stay unchanged.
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
    section_labels = {
        "Usage": str(catalog["section_usage"]),
        "Knowledge": str(catalog["section_knowledge"]),
        "Knowledge digest": str(catalog["section_knowledge_digest"]),
        "Error stage": str(catalog["section_error_stage"]),
        "Summary": str(catalog["section_summary"]),
    }

    status = _status_of(report)
    current = status is ExecutionStatus.COMPLETED
    if not current and not allow_noncurrent:
        _check_publishable(report)  # raises with the precise reason
    if current:
        _check_publishable(report)

    secrets = tuple(s for s in known_secrets if isinstance(s, str) and s)

    def esc(value: object, limit: int = MAX_FIELD_CHARS) -> str:
        return escape_markdown(value, known_secrets=secrets, max_chars=limit)

    def esc_bilingual(value: object, limit: int) -> str:
        return escape_bilingual_markdown(
            value, known_secrets=secrets, max_chars=limit
        )

    findings = tuple(getattr(report, "findings", ()) or ())
    marker = idempotency_marker(report)
    verdict = getattr(report, "verdict", Verdict.UNDETERMINED)
    verdict_text = localized_verdict(verdict)
    counts = {
        sev: sum(
            1
            for f in findings
            if (_canonical_severity(getattr(f, "severity", None)) or Severity.INFO).value == sev
            and _canonical_severity(getattr(f, "severity", None)) is not None
        )
        for sev in _SEVERITIES
    }
    counts_text = ", ".join(
        "{0}={1}".format(severity_label(sev), counts[sev])
        for sev in _SEVERITIES
        if counts[sev]
    ) or str(catalog["findings_none"])

    coverage_complete = (
        isinstance(report.coverage, Coverage)
        and not report.coverage.implies_incomplete()
    ) or (
        isinstance(report.coverage, str) and report.coverage == "complete"
    )
    if coverage_complete:
        coverage_display = str(catalog["coverage_complete"])
    elif isinstance(report.coverage, str) and report.coverage:
        # Non-complete string form: keep canonical token escaped, then
        # bilingual incomplete label when it is the incomplete sentinel.
        coverage_display = (
            str(catalog["coverage_incomplete"])
            if report.coverage == "incomplete"
            else esc(report.coverage)
        )
    else:
        coverage_display = str(catalog["coverage_incomplete"])

    lines: List[str] = []
    if current:
        lines.append(str(catalog["heading_current"]))
    else:
        lines.append(str(catalog["heading_not_current"]))
        lines.append("")
        lines.append(
            str(catalog["not_current_body"]).format(
                status=esc(status.value if status else "unknown")
            )
        )
    lines.append("")
    lines.append(str(catalog["advisory_notice"]))
    lines.append("")
    if current:
        lines.append(str(catalog["verdict_current"]).format(label=verdict_text))
    else:
        lines.append(
            str(catalog["verdict_not_current"]).format(label=verdict_text)
        )
    lines.append("")
    lines.append("| Field | Value |")
    lines.append("| --- | --- |")
    rows = [
        ("Actual model", esc(report.actual_model) or not_recorded),
        ("Requested model alias", esc(report.requested_model) or not_recorded),
        ("Mode", esc(report.mode) or not_recorded),
        ("Run ID", esc(report.run_id) or not_recorded),
        ("Request ID", esc(report.request_id) or not_recorded),
        ("Finish reason", esc(report.finish_reason) or not_recorded),
        ("Coverage", coverage_display or not_recorded),
        ("Project", esc(report.project)),
        ("Pull request", str(report.pr_number)),
        ("Source SHA", esc(report.source_sha)),
        ("Target SHA", esc(report.target_sha)),
        ("Merge-base SHA", esc(report.merge_base_sha)),
        ("Diff evidence", esc(report.diff_evidence_source) or not_recorded),
        ("Findings", f"{len(findings)} ({counts_text})"),
    ]
    optional_rows: List[Tuple[str, str]] = []
    usage_text = _usage_text(report)
    if usage_text:
        optional_rows.append((section_labels["Usage"], esc(usage_text)))
    knowledge = tuple(getattr(report, "knowledge_names", ()) or ())
    if knowledge:
        optional_rows.append(
            (
                section_labels["Knowledge"],
                ", ".join(esc(name) for name in knowledge[:16])
                + (f" (+{len(knowledge) - 16} more)" if len(knowledge) > 16 else ""),
            )
        )
    if getattr(report, "knowledge_digest", ""):
        optional_rows.append(
            (
                section_labels["Knowledge digest"],
                esc(report.knowledge_digest),
            )
        )
    if not current and getattr(report, "error_stage", ""):
        optional_rows.append(
            (section_labels["Error stage"], esc(report.error_stage))
        )
    mandatory_lines = lines + [f"| {n} | {v} |" for n, v in rows]

    summary = esc_bilingual(report.summary, MAX_SUMMARY_CHARS)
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

    def _bilingual_block_lines(prefix, body):
        # type: (str, str) -> List[str]
        """Attach escaped bilingual body as separate paragraphs.

        A blank line between language parts is a renderer-owned hard
        paragraph break (not a Markdown soft break from a single
        newline + indent), so OneDev shows Chinese and English on
        distinct visual lines while each part stays escaped.
        """
        if not body:
            return [prefix] if prefix else []
        parts = body.split(_BILINGUAL_BREAK)
        if len(parts) == 1:
            return [prefix + parts[0]] if prefix else [parts[0]]
        return [prefix + parts[0], "", parts[1]]

    # Each finding is one whole block (never split, evidence never
    # orphaned). Canonical OAR-08 field names (summary/start_line)
    # and legacy OAR-07 names (message/line) both render.
    blocks: List[List[str]] = []
    evidence_label = str(catalog["evidence_label"])
    for index, finding in enumerate(findings[:max_findings], start=1):
        sev = _canonical_severity(getattr(finding, "severity", None))
        severity = (
            severity_label(sev.value)
            if sev is not None
            else str(catalog["unknown_severity"])
        )
        path = (
            esc(getattr(finding, "path", ""), MAX_PATH_CHARS)
            or str(catalog["unknown_path"])
        )
        line_no = getattr(finding, "line", None)
        if line_no is None:
            line_no = getattr(finding, "start_line", None)
        location = path + (
            f":{line_no}"
            if isinstance(line_no, int)
            and not isinstance(line_no, bool)
            and line_no > 0
            else ""
        )
        message = esc_bilingual(
            getattr(finding, "message", "") or getattr(finding, "summary", ""),
            MAX_FINDING_TEXT_CHARS,
        )
        evidence = esc_bilingual(
            getattr(finding, "evidence", ""), MAX_FINDING_TEXT_CHARS
        )
        block = _bilingual_block_lines(
            "{0}\\. **{1}** {2} — ".format(index, severity, location),
            message,
        )
        if evidence:
            block.extend(
                _bilingual_block_lines(
                    "   {0}: ".format(evidence_label), evidence
                )
            )
        blocks.append(block)
    if not findings:
        blocks = [[str(catalog["no_findings"])]]

    footer = [
        "",
        "---",
        "Generated by OneDev AI Reviewer (advisory). Before "
        "re-publishing after an ambiguous failure, search existing "
        "comments for the marker below to avoid duplicates.",
        f"Idempotency marker: {esc(marker)}",
        f"<!-- {marker} -->",
    ]

    def omitted_names(
        optional: List[Tuple[str, str]], *, has_summary: bool
    ) -> List[str]:
        """Optional attribution rows and Summary dropped to fit."""
        chosen = {name for name, _ in optional}
        names = [name for name, _ in optional_rows if name not in chosen]
        if not has_summary:
            names.append(section_labels["Summary"])
        return names

    def truncation_lines(shown: int, omitted: List[str]) -> List[str]:
        findings_cut = shown < len(findings)
        if not omitted and not findings_cut:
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
        optional: List[Tuple[str, str]],
        sections: List[List[str]],
        shown: int,
        omitted: List[str],
        *,
        reserve_note: bool = False,
    ) -> str:
        parts = mandatory_lines + [f"| {n} | {v} |" for n, v in optional]
        for section in sections:
            parts = parts + section
        note = truncation_lines(shown, omitted)
        if reserve_note and not note:
            # Mid-pack: keep budget for a note that may be required once
            # later optional rows/sections/findings are dropped.
            note = truncation_lines(
                min(shown, max(0, len(findings) - 1)) if findings else 0,
                omitted or [section_labels["Summary"]],
            )
        parts = parts + note
        return "\n".join(parts + footer) + "\n"

    # Phase 1: everything that will be rendered fits → only note when
    # max_findings already dropped findings (shown < total).
    blocks_shown = len(findings[:max_findings]) if findings else 0
    full_sections = [summary_section, findings_header] + blocks
    full = assemble(optional_rows, full_sections, blocks_shown, [])
    if len(full) <= max_chars:
        return full

    # Phase 2: truncate. Reserve note budget on every trial so omitted
    # optional rows/Summary cannot silently disappear when all findings
    # still fit. Optional rows/sections/findings are added whole only.
    minimum = assemble([], [findings_header], 0, ["Summary"], reserve_note=True)
    if len(minimum) > max_chars:
        raise PublishRefusedError(
            "refusing to render: mandatory attribution and marker "
            f"do not fit in {max_chars} chars",
            marker=marker,
        )
    chosen_optional: List[Tuple[str, str]] = []
    for row in optional_rows:
        trial_optional = chosen_optional + [row]
        trial = assemble(
            trial_optional,
            [findings_header],
            0,
            omitted_names(trial_optional, has_summary=False),
            reserve_note=True,
        )
        if len(trial) <= max_chars:
            chosen_optional.append(row)
    sections: List[List[str]] = []
    has_summary = False
    trial = assemble(
        chosen_optional,
        [summary_section, findings_header],
        0,
        omitted_names(chosen_optional, has_summary=True),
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
            chosen_optional,
            sections + [block],
            next_shown,
            omitted_names(chosen_optional, has_summary=has_summary),
            reserve_note=True,
        )
        if len(trial) > max_chars:
            break
        sections.append(block)
        if is_finding:
            shown += 1
    omitted = omitted_names(chosen_optional, has_summary=has_summary)
    text = assemble(chosen_optional, sections, shown, omitted)
    assert len(text) <= max_chars
    # Truncation is never silent once phase 2 runs.
    assert "[已截斷 / Truncated:" in text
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
        self.last_preview: str = ""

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
            return PublishReceipt(
                receipt_id=f"dry-run:{marker.rsplit('digest=', 1)[-1]}",
                published=False,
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
        return PublishReceipt(receipt_id=receipt_id)
