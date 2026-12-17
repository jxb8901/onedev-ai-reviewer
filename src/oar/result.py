"""Structured review result schema and validation (OAR-08).

Versioned JSON for model/orchestrator review output (ADR-006, ADR-014).
Execution status stays separate from review verdict. Invalid, truncated or
inconsistent payloads never pass as a successful empty review.

Stdlib only. Synthetic fixtures in tests and CLI demos; no live model or
OneDev calls here.
"""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from enum import Enum
from pathlib import Path
from typing import Any

from oar.diagnostics import ExecutionStatus, parse_execution_status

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
    """Invalid review result. Messages never include raw prompts or secrets."""

    def __init__(self, message: str, *, path: str = "") -> None:
        self.path = path
        prefix = f"{path}: " if path else ""
        super().__init__(f"{prefix}{message}")


# ---------------------------------------------------------------------------
# Dataclasses
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Coverage:
    """Mandatory context coverage for the review result."""

    mandatory_complete: bool = False
    truncated: bool = False
    omitted: tuple[str, ...] = ()
    detail: str = ""

    def implies_incomplete(self) -> bool:
        return (
            not self.mandatory_complete
            or self.truncated
            or bool(self.omitted)
        )

    def to_dict(self) -> dict[str, Any]:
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
    start_line: int | None = None
    end_line: int | None = None

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {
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
        return out


@dataclass(frozen=True)
class KnowledgeSuggestion:
    """Structured knowledge change proposal (human maintenance only)."""

    action: str
    target: str
    proposed_text: str = ""
    rationale: str = ""
    related_finding: str = ""

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {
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
    findings: tuple[Finding, ...] = ()
    knowledge_suggestions: tuple[KnowledgeSuggestion, ...] = ()
    schema_id: str = SCHEMA_ID
    schema_version: int = SCHEMA_VERSION

    def to_dict(self) -> dict[str, Any]:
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

    def to_json(self, *, indent: int | None = 2) -> str:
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
        raise ValidationError(f"unknown verdict: {value!r}", path="verdict")
    try:
        return Verdict(value)
    except ValueError as exc:
        raise ValidationError(f"unknown verdict: {value!r}", path="verdict") from exc


def parse_severity(value: object, *, field_path: str) -> Severity:
    if isinstance(value, Severity):
        return value
    if not isinstance(value, str):
        raise ValidationError(f"invalid severity: {value!r}", path=field_path)
    try:
        return Severity(value)
    except ValueError as exc:
        raise ValidationError(
            f"invalid severity: {value!r}", path=field_path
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
    obj: Mapping[str, Any], allowed: frozenset[str], *, field_path: str
) -> None:
    unknown = sorted(set(obj.keys()) - allowed)
    if unknown:
        raise ValidationError(
            f"unknown keys: {', '.join(unknown)}", path=field_path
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
    omitted: list[str] = []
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
                f"missing required field {required!r}", path=path_prefix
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

    start_line: int | None = None
    end_line: int | None = None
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

    return Finding(
        id=finding_id,
        severity=severity,
        summary=summary,
        evidence=evidence,
        path=path,
        start_line=start_line,
        end_line=end_line,
    )


def _parse_knowledge(raw: object, *, index: int) -> KnowledgeSuggestion:
    path_prefix = f"knowledge_suggestions[{index}]"
    obj = _require_mapping(raw, field_path=path_prefix)
    _unknown_keys(obj, _KNOWLEDGE_KEYS, field_path=path_prefix)
    for required in ("action", "target"):
        if required not in obj:
            raise ValidationError(
                f"missing required field {required!r}", path=path_prefix
            )
    action = _require_str(
        obj["action"], field_path=f"{path_prefix}.action", max_chars=32
    )
    if action not in KNOWLEDGE_ACTIONS:
        raise ValidationError(
            f"invalid action: {action!r}", path=f"{path_prefix}.action"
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
            f"proposed_text required for action {action!r}",
            path=f"{path_prefix}.proposed_text",
        )
    if action == "remove" and proposed.strip():
        raise ValidationError(
            "proposed_text must be empty for action 'remove'",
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

    Rejects malformed structure, unknown schema, truncated coverage on a
    COMPLETED claim, invalid severity/path/line, and verdict mismatches.
    A completed empty finding list is valid only as ``NO_FINDINGS``.
    """
    obj = _require_mapping(payload, field_path="$")
    _unknown_keys(obj, _TOP_KEYS, field_path="$")

    schema_id = obj.get("schema_id", SCHEMA_ID)
    if not isinstance(schema_id, str) or schema_id != SCHEMA_ID:
        raise ValidationError(
            f"unsupported schema_id: {schema_id!r}", path="schema_id"
        )
    schema_version = obj.get("schema_version", SCHEMA_VERSION)
    if type(schema_version) is not int or isinstance(schema_version, bool):
        raise ValidationError(
            "schema_version must be an integer", path="schema_version"
        )
    if schema_version != SCHEMA_VERSION:
        raise ValidationError(
            f"unsupported schema_version: {schema_version}",
            path="schema_version",
        )

    for required in (
        "execution_status",
        "verdict",
        "summary",
        "coverage",
        "findings",
    ):
        if required not in obj:
            raise ValidationError(
                f"missing required field {required!r}", path="$"
            )

    try:
        execution_status = parse_execution_status(obj["execution_status"])
    except ValueError as exc:
        raise ValidationError(
            f"unknown execution_status: {obj['execution_status']!r}",
            path="execution_status",
        ) from exc

    verdict = parse_verdict(obj["verdict"])
    summary = _require_str(
        obj["summary"], field_path="summary", max_chars=MAX_SUMMARY_CHARS
    )
    coverage = _parse_coverage(obj["coverage"])

    # Truncated coverage never validates as a successful complete review.
    if coverage.truncated:
        raise ValidationError(
            "truncated coverage is rejected (incomplete, not empty findings)",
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
    seen_ids: set[str] = set()
    for i, finding in enumerate(findings):
        if not finding.id:
            continue
        if finding.id in seen_ids:
            raise ValidationError(
                f"duplicate finding id: {finding.id!r}",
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
                f"related_finding {suggestion.related_finding!r} "
                "does not match any finding id",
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
            f"verdict {verdict.value!r} inconsistent with "
            f"execution_status={execution_status.value}, "
            f"findings={len(findings)}, coverage incomplete="
            f"{coverage.implies_incomplete()}; expected {expected.value!r}",
            path="verdict",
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


def parse_review_result_json(
    text: str | bytes,
    *,
    max_bytes: int = MAX_RESULT_BYTES,
) -> ReviewResult:
    """Parse and validate a JSON document. Rejects oversize and truncated JSON."""
    if isinstance(text, str):
        raw = text.encode("utf-8")
    elif isinstance(text, bytes):
        raw = text
    else:
        raise ValidationError("payload must be str or bytes", path="$")
    if len(raw) > max_bytes:
        raise ValidationError(
            f"payload exceeds {max_bytes} bytes (truncation rejected)",
            path="$",
        )
    if not raw.strip():
        raise ValidationError("payload is empty", path="$")
    try:
        payload = json.loads(raw.decode("utf-8"))
    except UnicodeDecodeError as exc:
        raise ValidationError(
            "payload is not valid UTF-8", path="$"
        ) from exc
    except json.JSONDecodeError as exc:
        # Incomplete / truncated JSON is never treated as empty findings.
        raise ValidationError(
            f"malformed or truncated JSON: {exc.msg}", path="$"
        ) from exc
    return parse_review_result(payload)


def loads_review_result(text: str | bytes) -> ReviewResult:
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


def build_fixture_payload(name: str) -> dict[str, Any] | str:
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
        return {
            "schema_id": SCHEMA_ID,
            "schema_version": SCHEMA_VERSION,
            "execution_status": ExecutionStatus.COMPLETED.value,
            "verdict": Verdict.NO_FINDINGS.value,
            "summary": "Claims complete but coverage truncated.",
            "coverage": {
                "mandatory_complete": True,
                "truncated": True,
                "omitted": [],
            },
            "findings": [],
        }
    raise ValueError(f"unknown fixture: {name!r}")


def validate_fixture(name: str) -> tuple[bool, str]:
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
