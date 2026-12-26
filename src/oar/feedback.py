"""Stable finding identity and human feedback protocol (#80).

This module is the canonical contract that #81 (authorized collection
and durable SQLite storage), #82 (memory/analytics) and #88
(source-aware review integration) build on. It is deliberately pure
and deterministic:

- A public **run ID** (``R`` + 24 hex chars) is derived from the
  canonical binding of one review run: trusted server identity,
  project/PR, source/target/merge-base SHAs, requested model alias,
  actual model, profile, trusted-instructions digest, knowledge
  revision, the actual supplied knowledge item digests (plus the
  overall knowledge digest, rule digest and supplied rule IDs), the
  execution mode, and a digest of the internal per-run nonce. The raw
  internal run ID is never published. Repeat reviews and different
  models/profiles/knowledge therefore never collide, while
  re-rendering the same report always yields the same public ID.
- A public **finding ID** (``F`` + 16 hex chars) is derived from the
  canonical finding alone (canonical severity, path, line range,
  normalized message/evidence, exact rule IDs). The same canonical
  finding keeps the same finding ID across runs and models, which is
  what later analytics deduplicate on; the *(run ID, finding ID)*
  pair is the feedback address and is unique per run. Byte-identical
  duplicate findings inside one run get deterministic ``-2``/``-3``
  suffixes. The model/engine-internal finding id (``F1`` …) is not
  part of the canonical finding and is never the feedback address.
- The **feedback grammar** is a strict, bounded parser for
  ``/oar-feedback`` comments. Comment text is untrusted data: it is
  never executed, evaluated, or passed to a shell or an LLM, and
  parsing makes no LLM call. Authorization (who may give feedback)
  is #81's job; this module only defines syntax, identity binding,
  append-only correction semantics, and state derivation.
- Original findings are **immutable**. Corrections and revocations
  are new append-only events; disposition and severity are
  orthogonal dimensions, so an author's latest event supersedes only
  that author's earlier stance on the dimension it states
  (``revoked`` withdraws both), disagreement between authors is
  ``conflicting`` (never last-writer-wins), ``accepted-risk`` is a
  real finding and never collapses into ``false-positive``, and a
  finding with no feedback is ``unreviewed`` (unknown, not a true
  positive).

No active knowledge is read or edited here, and nothing in this
module performs I/O. Python 3.6.8 stdlib only.
"""

from __future__ import print_function

import hashlib
import json
import re
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple
from urllib.parse import urlsplit

from oar.compat import dataclass, field

__all__ = [
    "DISPOSITION_KINDS",
    "FEEDBACK_KINDS",
    "FINDING_ID_RE",
    "MAX_FEEDBACK_CHARS",
    "RUN_ID_RE",
    "SEVERITY_VALUES",
    "FeedbackError",
    "FeedbackEvent",
    "FeedbackLedger",
    "FeedbackState",
    "OriginalFinding",
    "ParsedFeedback",
    "ReviewIdentity",
    "RunRecord",
    "canonical_finding",
    "canonical_json_bytes",
    "ensure_identity_block",
    "identity_for_report",
    "normalize_server_id",
    "parse_feedback",
    "public_finding_ids",
    "public_run_id",
    "render_identity_block",
    "run_binding",
    "visible_text",
]

RUN_ID_RE = re.compile(r"^R[0-9a-f]{24}$")
FINDING_ID_RE = re.compile(r"^F[0-9a-f]{16}(?:-[0-9]{1,3})?$")
_SHA_RE = re.compile(r"^[0-9a-f]{40}(?:[0-9a-f]{24})?$")
_DIGEST_RE = re.compile(r"^[0-9a-f]{64}$")
_CONTROL_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")

FEEDBACK_KINDS = (
    "confirmed",
    "false-positive",
    "partial",
    "severity",
    "accepted-risk",
    "missed",
    "revoked",
)
# Kinds that state a disposition about whether the finding is real.
# ``severity`` is an orthogonal dimension; ``accepted-risk`` stays
# distinct from ``false-positive`` by construction.
DISPOSITION_KINDS = ("confirmed", "false-positive", "partial", "accepted-risk")
SEVERITY_VALUES = ("P0", "P1", "P2", "P3")

MAX_FEEDBACK_CHARS = 4000
MAX_FEEDBACK_LINES = 40
MAX_REASON_CHARS = 1000
MAX_EVIDENCE_CHARS = 2000
MAX_PATH_CHARS = 512
MAX_CANONICAL_TEXT_CHARS = 16000
MAX_BINDING_FIELD_CHARS = 512
MAX_KNOWLEDGE_ITEMS = 512

_LEGACY_SEVERITY = {
    "critical": "required",
    "major": "warning",
    "minor": "suggestion",
    "info": "info",
}


class FeedbackError(ValueError):
    """Feedback identity/protocol failure with a stable ``code``.

    Codes: ``malformed``, ``reason_required``, ``unknown_run``,
    ``unknown_finding``, ``stale_run``, ``duplicate_run``,
    ``duplicate_event``, ``invalid_binding``, ``too_large``.
    Messages never echo untrusted comment text.
    """

    def __init__(self, code, message):
        # type: (str, str) -> None
        self.code = code
        super(FeedbackError, self).__init__(message)


def canonical_json_bytes(value):
    # type: (Any) -> bytes
    """Deterministic JSON encoding used for every identity digest."""
    return json.dumps(
        value,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=True,
    ).encode("utf-8")


def _digest(value):
    # type: (Any) -> str
    return hashlib.sha256(canonical_json_bytes(value)).hexdigest()


def _bounded_text(value, *, what, limit=MAX_BINDING_FIELD_CHARS, allow_empty=True):
    # type: (object, str, int, bool) -> str
    if value is None:
        value = ""
    if not isinstance(value, str):
        raise FeedbackError(
            "invalid_binding", "{0} must be text".format(what)
        )
    if len(value) > limit or _CONTROL_RE.search(value):
        raise FeedbackError(
            "invalid_binding", "{0} is oversized or contains controls".format(what)
        )
    if not allow_empty and not value.strip():
        raise FeedbackError("invalid_binding", "{0} must not be empty".format(what))
    return value


def normalize_server_id(value):
    # type: (object) -> str
    """Normalize a trusted server identity for binding.

    Accepts ``""`` (explicitly no server, e.g. synthetic mock runs).
    Otherwise the value must be an http(s) URL without credentials,
    query, or fragment; scheme/host are lowercased, a default port is
    dropped, and a trailing slash is removed. A path prefix (OneDev
    behind a reverse-proxy path) is preserved. Anything else fails
    closed so a credential-bearing URL can never enter an identity.
    """
    text = _bounded_text(value, what="server identity").strip()
    if not text:
        return ""
    if any(ch.isspace() for ch in text):
        raise FeedbackError("invalid_binding", "server identity contains spaces")
    parts = urlsplit(text)
    if parts.scheme.lower() not in ("http", "https") or not parts.hostname:
        raise FeedbackError(
            "invalid_binding", "server identity must be an http(s) URL"
        )
    if parts.username or parts.password or parts.query or parts.fragment:
        raise FeedbackError(
            "invalid_binding",
            "server identity must not carry credentials, query or fragment",
        )
    try:
        port = parts.port
    except ValueError:
        raise FeedbackError("invalid_binding", "server identity port is invalid")
    scheme = parts.scheme.lower()
    host = parts.hostname.lower()
    if ":" in host and not host.startswith("["):
        host = "[{0}]".format(host)
    authority = host
    if port is not None and not (
        (scheme == "https" and port == 443) or (scheme == "http" and port == 80)
    ):
        authority = "{0}:{1}".format(host, port)
    path = parts.path.rstrip("/")
    return "{0}://{1}{2}".format(scheme, authority, path)


def _normalize_finding_text(value, *, what):
    # type: (object, str) -> str
    if value is None:
        value = ""
    if not isinstance(value, str):
        raise FeedbackError("invalid_binding", "{0} must be text".format(what))
    if len(value) > MAX_CANONICAL_TEXT_CHARS:
        raise FeedbackError(
            "too_large", "{0} exceeds the canonical finding bound".format(what)
        )
    text = value.replace("\r\n", "\n").replace("\r", "\n")
    lines = [line.rstrip() for line in text.split("\n")]
    return "\n".join(lines).strip()


def _line_or_none(value):
    # type: (object) -> Optional[int]
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        return None
    return value


def canonical_finding(finding):
    # type: (object) -> Dict[str, Any]
    """Canonical form of one finding, independent of its internal id.

    Accepts both the engine finding shape (``message``/``line``,
    legacy severities) and the canonical result shape
    (``summary``/``start_line``/``end_line``, OAR-08 severities), so
    #88 can bind source-aware findings through the same contract
    without a second identity scheme.
    """
    severity_raw = getattr(finding, "severity", "")
    severity = getattr(severity_raw, "value", severity_raw)
    severity = severity.strip().lower() if isinstance(severity, str) else ""
    severity = _LEGACY_SEVERITY.get(severity, severity)
    path = getattr(finding, "path", "")
    path = path.strip() if isinstance(path, str) else ""
    if len(path) > MAX_PATH_CHARS or _CONTROL_RE.search(path):
        raise FeedbackError("invalid_binding", "finding path is oversized")
    start = _line_or_none(getattr(finding, "start_line", None))
    if start is None:
        start = _line_or_none(getattr(finding, "line", None))
    end = _line_or_none(getattr(finding, "end_line", None))
    if end is not None and start is not None and end < start:
        end = start
    message = getattr(finding, "message", "") or getattr(finding, "summary", "")
    rule_ids = []
    for rule_id in tuple(getattr(finding, "rule_ids", ()) or ()):
        if isinstance(rule_id, str) and rule_id and rule_id not in rule_ids:
            rule_ids.append(rule_id)
    canonical = {
        "schema": "oar.canonical_finding.v1",
        "severity": _bounded_text(severity, what="finding severity", limit=64),
        "path": path,
        "start_line": start,
        "end_line": end,
        "message": _normalize_finding_text(message, what="finding message"),
        "evidence": _normalize_finding_text(
            getattr(finding, "evidence", ""), what="finding evidence"
        ),
        "rule_ids": sorted(rule_ids),
    }
    # #88: verified source citations are part of finding identity
    # only when present, so legacy finding IDs are unchanged for
    # findings without source refs.  Refs are canonicalized from
    # duck-typed objects or mappings and defensively bounded; the
    # engine has already verified delivery before publication.
    refs = []
    seen_refs = set()
    for ref in tuple(getattr(finding, "source_refs", ()) or ()):
        if isinstance(ref, dict):
            get = ref.get
        else:
            get = lambda key, _ref=ref: getattr(_ref, key, None)
        side = get("side")
        commit_sha = get("commit_sha")
        ref_path = get("path")
        ref_start = _line_or_none(get("start_line"))
        ref_end = _line_or_none(get("end_line"))
        digest = get("content_digest")
        if (
            side not in ("old", "new")
            or not isinstance(commit_sha, str)
            or len(commit_sha) != 40
            or any(c not in "0123456789abcdef" for c in commit_sha)
            or not isinstance(ref_path, str)
            or not ref_path
            or len(ref_path) > MAX_PATH_CHARS
            or _CONTROL_RE.search(ref_path)
            or ref_start is None
            or ref_end is None
            or ref_end < ref_start
            or not isinstance(digest, str)
            or not digest.startswith("sha256:")
            or len(digest) != 71
            or any(c not in "0123456789abcdef" for c in digest[7:])
        ):
            raise FeedbackError(
                "invalid_binding", "finding source ref is invalid"
            )
        entry = {
            "side": side,
            "commit_sha": commit_sha,
            "path": ref_path,
            "start_line": ref_start,
            "end_line": ref_end,
            "content_digest": digest,
        }
        key = tuple(sorted(entry.items()))
        if key not in seen_refs:
            seen_refs.add(key)
            refs.append(entry)
    if len(refs) > 8:
        raise FeedbackError(
            "invalid_binding", "finding source refs are oversized"
        )
    if refs:
        refs.sort(
            key=lambda item: (
                item["side"],
                item["commit_sha"],
                item["path"],
                item["start_line"],
                item["end_line"],
                item["content_digest"],
            )
        )
        canonical["source_refs"] = refs
    return canonical


def public_finding_ids(findings):
    # type: (Sequence[object]) -> Tuple[str, ...]
    """Public finding IDs aligned with ``findings`` order.

    Identical canonical findings in one run are interchangeable, so
    occurrence suffixes are assigned in encounter order.
    """
    seen = {}  # type: Dict[str, int]
    out = []  # type: List[str]
    for finding in findings:
        base = "F" + _digest(canonical_finding(finding))[:16]
        count = seen.get(base, 0) + 1
        seen[base] = count
        out.append(base if count == 1 else "{0}-{1}".format(base, count))
    return tuple(out)


def _knowledge_items(report):
    # type: (object) -> List[List[str]]
    raw = tuple(getattr(report, "knowledge_digests", ()) or ())
    if len(raw) > MAX_KNOWLEDGE_ITEMS:
        raise FeedbackError("too_large", "too many knowledge digests to bind")
    items = []
    for entry in raw:
        if isinstance(entry, (list, tuple)) and len(entry) == 2:
            name, digest = entry
        else:
            raise FeedbackError(
                "invalid_binding", "knowledge digests must be name/digest pairs"
            )
        name = _bounded_text(name, what="knowledge item name", allow_empty=False)
        digest = _bounded_text(digest, what="knowledge item digest", limit=64)
        if digest and _DIGEST_RE.match(digest) is None:
            raise FeedbackError(
                "invalid_binding", "knowledge item digest is not a SHA-256"
            )
        items.append([name, digest])
    return sorted(items)


def run_binding(report):
    # type: (object) -> Dict[str, Any]
    """Canonical binding dict for one review report (duck-typed).

    Only trusted identity fields are read; PR title/description/diff
    and model prose never enter the binding. Missing optional fields
    bind as explicit empty values so ``no profile`` and ``profile X``
    can never collide.
    """
    pr_number = getattr(report, "pr_number", None)
    if isinstance(pr_number, bool) or not isinstance(pr_number, int) or pr_number <= 0:
        raise FeedbackError("invalid_binding", "pr_number must be a positive integer")
    binding = {
        "schema": "oar.feedback_run.v1",
        "server": normalize_server_id(getattr(report, "server_id", "")),
        "project": _bounded_text(
            getattr(report, "project", ""), what="project", allow_empty=False
        ),
        "pr_number": pr_number,
        "requested_model": _bounded_text(
            getattr(report, "requested_model", ""), what="requested model"
        ),
        "actual_model": _bounded_text(
            getattr(report, "actual_model", ""), what="actual model"
        ),
        "profile_id": _bounded_text(
            getattr(report, "profile_id", ""), what="profile id", limit=128
        ),
        "instructions_digest": _bounded_text(
            getattr(report, "instructions_digest", ""),
            what="instructions digest",
            limit=64,
        ),
        "knowledge_revision": _bounded_text(
            getattr(report, "knowledge_revision", ""),
            what="knowledge revision",
            limit=256,
        ),
        "knowledge_items": _knowledge_items(report),
        "knowledge_names": sorted(
            _bounded_text(name, what="knowledge name", allow_empty=False)
            for name in tuple(getattr(report, "knowledge_names", ()) or ())
            if isinstance(name, str) and name
        ),
        "knowledge_digest": _bounded_text(
            getattr(report, "knowledge_digest", ""),
            what="knowledge digest",
            limit=64,
        ),
        "rule_digest": _bounded_text(
            getattr(report, "rule_digest", ""), what="rule digest", limit=64
        ),
        "supplied_rule_ids": sorted(
            rule_id
            for rule_id in tuple(getattr(report, "supplied_rule_ids", ()) or ())
            if isinstance(rule_id, str) and rule_id
        ),
        "mode": _bounded_text(getattr(report, "mode", ""), what="mode", limit=64),
        # Digest only: the raw internal nonce may be caller-supplied
        # and must never be published or stored verbatim by #81.
        "run_nonce_digest": hashlib.sha256(
            _bounded_text(
                getattr(report, "run_id", ""), what="run id", allow_empty=False
            ).encode("utf-8")
        ).hexdigest(),
    }
    for name in ("source_sha", "target_sha", "merge_base_sha"):
        value = getattr(report, name, "")
        if not isinstance(value, str) or _SHA_RE.match(value) is None:
            raise FeedbackError(
                "invalid_binding", "{0} must be a full commit id".format(name)
            )
        binding[name] = value
    for name in ("instructions_digest", "knowledge_digest", "rule_digest"):
        if binding[name] and _DIGEST_RE.match(binding[name]) is None:
            raise FeedbackError(
                "invalid_binding", "{0} is not a SHA-256".format(name)
            )
    return binding


def public_run_id(report_or_binding):
    # type: (object) -> str
    """Public run ID for a report or an already-built binding dict."""
    if isinstance(report_or_binding, Mapping):
        binding = dict(report_or_binding)
    else:
        binding = run_binding(report_or_binding)
    return "R" + _digest(binding)[:24]


@dataclass(frozen=True)
class ReviewIdentity:
    """Public identity of one run and its findings."""

    run_id: str
    binding: Mapping[str, Any] = field(repr=False)
    finding_ids: Tuple[str, ...] = ()
    canonical_findings: Tuple[Mapping[str, Any], ...] = field(
        default=(), repr=False
    )

    def to_dict(self):
        # type: () -> Dict[str, Any]
        return {
            "run_id": self.run_id,
            "binding": dict(self.binding),
            "finding_ids": list(self.finding_ids),
            "findings": [dict(item) for item in self.canonical_findings],
        }


def identity_for_report(report):
    # type: (object) -> ReviewIdentity
    """Derive the full public identity for a review report."""
    binding = run_binding(report)
    findings = tuple(getattr(report, "findings", ()) or ())
    canonical = tuple(canonical_finding(finding) for finding in findings)
    seen = {}  # type: Dict[str, int]
    finding_ids = []
    for item in canonical:
        base = "F" + _digest(item)[:16]
        count = seen.get(base, 0) + 1
        seen[base] = count
        finding_ids.append(base if count == 1 else "{0}-{1}".format(base, count))
    return ReviewIdentity(
        run_id="R" + _digest(binding)[:24],
        binding=binding,
        finding_ids=tuple(finding_ids),
        canonical_findings=canonical,
    )


def feedback_link(report, run, finding="missed"):
    origin = getattr(report, "feedback_origin", "")
    if (not origin or not re.fullmatch(r"https://[A-Za-z0-9.-]+(?::[0-9]{1,5})?", origin)
            or not RUN_ID_RE.fullmatch(run)
            or (finding != "missed" and not FINDING_ID_RE.fullmatch(finding))):
        return ""
    label = "回報遺漏" if finding == "missed" else "提供回饋"
    return "[{}]({}/feedback/{}/{})".format(label, origin, run, finding)


def render_identity_block(identity, *, include_findings=True):
    # type: (ReviewIdentity, bool) -> str
    """Renderer-owned Traditional Chinese identity block.

    This block is appended outside any custom summary template, so a
    template can never omit the feedback address.
    """
    lines = [
        "**評審執行識別碼：** `{0}`".format(identity.run_id),
    ]
    if include_findings:
        if identity.finding_ids:
            lines.append(
                "**發現項識別碼：** "
                + "、".join("`{0}`".format(fid) for fid in identity.finding_ids)
            )
        else:
            lines.append("**發現項識別碼：** 無")
    lines.append(
        "人工回饋：`/oar-feedback {0} <發現項識別碼> confirmed`"
        "（其他種類及理由要求見回饋協議）。".format(identity.run_id)
    )
    return "\n\n".join(lines)


_HTML_COMMENT_RE = re.compile(r"<!--.*?-->", re.DOTALL)


def visible_text(text):
    # type: (str) -> str
    """Text outside HTML comments (what a reader actually sees)."""
    return _HTML_COMMENT_RE.sub("", text)


def ensure_identity_block(text, identity, *, max_chars):
    # type: (str, ReviewIdentity, int) -> str
    """Return ``text`` with the identity block guaranteed present.

    Used for custom templates: if the rendered template already
    visibly contains the run ID and every finding ID (an ID hidden
    in an HTML comment does not count), it is returned as-is;
    otherwise the renderer-owned block is appended. The result never
    exceeds ``max_chars``; when the identity cannot fit, this fails
    closed instead of silently dropping the feedback address.
    """
    if not isinstance(text, str):
        raise FeedbackError("malformed", "rendered summary must be text")
    visible = visible_text(text)
    present = identity.run_id in visible and all(
        fid in visible for fid in identity.finding_ids
    )
    result = text if present else (
        text.rstrip("\n") + "\n\n" + render_identity_block(identity) + "\n"
    )
    if len(result) > max_chars:
        raise FeedbackError(
            "too_large",
            "summary with mandatory feedback identity exceeds the size bound",
        )
    return result


# ---------------------------------------------------------------------------
# Feedback grammar
# ---------------------------------------------------------------------------

_COMMAND = "/oar-feedback"
_LABELS = ("Reason", "Path", "Evidence")
_REASON_REQUIRED = frozenset(
    ("false-positive", "partial", "severity", "accepted-risk", "missed", "revoked")
)


@dataclass(frozen=True)
class ParsedFeedback:
    """One parsed feedback command. Text fields are inert data."""

    run_id: str
    finding_id: str  # "" for missed
    kind: str
    severity: str = ""  # P0..P3, only for kind == "severity"
    reason: str = field(default="", repr=False)
    path: str = ""  # missed only, repository-relative
    line: Optional[int] = None  # missed only
    evidence: str = field(default="", repr=False)

    def canonical(self):
        # type: () -> Dict[str, Any]
        return {
            "schema": "oar.feedback.v1",
            "run_id": self.run_id,
            "finding_id": self.finding_id,
            "kind": self.kind,
            "severity": self.severity,
            "reason": self.reason,
            "path": self.path,
            "line": self.line,
            "evidence": self.evidence,
        }

    @property
    def content_digest(self):
        # type: () -> str
        return _digest(self.canonical())


def _validate_missed_path(raw):
    # type: (str) -> Tuple[str, Optional[int]]
    text = raw.strip()
    if not text or len(text) > MAX_PATH_CHARS or any(
        ch.isspace() for ch in text
    ):
        raise FeedbackError("malformed", "missed Path must be one bounded path")
    path = text
    line = None  # type: Optional[int]
    match = re.match(r"^(.+):([0-9]{1,8})$", text)
    if match is not None:
        path = match.group(1)
        line = int(match.group(2))
        if line < 1:
            raise FeedbackError("malformed", "missed Path line must be positive")
    if (
        path.startswith("/")
        or path.startswith("~")
        or "\\" in path
        or (len(path) >= 2 and path[1] == ":" and path[0].isalpha())
    ):
        raise FeedbackError("malformed", "missed Path must be repository-relative")
    parts = path.split("/")
    if any(part in ("", ".", "..") for part in parts):
        raise FeedbackError("malformed", "missed Path contains unsafe segments")
    return path, line


def parse_feedback(text):
    # type: (object) -> ParsedFeedback
    """Parse one ``/oar-feedback`` comment strictly and boundedly.

    Grammar (command on the first line, labels afterwards)::

        /oar-feedback RUN FINDING confirmed
        /oar-feedback RUN FINDING false-positive|partial|accepted-risk|revoked
        Reason: <required for negative/partial/risk/revoked>
        /oar-feedback RUN FINDING severity P0|P1|P2|P3
        Reason: <required>
        /oar-feedback RUN missed
        Path: <repo-relative path>[:line]
        Evidence: <required>
        Reason: <required>

    Anything else — leading prose, code fences, a second command,
    unknown labels or kinds, oversized or control-bearing text — is
    rejected. Reason/evidence text is stored as inert data only.
    """
    if not isinstance(text, str):
        raise FeedbackError("malformed", "feedback must be text")
    if len(text) > MAX_FEEDBACK_CHARS:
        raise FeedbackError("too_large", "feedback exceeds the size bound")
    normalized = text.replace("\r\n", "\n").replace("\r", "\n")
    if _CONTROL_RE.search(normalized.replace("\n", "").replace("\t", "")):
        raise FeedbackError("malformed", "feedback contains control characters")
    lines = normalized.split("\n")
    if len(lines) > MAX_FEEDBACK_LINES:
        raise FeedbackError("too_large", "feedback exceeds the line bound")
    while lines and not lines[0].strip():
        lines.pop(0)
    while lines and not lines[-1].strip():
        lines.pop()
    if not lines:
        raise FeedbackError("malformed", "feedback is empty")
    tokens = lines[0].split()
    if not tokens or tokens[0] != _COMMAND:
        raise FeedbackError(
            "malformed", "feedback must start with the /oar-feedback command"
        )
    if len(tokens) < 3 or RUN_ID_RE.match(tokens[1]) is None:
        raise FeedbackError("malformed", "feedback run ID is malformed")
    run_id = tokens[1]
    finding_id = ""
    kind = ""
    severity = ""
    if tokens[2] == "missed":
        if len(tokens) != 3:
            raise FeedbackError("malformed", "missed feedback takes no finding ID")
        kind = "missed"
    else:
        if FINDING_ID_RE.match(tokens[2]) is None:
            raise FeedbackError("malformed", "feedback finding ID is malformed")
        finding_id = tokens[2]
        if len(tokens) < 4 or tokens[3] not in FEEDBACK_KINDS or tokens[3] == "missed":
            raise FeedbackError("malformed", "feedback kind is unknown")
        kind = tokens[3]
        if kind == "severity":
            if len(tokens) != 5 or tokens[4] not in SEVERITY_VALUES:
                raise FeedbackError(
                    "malformed", "severity feedback requires one of P0..P3"
                )
            severity = tokens[4]
        elif len(tokens) != 4:
            raise FeedbackError("malformed", "feedback command has extra tokens")

    fields = {}  # type: Dict[str, List[str]]
    current = None  # type: Optional[str]
    for raw_line in lines[1:]:
        if raw_line.strip().startswith(_COMMAND):
            raise FeedbackError(
                "malformed", "one comment carries exactly one feedback command"
            )
        label_match = re.match(r"^(Reason|Path|Evidence):[ \t]?(.*)$", raw_line)
        if label_match is not None:
            label = label_match.group(1)
            if label in fields:
                raise FeedbackError("malformed", "duplicate feedback label")
            fields[label] = [label_match.group(2)]
            current = label
            continue
        if re.match(r"^[A-Za-z][A-Za-z0-9_-]{0,31}:", raw_line):
            raise FeedbackError("malformed", "unknown feedback label")
        if current is None:
            if raw_line.strip():
                raise FeedbackError(
                    "malformed", "feedback body must use Reason/Path/Evidence labels"
                )
            continue
        fields[current].append(raw_line)

    def field_text(label, limit):
        # type: (str, int) -> str
        if label not in fields:
            return ""
        value = "\n".join(fields[label]).strip()
        if len(value) > limit:
            raise FeedbackError(
                "too_large", "feedback {0} exceeds the size bound".format(label)
            )
        return value

    reason = field_text("Reason", MAX_REASON_CHARS)
    evidence = field_text("Evidence", MAX_EVIDENCE_CHARS)
    path_raw = field_text("Path", MAX_PATH_CHARS)
    if kind == "missed":
        if not path_raw:
            raise FeedbackError("malformed", "missed feedback requires Path")
        if not evidence:
            raise FeedbackError("malformed", "missed feedback requires Evidence")
        path, line = _validate_missed_path(path_raw)
    else:
        if path_raw or evidence:
            raise FeedbackError(
                "malformed", "Path/Evidence labels are only valid for missed"
            )
        path, line = "", None
    if kind in _REASON_REQUIRED and not reason:
        raise FeedbackError(
            "reason_required",
            "feedback kind {0} requires a Reason".format(kind),
        )
    return ParsedFeedback(
        run_id=run_id,
        finding_id=finding_id,
        kind=kind,
        severity=severity,
        reason=reason,
        path=path,
        line=line,
        evidence=evidence,
    )


# ---------------------------------------------------------------------------
# Append-only records and state derivation (storage is #81)
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class OriginalFinding:
    """Immutable original finding as published for one run."""

    finding_id: str
    canonical_json: str = field(repr=False)
    digest: str = ""

    @property
    def canonical(self):
        # type: () -> Dict[str, Any]
        return json.loads(self.canonical_json)


@dataclass(frozen=True)
class RunRecord:
    """Immutable run registration: binding, originals, publication."""

    run_id: str
    binding_json: str = field(repr=False)
    findings: Tuple[OriginalFinding, ...] = ()
    publication_outcome: str = ""
    publication_marker: str = ""
    publish_receipt_id: str = ""

    @property
    def binding(self):
        # type: () -> Dict[str, Any]
        return json.loads(self.binding_json)

    @classmethod
    def from_identity(
        cls,
        identity,
        *,
        publication_outcome="",
        publication_marker="",
        publish_receipt_id="",
    ):
        # type: (ReviewIdentity, str, str, str) -> RunRecord
        originals = tuple(
            OriginalFinding(
                finding_id=finding_id,
                canonical_json=canonical_json_bytes(canonical).decode("utf-8"),
                digest=_digest(canonical),
            )
            for finding_id, canonical in zip(
                identity.finding_ids, identity.canonical_findings
            )
        )
        return cls(
            run_id=identity.run_id,
            binding_json=canonical_json_bytes(dict(identity.binding)).decode(
                "utf-8"
            ),
            findings=originals,
            publication_outcome=_bounded_text(
                publication_outcome, what="publication outcome", limit=128
            ),
            publication_marker=_bounded_text(
                publication_marker, what="publication marker", limit=512
            ),
            publish_receipt_id=_bounded_text(
                publish_receipt_id, what="publish receipt id", limit=256
            ),
        )


@dataclass(frozen=True)
class FeedbackEvent:
    """Parsed feedback plus trusted provenance supplied by #81.

    ``author_id``/``comment_id`` come from the verified collector,
    never from comment text. ``comment_id`` must identify one exact
    comment revision so an edited comment is a new append-only event,
    not a silent rewrite.
    """

    parsed: ParsedFeedback
    author_id: str
    comment_id: str
    created_at: str = ""
    source: str = "onedev"

    def __post_init__(self):
        # type: () -> None
        for name, limit in (
            ("author_id", 128),
            ("comment_id", 256),
            ("created_at", 64),
            ("source", 64),
        ):
            value = getattr(self, name)
            if isinstance(value, int) and not isinstance(value, bool):
                value = str(value)
                object.__setattr__(self, name, value)
            _bounded_text(
                value,
                what=name,
                limit=limit,
                allow_empty=name == "created_at",
            )
            if any(ch.isspace() for ch in value):
                raise FeedbackError(
                    "malformed", "{0} must not contain spaces".format(name)
                )

    @property
    def event_id(self):
        # type: () -> str
        return "{0}:{1}".format(self.source, self.comment_id)


@dataclass(frozen=True)
class FeedbackState:
    """Derived state for one finding; originals/history untouched."""

    status: str  # unreviewed|confirmed|false-positive|partial|
    #              accepted-risk|severity|conflicting|revoked
    disposition: str = ""
    severity: str = ""
    dispositions: Tuple[str, ...] = ()
    severities: Tuple[str, ...] = ()
    authors: Tuple[str, ...] = ()
    event_count: int = 0


class FeedbackLedger(object):
    """In-memory append-only reference semantics for #81's store.

    Registration and appends validate identity binding; nothing is
    ever mutated or deleted. Durable storage, authorization, and
    OneDev collection are #81, which must preserve these semantics.
    """

    def __init__(self):
        # type: () -> None
        self._runs = {}  # type: Dict[str, RunRecord]
        self._events = []  # type: List[FeedbackEvent]
        self._events_by_id = {}  # type: Dict[str, FeedbackEvent]

    @property
    def runs(self):
        # type: () -> Tuple[RunRecord, ...]
        return tuple(self._runs.values())

    @property
    def events(self):
        # type: () -> Tuple[FeedbackEvent, ...]
        return tuple(self._events)

    def register_run(self, record):
        # type: (RunRecord) -> bool
        """Register one run; identical re-registration is idempotent."""
        existing = self._runs.get(record.run_id)
        if existing is not None:
            if existing == record:
                return False
            raise FeedbackError(
                "duplicate_run",
                "run ID is already registered with different identity/originals",
            )
        self._runs[record.run_id] = record
        return True

    def append(
        self,
        event,
        *,
        expected_server="",
        expected_project="",
        expected_pr_number=None,
    ):
        # type: (FeedbackEvent, str, str, Optional[int]) -> bool
        """Append one event after unknown/stale identity checks.

        Returns ``False`` for an exact duplicate delivery (same
        source/comment revision and content). The same comment
        revision with different content is rejected: edits must arrive
        as a new revision event.
        """
        parsed = event.parsed
        record = self._runs.get(parsed.run_id)
        if record is None:
            raise FeedbackError("unknown_run", "feedback run ID is not registered")
        binding = record.binding
        if expected_server and normalize_server_id(expected_server) != binding.get(
            "server", ""
        ):
            raise FeedbackError("stale_run", "feedback run belongs to another server")
        if expected_project and expected_project != binding.get("project", ""):
            raise FeedbackError("stale_run", "feedback run belongs to another project")
        if (
            expected_pr_number is not None
            and expected_pr_number != binding.get("pr_number")
        ):
            raise FeedbackError("stale_run", "feedback run belongs to another PR")
        if parsed.kind != "missed" and parsed.finding_id not in tuple(
            item.finding_id for item in record.findings
        ):
            raise FeedbackError(
                "unknown_finding", "feedback finding ID is not in this run"
            )
        existing = self._events_by_id.get(event.event_id)
        if existing is not None:
            if existing == event:
                return False
            raise FeedbackError(
                "duplicate_event",
                "comment revision already recorded with different content",
            )
        self._events.append(event)
        self._events_by_id[event.event_id] = event
        return True

    def events_for(self, run_id, finding_id=None):
        # type: (str, Optional[str]) -> Tuple[FeedbackEvent, ...]
        return tuple(
            event
            for event in self._events
            if event.parsed.run_id == run_id
            and (finding_id is None or event.parsed.finding_id == finding_id)
        )

    def missed_for(self, run_id):
        # type: (str) -> Tuple[FeedbackEvent, ...]
        """Missed-finding events, deduplicated per author/content."""
        seen = set()
        out = []
        for event in self.events_for(run_id):
            if event.parsed.kind != "missed":
                continue
            key = (event.author_id, event.parsed.content_digest)
            if key in seen:
                continue
            seen.add(key)
            out.append(event)
        return tuple(out)

    def state_for(self, run_id, finding_id):
        # type: (str, str) -> FeedbackState
        record = self._runs.get(run_id)
        if record is None:
            raise FeedbackError("unknown_run", "feedback run ID is not registered")
        if finding_id not in tuple(item.finding_id for item in record.findings):
            raise FeedbackError(
                "unknown_finding", "feedback finding ID is not in this run"
            )
        events = self.events_for(run_id, finding_id)
        return self.adjudicate(events)

    @staticmethod
    def adjudicate(events):
        """Derive one finding from ordered, authorized active events."""
        if not events:
            return FeedbackState(status="unreviewed")
        # Disposition and severity are orthogonal dimensions, so each
        # author holds one stance per dimension: a severity correction
        # never erases that author's disposition and vice versa.
        # ``revoked`` withdraws the author's stance on both dimensions;
        # a later event re-establishes only the dimension it states.
        # Earlier events stay in history. Disagreement across authors
        # is conflicting per dimension, never last-writer-wins.
        disposition_stance = {}  # type: Dict[str, str]
        severity_stance = {}  # type: Dict[str, str]
        seen_authors = set()
        for event in events:
            author = event.author_id
            seen_authors.add(author)
            parsed = event.parsed
            if parsed.kind in DISPOSITION_KINDS:
                disposition_stance[author] = parsed.kind
            elif parsed.kind == "severity":
                severity_stance[author] = parsed.severity
            elif parsed.kind == "revoked":
                disposition_stance.pop(author, None)
                severity_stance.pop(author, None)
        authors = tuple(
            sorted(set(disposition_stance) | set(severity_stance))
        )
        if not authors:
            return FeedbackState(
                status="revoked",
                authors=tuple(sorted(seen_authors)),
                event_count=len(events),
            )
        dispositions = tuple(sorted(set(disposition_stance.values())))
        severities = tuple(sorted(set(severity_stance.values())))
        if len(dispositions) > 1 or len(severities) > 1:
            return FeedbackState(
                status="conflicting",
                # The unambiguous dimension stays readable even when
                # the other dimension conflicts.
                disposition=dispositions[0] if len(dispositions) == 1 else "",
                severity=severities[0] if len(severities) == 1 else "",
                dispositions=dispositions,
                severities=severities,
                authors=authors,
                event_count=len(events),
            )
        disposition = dispositions[0] if dispositions else ""
        severity = severities[0] if severities else ""
        return FeedbackState(
            status=disposition or "severity",
            disposition=disposition,
            severity=severity,
            dispositions=dispositions,
            severities=severities,
            authors=authors,
            event_count=len(events),
        )
