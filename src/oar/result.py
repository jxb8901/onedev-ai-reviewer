"""Structured review result schema and validation (OAR-08).

Versioned JSON for model/orchestrator review output (ADR-006, ADR-014).
Execution status stays separate from review verdict. Invalid or inconsistent
payloads never pass as a successful empty review.

Model output is untrusted: public validation errors use fixed messages and
legitimate field paths only. Untrusted values (keys, IDs, raw status strings)
stay in ``ValidationError.trusted_detail`` for local operators and are
redacted via OAR-06 helpers when logged.

Stdlib only. Synthetic fixtures in tests and CLI demos; no live model or
OneDev calls here. This module owns the canonical result schema; temporary
validators in the review engine (OAR-07) are replaced at integration.
"""


import json
import re
from oar.compat import dataclass
from enum import Enum
from pathlib import Path
from typing import Any, Dict, FrozenSet, List, Mapping, Optional, Sequence, Set, Tuple, Union

from oar.diagnostics import (
    ExecutionStatus,
    parse_execution_status,
    trusted_text,
)

# ---------------------------------------------------------------------------
# Schema identity
# ---------------------------------------------------------------------------

SCHEMA_ID = "oar.review_result.v1"
SCHEMA_VERSION = 1
MAX_RESULT_BYTES = 1_000_000

# Finding / suggestion text bounds (reject, never silently truncate).
MAX_SUMMARY_CHARS = 2_000
MAX_EVIDENCE_CHARS = 8_000
MAX_PROPOSED_TEXT_CHARS = 8_000
MAX_RATIONALE_CHARS = 2_000
MAX_FINDINGS = 500
MAX_KNOWLEDGE_SUGGESTIONS = 100
MAX_PATH_CHARS = 512
MAX_FINDING_ID_CHARS = 128
MAX_FINDING_RULE_IDS = 32
_RULE_ID_RE = re.compile(r"^[a-z][a-z0-9_-]{0,63}$")


class Verdict(str, Enum):
    """Advisory review outcome; never a merge or formal approval (ADR-009)."""

    NO_FINDINGS = "NO_FINDINGS"
    CHANGES_SUGGESTED = "CHANGES_SUGGESTED"
    CHANGES_REQUIRED = "CHANGES_REQUIRED"
    UNDETERMINED = "UNDETERMINED"


class Severity(str, Enum):
    """Finding severity. ``warning`` / ``required`` imply CHANGES_REQUIRED."""

    INFO = "info"
    SUGGESTION = "suggestion"
    WARNING = "warning"
    REQUIRED = "required"


# Severities that require human action before merge (advisory, not blocking).
REQUIRED_SEVERITIES = frozenset({Severity.WARNING, Severity.REQUIRED})
SUGGESTION_SEVERITIES = frozenset({Severity.INFO, Severity.SUGGESTION})

KNOWLEDGE_ACTIONS = frozenset({"add", "update", "remove"})

# Allowed top-level keys for schema v1 (unknown keys rejected).
_TOP_KEYS = frozenset(
    {
        "schema_id",
        "schema_version",
        "execution_status",
        "verdict",
        "summary",
        "coverage",
        "findings",
        "knowledge_suggestions",
    }
)
_COVERAGE_KEYS = frozenset(
    {"mandatory_complete", "truncated", "omitted", "detail"}
)
_FINDING_KEYS = frozenset(
    {
        "id",
        "severity",
        "summary",
        "evidence",
        "path",
        "start_line",
        "end_line",
        "rule_ids",
    }
)
_KNOWLEDGE_KEYS = frozenset(
    {
        "action",
        "target",
        "proposed_text",
        "rationale",
        "related_finding",
    }
)


class ValidationError(ValueError):
    """Invalid review result.

    ``str(exc)`` / ``public_message()`` is a fixed phrase plus an optional
    legitimate field path (``findings[0].severity``). Untrusted model values
    belong only in ``trusted_detail`` for local operators.
    """

    def __init__(
        self,
        message: str,
        *,
        path: str = "",
        trusted_detail: str = "",
    ) -> None:
        self.message = message
        self.path = path
        self.trusted_detail = trusted_detail
        prefix = f"{path}: " if path else ""
        super().__init__(f"{prefix}{message}")

    def public_message(self) -> str:
        return str(self)

    def trusted_message(
        self,
        *,
        secrets_list: Optional[Sequence[str]] = None,
        prompts: Optional[Sequence[str]] = None,
    ) -> str:
        """Public message plus redacted trusted detail for local diagnostics."""
        base = self.public_message()
        if not self.trusted_detail:
            return base
        detail = trusted_text(
            self.trusted_detail,
            secrets_list=secrets_list,
            prompts=prompts,
            limit=400,
        )
        return f"{base} | detail={detail}"


# ---------------------------------------------------------------------------
# Dataclasses
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Coverage:
    """Mandatory context coverage for the review result."""

    mandatory_complete: bool = False
    truncated: bool = False
    omitted: Tuple[str, ...] = ()
    detail: str = ""

    def implies_incomplete(self) -> bool:
        return (
            not self.mandatory_complete
            or self.truncated
            or bool(self.omitted)
        )

    def to_dict(self) -> Dict[str, Any]:
        return {
            "mandatory_complete": self.mandatory_complete,
            "truncated": self.truncated,
            "omitted": list(self.omitted),
            "detail": self.detail,
        }


@dataclass(frozen=True)
class Finding:
    """One advisory finding with evidence and optional location."""

    severity: Severity
    summary: str
    evidence: str
    path: str
    id: str = ""
    start_line: Optional[int] = None
    end_line: Optional[int] = None
    rule_ids: Tuple[str, ...] = ()

    def to_dict(self) -> Dict[str, Any]:
        out: Dict[str, Any] = {
            "severity": self.severity.value,
            "summary": self.summary,
            "evidence": self.evidence,
            "path": self.path,
        }
        if self.id:
            out["id"] = self.id
        if self.start_line is not None:
            out["start_line"] = self.start_line
        if self.end_line is not None:
            out["end_line"] = self.end_line
        if self.rule_ids:
            out["rule_ids"] = list(self.rule_ids)
        return out


@dataclass(frozen=True)
class KnowledgeSuggestion:
    """Structured knowledge change proposal (human maintenance only)."""

    action: str
    target: str
    proposed_text: str = ""
    rationale: str = ""
    related_finding: str = ""

    def to_dict(self) -> Dict[str, Any]:
        out: Dict[str, Any] = {
            "action": self.action,
            "target": self.target,
        }
        if self.proposed_text:
            out["proposed_text"] = self.proposed_text
        if self.rationale:
            out["rationale"] = self.rationale
        if self.related_finding:
            out["related_finding"] = self.related_finding
        return out


@dataclass(frozen=True)
class ReviewResult:
    """Validated review result. Construction via ``parse_review_result`` only."""

    execution_status: ExecutionStatus
    verdict: Verdict
    summary: str
    coverage: Coverage
    findings: Tuple[Finding, ...] = ()
    knowledge_suggestions: Tuple[KnowledgeSuggestion, ...] = ()
    schema_id: str = SCHEMA_ID
    schema_version: int = SCHEMA_VERSION

    def to_dict(self) -> Dict[str, Any]:
        return {
            "schema_id": self.schema_id,
            "schema_version": self.schema_version,
            "execution_status": self.execution_status.value,
            "verdict": self.verdict.value,
            "summary": self.summary,
            "coverage": self.coverage.to_dict(),
            "findings": [f.to_dict() for f in self.findings],
            "knowledge_suggestions": [
                k.to_dict() for k in self.knowledge_suggestions
            ],
        }

    def to_json(self, *, indent: Optional[int] = 2) -> str:
        return json.dumps(self.to_dict(), indent=indent, sort_keys=True) + "\n"

    def is_empty_completed(self) -> bool:
        """True when a completed review legitimately has no findings."""
        return (
            self.execution_status is ExecutionStatus.COMPLETED
            and self.verdict is Verdict.NO_FINDINGS
            and not self.findings
            and not self.coverage.implies_incomplete()
        )


# ---------------------------------------------------------------------------
# Path / field helpers
# ---------------------------------------------------------------------------


def validate_repo_relative_path(path: str, *, field_path: str = "path") -> str:
    """Reject absolute / traversal / empty paths without rewriting.

    Semantics match ``oar.clients.git.validate_repo_relative_path`` so
    finding locations stay consistent with Git blob reads (ADR-007/016).
    """
    if not isinstance(path, str) or path == "":
        raise ValidationError(
            "must be a non-empty repository-relative path", path=field_path
        )
    if len(path) > MAX_PATH_CHARS:
        raise ValidationError(
            f"path exceeds {MAX_PATH_CHARS} characters", path=field_path
        )
    if "\0" in path:
        raise ValidationError("must not contain NUL", path=field_path)
    if path.startswith("/") or path.startswith("~"):
        raise ValidationError("absolute paths are not allowed", path=field_path)
    if len(path) >= 2 and path[1] == ":" and path[0].isalpha():
        raise ValidationError("absolute paths are not allowed", path=field_path)
    for sep in ("/", "\\"):
        if sep == "\\" and sep not in path:
            continue
        parts = path.split(sep)
        if any(part == "" for part in parts):
            raise ValidationError("path contains empty segments", path=field_path)
        if any(part == ".." for part in parts):
            raise ValidationError("path traversal is not allowed", path=field_path)
        if any(part == "." for part in parts):
            raise ValidationError("path contains '.' segments", path=field_path)
    return path


def parse_verdict(value: object) -> Verdict:
    if isinstance(value, Verdict):
        return value
    if not isinstance(value, str):
        raise ValidationError(
            "unknown verdict",
            path="verdict",
            trusted_detail=f"type={type(value).__name__}",
        )
    try:
        return Verdict(value)
    except ValueError as exc:
        raise ValidationError(
            "unknown verdict",
            path="verdict",
            trusted_detail=f"value_len={len(value)}",
        ) from exc


def parse_severity(value: object, *, field_path: str) -> Severity:
    if isinstance(value, Severity):
        return value
    if not isinstance(value, str):
        raise ValidationError(
            "invalid severity",
            path=field_path,
            trusted_detail=f"type={type(value).__name__}",
        )
    try:
        return Severity(value)
    except ValueError as exc:
        raise ValidationError(
            "invalid severity",
            path=field_path,
            trusted_detail=f"value_len={len(value)}",
        ) from exc


def expected_verdict(
    execution_status: ExecutionStatus,
    findings: Sequence[Finding],
    coverage: Coverage,
) -> Verdict:
    """Derive the only verdict consistent with status, coverage and findings."""
    if execution_status is not ExecutionStatus.COMPLETED or coverage.implies_incomplete():
        return Verdict.UNDETERMINED
    if not findings:
        return Verdict.NO_FINDINGS
    if any(f.severity in REQUIRED_SEVERITIES for f in findings):
        return Verdict.CHANGES_REQUIRED
    return Verdict.CHANGES_SUGGESTED


def _require_mapping(value: object, *, field_path: str) -> Mapping[str, Any]:
    if not isinstance(value, Mapping) or isinstance(value, (str, bytes)):
        raise ValidationError("must be a JSON object", path=field_path)
    return value


def _require_bool(value: object, *, field_path: str) -> bool:
    # bool is a subclass of int; accept only real bools.
    if type(value) is not bool:
        raise ValidationError("must be a boolean", path=field_path)
    return value


def _require_str(
    value: object,
    *,
    field_path: str,
    allow_empty: bool = False,
    max_chars: int,
) -> str:
    if not isinstance(value, str):
        raise ValidationError("must be a string", path=field_path)
    if "\0" in value:
        raise ValidationError("must not contain NUL", path=field_path)
    if not allow_empty and not value.strip():
        raise ValidationError("must not be empty", path=field_path)
    if len(value) > max_chars:
        raise ValidationError(
            f"exceeds {max_chars} characters (truncation rejected)",
            path=field_path,
        )
    return value


def _optional_str(
    obj: Mapping[str, Any],
    key: str,
    *,
    field_path: str,
    max_chars: int,
) -> str:
    if key not in obj:
        return ""
    return _require_str(
        obj[key], field_path=field_path, allow_empty=True, max_chars=max_chars
    )


def _parse_line(
    value: object, *, field_path: str
) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValidationError("line must be a positive integer", path=field_path)
    if value < 1:
        raise ValidationError("line must be >= 1", path=field_path)
    return value


def _unknown_keys(
    obj: Mapping[str, Any], allowed: FrozenSet[str], *, field_path: str
) -> None:
    unknown = sorted(set(obj.keys()) - allowed)
    if unknown:
        # Do not echo untrusted key names in the public message.
        raise ValidationError(
            "unknown keys are not allowed",
            path=field_path,
            trusted_detail=f"unknown_count={len(unknown)}",
        )


# ---------------------------------------------------------------------------
# Parsers
# ---------------------------------------------------------------------------


def _parse_coverage(raw: object) -> Coverage:
    obj = _require_mapping(raw, field_path="coverage")
    _unknown_keys(obj, _COVERAGE_KEYS, field_path="coverage")
    if "mandatory_complete" not in obj or "truncated" not in obj:
        raise ValidationError(
            "mandatory_complete and truncated are required", path="coverage"
        )
    mandatory = _require_bool(
        obj["mandatory_complete"], field_path="coverage.mandatory_complete"
    )
    truncated = _require_bool(obj["truncated"], field_path="coverage.truncated")
    omitted_raw = obj.get("omitted", [])
    if not isinstance(omitted_raw, list):
        raise ValidationError("must be an array", path="coverage.omitted")
    omitted: List[str] = []
    for i, item in enumerate(omitted_raw):
        omitted.append(
            _require_str(
                item,
                field_path=f"coverage.omitted[{i}]",
                max_chars=200,
            )
        )
    detail = _optional_str(
        obj, "detail", field_path="coverage.detail", max_chars=500
    )
    return Coverage(
        mandatory_complete=mandatory,
        truncated=truncated,
        omitted=tuple(omitted),
        detail=detail,
    )


def _parse_finding(raw: object, *, index: int) -> Finding:
    path_prefix = f"findings[{index}]"
    obj = _require_mapping(raw, field_path=path_prefix)
    _unknown_keys(obj, _FINDING_KEYS, field_path=path_prefix)

    for required in ("severity", "summary", "evidence", "path"):
        if required not in obj:
            raise ValidationError(
                f"missing required field {required}",
                path=path_prefix,
            )

    severity = parse_severity(
        obj["severity"], field_path=f"{path_prefix}.severity"
    )
    summary = _require_str(
        obj["summary"],
        field_path=f"{path_prefix}.summary",
        max_chars=MAX_SUMMARY_CHARS,
    )
    evidence = _require_str(
        obj["evidence"],
        field_path=f"{path_prefix}.evidence",
        max_chars=MAX_EVIDENCE_CHARS,
    )
    path = validate_repo_relative_path(
        _require_str(
            obj["path"],
            field_path=f"{path_prefix}.path",
            max_chars=MAX_PATH_CHARS,
        ),
        field_path=f"{path_prefix}.path",
    )

    finding_id = _optional_str(
        obj, "id", field_path=f"{path_prefix}.id", max_chars=MAX_FINDING_ID_CHARS
    )
    if finding_id and not finding_id.strip():
        raise ValidationError("id must not be blank", path=f"{path_prefix}.id")
    if finding_id:
        finding_id = finding_id.strip()
        if any(c.isspace() for c in finding_id):
            raise ValidationError(
                "id must not contain whitespace", path=f"{path_prefix}.id"
            )

    start_line: Optional[int] = None
    end_line: Optional[int] = None
    if "start_line" in obj:
        start_line = _parse_line(
            obj["start_line"], field_path=f"{path_prefix}.start_line"
        )
    if "end_line" in obj:
        end_line = _parse_line(
            obj["end_line"], field_path=f"{path_prefix}.end_line"
        )
    if end_line is not None and start_line is None:
        raise ValidationError(
            "end_line requires start_line", path=f"{path_prefix}.end_line"
        )
    if (
        start_line is not None
        and end_line is not None
        and end_line < start_line
    ):
        raise ValidationError(
            "end_line must be >= start_line", path=f"{path_prefix}.end_line"
        )

    rule_ids: Tuple[str, ...] = ()
    if "rule_ids" in obj:
        raw_rules = obj["rule_ids"]
        if not isinstance(raw_rules, list):
            raise ValidationError(
                "must be an array", path=f"{path_prefix}.rule_ids"
            )
        if len(raw_rules) > MAX_FINDING_RULE_IDS:
            raise ValidationError(
                f"exceeds {MAX_FINDING_RULE_IDS} rule ids",
                path=f"{path_prefix}.rule_ids",
            )
        parsed_rules: List[str] = []
        seen_rules: Set[str] = set()
        for i, rule_id in enumerate(raw_rules):
            field_path = f"{path_prefix}.rule_ids[{i}]"
            if not isinstance(rule_id, str) or _RULE_ID_RE.fullmatch(rule_id) is None:
                raise ValidationError(
                    "invalid rule id",
                    path=field_path,
                    trusted_detail=(
                        f"type={type(rule_id).__name__}"
                        if not isinstance(rule_id, str)
                        else f"value_len={len(rule_id)}"
                    ),
                )
            if rule_id in seen_rules:
                raise ValidationError("duplicate rule id", path=field_path)
            seen_rules.add(rule_id)
            parsed_rules.append(rule_id)
        rule_ids = tuple(parsed_rules)

    return Finding(
        id=finding_id,
        severity=severity,
        summary=summary,
        evidence=evidence,
        path=path,
        start_line=start_line,
        end_line=end_line,
        rule_ids=rule_ids,
    )


def _parse_knowledge(raw: object, *, index: int) -> KnowledgeSuggestion:
    path_prefix = f"knowledge_suggestions[{index}]"
    obj = _require_mapping(raw, field_path=path_prefix)
    _unknown_keys(obj, _KNOWLEDGE_KEYS, field_path=path_prefix)
    for required in ("action", "target"):
        if required not in obj:
            raise ValidationError(
                f"missing required field {required}",
                path=path_prefix,
            )
    action = _require_str(
        obj["action"], field_path=f"{path_prefix}.action", max_chars=32
    )
    if action not in KNOWLEDGE_ACTIONS:
        raise ValidationError(
            "invalid knowledge action",
            path=f"{path_prefix}.action",
        )
    target = _require_str(
        obj["target"],
        field_path=f"{path_prefix}.target",
        max_chars=MAX_PATH_CHARS,
    )
    # Knowledge targets are repository- or knowledge-root relative paths.
    validate_repo_relative_path(target, field_path=f"{path_prefix}.target")
    proposed = _optional_str(
        obj,
        "proposed_text",
        field_path=f"{path_prefix}.proposed_text",
        max_chars=MAX_PROPOSED_TEXT_CHARS,
    )
    if action in {"add", "update"} and not proposed.strip():
        raise ValidationError(
            "proposed_text required for add/update",
            path=f"{path_prefix}.proposed_text",
        )
    if action == "remove" and proposed.strip():
        raise ValidationError(
            "proposed_text must be empty for remove",
            path=f"{path_prefix}.proposed_text",
        )
    rationale = _optional_str(
        obj,
        "rationale",
        field_path=f"{path_prefix}.rationale",
        max_chars=MAX_RATIONALE_CHARS,
    )
    related = _optional_str(
        obj,
        "related_finding",
        field_path=f"{path_prefix}.related_finding",
        max_chars=MAX_FINDING_ID_CHARS,
    )
    return KnowledgeSuggestion(
        action=action,
        target=target,
        proposed_text=proposed,
        rationale=rationale,
        related_finding=related.strip() if related else "",
    )


def parse_review_result(payload: object) -> ReviewResult:
    """Validate a decoded JSON object into a ``ReviewResult``.

    Rejects malformed structure, unknown schema, invalid severity/path/line,
    and verdict mismatches. Truncated *coverage* is always rejected (Jeff
    2026-12-18): incomplete runs use ``mandatory_complete=false`` /
    ``omitted``; diagnostics own truncated-run signaling. Truncated or
    malformed *JSON* is always rejected and is never treated as empty
    findings. A completed empty finding list is valid only as
    ``NO_FINDINGS``.
    """
    obj = _require_mapping(payload, field_path="$")
    _unknown_keys(obj, _TOP_KEYS, field_path="$")

    for required in (
        "schema_id",
        "schema_version",
        "execution_status",
        "verdict",
        "summary",
        "coverage",
        "findings",
    ):
        if required not in obj:
            raise ValidationError(
                f"missing required field {required}",
                path="$",
            )

    schema_id = obj["schema_id"]
    if not isinstance(schema_id, str) or schema_id != SCHEMA_ID:
        raise ValidationError(
            "unsupported schema_id",
            path="schema_id",
            trusted_detail=(
                f"type={type(schema_id).__name__}"
                if not isinstance(schema_id, str)
                else f"value_len={len(schema_id)}"
            ),
        )
    schema_version = obj["schema_version"]
    if type(schema_version) is not int or isinstance(schema_version, bool):
        raise ValidationError(
            "schema_version must be an integer",
            path="schema_version",
        )
    if schema_version != SCHEMA_VERSION:
        raise ValidationError(
            "unsupported schema_version",
            path="schema_version",
            trusted_detail=f"got={schema_version}",
        )

    try:
        execution_status = parse_execution_status(obj["execution_status"])
    except ValueError as exc:
        raise ValidationError(
            "unknown execution_status",
            path="execution_status",
        ) from exc

    verdict = parse_verdict(obj["verdict"])
    summary = _require_str(
        obj["summary"], field_path="summary", max_chars=MAX_SUMMARY_CHARS
    )
    coverage = _parse_coverage(obj["coverage"])

    # Truncated coverage never validates (decided Jeff 2026-12-18 Asia/Hong_Kong).
    # Distinct from truncated JSON (also rejected above in parse_review_result_json).
    if coverage.truncated:
        raise ValidationError(
            "truncated coverage is rejected",
            path="coverage.truncated",
        )

    findings_raw = obj["findings"]
    if not isinstance(findings_raw, list):
        raise ValidationError("must be an array", path="findings")
    if len(findings_raw) > MAX_FINDINGS:
        raise ValidationError(
            f"exceeds {MAX_FINDINGS} findings", path="findings"
        )
    findings = tuple(
        _parse_finding(item, index=i) for i, item in enumerate(findings_raw)
    )

    # Duplicate finding ids are rejected so memory can key on them later.
    seen_ids: Set[str] = set()
    for i, finding in enumerate(findings):
        if not finding.id:
            continue
        if finding.id in seen_ids:
            raise ValidationError(
                "duplicate finding id",
                path=f"findings[{i}].id",
            )
        seen_ids.add(finding.id)

    suggestions_raw = obj.get("knowledge_suggestions", [])
    if not isinstance(suggestions_raw, list):
        raise ValidationError("must be an array", path="knowledge_suggestions")
    if len(suggestions_raw) > MAX_KNOWLEDGE_SUGGESTIONS:
        raise ValidationError(
            f"exceeds {MAX_KNOWLEDGE_SUGGESTIONS} suggestions",
            path="knowledge_suggestions",
        )
    suggestions = tuple(
        _parse_knowledge(item, index=i)
        for i, item in enumerate(suggestions_raw)
    )
    finding_ids = {f.id for f in findings if f.id}
    for i, suggestion in enumerate(suggestions):
        if (
            suggestion.related_finding
            and suggestion.related_finding not in finding_ids
        ):
            raise ValidationError(
                "related_finding does not match any finding id",
                path=f"knowledge_suggestions[{i}].related_finding",
            )

    # COMPLETED requires verified mandatory coverage (architecture / ADR-012).
    if execution_status is ExecutionStatus.COMPLETED:
        if not coverage.mandatory_complete:
            raise ValidationError(
                "COMPLETED requires coverage.mandatory_complete=true",
                path="coverage.mandatory_complete",
            )
        if coverage.omitted:
            raise ValidationError(
                "COMPLETED forbids omitted mandatory context",
                path="coverage.omitted",
            )

    expected = expected_verdict(execution_status, findings, coverage)
    if verdict is not expected:
        raise ValidationError(
            "verdict inconsistent with execution_status, findings and coverage",
            path="verdict",
            trusted_detail=(
                f"got={verdict.value} expected={expected.value} "
                f"status={execution_status.value} findings={len(findings)} "
                f"incomplete={coverage.implies_incomplete()}"
            ),
        )

    return ReviewResult(
        schema_id=SCHEMA_ID,
        schema_version=SCHEMA_VERSION,
        execution_status=execution_status,
        verdict=verdict,
        summary=summary,
        coverage=coverage,
        findings=findings,
        knowledge_suggestions=suggestions,
    )


def _object_no_duplicates(pairs: List[Tuple[str, object]]) -> Dict[str, object]:
    """Reject duplicate object keys at every nesting level (fail closed)."""
    obj: Dict[str, object] = {}
    for key, value in pairs:
        if key in obj:
            raise ValidationError(
                "duplicate key in JSON object",
                path="$",
                trusted_detail=f"key_len={len(key) if isinstance(key, str) else -1}",
            )
        obj[key] = value
    return obj


def _reject_json_constant(name: str) -> object:
    raise ValidationError(
        "nonstandard JSON constant is not allowed",
        path="$",
        trusted_detail=f"constant={name}",
    )


def parse_review_result_json(
    text: Union[str, bytes],
    *,
    max_bytes: int = MAX_RESULT_BYTES,
) -> ReviewResult:
    """Parse and validate a JSON document.

    Rejects oversize payloads, duplicate keys, nonstandard constants
    (NaN/Infinity), malformed/truncated JSON, and recursion/Unicode errors.
    Those failures are never treated as empty findings.
    """
    if isinstance(text, str):
        raw = text.encode("utf-8")
    elif isinstance(text, bytes):
        raw = text
    else:
        raise ValidationError("payload must be str or bytes", path="$")
    if len(raw) > max_bytes:
        raise ValidationError(
            f"payload exceeds {max_bytes} bytes",
            path="$",
        )
    if not raw.strip():
        raise ValidationError("payload is empty", path="$")
    try:
        text_s = raw.decode("utf-8")
        payload = json.loads(
            text_s,
            object_pairs_hook=_object_no_duplicates,
            parse_constant=_reject_json_constant,
        )
    except ValidationError:
        raise
    except UnicodeDecodeError as exc:
        raise ValidationError("payload is not valid UTF-8", path="$") from exc
    except (ValueError, RecursionError) as exc:
        # ValueError covers JSONDecodeError and oversized-integer limits.
        # Truncated/malformed JSON ≠ empty findings / incomplete coverage.
        raise ValidationError(
            "malformed or truncated JSON",
            path="$",
        ) from exc
    return parse_review_result(payload)


def loads_review_result(text: Union[str, bytes]) -> ReviewResult:
    """Alias for ``parse_review_result_json``."""
    return parse_review_result_json(text)


# ---------------------------------------------------------------------------
# Synthetic fixtures / CLI helpers
# ---------------------------------------------------------------------------

FIXTURE_NAMES = (
    "empty-completed",
    "changes-suggested",
    "changes-required",
    "incomplete",
    "failed",
    "invalid-severity",
    "invalid-path",
    "truncated-json",
    "truncated-coverage",
)


def build_fixture_payload(name: str) -> Union[Dict[str, Any], str]:
    """Return a synthetic payload (object or raw truncated JSON string)."""
    if name == "empty-completed":
        return {
            "schema_id": SCHEMA_ID,
            "schema_version": SCHEMA_VERSION,
            "execution_status": ExecutionStatus.COMPLETED.value,
            "verdict": Verdict.NO_FINDINGS.value,
            "summary": "Synthetic completed review with no findings.",
            "coverage": {
                "mandatory_complete": True,
                "truncated": False,
                "omitted": [],
                "detail": "",
            },
            "findings": [],
            "knowledge_suggestions": [],
        }
    if name == "changes-suggested":
        return {
            "schema_id": SCHEMA_ID,
            "schema_version": SCHEMA_VERSION,
            "execution_status": ExecutionStatus.COMPLETED.value,
            "verdict": Verdict.CHANGES_SUGGESTED.value,
            "summary": "Synthetic review with a suggestion.",
            "coverage": {
                "mandatory_complete": True,
                "truncated": False,
                "omitted": [],
            },
            "findings": [
                {
                    "id": "F1",
                    "severity": Severity.SUGGESTION.value,
                    "summary": "Consider renaming helper for clarity.",
                    "evidence": "helper_fn is only used once in module.",
                    "path": "src/example.py",
                    "start_line": 10,
                    "end_line": 12,
                }
            ],
            "knowledge_suggestions": [
                {
                    "action": "update",
                    "target": "knowledge/style.md",
                    "proposed_text": "Prefer descriptive helper names.",
                    "rationale": "Aligns with finding F1.",
                    "related_finding": "F1",
                }
            ],
        }
    if name == "changes-required":
        return {
            "schema_id": SCHEMA_ID,
            "schema_version": SCHEMA_VERSION,
            "execution_status": ExecutionStatus.COMPLETED.value,
            "verdict": Verdict.CHANGES_REQUIRED.value,
            "summary": "Synthetic review requiring changes.",
            "coverage": {
                "mandatory_complete": True,
                "truncated": False,
                "omitted": [],
            },
            "findings": [
                {
                    "id": "F-REQ",
                    "severity": Severity.REQUIRED.value,
                    "summary": "Missing input validation on public API.",
                    "evidence": "handler accepts unchecked user path.",
                    "path": "src/api.py",
                    "start_line": 42,
                }
            ],
        }
    if name == "incomplete":
        return {
            "schema_id": SCHEMA_ID,
            "schema_version": SCHEMA_VERSION,
            "execution_status": ExecutionStatus.INCOMPLETE.value,
            "verdict": Verdict.UNDETERMINED.value,
            "summary": "Mandatory diff omitted; review incomplete.",
            "coverage": {
                "mandatory_complete": False,
                "truncated": False,
                "omitted": ["diff"],
                "detail": "diff exceeded budget",
            },
            "findings": [],
        }
    if name == "failed":
        return {
            "schema_id": SCHEMA_ID,
            "schema_version": SCHEMA_VERSION,
            "execution_status": ExecutionStatus.FAILED.value,
            "verdict": Verdict.UNDETERMINED.value,
            "summary": "Gateway call failed; no verdict.",
            "coverage": {
                "mandatory_complete": False,
                "truncated": False,
                "omitted": ["llm_response"],
            },
            "findings": [],
        }
    if name == "invalid-severity":
        payload = build_fixture_payload("changes-suggested")
        assert isinstance(payload, dict)
        payload = dict(payload)
        findings = [dict(payload["findings"][0])]
        findings[0]["severity"] = "critical"
        payload["findings"] = findings
        return payload
    if name == "invalid-path":
        payload = build_fixture_payload("changes-suggested")
        assert isinstance(payload, dict)
        payload = dict(payload)
        findings = [dict(payload["findings"][0])]
        findings[0]["path"] = "../secret.py"
        payload["findings"] = findings
        return payload
    if name == "truncated-json":
        return '{"schema_id":"oar.review_result.v1","schema_version":1,"execution_status":"COMPLETED"'
    if name == "truncated-coverage":
        # coverage.truncated=true is always rejected (any execution_status).
        return {
            "schema_id": SCHEMA_ID,
            "schema_version": SCHEMA_VERSION,
            "execution_status": ExecutionStatus.INCOMPLETE.value,
            "verdict": Verdict.UNDETERMINED.value,
            "summary": "Claims incomplete with truncated coverage flag.",
            "coverage": {
                "mandatory_complete": False,
                "truncated": True,
                "omitted": ["diff"],
            },
            "findings": [],
        }
    raise ValueError(f"unknown fixture: {name!r}")


def validate_fixture(name: str) -> Tuple[bool, str]:
    """Validate a named fixture. Returns (ok, message)."""
    if name not in FIXTURE_NAMES:
        raise ValueError(f"unknown fixture: {name!r}")
    payload = build_fixture_payload(name)
    try:
        if isinstance(payload, str):
            result = parse_review_result_json(payload)
        else:
            result = parse_review_result(payload)
    except ValidationError as exc:
        return False, str(exc)
    return True, (
        f"ok execution_status={result.execution_status.value} "
        f"verdict={result.verdict.value} findings={len(result.findings)}"
    )


def console_summary(result: ReviewResult) -> str:
    lines = [
        "oar validate-result",
        f"schema={result.schema_id}",
        f"execution_status={result.execution_status.value}",
        f"verdict={result.verdict.value}",
        f"findings={len(result.findings)}",
        f"knowledge_suggestions={len(result.knowledge_suggestions)}",
        (
            "coverage "
            f"mandatory_complete={result.coverage.mandatory_complete} "
            f"truncated={result.coverage.truncated} "
            f"omitted={len(result.coverage.omitted)}"
        ),
        f"empty_completed={result.is_empty_completed()}",
    ]
    return "\n".join(lines) + "\n"


def write_result(result: ReviewResult, path: Path) -> None:
    path.write_text(result.to_json(), encoding="utf-8")
