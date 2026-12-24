"""Native OneDev inline code-comment publication (#43 Phase B).

Uses the tagged OneDev ``v16.8.0`` REST contract inspected from public
source: ``GET /pulls/{id}/code-comments`` and ``POST /code-comments``.
That source inspection is **not** a verified live host contract. If the
live API is unsupported or unverified, callers stay summary-only and
must not attempt undocumented writes.

Anchors come only from #42 verified diff evidence. File-level findings
without a verified line range stay in the summary.

Stdlib only. Python 3.6.8 compatible.
"""

from __future__ import print_function

from oar.compat import dataclass
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

from oar.anchors import (
    SIDE_NEW,
    SIDE_OLD,
    locate_finding,
    parse_unified_diff,
)
from oar.clients.onedev import (
    OneDevAuthError,
    OneDevError,
    OneDevNotFoundError,
    version_has_code_comment_crud_source,
)
from oar.publisher import (
    escape_markdown,
    escape_review_prose,
    idempotency_marker,
)

API_SUPPORTED = "supported"
API_UNSUPPORTED = "unsupported"
API_UNVERIFIED = "unverified"

OUTCOME_DISABLED = "disabled"
OUTCOME_SUMMARY_ONLY = "summary_only"
OUTCOME_COMPLETE = "complete"
OUTCOME_PARTIAL = "partial"
OUTCOME_DRY_RUN = "dry_run"

MAX_INLINE_CONTENT_CHARS = 4000


@dataclass(frozen=True)
class InlineApiAssessment:
    status: str
    reason: str
    version_family_ok: bool = False


@dataclass(frozen=True)
class InlineCommentItem:
    finding_index: int
    path: str
    commit_hash: str
    from_row: int
    to_row: int
    side: str
    content: str


@dataclass(frozen=True)
class InlinePublicationPlan:
    items: Tuple[InlineCommentItem, ...]
    skipped: Tuple[Tuple[int, str], ...]
    capped: Tuple[int, ...]


@dataclass(frozen=True)
class InlineItemReceipt:
    finding_index: int
    outcome: str
    receipt_id: str = ""
    reason: str = ""


def _finding_fields(finding):
    # type: (object) -> Tuple[str, Optional[int], Optional[int], Optional[int]]
    path = getattr(finding, "path", "")
    path_text = path if isinstance(path, str) else ""
    line_no = getattr(finding, "line", None)
    start_line = getattr(finding, "start_line", None)
    end_line = getattr(finding, "end_line", None)
    if start_line is None:
        start_line = line_no
    line = (
        line_no
        if isinstance(line_no, int) and not isinstance(line_no, bool)
        else None
    )
    start = (
        start_line
        if isinstance(start_line, int) and not isinstance(start_line, bool)
        else None
    )
    end = (
        end_line
        if isinstance(end_line, int) and not isinstance(end_line, bool)
        else None
    )
    return path_text, line, start, end


def render_inline_comment(
    finding,
    report,
    *,
    finding_index,
    known_secrets=(),
):
    # type: (object, object, int, Sequence[str]) -> str
    """Render one Chinese-only inline comment from a validated finding."""
    secrets = tuple(s for s in known_secrets if isinstance(s, str) and s)
    severity = getattr(finding, "severity", "") or ""
    path, _line, start, end = _finding_fields(finding)
    location = escape_markdown(path, known_secrets=secrets, max_chars=512) or "未知路徑"
    if isinstance(start, int) and start > 0:
        if isinstance(end, int) and end > start:
            location = "{0}:{1}-{2}".format(location, start, end)
        else:
            location = "{0}:{1}".format(location, start)
    message = getattr(finding, "message", "") or ""
    body = escape_review_prose(
        message if isinstance(message, str) else "",
        known_secrets=secrets,
        max_chars=MAX_INLINE_CONTENT_CHARS,
    )
    marker = idempotency_marker(report)
    text = (
        "**嚴重程度：** {severity}\n\n"
        "**位置：** {location}\n\n"
        "{body}\n\n"
        "此為諮詢評審發現項，不是正式核准。\n\n"
        "{marker} finding={index}"
    ).format(
        severity=escape_markdown(str(severity), known_secrets=secrets, max_chars=32),
        location=location,
        body=body or "（無說明）",
        marker=marker,
        index=finding_index,
    )
    if len(text) > MAX_INLINE_CONTENT_CHARS:
        text = text[: MAX_INLINE_CONTENT_CHARS - 1] + "…"
    return text


def build_inline_plan(
    report,
    *,
    max_comments,
    known_secrets=(),
):
    # type: (object, int, Sequence[str]) -> InlinePublicationPlan
    """Build a deterministic bounded plan from verified anchors only."""
    findings = tuple(getattr(report, "findings", ()) or ())
    diff_text = getattr(report, "diff", "")
    diff_text = diff_text if isinstance(diff_text, str) else ""
    files = parse_unified_diff(diff_text)
    source_sha = getattr(report, "source_sha", "") or ""
    merge_base = getattr(report, "merge_base_sha", "") or ""
    eligible = []  # type: List[InlineCommentItem]
    skipped = []  # type: List[Tuple[int, str]]
    for index, finding in enumerate(findings, start=1):
        path, line, start, end = _finding_fields(finding)
        anchor = locate_finding(
            path=path,
            line=line,
            start_line=start,
            end_line=end,
            diff_text=diff_text,
            source_sha=source_sha,
            merge_base_sha=merge_base,
            diff_files=files,
        )
        if not anchor.anchored or not isinstance(anchor.start_line, int):
            skipped.append((index, anchor.reason or "unanchorable"))
            continue
        if anchor.side not in (SIDE_NEW, SIDE_OLD) or not anchor.commit_sha:
            skipped.append((index, anchor.reason or "unanchorable"))
            continue
        start_line = anchor.start_line
        end_line = (
            anchor.end_line
            if isinstance(anchor.end_line, int) and anchor.end_line >= start_line
            else start_line
        )
        eligible.append(
            InlineCommentItem(
                finding_index=index,
                path=anchor.path,
                commit_hash=anchor.commit_sha,
                from_row=start_line - 1,
                to_row=end_line - 1,
                side=anchor.side,
                content=render_inline_comment(
                    finding,
                    report,
                    finding_index=index,
                    known_secrets=known_secrets,
                ),
            )
        )
    cap = max_comments if isinstance(max_comments, int) and max_comments > 0 else 0
    selected = tuple(eligible[:cap])
    capped = tuple(item.finding_index for item in eligible[cap:])
    return InlinePublicationPlan(
        items=selected,
        skipped=tuple(skipped),
        capped=capped,
    )


def assess_inline_api(client, request_id):
    # type: (Any, int) -> InlineApiAssessment
    """Read-only live capability check. Never POSTs a code comment.

    A successful check means the inspected 16.8.0 paths responded on this
    run. It does **not** verify UI placement, permissions beyond the read,
    or a production contract.
    """
    if client is None:
        return InlineApiAssessment(
            API_UNVERIFIED,
            "inline_comments_unverified: no OneDev client",
        )
    try:
        version = client.read_server_version()
    except OneDevError as exc:
        return InlineApiAssessment(
            API_UNVERIFIED,
            "inline_comments_unverified: server version unreadable ({0})".format(
                type(exc).__name__
            ),
        )
    except Exception as exc:  # noqa: BLE001
        return InlineApiAssessment(
            API_UNVERIFIED,
            "inline_comments_unverified: server version unreadable ({0})".format(
                type(exc).__name__
            ),
        )
    if not version_has_code_comment_crud_source(version):
        return InlineApiAssessment(
            API_UNSUPPORTED,
            "inline_comments_unsupported: server version is outside the "
            "tagged 16.8.0 Code Comment CRUD family",
        )
    try:
        rows = client.get_pull_request_code_comments(request_id)
    except OneDevAuthError:
        return InlineApiAssessment(
            API_UNVERIFIED,
            "inline_comments_unverified: code-comment list permission denied",
            version_family_ok=True,
        )
    except OneDevNotFoundError:
        return InlineApiAssessment(
            API_UNSUPPORTED,
            "inline_comments_unsupported: GET /pulls/{id}/code-comments "
            "is not available",
            version_family_ok=True,
        )
    except OneDevError as exc:
        status = getattr(exc, "http_status", None)
        if status in (404, 405, 410):
            return InlineApiAssessment(
                API_UNSUPPORTED,
                "inline_comments_unsupported: code-comment list endpoint "
                "rejected with HTTP {0}".format(status),
                version_family_ok=True,
            )
        return InlineApiAssessment(
            API_UNVERIFIED,
            "inline_comments_unverified: code-comment list failed ({0})".format(
                type(exc).__name__
            ),
            version_family_ok=True,
        )
    except Exception as exc:  # noqa: BLE001
        return InlineApiAssessment(
            API_UNVERIFIED,
            "inline_comments_unverified: code-comment list failed ({0})".format(
                type(exc).__name__
            ),
            version_family_ok=True,
        )
    if not isinstance(rows, list):
        return InlineApiAssessment(
            API_UNVERIFIED,
            "inline_comments_unverified: code-comment list payload malformed",
            version_family_ok=True,
        )
    return InlineApiAssessment(
        API_SUPPORTED,
        "inline_comments_api_present: tagged 16.8.0 list path responded; "
        "live contract remains unverified until a human probe",
        version_family_ok=True,
    )


def diagnostic_for_assessment(assessment):
    # type: (InlineApiAssessment) -> str
    return assessment.reason
