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
- The comment is size-bounded with an explicit truncation marker and
  findings count; truncation is never silent.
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

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass, field
from typing import Any, Callable, Protocol, Sequence

from oar.diagnostics import ExecutionStatus, redact_secrets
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

_VERDICT_LABELS = {
    Verdict.NO_FINDINGS: "No findings",
    Verdict.CHANGES_SUGGESTED: "Changes suggested",
    Verdict.CHANGES_REQUIRED: "Changes required",
    Verdict.UNDETERMINED: "Undetermined",
}
_SEVERITIES = ("critical", "major", "minor", "info")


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
        http_status: int | None = None,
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
        self, *, project: str, pr_number: int, body: str
    ) -> str | int:
        ...


@dataclass
class MockTransport:
    """Offline transport for tests/dry runs; records every call."""

    error: Exception | None = None
    receipt_id: str = ""
    calls: list[dict[str, Any]] = field(default_factory=list)

    def post_comment(
        self, *, project: str, pr_number: int, body: str
    ) -> str:
        self.calls.append(
            {"project": project, "pr_number": pr_number, "body": body}
        )
        if self.error is not None:
            raise self.error
        return self.receipt_id or f"mock-comment-{len(self.calls)}"


class OneDevCommentTransport:
    """Adapt the provisional OneDev client comment shape (unverified).

    ``client`` is duck-typed: anything with
    ``create_pull_request_comment(request_id, content) -> int`` (the
    OAR-02 client's provisional ``POST /pull-request-comments`` shape).
    OneDev's internal request id differs from the PR number, so the
    caller must inject ``resolve_request_id(project, pr_number)``.
    No live behaviour is claimed; verify against 16.5.8 via the probe
    before trusting this in production.
    """

    def __init__(
        self,
        client: Any,
        resolve_request_id: Callable[[str, int], int],
    ) -> None:
        self._client = client
        self._resolve = resolve_request_id

    def post_comment(
        self, *, project: str, pr_number: int, body: str
    ) -> str:
        # Resolution failure happens before any write: definite.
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
        # Client errors propagate; CommentPublisher classifies them by
        # http_status / timeout type (OneDevError carries http_status,
        # OneDevTimeoutError is a timeout).
        comment_id = self._client.create_pull_request_comment(
            request_id, body
        )
        return str(comment_id)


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
    over-long input is cut with an explicit ``[truncated]`` marker.
    """
    text = value if isinstance(value, str) else ""
    text = redact_secrets(text, list(known_secrets))
    text = _CONTROL_RE.sub(" ", text)
    text = " ".join(text.split())
    if len(text) > max_chars:
        text = text[:max_chars].rstrip() + " [truncated]"
    return _ESCAPE_RE.sub(r"\\\1", text)


def _marker_component(value: object) -> str:
    text = value if isinstance(value, str) else ""
    cleaned = _MARKER_SAFE_RE.sub("-", text).strip("-")[:128]
    return cleaned or "unknown"


def idempotency_marker(report: ReviewReport) -> str:
    """Stable duplicate-detection marker: run ID + SHAs + digest.

    Components are sanitised to ``[A-Za-z0-9._-]`` so untrusted values
    cannot break out of the HTML comment that carries the marker.
    """
    run = _marker_component(getattr(report, "run_id", ""))
    source = _marker_component(getattr(report, "source_sha", ""))
    target = _marker_component(getattr(report, "target_sha", ""))
    digest = hashlib.sha256(
        f"{run}\0{source}\0{target}".encode("utf-8", "replace")
    ).hexdigest()[:16]
    return (
        f"oar-review:v1 run={run} source={source} "
        f"target={target} digest={digest}"
    )


def _status_of(report: ReviewReport) -> ExecutionStatus | None:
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
    if getattr(report, "coverage", "") != "complete":
        raise PublishRefusedError(
            "refusing to publish: review coverage is not complete",
            marker=idempotency_marker(report),
        )
    verdict = getattr(report, "verdict", None)
    if verdict not in _VERDICT_LABELS or verdict is Verdict.UNDETERMINED:
        raise PublishRefusedError(
            "refusing to publish: verdict is undetermined",
            marker=idempotency_marker(report),
        )
    for name in ("run_id", "actual_model"):
        value = getattr(report, name, "")
        if not isinstance(value, str) or not value.strip():
            raise PublishRefusedError(
                f"refusing to publish: {name} attribution is missing "
                "and will not be fabricated",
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
    status = _status_of(report)
    current = status is ExecutionStatus.COMPLETED
    if not current and not allow_noncurrent:
        _check_publishable(report)  # raises with the precise reason
    if current:
        _check_publishable(report)

    secrets = tuple(s for s in known_secrets if isinstance(s, str) and s)

    def esc(value: object, limit: int = MAX_FIELD_CHARS) -> str:
        return escape_markdown(value, known_secrets=secrets, max_chars=limit)

    findings = tuple(getattr(report, "findings", ()) or ())
    marker = idempotency_marker(report)
    verdict = getattr(report, "verdict", Verdict.UNDETERMINED)
    verdict_label = _VERDICT_LABELS.get(verdict, "Undetermined")
    counts = {
        sev: sum(1 for f in findings if getattr(f, "severity", "") == sev)
        for sev in _SEVERITIES
    }
    counts_text = ", ".join(
        f"{sev}={counts[sev]}" for sev in _SEVERITIES if counts[sev]
    ) or "none"

    lines: list[str] = []
    if current:
        lines.append("## Advisory AI review")
    else:
        lines.append("## Advisory AI review (NOT CURRENT)")
        lines.append("")
        lines.append(
            f"**This result is not current** (status: "
            f"{esc(status.value if status else 'unknown')}). It must not "
            "be read as a verdict on the current source/target. "
            "Re-run the review for a current result."
        )
    lines.append("")
    lines.append(
        "Advisory only: this comment is not a formal approval, does "
        "not approve or merge anything, and does not replace human "
        "review. A human decides whether to merge."
    )
    lines.append("")
    if current:
        lines.append(f"**Advisory verdict:** {verdict_label}")
    else:
        lines.append(
            f"**Verdict at review time (not current):** {verdict_label}"
        )
    lines.append("")
    lines.append("| Field | Value |")
    lines.append("| --- | --- |")
    rows = [
        ("Actual model", esc(report.actual_model) or "not recorded"),
        ("Requested model alias", esc(report.requested_model) or "not recorded"),
        ("Mode", esc(report.mode) or "not recorded"),
        ("Run ID", esc(report.run_id) or "not recorded"),
        ("Request ID", esc(report.request_id) or "not recorded"),
        ("Finish reason", esc(report.finish_reason) or "not recorded"),
        ("Coverage", esc(report.coverage) or "not recorded"),
        ("Project", esc(report.project)),
        ("Pull request", str(report.pr_number)),
        ("Source SHA", esc(report.source_sha)),
        ("Target SHA", esc(report.target_sha)),
        ("Merge-base SHA", esc(report.merge_base_sha)),
        ("Diff evidence", esc(report.diff_evidence_source) or "not recorded"),
        ("Findings", f"{len(findings)} ({counts_text})"),
    ]
    usage_text = _usage_text(report)
    if usage_text:
        rows.append(("Usage", esc(usage_text)))
    knowledge = tuple(getattr(report, "knowledge_names", ()) or ())
    if knowledge:
        rows.append(
            (
                "Knowledge",
                ", ".join(esc(name) for name in knowledge[:16])
                + (f" (+{len(knowledge) - 16} more)" if len(knowledge) > 16 else ""),
            )
        )
    if getattr(report, "knowledge_digest", ""):
        rows.append(("Knowledge digest", esc(report.knowledge_digest)))
    if not current and getattr(report, "error_stage", ""):
        rows.append(("Error stage", esc(report.error_stage)))
    for name, value in rows:
        lines.append(f"| {name} | {value} |")
    lines.append("")

    summary = esc(report.summary, MAX_SUMMARY_CHARS)
    lines.append("### Summary")
    lines.append("")
    lines.append(summary or "(no summary recorded)")
    lines.append("")
    lines.append(f"### Findings ({len(findings)})")
    lines.append("")

    shown = findings[:max_findings]
    finding_lines: list[str] = []
    for index, finding in enumerate(shown, start=1):
        severity = esc(getattr(finding, "severity", ""), 32) or "unknown"
        path = esc(getattr(finding, "path", ""), MAX_PATH_CHARS) or "unknown path"
        line_no = getattr(finding, "line", None)
        location = path + (
            f":{line_no}"
            if isinstance(line_no, int)
            and not isinstance(line_no, bool)
            and line_no > 0
            else ""
        )
        message = esc(getattr(finding, "message", ""), MAX_FINDING_TEXT_CHARS)
        evidence = esc(getattr(finding, "evidence", ""), MAX_FINDING_TEXT_CHARS)
        finding_lines.append(f"{index}\\. **{severity}** {location} — {message}")
        if evidence:
            finding_lines.append(f"   Evidence: {evidence}")
    if not findings:
        finding_lines.append("No findings were reported for the reviewed diff.")

    footer = [
        "",
        "---",
        "Generated by OneDev AI Reviewer (advisory). Before "
        "re-publishing after an ambiguous failure, search existing "
        "comments for the marker below to avoid duplicates.",
        f"Idempotency marker: {esc(marker)}",
        f"<!-- {marker} -->",
    ]

    def assemble(body_lines: list[str], note: str) -> str:
        parts = lines + body_lines
        if note:
            parts = parts + ["", note]
        return "\n".join(parts + footer) + "\n"

    omitted = len(findings) - len(shown)
    note = ""
    if omitted > 0:
        note = (
            f"[Truncated: showing {len(shown)} of {len(findings)} "
            f"findings; {omitted} omitted by the findings bound.]"
        )
    text = assemble(finding_lines, note)
    # Size bound: drop finding lines from the end, then shorten the
    # summary line, always keeping an explicit truncation marker.
    dropped = 0
    while len(text) > max_chars and finding_lines:
        finding_lines.pop()
        dropped += 1
        shown_count = sum(
            1 for line in finding_lines if re.match(r"\d+\\\. ", line)
        )
        note = (
            f"[Truncated: showing {shown_count} of {len(findings)} "
            f"findings; comment truncated to fit {max_chars} chars.]"
        )
        text = assemble(finding_lines, note)
    if len(text) > max_chars:
        # Last resort: hard-cut the summary-bearing middle, keeping
        # header, attribution, marker and truncation note intact.
        note = (
            f"[Truncated: showing 0 of {len(findings)} findings; "
            f"comment truncated to fit {max_chars} chars.]"
        )
        text = assemble([], note)
        if len(text) > max_chars:
            head = "\n".join(lines[:6]) + "\n"
            tail = "\n".join([note] + footer) + "\n"
            room = max_chars - len(head) - len(tail)
            middle = "\n".join(lines[6:])
            text = head + middle[: max(room - 1, 0)] + "\n" + tail
    assert len(text) <= max_chars
    return text


def _classify(exc: Exception) -> bool:
    """Return True when the transport outcome is ambiguous."""
    if isinstance(exc, TransportError):
        if exc.http_status is not None:
            return _http_ambiguous(exc.http_status)
        return exc.ambiguous
    http_status = getattr(exc, "http_status", None)
    if isinstance(http_status, int) and not isinstance(http_status, bool):
        return _http_ambiguous(http_status)
    name = type(exc).__name__.lower()
    if "timeout" in name or isinstance(exc, (TimeoutError, ConnectionError, OSError)):
        return True
    # Unknown failure after the request may have been sent: unknown.
    return True


def _http_ambiguous(http_status: int) -> bool:
    if http_status >= 500 or http_status == 408:
        return True  # may have been processed before failing/timing out
    return False  # other 4xx (incl. 429): rejected, not created


class CommentPublisher:
    """Publish one completed report as one comment; never retries.

    ``dry_run=True`` (the default) renders and records the preview but
    performs no transport write, returning a clearly labelled
    ``dry-run:<run>`` receipt. Do not pass a dry-run publisher to the
    review engine's ``publish=True`` path: the engine treats any
    receipt as published. Use :meth:`preview` for dry runs there.
    """

    def __init__(
        self,
        transport: CommentTransport | None = None,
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

    def publish(self, report: ReviewReport) -> PublishReceipt:
        """Publish once, or raise a classified :class:`PublishError`.

        Refusals happen before any write. Transport failures are
        classified definite vs ambiguous; there is no silent retry in
        either case. Ambiguous failures carry the idempotency marker
        so the caller can check for an existing comment first.
        """
        _check_publishable(report)
        marker = idempotency_marker(report)
        body = self.preview(report)
        if self._dry_run:
            return PublishReceipt(
                receipt_id=f"dry-run:{_marker_component(report.run_id)}"
            )
        assert self._transport is not None
        try:
            receipt = self._transport.post_comment(
                project=report.project,
                pr_number=report.pr_number,
                body=body,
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
        receipt_id = str(receipt).strip() if receipt is not None else ""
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
