"""Structured diagnostics and error handling (OAR-06).

Correlates a review run with run ID, stage, commit identity, model,
duration, gateway request ID, coverage, HTTP status and exception cause
(ADR-008). Public views are allowlisted and redacted; trusted local views
keep exact legitimate identifiers and chained causes for operators.

Execution status (COMPLETED / INCOMPLETE / FAILED / STALE) is separate
from review verdict (ADR-006 / ADR-014). This module does not define
verdicts — that belongs to result validation (OAR-08).

Stdlib only. Synthetic fixtures in tests; never log raw prompts or
credentials by default.
"""


import json
import re
import secrets
import time
import traceback
from oar.compat import dataclass, field
from enum import Enum
from pathlib import Path
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence, Set, Tuple, Union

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
EXIT_CODE: Dict[ExecutionStatus, int] = {
    ExecutionStatus.COMPLETED: 0,
    ExecutionStatus.INCOMPLETE: 1,
    ExecutionStatus.FAILED: 2,
    ExecutionStatus.STALE: 3,
}

# Monotonic severity: higher wins; explicit finalize status cannot promote.
_SEVERITY: Dict[ExecutionStatus, int] = {
    ExecutionStatus.COMPLETED: 0,
    ExecutionStatus.INCOMPLETE: 1,
    ExecutionStatus.STALE: 2,
    ExecutionStatus.FAILED: 3,
}


def exit_code_for(status: Union[ExecutionStatus, str]) -> int:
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


def parse_execution_status(value: object) -> ExecutionStatus:
    """Parse a status string; raise ValueError if unknown."""
    if isinstance(value, ExecutionStatus):
        return value
    if not isinstance(value, str):
        raise ValueError(f"unknown execution status: {value!r}")
    try:
        return ExecutionStatus(value)
    except ValueError as exc:
        raise ValueError(f"unknown execution status: {value!r}") from exc


def _worse(a: ExecutionStatus, b: ExecutionStatus) -> ExecutionStatus:
    return a if _SEVERITY[a] >= _SEVERITY[b] else b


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

# Allowlisted ``extra`` keys. Public emit only these; trusted may add adapter
# trusted_dict fields from the secondary allowlist.
EXTRA_PUBLIC_KEYS = frozenset(
    {
        "git_exit_code",
        "classification",
        "command",
        "method",
        "path",
        "terminated_for_budget",
        "partial_stdout_bytes",
        "stderr_bytes",
        "finish_reason",
        "truncated",
        # Adaptive / context budget plan (numeric; no prompt bodies).
        "estimated_input_tokens",
        "estimated_mandatory_tokens",
        "context_length",
        "max_context_length",
        "server_context_limit",
        "effective_context",
        "output_reserve_tokens",
        "safety_margin_ratio",
        "margin_tokens",
        "fits",
        "pruned_optional",
        "mandatory_overflow",
        "expanded",
        # Fixed vs adaptive incomplete classification (numeric + labels).
        "bound_kind",
        "bound_name",
        "actual_bytes",
        "limit_bytes",
        "actual_count",
        "limit_count",
        "actual_chars",
        "limit_chars",
        # LLM/HTTP timeout diagnostics (no bodies; retries documents
        # fail-closed single-attempt policy).
        "timeout_seconds",
        "elapsed_ms",
        "timeout_kind",
        "retries",
        # Validate-stage diagnostics (no raw model bodies / diffs).
        "coverage_reason",
        "coverage_limitation_count",
        "tool_reason",
        "diff_bytes",
        "changed_path_count",
        "prompt_bytes",
        "max_output_tokens",
        "sent_max_tokens",
        "validation_kind",
        "rule",
        "field_path",
        "expected",
        "actual_type",
        "actual_count",
        "actual_shape",
        "extra_key_count",
        "missing_key_count",
        # Bounded recovery (#79) attempt counters/labels only.
        "recovery_attempts",
        "recovery_retries",
        "recovery_reason",
    }
)
EXTRA_TRUSTED_KEYS = EXTRA_PUBLIC_KEYS | frozenset(
    {
        "argv",
        "repo_path",
        "stderr",
        "remote",
        "ref",
        "message",
        "cause",
        "cause_type",
        "error",
    }
)

# ---------------------------------------------------------------------------
# Redaction / display safety
# ---------------------------------------------------------------------------

_REDACTED = "***"
_PROMPT_PLACEHOLDER = "<redacted_prompt>"
_MAX_PUBLIC_MESSAGE = 240
_MAX_TRUSTED_MESSAGE = 4000
_MAX_TRUSTED_CAUSE = 12_000
# Short PR titles / fragments must not be registered as prompt redaction
# bodies: a 1-char title would otherwise destroy every diagnostic line.
_MIN_PROMPT_REDACT_CHARS = 8
_IDENTIFIER_UNSAFE = re.compile(r"[^A-Za-z0-9._:/-]")
_KEY_SAFE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")

_SECRET_PATTERNS = (
    # Scheme-aware: redact the credential after Bearer/Basic, not only the
    # scheme word. Avoid a generic "Authorization: \S+" pattern — it would
    # re-match "Basic" after the Basic rule and leave the encoded value.
    re.compile(r"(?i)(authorization\s*:\s*bearer\s+)\S+"),
    re.compile(r"(?i)(authorization\s*:\s*basic\s+)\S+"),
    re.compile(r"(?i)(authorization\s*:\s*)(?!(?:bearer|basic)\b)\S+"),
    re.compile(r"(?i)((?:api[_-]?key|token|password|secret|passwd)\s*[=:]\s*)\S+"),
    re.compile(r"(?i)(bearer\s+)[A-Za-z0-9._\-+/=]{8,}"),
    re.compile(r"(?i)(basic\s+)[A-Za-z0-9+/]+=*"),
)


def expand_credential_secrets(
    secrets_list=None,  # type: Optional[Sequence[str]]
    *,
    username="",  # type: str
    token="",  # type: str
    api_key="",  # type: str
):
    # type: (...) -> Tuple[str, ...]
    """Deduplicate known secrets and add HTTP Basic encodings.

    OneDev uses ``Authorization: Basic base64(username:token)``. Callers
    that only register the raw username/token must also register the
    encoded forms so cause/traceback text cannot leak them.
    """
    import base64

    out = []  # type: List[str]
    seen = set()  # type: set

    def add(value):
        # type: (object) -> None
        if isinstance(value, str) and value and value not in seen:
            seen.add(value)
            out.append(value)

    for item in secrets_list or ():
        add(item)
    add(username)
    add(token)
    add(api_key)
    user = username if isinstance(username, str) else ""
    tok = token if isinstance(token, str) else ""
    if user and tok:
        pair = "{0}:{1}".format(user, tok)
        add(pair)
        encoded = base64.b64encode(pair.encode("utf-8")).decode("ascii")
        add(encoded)
    return tuple(out)


def new_run_id() -> str:
    """Return an opaque run correlation id (not a secret)."""
    return "oar-{0}-{1}".format(secrets.token_hex(6), secrets.token_hex(4))


def display_identifier(value: object, *, limit: int = 64) -> str:
    """Escape an identifier for a single-line public summary.

    Display escaping only (log-forging protection). Not secret redaction.
    """
    if not isinstance(value, str):
        return ""
    return _IDENTIFIER_UNSAFE.sub("?", value)[:limit]


def redact_secrets(text: str, secrets_list: Optional[Sequence[str]] = None) -> str:
    """Replace known secret substrings, then apply credential heuristics."""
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


def redact_prompt_content(text: str, prompts: Optional[Sequence[str]] = None) -> str:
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


def redact_known(
    text: object,
    *,
    secrets_list: Optional[Sequence[str]] = None,
    prompts: Optional[Sequence[str]] = None,
) -> str:
    """Apply prompt then secret redaction (before display escaping)."""
    if text is None:
        return ""
    raw = text if isinstance(text, str) else str(text)
    return redact_secrets(redact_prompt_content(raw, prompts), secrets_list)


def safe_message(
    message: object,
    *,
    secrets_list: Optional[Sequence[str]] = None,
    prompts: Optional[Sequence[str]] = None,
    limit: int = _MAX_PUBLIC_MESSAGE,
) -> str:
    """Bound and redact a message for public / default logs (single-line)."""
    text = redact_known(message, secrets_list=secrets_list, prompts=prompts)
    text = "".join(ch if ch >= " " and ch != "\x7f" else " " for ch in text).strip()
    if len(text) > limit:
        text = text[: max(0, limit - 3)] + "..."
    return text


def trusted_text(
    message: object,
    *,
    secrets_list: Optional[Sequence[str]] = None,
    prompts: Optional[Sequence[str]] = None,
    limit: int = _MAX_TRUSTED_CAUSE,
) -> str:
    """Redact secrets/prompts but preserve legitimate multiline content.

    Newlines and tabs are kept (unlike ``safe_message``). Other control
    characters are replaced with ``?``. Used for trusted cause chains,
    argv, and stderr bodies.
    """
    text = redact_known(message, secrets_list=secrets_list, prompts=prompts)
    text = "".join(
        ch if (ch >= " " or ch in "\n\t") and ch != "\x7f" else "?" for ch in text
    )
    if len(text) > limit:
        text = text[: max(0, limit - 3)] + "..."
    return text


def public_identifier(
    value: object,
    *,
    secrets_list: Optional[Sequence[str]] = None,
    prompts: Optional[Sequence[str]] = None,
    limit: int = 64,
) -> str:
    """Redact known secrets/prompts, then display-escape for public logs."""
    return display_identifier(
        redact_known(value, secrets_list=secrets_list, prompts=prompts),
        limit=limit,
    )


def trusted_identifier(
    value: object,
    *,
    secrets_list: Optional[Sequence[str]] = None,
    prompts: Optional[Sequence[str]] = None,
) -> str:
    """Keep exact legitimate identifiers; strip only known secrets/prompts."""
    if not isinstance(value, str):
        return ""
    return redact_known(value, secrets_list=secrets_list, prompts=prompts)


def _sanitize_key(key: object) -> Optional[str]:
    if not isinstance(key, str) or not _KEY_SAFE.fullmatch(key):
        return None
    return key


def _scrub_extra_value(
    value: Any,
    *,
    secrets_list: Optional[Sequence[str]],
    prompts: Optional[Sequence[str]],
    trusted: bool,
) -> Any:
    if isinstance(value, str):
        if trusted:
            return trusted_text(
                value,
                secrets_list=secrets_list,
                prompts=prompts,
                limit=_MAX_TRUSTED_MESSAGE,
            )
        return safe_message(
            value, secrets_list=secrets_list, prompts=prompts, limit=120
        )
    if isinstance(value, bool) or value is None:
        return value
    if isinstance(value, int) and not isinstance(value, bool):
        return value
    if isinstance(value, float):
        return value
    if isinstance(value, Sequence) and not isinstance(value, (str, bytes, bytearray)):
        # argv-like lists: redact string elements; keep structure.
        out_list = []
        for item in value:
            if isinstance(item, str):
                if trusted:
                    out_list.append(
                        trusted_text(
                            item,
                            secrets_list=secrets_list,
                            prompts=prompts,
                            limit=_MAX_TRUSTED_MESSAGE,
                        )
                    )
                else:
                    out_list.append(
                        safe_message(
                            item,
                            secrets_list=secrets_list,
                            prompts=prompts,
                            limit=120,
                        )
                    )
            elif isinstance(item, (int, float, bool)) or item is None:
                out_list.append(item)
            else:
                out_list.append(type(item).__name__)
        return out_list
    return type(value).__name__


def filter_extra(
    extra: Optional[Mapping[str, Any]],
    *,
    secrets_list: Optional[Sequence[str]] = None,
    prompts: Optional[Sequence[str]] = None,
    trusted: bool = False,
) -> Dict[str, Any]:
    """Emit allowlisted extra keys only; redact string values."""
    if not extra:
        return {}
    allow = EXTRA_TRUSTED_KEYS if trusted else EXTRA_PUBLIC_KEYS
    out: Dict[str, Any] = {}
    for raw_key, value in extra.items():
        key = _sanitize_key(raw_key)
        if key is None or key not in allow:
            continue
        out[key] = _scrub_extra_value(
            value, secrets_list=secrets_list, prompts=prompts, trusted=trusted
        )
    return out


def _iter_cause_chain(exc: Optional[BaseException]) -> List[BaseException]:
    """Walk ``__cause__`` then ``__context__``; cycle-safe, depth-bounded."""
    out: List[BaseException] = []
    seen: Set[int] = set()
    current: Optional[BaseException] = exc
    depth = 0
    while current is not None and depth < 32:
        if id(current) in seen:
            break
        seen.add(id(current))
        out.append(current)
        nxt = current.__cause__
        if nxt is None and not getattr(current, "__suppress_context__", False):
            nxt = current.__context__
        current = nxt
        depth += 1
    return out


def format_cause_summary(
    exc: Optional[BaseException],
    *,
    secrets_list: Optional[Sequence[str]] = None,
    prompts: Optional[Sequence[str]] = None,
    limit: int = _MAX_TRUSTED_MESSAGE,
) -> str:
    """Concise ``Type: message`` chain without traceback (trusted local)."""
    if exc is None:
        return ""
    parts: List[str] = []
    for current in _iter_cause_chain(exc):
        parts.append(
            trusted_text(
                "{0}: {1}".format(type(current).__name__, current),
                secrets_list=secrets_list,
                prompts=prompts,
                limit=limit,
            )
        )
    return " | ".join(parts)


def format_cause_chain(
    exc: Optional[BaseException],
    *,
    secrets_list: Optional[Sequence[str]] = None,
    prompts: Optional[Sequence[str]] = None,
) -> str:
    """Full exception chain with traceback; cycle-safe; secrets redacted."""
    if exc is None:
        return ""
    parts: List[str] = []
    seen: Set[int] = set()
    current: Optional[BaseException] = exc
    depth = 0
    while current is not None and depth < 32:
        if id(current) in seen:
            parts.append("<cause cycle detected>")
            break
        seen.add(id(current))
        parts.append(
            trusted_text(
                "{0}: {1}".format(type(current).__name__, current),
                secrets_list=secrets_list,
                prompts=prompts,
            )
        )
        if current.__traceback__ is not None:
            raw_tb = "".join(
                traceback.format_exception(
                    type(current), current, current.__traceback__
                )
            ).rstrip()
            parts.append(
                trusted_text(
                    raw_tb,
                    secrets_list=secrets_list,
                    prompts=prompts,
                )
            )
        nxt = current.__cause__
        if nxt is None and not getattr(current, "__suppress_context__", False):
            # Prefer explicit cause; only walk context when no cause.
            nxt = current.__context__
        current = nxt
        depth += 1
    return "\n".join(parts)


# ---------------------------------------------------------------------------
# Identity and coverage
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class CommitIdentity:
    """Immutable commit identity for a review run (ADR-005)."""

    source_sha: str = ""
    target_sha: str = ""
    merge_base_sha: str = ""

    def public_dict(
        self,
        *,
        secrets_list: Optional[Sequence[str]] = None,
        prompts: Optional[Sequence[str]] = None,
    ) -> Dict[str, Any]:
        """Allowlisted lengths / prefixes only — not full SHAs.

        Redact known secrets/prompts before prefix truncation so a secret
        substring cannot leak via the first N characters.
        """
        return {
            "source_sha_len": len(self.source_sha) if self.source_sha else 0,
            "target_sha_len": len(self.target_sha) if self.target_sha else 0,
            "merge_base_sha_len": (
                len(self.merge_base_sha) if self.merge_base_sha else 0
            ),
            "source_sha_prefix": _redacted_sha_prefix(
                self.source_sha, secrets_list=secrets_list, prompts=prompts
            ),
            "target_sha_prefix": _redacted_sha_prefix(
                self.target_sha, secrets_list=secrets_list, prompts=prompts
            ),
            "merge_base_sha_prefix": _redacted_sha_prefix(
                self.merge_base_sha, secrets_list=secrets_list, prompts=prompts
            ),
        }

    def trusted_dict(
        self,
        *,
        secrets_list: Optional[Sequence[str]] = None,
        prompts: Optional[Sequence[str]] = None,
    ) -> Dict[str, Any]:
        """Full SHAs for trusted operators; secrets/prompts still stripped."""
        return {
            "source_sha": trusted_identifier(
                self.source_sha, secrets_list=secrets_list, prompts=prompts
            ),
            "target_sha": trusted_identifier(
                self.target_sha, secrets_list=secrets_list, prompts=prompts
            ),
            "merge_base_sha": trusted_identifier(
                self.merge_base_sha, secrets_list=secrets_list, prompts=prompts
            ),
        }


def _sha_prefix(sha: str, *, n: int = 7) -> str:
    if not isinstance(sha, str) or not sha:
        return ""
    return sha[:n]


def _redacted_sha_prefix(
    sha: str,
    *,
    secrets_list: Optional[Sequence[str]] = None,
    prompts: Optional[Sequence[str]] = None,
    n: int = 7,
) -> str:
    cleaned = redact_known(sha, secrets_list=secrets_list, prompts=prompts)
    return display_identifier(_sha_prefix(cleaned, n=n), limit=n)


@dataclass(frozen=True)
class CoverageInfo:
    """Mandatory context coverage; omissions never silently succeed.

    ``mandatory_complete`` defaults to False: callers must explicitly mark
    coverage complete after verification. A session that never sets coverage
    cannot finalize as COMPLETED.
    """

    mandatory_complete: bool = False
    truncated: bool = False
    omitted: Tuple[str, ...] = ()
    detail: str = ""
    # #75 structured reason code + limitation count (never raw text).
    reason: str = ""
    limitation_count: int = 0

    def public_dict(
        self,
        *,
        secrets_list: Optional[Sequence[str]] = None,
        prompts: Optional[Sequence[str]] = None,
    ) -> Dict[str, Any]:
        return {
            "mandatory_complete": self.mandatory_complete,
            "truncated": self.truncated,
            "omitted": [
                safe_message(item, secrets_list=secrets_list, prompts=prompts, limit=80)
                for item in self.omitted
            ],
            "detail": safe_message(
                self.detail, secrets_list=secrets_list, prompts=prompts, limit=120
            ),
            "reason": safe_message(
                self.reason, secrets_list=secrets_list, prompts=prompts, limit=64
            ),
            "limitation_count": int(self.limitation_count or 0),
        }

    def implies_incomplete(self) -> bool:
        return (
            not self.mandatory_complete
            or self.truncated
            or bool(self.omitted)
            or bool(self.reason)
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
    http_status: Optional[int] = None
    request_id: str = ""
    model: str = ""
    actual_model: str = ""
    duration_ms: Optional[int] = None
    cause_type: Optional[str] = None
    _cause_text: str = field(default="", repr=False)
    extra: Dict[str, Any] = field(default_factory=dict)
    _adapter_trusted: Dict[str, Any] = field(default_factory=dict, repr=False)

    def public_dict(
        self,
        *,
        secrets_list: Optional[Sequence[str]] = None,
        prompts: Optional[Sequence[str]] = None,
    ) -> Dict[str, Any]:
        out: Dict[str, Any] = {
            "stage": public_identifier(
                self.stage, secrets_list=secrets_list, prompts=prompts, limit=64
            ),
            "status": self.status.value,
            "message": safe_message(
                self.message, secrets_list=secrets_list, prompts=prompts
            ),
            "http_status": self.http_status,
            "request_id": public_identifier(
                self.request_id, secrets_list=secrets_list, prompts=prompts
            ),
            "model": public_identifier(
                self.model, secrets_list=secrets_list, prompts=prompts
            ),
            "actual_model": public_identifier(
                self.actual_model, secrets_list=secrets_list, prompts=prompts
            ),
            "duration_ms": self.duration_ms,
            "cause_type": public_identifier(
                self.cause_type or "",
                secrets_list=secrets_list,
                prompts=prompts,
                limit=64,
            )
            or None,
        }
        extra = filter_extra(
            self.extra, secrets_list=secrets_list, prompts=prompts, trusted=False
        )
        if extra:
            out["extra"] = extra
        return out

    def trusted_dict(
        self,
        *,
        secrets_list: Optional[Sequence[str]] = None,
        prompts: Optional[Sequence[str]] = None,
    ) -> Dict[str, Any]:
        out = self.public_dict(secrets_list=secrets_list, prompts=prompts)
        # Exact legitimate identifiers (secret/prompt substrings still removed).
        out["stage"] = trusted_identifier(
            self.stage, secrets_list=secrets_list, prompts=prompts
        )
        out["request_id"] = trusted_identifier(
            self.request_id, secrets_list=secrets_list, prompts=prompts
        )
        out["model"] = trusted_identifier(
            self.model, secrets_list=secrets_list, prompts=prompts
        )
        out["actual_model"] = trusted_identifier(
            self.actual_model, secrets_list=secrets_list, prompts=prompts
        )
        out["cause_type"] = trusted_identifier(
            self.cause_type or "",
            secrets_list=secrets_list,
            prompts=prompts,
        ) or None
        if self._cause_text:
            out["cause"] = trusted_text(
                self._cause_text,
                secrets_list=secrets_list,
                prompts=prompts,
                limit=_MAX_TRUSTED_CAUSE,
            )
        merged_extra = dict(self.extra)
        merged_extra.update(self._adapter_trusted)
        trusted_extra = filter_extra(
            merged_extra, secrets_list=secrets_list, prompts=prompts, trusted=True
        )
        if trusted_extra:
            out["extra"] = trusted_extra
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
    stages: List[StageRecord] = field(default_factory=list)
    duration_ms: Optional[int] = None
    notes: List[str] = field(default_factory=list)
    _secrets: Tuple[str, ...] = field(default=(), repr=False)
    _prompts: Tuple[str, ...] = field(default=(), repr=False)

    def public_dict(self) -> Dict[str, Any]:
        secrets_list = self._secrets
        prompts = self._prompts
        return {
            "run_id": public_identifier(
                self.run_id, secrets_list=secrets_list, prompts=prompts
            ),
            "status": self.status.value,
            "exit_code": exit_code_for(self.status),
            "identity": self.identity.public_dict(
                secrets_list=secrets_list, prompts=prompts
            ),
            "model": public_identifier(
                self.model, secrets_list=secrets_list, prompts=prompts
            ),
            "actual_model": public_identifier(
                self.actual_model, secrets_list=secrets_list, prompts=prompts
            ),
            "request_id": public_identifier(
                self.request_id, secrets_list=secrets_list, prompts=prompts
            ),
            "coverage": self.coverage.public_dict(
                secrets_list=secrets_list, prompts=prompts
            ),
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

    def trusted_dict(self) -> Dict[str, Any]:
        secrets_list = self._secrets
        prompts = self._prompts
        out = self.public_dict()
        out["run_id"] = trusted_identifier(
            self.run_id, secrets_list=secrets_list, prompts=prompts
        )
        out["model"] = trusted_identifier(
            self.model, secrets_list=secrets_list, prompts=prompts
        )
        out["actual_model"] = trusted_identifier(
            self.actual_model, secrets_list=secrets_list, prompts=prompts
        )
        out["request_id"] = trusted_identifier(
            self.request_id, secrets_list=secrets_list, prompts=prompts
        )
        out["identity"] = self.identity.trusted_dict(
            secrets_list=secrets_list, prompts=prompts
        )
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
        if cov.get("reason"):
            parts.append("coverage_reason={0}".format(cov["reason"]))
        if cov.get("limitation_count"):
            parts.append(
                "coverage_limitations={0}".format(cov["limitation_count"])
            )
        failed_recs = [
            s for s in self.stages if s.status is not ExecutionStatus.COMPLETED
        ]
        if failed_recs:
            last_rec = failed_recs[-1]
            # Stage names are fixed allowlisted tokens; secret-redact only so
            # short PR titles registered as prompt bodies cannot destroy them.
            stage_name = display_identifier(
                redact_secrets(last_rec.stage, secrets_list=self._secrets)
            )
            parts.append("stage={0}".format(stage_name or last_rec.stage))
            if last_rec.http_status is not None:
                parts.append("http_status={0}".format(last_rec.http_status))
            if last_rec.cause_type:
                cause = display_identifier(
                    redact_secrets(
                        last_rec.cause_type, secrets_list=self._secrets
                    )
                )
                if cause:
                    parts.append("cause_type={0}".format(cause))
            # Operator-facing failure reason: secret-redact + bound. Fixed
            # ReviewError/KnowledgeError text has no prompt bodies; avoid
            # prompt-substring redaction that mangles diagnostics.
            if last_rec.message:
                reason = safe_message(
                    last_rec.message,
                    secrets_list=self._secrets,
                    prompts=None,
                    limit=_MAX_PUBLIC_MESSAGE,
                )
                if reason:
                    parts.append("reason={0}".format(reason))
            extra = filter_extra(
                last_rec.extra,
                secrets_list=self._secrets,
                prompts=self._prompts,
                trusted=False,
            )
            for key in (
                "coverage_reason",
                "coverage_limitation_count",
                "tool_reason",
                "finish_reason",
                "classification",
                "command",
                "git_exit_code",
                "bound_kind",
                "bound_name",
                "actual_bytes",
                "limit_bytes",
                "actual_chars",
                "limit_chars",
                "actual_count",
                "limit_count",
                "estimated_input_tokens",
                "estimated_mandatory_tokens",
                "context_length",
                "effective_context",
                "max_context_length",
                "server_context_limit",
                "output_reserve_tokens",
                "safety_margin_ratio",
                "margin_tokens",
                "fits",
                "pruned_optional",
                "mandatory_overflow",
                "expanded",
                "timeout_seconds",
                "elapsed_ms",
                "timeout_kind",
                "retries",
                "validation_kind",
                "rule",
                "field_path",
                "expected",
                "actual_type",
                "actual_shape",
                "extra_key_count",
                "missing_key_count",
            ):
                if key in extra and extra[key] is not None:
                    parts.append("{0}={1}".format(key, extra[key]))
        return " ".join(parts)

    def to_json(self, *, trusted: bool = False, indent: Optional[int] = 2) -> str:
        payload = self.trusted_dict() if trusted else self.public_dict()
        return json.dumps(payload, indent=indent, sort_keys=True) + "\n"


def evidence_status(
    stages: Sequence[StageRecord],
    coverage: CoverageInfo,
) -> ExecutionStatus:
    """Derive status from stages + coverage only (never from caller intent)."""
    if any(s.status is ExecutionStatus.FAILED for s in stages):
        return ExecutionStatus.FAILED
    if any(s.status is ExecutionStatus.STALE for s in stages):
        return ExecutionStatus.STALE
    if (
        not stages
        or coverage.implies_incomplete()
        or any(s.status is ExecutionStatus.INCOMPLETE for s in stages)
    ):
        return ExecutionStatus.INCOMPLETE
    return ExecutionStatus.COMPLETED


# ---------------------------------------------------------------------------
# Session
# ---------------------------------------------------------------------------


class DiagnosticSession:
    """Mutable builder for a single-process review / probe run."""

    def __init__(
        self,
        *,
        run_id: Optional[str] = None,
        identity: Optional[CommitIdentity] = None,
        model: str = "",
        secrets_list: Optional[Sequence[str]] = None,
        prompts: Optional[Sequence[str]] = None,
    ) -> None:
        self.run_id = run_id or new_run_id()
        self.identity = identity or CommitIdentity()
        self.model = model
        self.actual_model = ""
        self.request_id = ""
        self.coverage = CoverageInfo()
        self.stages: List[StageRecord] = []
        self.notes: List[str] = []
        self._secrets = tuple(s for s in (secrets_list or ()) if s)
        self._prompts = tuple(
            p
            for p in (prompts or ())
            if isinstance(p, str) and len(p) >= _MIN_PROMPT_REDACT_CHARS
        )
        self._started_mono = time.monotonic()

    def set_identity(self, identity: CommitIdentity) -> None:
        self.identity = identity

    def set_model(
        self,
        *,
        model: Optional[str] = None,
        actual_model: Optional[str] = None,
        request_id: Optional[str] = None,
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

    def add_redaction_context(
        self,
        *,
        secrets_list: Optional[Sequence[str]] = None,
        prompts: Optional[Sequence[str]] = None,
    ) -> None:
        """Register known secret/prompt/response values for redaction.

        Values learned during a run (serialized prompt, model response,
        credential values) can be added after construction; they are
        applied to every public and trusted view at finalize/render
        time, including cause text recorded earlier. Legitimate
        identifiers (paths, SHAs, model/request IDs) are not added
        here and remain preserved.
        """
        for secret in secrets_list or ():
            if isinstance(secret, str) and secret and secret not in self._secrets:
                self._secrets = (*self._secrets, secret)
        for prompt in prompts or ():
            if (
                isinstance(prompt, str)
                and len(prompt) >= _MIN_PROMPT_REDACT_CHARS
                and prompt not in self._prompts
            ):
                self._prompts = (*self._prompts, prompt)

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
        http_status: Optional[int] = None,
        request_id: str = "",
        model: str = "",
        actual_model: str = "",
        duration_ms: Optional[int] = None,
        cause: Optional[BaseException] = None,
        extra: Optional[Mapping[str, Any]] = None,
        adapter_trusted: Optional[Mapping[str, Any]] = None,
    ) -> StageRecord:
        if not isinstance(stage, str) or not stage.strip():
            raise ValueError("stage must be a non-empty string")
        if not isinstance(status, ExecutionStatus):
            raise ValueError("status must be an ExecutionStatus")
        cause_type: Optional[str] = None
        cause_text = ""
        if cause is not None:
            cause_type = type(cause).__name__
            cause_text = format_cause_chain(
                cause,
                secrets_list=self._secrets,
                prompts=self._prompts,
            )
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
            _adapter_trusted=dict(adapter_trusted) if adapter_trusted else {},
        )
        self.stages.append(record)
        return record

    def record_exception(
        self,
        stage: str,
        exc: BaseException,
        *,
        message: str = "",
        status: ExecutionStatus = ExecutionStatus.FAILED,
        duration_ms: Optional[int] = None,
        extra: Optional[Mapping[str, Any]] = None,
    ) -> StageRecord:
        """Normalize a client / adapter exception into a stage record.

        Adapter metadata is preserved where present: HTTP status,
        finish reason (allowlisted ``extra``), requested/actual model
        and request ID, plus the adapter's own stage name. ``status``
        defaults to FAILED; callers whose failure is genuinely
        incomplete coverage (e.g. a truncated LLM response) pass
        INCOMPLETE so it is not promoted to FAILED.
        """
        if not isinstance(status, ExecutionStatus):
            raise ValueError("status must be an ExecutionStatus")
        http_status = getattr(exc, "http_status", None)
        if http_status is not None and (
            isinstance(http_status, bool) or not isinstance(http_status, int)
        ):
            http_status = None
        request_id = getattr(exc, "request_id", "") or ""
        model = getattr(exc, "model", "") or ""
        actual_model = getattr(exc, "actual_model", "") or ""
        exc_stage = getattr(exc, "stage", None)
        if isinstance(exc_stage, str) and exc_stage.strip():
            stage = exc_stage.strip()
        public_msg = message or safe_message(
            str(exc), secrets_list=self._secrets, prompts=self._prompts
        )
        adapter_extra: Dict[str, Any] = {}
        public_dict = getattr(exc, "public_dict", None)
        if callable(public_dict):
            try:
                raw = public_dict()
                if isinstance(raw, Mapping):
                    for key in EXTRA_PUBLIC_KEYS:
                        if key in raw:
                            adapter_extra[key] = raw[key]
            except Exception:  # noqa: BLE001
                pass
        adapter_trusted: Dict[str, Any] = {}
        trusted_dict = getattr(exc, "trusted_dict", None)
        if callable(trusted_dict):
            try:
                raw_t = trusted_dict()
                if isinstance(raw_t, Mapping):
                    for key in EXTRA_TRUSTED_KEYS:
                        if key in raw_t:
                            adapter_trusted[key] = raw_t[key]
            except Exception:  # noqa: BLE001
                pass
        finish_reason = getattr(exc, "finish_reason", "")
        if isinstance(finish_reason, str) and finish_reason:
            adapter_extra.setdefault("finish_reason", finish_reason)
        if extra:
            adapter_extra.update(dict(extra))
        return self.record_stage(
            stage,
            status,
            message=public_msg,
            http_status=http_status,
            request_id=request_id if isinstance(request_id, str) else "",
            model=model if isinstance(model, str) else "",
            actual_model=actual_model if isinstance(actual_model, str) else "",
            duration_ms=duration_ms,
            cause=exc,
            extra=adapter_extra or None,
            adapter_trusted=adapter_trusted or None,
        )

    def finalize(
        self,
        *,
        status: Optional[ExecutionStatus] = None,
    ) -> DiagnosticReport:
        """Seal the report.

        Outcome is derived from stages + coverage. An explicit ``status``
        may only demote (worsen) the evidence-based result — never promote.
        """
        duration_ms = int((time.monotonic() - self._started_mono) * 1000)
        evidence = evidence_status(self.stages, self.coverage)
        if status is None:
            final = evidence
        else:
            if not isinstance(status, ExecutionStatus):
                raise ValueError("status must be an ExecutionStatus")
            final = _worse(evidence, status)
            if final is not status:
                self.notes.append(
                    f"explicit status {status.value} demoted to {final.value} "
                    f"by evidence {evidence.value}"
                )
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
# Safe logging / output helpers
# ---------------------------------------------------------------------------


def format_log_line(
    report: Union[DiagnosticReport, Mapping[str, Any]],
    *,
    level: str = "INFO",
) -> str:
    """Format a single public log line (no prompts / credentials)."""
    if isinstance(report, DiagnosticReport):
        body = report.console_summary()
    else:
        raw_status = report.get("status", "?")
        try:
            status = parse_execution_status(raw_status).value
        except ValueError:
            status = public_identifier(raw_status, limit=32) or "?"
        run_id = public_identifier(report.get("run_id", ""))
        body = f"run_id={run_id} status={status}"
    level_s = public_identifier(level, limit=16) or "INFO"
    return f"oar[{level_s}] {body}"


def write_public_report(report: DiagnosticReport, path: Any) -> None:
    """Write sanitized JSON to *path*.

    Raises OSError on filesystem failures (callers map to exit 2).
    """
    Path(path).write_text(report.to_json(trusted=False), encoding="utf-8")


# ---------------------------------------------------------------------------
# Synthetic scenario helpers
# ---------------------------------------------------------------------------

SCENARIO_NAMES = ("completed", "incomplete", "failed", "stale")


def build_scenario(
    name: str,
    *,
    secret: str = "synth-token-not-real",
    prompt: str = "SYSTEM: synthetic prompt body do-not-log",
) -> DiagnosticReport:
    """Build a synthetic DiagnosticReport for a named execution status."""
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
        exc = RuntimeError(
            f"transport failed Authorization: Bearer {secret} prompt={prompt}"
        )
        session.record_exception(
            "llm",
            exc,
            message=f"gateway HTTP transport failed token={secret}",
        )
        session.stages[-1].http_status = 503
        return session.finalize()

    session.record_stage("git", ExecutionStatus.COMPLETED, message="diff ok")
    session.mark_stale(f"target SHA moved before publish (saw token={secret})")
    return session.finalize()


def merge_public_dicts(
    *parts: Mapping[str, Any],
) -> Dict[str, Any]:
    """Shallow-merge allowlisted public dicts (later keys win)."""
    out: Dict[str, Any] = {}
    for part in parts:
        out.update(dict(part))
    return out


def ensure_no_sensitive(
    payload: Any,
    *,
    secrets_list: Iterable[str] = (),
    prompts: Iterable[str] = (),
) -> None:
    """Raise ValueError if *payload* JSON contains secrets or prompts."""
    blob = json.dumps(payload, default=str)
    for secret in secrets_list:
        if secret and secret in blob:
            raise ValueError("public diagnostic payload contains a secret")
    for prompt in prompts:
        if prompt and prompt in blob:
            raise ValueError("public diagnostic payload contains raw prompt text")
