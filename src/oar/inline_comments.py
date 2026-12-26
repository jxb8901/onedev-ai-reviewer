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
    parse_onedev_version_tuple,
)
from oar.config import normalize_inline_server
from oar.feedback import FeedbackError, identity_for_report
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
    finding_id: str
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
    finding_id: str
    outcome: str
    receipt_id: str = ""
    reason: str = ""


@dataclass(frozen=True)
class InlinePublicationCounts:
    planned: int = 0
    created: int = 0
    skipped: int = 0
    capped: int = 0
    failed: int = 0
    unknown: int = 0
    not_attempted: int = 0

    def as_dict(self):
        # type: () -> Dict[str, int]
        return {
            "planned": self.planned,
            "created": self.created,
            "skipped": self.skipped,
            "capped": self.capped,
            "failed": self.failed,
            "unknown": self.unknown,
            "not_attempted": self.not_attempted,
        }


def finding_correlation_id(finding, finding_index):
    # type: (object, int) -> str
    raw = getattr(finding, "id", "") or ""
    if isinstance(raw, str) and raw.strip():
        return raw.strip()[:64]
    return "F{0}".format(finding_index)


def count_inline_receipts(plan, receipts):
    # type: (Any, Sequence[Any]) -> InlinePublicationCounts
    planned = len(getattr(plan, "items", ()) or ()) if plan is not None else 0
    skipped = len(getattr(plan, "skipped", ()) or ()) if plan is not None else 0
    capped = len(getattr(plan, "capped", ()) or ()) if plan is not None else 0
    created = failed = unknown = not_attempted = 0
    for item in receipts or ():
        outcome = getattr(item, "outcome", "")
        if outcome == "created":
            created += 1
        elif outcome == "failed":
            failed += 1
        elif outcome == "unknown":
            unknown += 1
        elif outcome == "not_attempted":
            not_attempted += 1
    return InlinePublicationCounts(
        planned=planned,
        created=created,
        skipped=skipped,
        capped=capped,
        failed=failed,
        unknown=unknown,
        not_attempted=not_attempted,
    )


def _finding_evidence(finding):
    # type: (object) -> str
    # Production findings always carry an evidence field: pass it as
    # supplied (empty/whitespace stays invalid supplied evidence).
    # A missing or non-string value becomes "" -- never None, which
    # locate_finding reserves for legacy internal line-only callers.
    evidence = getattr(finding, "evidence", "")
    return evidence if isinstance(evidence, str) else ""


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
    anchor=None,
):
    # type: (object, object, int, Sequence[str], object) -> str
    """Render one Chinese-only inline comment from a validated finding.

    When ``anchor`` is supplied (#76) the printed location is the
    resolved verified anchor, not the unverified model range.
    """
    secrets = tuple(s for s in known_secrets if isinstance(s, str) and s)
    severity = getattr(finding, "severity", "") or ""
    path, _line, start, end = _finding_fields(finding)
    if anchor is not None:
        path = getattr(anchor, "display_path", "") or getattr(
            anchor, "path", path
        )
        start = getattr(anchor, "start_line", None)
        end = getattr(anchor, "end_line", None)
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
    # Public feedback address (#80); internal correlation id is only
    # a fallback for malformed reports that cannot derive identity.
    try:
        identity = identity_for_report(report)
        run_id = identity.run_id
        finding_id = identity.finding_ids[finding_index - 1]
    except (FeedbackError, IndexError):
        run_id = ""
        finding_id = finding_correlation_id(finding, finding_index)
    prefix = (
        "**嚴重程度：** {0}\n\n"
        "**位置：** {1}\n\n"
    ).format(
        escape_markdown(str(severity), known_secrets=secrets, max_chars=32),
        location,
    )
    suffix = (
        "\n\n此為諮詢評審發現項，不是正式核准。\n\n"
        "**評審執行識別碼：** `{2}`\n\n"
        "**發現項識別碼：** `{1}`\n\n"
        "{0} finding={1}"
    ).format(marker, finding_id, run_id)
    from .feedback import feedback_link
    link = feedback_link(report, run_id, finding_id)
    if link:
        suffix = "\n\n" + link + suffix
    reserved = len(prefix) + len(suffix)
    body_budget = MAX_INLINE_CONTENT_CHARS - reserved
    if body_budget < 1:
        body_budget = 1
    body_text = body or "（無說明）"
    if len(body_text) > body_budget:
        body_text = body_text[: max(0, body_budget - 1)] + "…"
    text = prefix + body_text + suffix
    if len(text) > MAX_INLINE_CONTENT_CHARS:
        keep = MAX_INLINE_CONTENT_CHARS - len(suffix)
        if keep < 1:
            return suffix[-MAX_INLINE_CONTENT_CHARS:]
        text = text[:keep] + suffix
        if len(text) > MAX_INLINE_CONTENT_CHARS:
            text = text[: MAX_INLINE_CONTENT_CHARS - len(suffix)] + suffix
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
    try:
        identity = identity_for_report(report)
        public_ids = identity.finding_ids
    except FeedbackError:
        public_ids = ()
    eligible = []  # type: List[InlineCommentItem]
    skipped = []  # type: List[Tuple[int, str]]
    for index, finding in enumerate(findings, start=1):
        path, line, start, end = _finding_fields(finding)
        anchor = locate_finding(
            path=path,
            line=line,
            start_line=start,
            end_line=end,
            evidence=_finding_evidence(finding),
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
                finding_id=(
                    public_ids[index - 1]
                    if index - 1 < len(public_ids)
                    else finding_correlation_id(finding, index)
                ),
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
                    anchor=anchor,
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


def _versions_match(live, recorded):
    # type: (object, object) -> bool
    if not isinstance(live, str) or not isinstance(recorded, str):
        return False
    live_text = live.strip()
    recorded_text = recorded.strip()
    return bool(live_text) and live_text == recorded_text


def _meets_inline_minimum(version):
    # type: (object) -> bool
    parsed = parse_onedev_version_tuple(version)
    return parsed is not None and parsed >= (16, 8, 0)


def assess_inline_api(
    client,
    request_id,
    *,
    verified_contract=None,
    actual_server="",
):
    # type: (Any, int, Any, str) -> InlineApiAssessment
    """Read-only live capability check. Never POSTs a code comment.

    Inline writes require a trusted operator-verified contract scoped to
    the actual server origin and exact live version. Version family and a
    successful GET list are not that verification. Later versions are not
    assumed supported.
    """
    if verified_contract is None:
        return InlineApiAssessment(
            API_UNVERIFIED,
            "inline_comments_unverified: no operator-verified deployment "
            "contract; enabled alone is not evidence",
        )
    recorded_server = normalize_inline_server(
        getattr(verified_contract, "server", ""), recorded=True
    )
    recorded_version = getattr(verified_contract, "version", "")
    actual_origin = normalize_inline_server(actual_server)
    if not recorded_server or not actual_origin:
        return InlineApiAssessment(
            API_UNVERIFIED,
            "inline_comments_unverified: verified contract server is missing "
            "or does not match the actual OneDev origin",
        )
    if recorded_server != actual_origin:
        return InlineApiAssessment(
            API_UNVERIFIED,
            "inline_comments_unverified: verified contract server does not "
            "match the actual OneDev origin",
        )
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
    if not _versions_match(version, recorded_version):
        live_tuple = parse_onedev_version_tuple(version)
        if live_tuple is not None and live_tuple < (16, 8, 0):
            return InlineApiAssessment(
                API_UNSUPPORTED,
                "inline_comments_unsupported: live server version is outside "
                "the operator-verified contract",
            )
        return InlineApiAssessment(
            API_UNVERIFIED,
            "inline_comments_unverified: live server version does not match "
            "the operator-verified contract",
        )
    if not _meets_inline_minimum(version):
        return InlineApiAssessment(
            API_UNSUPPORTED,
            "inline_comments_unsupported: live server version is below the "
            "tagged 16.8.0 Code Comment family",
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
        "inline_comments_contract_matched: operator-verified server and "
        "version matched and the list path responded; UI placement still "
        "requires human inspection",
        version_family_ok=True,
    )


def diagnostic_for_assessment(assessment):
    # type: (InlineApiAssessment) -> str
    return assessment.reason
