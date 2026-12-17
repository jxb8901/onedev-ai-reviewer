"""Structured diagnostics and error handling (OAR-06).

Correlates a review run with run ID, stage, commit identity, model,
duration, gateway request ID, coverage, HTTP status and exception cause
(ADR-008). Public views are allowlisted and redacted; trusted local views
keep exact identifiers and chained causes for operators.

Execution status (COMPLETED / INCOMPLETE / FAILED / STALE) is separate
from review verdict (ADR-006 / ADR-014). This module does not define
verdicts — that belongs to result validation (OAR-08).

Stdlib only. Synthetic fixtures in tests; never log raw prompts or
credentials by default.
"""

from __future__ import annotations

import json
import re
import secrets
import time
import uuid
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from enum import Enum
from typing import Any

# ---------------------------------------------------------------------------
# Execution status (architecture) — not a review verdict
# ---------------------------------------------------------------------------


class ExecutionStatus(str, Enum):
    """Outcome of a run or stage; never a merge / approval decision."""

    COMPLETED = "COMPLETED"
    INCOMPLETE = "INCOMPLETE"
    FAILED = "FAILED"
    STALE = "STALE"


# Process exit codes for automation. COMPLETED is the only success.
# Incomplete coverage, hard failure and stale identity stay distinct so
# trusted CI can branch without parsing log text.
EXIT_CODE: dict[ExecutionStatus, int] = {
    ExecutionStatus.COMPLETED: 0,
    ExecutionStatus.INCOMPLETE: 1,
    ExecutionStatus.FAILED: 2,
    ExecutionStatus.STALE: 3,
}


def exit_code_for(status: ExecutionStatus | str) -> int:
    """Map an execution status to a process exit code."""
    if isinstance(status, str):
        try:
            status = ExecutionStatus(status)
        except ValueError as exc:
            raise ValueError(f"unknown execution status: {status!r}") from exc
    try:
        return EXIT_CODE[status]
    except KeyError as exc:  # pragma: no cover - Enum exhaustiveness
        raise ValueError(f"unknown execution status: {status!r}") from exc


# Canonical stage names used across adapters (extend, do not rename).
STAGES = (
    "config",
    "onedev",
    "git",
    "llm",
    "context",
    "validate",
    "publish",
    "stale_check",
)

# ---------------------------------------------------------------------------
# Redaction / display safety
# ---------------------------------------------------------------------------

_REDACTED = "***"
_PROMPT_PLACEHOLDER = "<redacted_prompt>"
_MAX_PUBLIC_MESSAGE = 240
_MAX_TRUSTED_MESSAGE = 4000
_IDENTIFIER_UNSAFE = re.compile(r"[^A-Za-z0-9._:/-]")

# Heuristic patterns for common credential shapes. Exact known secrets are
# still passed via redact_secrets; patterns catch accidental leakage when
# the secret list is incomplete.
_SECRET_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"(?i)(authorization\s*:\s*bearer\s+)\S+"),
    re.compile(r"(?i)(authorization\s*:\s*)\S+"),
    re.compile(r"(?i)((?:api[_-]?key|token|password|secret|passwd)\s*[=:]\s*)\S+"),
    re.compile(r"(?i)(bearer\s+)[A-Za-z0-9._\-+/=]{8,}"),
)


def new_run_id() -> str:
    """Return an opaque run correlation id (not a secret)."""
    # uuid4 is fine; secrets.token_hex adds entropy without looking like a
    # credential (no "sk-" / "Bearer" prefix).
    return f"oar-{uuid.uuid4().hex[:12]}-{secrets.token_hex(4)}"


def display_identifier(value: object, *, limit: int = 64) -> str:
    """Escape an identifier for a single-line public summary.

    Display escaping only (log-forging protection). Not secret redaction.
    Exact values remain on diagnostic objects for trusted local use.
    """
    if not isinstance(value, str):
        return ""
    return _IDENTIFIER_UNSAFE.sub("?", value)[:limit]


def redact_secrets(text: str, secrets_list: Sequence[str] | None = None) -> str:
    """Replace known secret substrings, then apply credential heuristics.

    Empty / None secrets are ignored. Longer secrets are applied first so
    overlapping substrings redact completely.
    """
    if not isinstance(text, str):
        return ""
    redacted = text
    if secrets_list:
        for secret in sorted(
            (s for s in secrets_list if isinstance(s, str) and s),
            key=len,
            reverse=True,
        ):
            redacted = redacted.replace(secret, _REDACTED)
    for pattern in _SECRET_PATTERNS:
        redacted = pattern.sub(lambda m: m.group(1) + _REDACTED, redacted)
    return redacted


def redact_prompt_content(text: str, prompts: Sequence[str] | None = None) -> str:
    """Remove known raw prompt / response bodies from diagnostic text."""
    if not isinstance(text, str):
        return ""
    redacted = text
    if prompts:
        for prompt in sorted(
            (p for p in prompts if isinstance(p, str) and p),
            key=len,
            reverse=True,
        ):
            if prompt in redacted:
                redacted = redacted.replace(prompt, _PROMPT_PLACEHOLDER)
    return redacted


def safe_message(
    message: object,
    *,
    secrets_list: Sequence[str] | None = None,
    prompts: Sequence[str] | None = None,
    limit: int = _MAX_PUBLIC_MESSAGE,
) -> str:
    """Bound and redact a message for public / default logs."""
    if message is None:
        return ""
    text = message if isinstance(message, str) else str(message)
    text = redact_prompt_content(text, prompts)
    text = redact_secrets(text, secrets_list)
    # Collapse control characters so multi-line exception dumps cannot
    # forge structured log lines.
    text = "".join(
        ch if ch >= " " and ch != "\x7f" else " " for ch in text
    ).strip()
    if len(text) > limit:
        text = text[: max(0, limit - 3)] + "..."
    return text


# ---------------------------------------------------------------------------
# Identity and coverage (public views never expose full enterprise SHAs)
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class CommitIdentity:
    """Immutable commit identity for a review run (ADR-005)."""

    source_sha: str = ""
    target_sha: str = ""
    merge_base_sha: str = ""

    def public_dict(self) -> dict[str, Any]:
        """Allowlisted lengths only — not full SHAs."""
        return {
            "source_sha_len": len(self.source_sha) if self.source_sha else 0,
            "target_sha_len": len(self.target_sha) if self.target_sha else 0,
            "merge_base_sha_len": (
                len(self.merge_base_sha) if self.merge_base_sha else 0
            ),
            "source_sha_prefix": _sha_prefix(self.source_sha),
            "target_sha_prefix": _sha_prefix(self.target_sha),
            "merge_base_sha_prefix": _sha_prefix(self.merge_base_sha),
        }

    def trusted_dict(self) -> dict[str, Any]:
        """Full SHAs for trusted local operators (not public fixtures)."""
        return {
            "source_sha": self.source_sha,
            "target_sha": self.target_sha,
            "merge_base_sha": self.merge_base_sha,
        }


def _sha_prefix(sha: str, *, n: int = 7) -> str:
    if not isinstance(sha, str) or not sha:
        return ""
    return sha[:n]


@dataclass(frozen=True)
class CoverageInfo:
    """Mandatory context coverage; omissions never silently succeed."""

    mandatory_complete: bool = True
    truncated: bool = False
    omitted: tuple[str, ...] = ()
    detail: str = ""

    def public_dict(self) -> dict[str, Any]:
        return {
            "mandatory_complete": self.mandatory_complete,
            "truncated": self.truncated,
            "omitted": list(self.omitted),
            "detail": safe_message(self.detail, limit=120),
        }

    def implies_incomplete(self) -> bool:
        return (
            not self.mandatory_complete
            or self.truncated
            or bool(self.omitted)
        )


# ---------------------------------------------------------------------------
# Stage records and run report
# ---------------------------------------------------------------------------


@dataclass
class StageRecord:
    """One pipeline stage outcome with allowlisted diagnostics."""

    stage: str
    status: ExecutionStatus
    message: str = ""
    http_status: int | None = None
    request_id: str = ""
    model: str = ""
    actual_model: str = ""
    duration_ms: int | None = None
    cause_type: str | None = None
    # Exact cause text kept for trusted_dict only; never emitted by default.
    _cause_text: str = field(default="", repr=False)
    extra: dict[str, Any] = field(default_factory=dict)

    def public_dict(
        self,
        *,
        secrets_list: Sequence[str] | None = None,
        prompts: Sequence[str] | None = None,
    ) -> dict[str, Any]:
        out: dict[str, Any] = {
            "stage": self.stage,
            "status": self.status.value,
            "message": safe_message(
                self.message, secrets_list=secrets_list, prompts=prompts
            ),
            "http_status": self.http_status,
            "request_id": display_identifier(self.request_id),
            "model": display_identifier(self.model),
            "actual_model": display_identifier(self.actual_model),
            "duration_ms": self.duration_ms,
            "cause_type": self.cause_type,
        }
        # Extra must already be allowlisted by the caller; still scrub
        # string values defensively.
        if self.extra:
            scrubbed: dict[str, Any] = {}
            for key, value in self.extra.items():
                if isinstance(value, str):
                    scrubbed[str(key)] = safe_message(
                        value, secrets_list=secrets_list, prompts=prompts, limit=120
                    )
                elif isinstance(value, (int, float, bool)) or value is None:
                    scrubbed[str(key)] = value
                else:
                    scrubbed[str(key)] = type(value).__name__
            out["extra"] = scrubbed
        return out

    def trusted_dict(
        self,
        *,
        secrets_list: Sequence[str] | None = None,
        prompts: Sequence[str] | None = None,
    ) -> dict[str, Any]:
        out = self.public_dict(secrets_list=secrets_list, prompts=prompts)
        # Trusted keeps exact identifiers (not display-escaped) and cause.
        out["request_id"] = self.request_id
        out["model"] = self.model
        out["actual_model"] = self.actual_model
        if self._cause_text:
            out["cause"] = safe_message(
                self._cause_text,
                secrets_list=secrets_list,
                prompts=prompts,
                limit=_MAX_TRUSTED_MESSAGE,
            )
        return out


@dataclass
class DiagnosticReport:
    """Structured run diagnostics suitable for console / JSON / CI."""

    run_id: str
    status: ExecutionStatus = ExecutionStatus.INCOMPLETE
    identity: CommitIdentity = field(default_factory=CommitIdentity)
    model: str = ""
    actual_model: str = ""
    request_id: str = ""
    coverage: CoverageInfo = field(default_factory=CoverageInfo)
    stages: list[StageRecord] = field(default_factory=list)
    duration_ms: int | None = None
    notes: list[str] = field(default_factory=list)
    # Secrets / prompts known for this run; applied on every public render.
    _secrets: tuple[str, ...] = field(default=(), repr=False)
    _prompts: tuple[str, ...] = field(default=(), repr=False)

    def public_dict(self) -> dict[str, Any]:
        secrets_list = self._secrets
        prompts = self._prompts
        return {
            "run_id": display_identifier(self.run_id),
            "status": self.status.value,
            "exit_code": exit_code_for(self.status),
            "identity": self.identity.public_dict(),
            "model": display_identifier(self.model),
            "actual_model": display_identifier(self.actual_model),
            "request_id": display_identifier(self.request_id),
            "coverage": self.coverage.public_dict(),
            "duration_ms": self.duration_ms,
            "stages": [
                s.public_dict(secrets_list=secrets_list, prompts=prompts)
                for s in self.stages
            ],
            "notes": [
                safe_message(n, secrets_list=secrets_list, prompts=prompts)
                for n in self.notes
            ],
        }

    def trusted_dict(self) -> dict[str, Any]:
        secrets_list = self._secrets
        prompts = self._prompts
        out = self.public_dict()
        out["run_id"] = self.run_id
        out["model"] = self.model
        out["actual_model"] = self.actual_model
        out["request_id"] = self.request_id
        out["identity"] = self.identity.trusted_dict()
        out["stages"] = [
            s.trusted_dict(secrets_list=secrets_list, prompts=prompts)
            for s in self.stages
        ]
        return out

    def console_summary(self) -> str:
        """Single-line-friendly public summary for stderr/stdout."""
        d = self.public_dict()
        parts = [
            f"run_id={d['run_id']}",
            f"status={d['status']}",
            f"exit_code={d['exit_code']}",
        ]
        if d["duration_ms"] is not None:
            parts.append(f"duration_ms={d['duration_ms']}")
        if d["model"]:
            parts.append(f"model={d['model']}")
        if d["request_id"]:
            parts.append(f"request_id={d['request_id']}")
        cov = d["coverage"]
        parts.append(
            "coverage="
            f"complete={cov['mandatory_complete']},"
            f"truncated={cov['truncated']},"
            f"omitted={len(cov['omitted'])}"
        )
        failed = [
            s for s in d["stages"] if s["status"] != ExecutionStatus.COMPLETED.value
        ]
        if failed:
            last = failed[-1]
            parts.append(f"stage={last['stage']}")
            if last.get("http_status") is not None:
                parts.append(f"http_status={last['http_status']}")
            if last.get("cause_type"):
                parts.append(f"cause_type={last['cause_type']}")
        return " ".join(parts)

    def to_json(self, *, trusted: bool = False, indent: int | None = 2) -> str:
        payload = self.trusted_dict() if trusted else self.public_dict()
        return json.dumps(payload, indent=indent, sort_keys=True) + "\n"


# ---------------------------------------------------------------------------
# Session: accumulate stages, finalize status
# ---------------------------------------------------------------------------


class DiagnosticSession:
    """Mutable builder for a single-process review / probe run."""

    def __init__(
        self,
        *,
        run_id: str | None = None,
        identity: CommitIdentity | None = None,
        model: str = "",
        secrets_list: Sequence[str] | None = None,
        prompts: Sequence[str] | None = None,
    ) -> None:
        self.run_id = run_id or new_run_id()
        self.identity = identity or CommitIdentity()
        self.model = model
        self.actual_model = ""
        self.request_id = ""
        self.coverage = CoverageInfo()
        self.stages: list[StageRecord] = []
        self.notes: list[str] = []
        self._secrets = tuple(s for s in (secrets_list or ()) if s)
        self._prompts = tuple(p for p in (prompts or ()) if p)
        self._started_mono = time.monotonic()
        self._forced_status: ExecutionStatus | None = None

    def set_identity(self, identity: CommitIdentity) -> None:
        self.identity = identity

    def set_model(
        self,
        *,
        model: str | None = None,
        actual_model: str | None = None,
        request_id: str | None = None,
    ) -> None:
        if model is not None:
            self.model = model
        if actual_model is not None:
            self.actual_model = actual_model
        if request_id is not None:
            self.request_id = request_id

    def set_coverage(self, coverage: CoverageInfo) -> None:
        self.coverage = coverage

    def add_note(self, note: str) -> None:
        self.notes.append(note)

    def mark_stale(self, message: str = "source or target SHA moved") -> StageRecord:
        """Record a stale-check failure (re-evaluate before publish)."""
        return self.record_stage(
            "stale_check",
            ExecutionStatus.STALE,
            message=message,
        )

    def record_stage(
        self,
        stage: str,
        status: ExecutionStatus,
        *,
        message: str = "",
        http_status: int | None = None,
        request_id: str = "",
        model: str = "",
        actual_model: str = "",
        duration_ms: int | None = None,
        cause: BaseException | None = None,
        extra: Mapping[str, Any] | None = None,
    ) -> StageRecord:
        if not isinstance(stage, str) or not stage.strip():
            raise ValueError("stage must be a non-empty string")
        cause_type: str | None = None
        cause_text = ""
        if cause is not None:
            cause_type = type(cause).__name__
            # Prefer __cause__ chain tip message; keep type of the wrapped error.
            root = cause
            while getattr(root, "__cause__", None) is not None:
                root = root.__cause__  # type: ignore[assignment]
            cause_text = f"{type(cause).__name__}: {cause}"
            if root is not cause:
                cause_text += f" | caused_by={type(root).__name__}: {root}"
        record = StageRecord(
            stage=stage.strip(),
            status=status,
            message=message,
            http_status=http_status,
            request_id=request_id or self.request_id,
            model=model or self.model,
            actual_model=actual_model or self.actual_model,
            duration_ms=duration_ms,
            cause_type=cause_type,
            _cause_text=cause_text,
            extra=dict(extra) if extra else {},
        )
        self.stages.append(record)
        if status is ExecutionStatus.STALE:
            self._forced_status = ExecutionStatus.STALE
        elif status is ExecutionStatus.FAILED and self._forced_status is None:
            self._forced_status = ExecutionStatus.FAILED
        return record

    def record_exception(
        self,
        stage: str,
        exc: BaseException,
        *,
        message: str = "",
        duration_ms: int | None = None,
        extra: Mapping[str, Any] | None = None,
    ) -> StageRecord:
        """Normalize a client / adapter exception into a FAILED stage."""
        http_status = getattr(exc, "http_status", None)
        if http_status is not None and not isinstance(http_status, int):
            http_status = None
        request_id = getattr(exc, "request_id", "") or ""
        model = getattr(exc, "model", "") or ""
        actual_model = getattr(exc, "actual_model", "") or ""
        # Prefer the exception's own stage when present (adapters set it).
        exc_stage = getattr(exc, "stage", None)
        if isinstance(exc_stage, str) and exc_stage.strip():
            stage = exc_stage.strip()
        public_msg = message or safe_message(
            str(exc), secrets_list=self._secrets, prompts=self._prompts
        )
        # Prefer adapter allowlists when available.
        adapter_extra: dict[str, Any] = {}
        public_dict = getattr(exc, "public_dict", None)
        if callable(public_dict):
            try:
                raw = public_dict()
                if isinstance(raw, Mapping):
                    for key in (
                        "git_exit_code",
                        "method",
                        "path",
                        "terminated_for_budget",
                        "partial_stdout_bytes",
                        "stderr_bytes",
                        "finish_reason",
                    ):
                        if key in raw:
                            adapter_extra[key] = raw[key]
            except Exception:  # noqa: BLE001 - never fail diagnostics on adapter
                pass
        if extra:
            adapter_extra.update(dict(extra))
        return self.record_stage(
            stage,
            ExecutionStatus.FAILED,
            message=public_msg,
            http_status=http_status,
            request_id=request_id if isinstance(request_id, str) else "",
            model=model if isinstance(model, str) else "",
            actual_model=actual_model if isinstance(actual_model, str) else "",
            duration_ms=duration_ms,
            cause=exc,
            extra=adapter_extra or None,
        )

    def finalize(
        self,
        *,
        status: ExecutionStatus | None = None,
    ) -> DiagnosticReport:
        """Seal the report. Incomplete coverage cannot become COMPLETED."""
        duration_ms = int((time.monotonic() - self._started_mono) * 1000)
        if status is not None:
            final = status
        elif self._forced_status is not None:
            final = self._forced_status
        elif self.coverage.implies_incomplete():
            final = ExecutionStatus.INCOMPLETE
        elif not self.stages:
            final = ExecutionStatus.INCOMPLETE
        elif any(s.status is ExecutionStatus.FAILED for s in self.stages):
            final = ExecutionStatus.FAILED
        elif any(s.status is ExecutionStatus.STALE for s in self.stages):
            final = ExecutionStatus.STALE
        elif any(s.status is ExecutionStatus.INCOMPLETE for s in self.stages):
            final = ExecutionStatus.INCOMPLETE
        else:
            final = ExecutionStatus.COMPLETED

        # Guard: never promote incomplete coverage to COMPLETED.
        if final is ExecutionStatus.COMPLETED and self.coverage.implies_incomplete():
            final = ExecutionStatus.INCOMPLETE
            self.notes.append(
                "status forced to INCOMPLETE: mandatory coverage incomplete"
            )

        # Guard: explicit FAILED / STALE stages win over a caller COMPLETED.
        if status is ExecutionStatus.COMPLETED:
            if self._forced_status is ExecutionStatus.FAILED:
                final = ExecutionStatus.FAILED
            elif self._forced_status is ExecutionStatus.STALE:
                final = ExecutionStatus.STALE

        return DiagnosticReport(
            run_id=self.run_id,
            status=final,
            identity=self.identity,
            model=self.model,
            actual_model=self.actual_model,
            request_id=self.request_id,
            coverage=self.coverage,
            stages=list(self.stages),
            duration_ms=duration_ms,
            notes=list(self.notes),
            _secrets=self._secrets,
            _prompts=self._prompts,
        )


# ---------------------------------------------------------------------------
# Safe logging helper
# ---------------------------------------------------------------------------


def format_log_line(
    report: DiagnosticReport | Mapping[str, Any],
    *,
    level: str = "INFO",
) -> str:
    """Format a single public log line (no prompts / credentials)."""
    if isinstance(report, DiagnosticReport):
        body = report.console_summary()
    else:
        # Mapping path: only allowlisted keys.
        status = report.get("status", "?")
        run_id = display_identifier(report.get("run_id", ""))
        body = f"run_id={run_id} status={status}"
    level_s = display_identifier(level, limit=16) or "INFO"
    return f"oar[{level_s}] {body}"


def write_public_report(report: DiagnosticReport, path: Any) -> None:
    """Write sanitized JSON to *path* (pathlib.Path or open file path)."""
    from pathlib import Path

    Path(path).write_text(report.to_json(trusted=False), encoding="utf-8")


# ---------------------------------------------------------------------------
# Synthetic scenario helpers (CLI self-check / unit tests only)
# ---------------------------------------------------------------------------

SCENARIO_NAMES = ("completed", "incomplete", "failed", "stale")


def build_scenario(
    name: str,
    *,
    secret: str = "synth-token-not-real",
    prompt: str = "SYSTEM: synthetic prompt body do-not-log",
) -> DiagnosticReport:
    """Build a synthetic DiagnosticReport for a named execution status.

    Used by ``oar diagnostics-demo`` and unit tests. Never contacts
    OneDev or a gateway.
    """
    if name not in SCENARIO_NAMES:
        raise ValueError(
            f"unknown scenario {name!r}; choose from {', '.join(SCENARIO_NAMES)}"
        )
    session = DiagnosticSession(
        run_id="oar-demo-00000000-deadbeef",
        identity=CommitIdentity(
            source_sha="aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
            target_sha="bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb",
            merge_base_sha="cccccccccccccccccccccccccccccccccccccccc",
        ),
        model="qwen",
        secrets_list=(secret,),
        prompts=(prompt,),
    )
    session.set_model(actual_model="qwen-mock", request_id="req-synth-1")
    session.record_stage("config", ExecutionStatus.COMPLETED, message="ok")

    if name == "completed":
        session.set_coverage(CoverageInfo(mandatory_complete=True))
        session.record_stage(
            "git",
            ExecutionStatus.COMPLETED,
            message="diff ok",
            duration_ms=12,
        )
        session.record_stage(
            "llm",
            ExecutionStatus.COMPLETED,
            message="mock complete",
            request_id="req-synth-1",
            duration_ms=5,
        )
        return session.finalize(status=ExecutionStatus.COMPLETED)

    if name == "incomplete":
        session.set_coverage(
            CoverageInfo(
                mandatory_complete=False,
                truncated=True,
                omitted=("diff_truncated", "knowledge_budget"),
                detail="mandatory diff truncated",
            )
        )
        session.record_stage(
            "git",
            ExecutionStatus.INCOMPLETE,
            message="diff truncated",
            extra={"truncated": True},
        )
        return session.finalize()

    if name == "failed":
        # Deliberately include secret + prompt in the exception text to
        # prove redaction on the public view.
        exc = RuntimeError(
            f"transport failed Authorization: Bearer {secret} prompt={prompt}"
        )
        session.record_exception(
            "llm",
            exc,
            message=f"gateway HTTP transport failed token={secret}",
            extra={"http_hint": 503},
        )
        # Attach http_status as adapters would.
        session.stages[-1].http_status = 503
        return session.finalize()

    # stale
    session.record_stage("git", ExecutionStatus.COMPLETED, message="diff ok")
    session.mark_stale(
        f"target SHA moved before publish (saw token={secret})"
    )
    return session.finalize()


def merge_public_dicts(
    *parts: Mapping[str, Any],
) -> dict[str, Any]:
    """Shallow-merge allowlisted public dicts (later keys win)."""
    out: dict[str, Any] = {}
    for part in parts:
        out.update(dict(part))
    return out


def ensure_no_sensitive(
    payload: Any,
    *,
    secrets_list: Iterable[str] = (),
    prompts: Iterable[str] = (),
) -> None:
    """Raise ValueError if *payload* JSON contains secrets or prompts.

    Convenience for tests and CI guards on public reports.
    """
    blob = json.dumps(payload, default=str)
    for secret in secrets_list:
        if secret and secret in blob:
            raise ValueError("public diagnostic payload contains a secret")
    for prompt in prompts:
        if prompt and prompt in blob:
            raise ValueError("public diagnostic payload contains raw prompt text")
