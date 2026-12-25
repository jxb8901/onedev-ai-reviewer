"""Non-streaming LLM interaction telemetry (#56).

Shared per-call and cumulative accounting for review, the tool
controller, and later optional benchmarks (#53). Distinguishes local
estimates, gateway-reported usage, and unknown values. Reasoning and
cache token subsets are never added on top of reported totals.

Raw prompts, tool payloads and reasoning text are never stored on the
telemetry snapshot, written to disk, or published. Reasoning display
is a separate, explicit, trusted-terminal path.
"""

from __future__ import print_function

import errno
import json
import os
import re
import stat
import time
from typing import Any, Callable, Dict, List, Mapping, Optional, Sequence, Tuple

from oar.compat import dataclass, field
from oar.diagnostics import (
    public_identifier,
    redact_known,
    trusted_text,
)
from oar.llm import Usage

KIND_ESTIMATED = "estimated"
KIND_REPORTED = "reported"
KIND_UNKNOWN = "unknown"
UNKNOWN_LABEL = "unknown"

MAX_CAPABILITY_EVIDENCE_BYTES = 256 * 1024
MAX_REASONING_DISPLAY_CHARS = 4000

_CI_ENV_KEYS = (
    "CI",
    "GITHUB_ACTIONS",
    "CONTINUOUS_INTEGRATION",
    "BUILD_ID",
    "BUILD_NUMBER",
    "JENKINS_URL",
    "TF_BUILD",
)

_CAPABILITY_MATRIX_KEYS = (
    "short_completion",
    "native_tools",
    "json_fallback",
    "reasoning_field",
    "reasoning_continuation",
    "reasoning_continuation_native",
    "reasoning_continuation_json",
    "usage",
)
_STATUS_VALUES = frozenset(
    {"verified_supported", "verified_unsupported", "unknown"}
)
_REASONING_FIELD_VALUES = frozenset({"present", "null", "absent", "unknown"})
_CONTINUATION_VALUES = frozenset({"required", "optional", "unknown"})
_SELECTED_PROTOCOLS = frozenset({"none", "native_tools", "json_fallback"})
_ALIAS_RE = re.compile(r"^[a-z][a-z0-9_-]{0,63}$")
_SOURCE_VALUES = frozenset({"absent", "probe"})

_FORBIDDEN_EVIDENCE_KEYS = frozenset(
    {
        "reasoning",
        "reasoning_content",
        "prompt",
        "prompts",
        "messages",
        "tool_payload",
        "tool_payloads",
        "authorization",
        "api_key",
    }
)


def utf8_tokens(text):
    # type: (object) -> int
    """Conservative token estimate: one token per UTF-8 byte."""
    if not isinstance(text, str) or not text:
        return 0
    return len(text.encode("utf-8"))


def token_display(value, kind=None):
    # type: (Optional[int], Optional[str]) -> str
    if value is None:
        return UNKNOWN_LABEL
    if kind:
        return "{0}:{1}".format(kind, value)
    return str(value)


def _nonneg_int(value):
    # type: (object) -> Optional[int]
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        return None
    return value


def _env_truthy(value):
    # type: (object) -> bool
    if not isinstance(value, str):
        return False
    text = value.strip().lower()
    return bool(text) and text not in ("0", "false", "no", "off")


def in_ci_environment(environ=None):
    # type: (Optional[Mapping[str, str]]) -> bool
    env = os.environ if environ is None else environ
    for key in _CI_ENV_KEYS:
        if _env_truthy(env.get(key)):
            return True
    return False


def stream_is_tty(stream):
    # type: (Any) -> bool
    if stream is None:
        return False
    checker = getattr(stream, "isatty", None)
    if not callable(checker):
        return False
    try:
        return bool(checker())
    except Exception:
        return False


def reasoning_display_allowed(
    debug,
    show_reasoning,
    stream=None,
    environ=None,
):
    # type: (bool, bool, Any, Optional[Mapping[str, str]]) -> bool
    """Reasoning text is shown only with explicit flags on a trusted TTY."""
    if not debug or not show_reasoning:
        return False
    if in_ci_environment(environ):
        return False
    if not stream_is_tty(stream):
        return False
    return True


def sanitize_reasoning_text(
    text,
    secrets_list=None,
    prompts=None,
    limit=MAX_REASONING_DISPLAY_CHARS,
):
    # type: (object, Optional[Sequence[str]], Optional[Sequence[str]], int) -> str
    """Redact secrets/prompts and strip terminal controls. Never persisted."""
    cleaned = trusted_text(
        text, secrets_list=secrets_list, prompts=prompts, limit=limit
    )
    return cleaned


@dataclass(frozen=True)
class CapabilityEvidence(object):
    """Sanitized #30 capability matrix. Unknown stays distinct from unsupported."""

    alias: str = ""
    usage: str = KIND_UNKNOWN
    reasoning_field: str = KIND_UNKNOWN
    reasoning_continuation: str = KIND_UNKNOWN
    reasoning_continuation_native: str = KIND_UNKNOWN
    reasoning_continuation_json: str = KIND_UNKNOWN
    native_tools: str = KIND_UNKNOWN
    json_fallback: str = KIND_UNKNOWN
    selected_protocol: str = "none"
    source: str = "absent"

    def continuation_required(self, protocol):
        # type: (str) -> bool
        if protocol == "native":
            return self.reasoning_continuation_native == "required"
        if protocol == "json":
            return self.reasoning_continuation_json == "required"
        return False

    def public_dict(self):
        # type: () -> Dict[str, str]
        return {
            "alias": (
                self.alias
                if isinstance(self.alias, str) and _ALIAS_RE.match(self.alias)
                else ""
            ),
            "usage": _safe_enum(self.usage, _STATUS_VALUES, KIND_UNKNOWN),
            "reasoning_field": _safe_enum(
                self.reasoning_field, _REASONING_FIELD_VALUES, KIND_UNKNOWN
            ),
            "reasoning_continuation": _safe_enum(
                self.reasoning_continuation, _CONTINUATION_VALUES, KIND_UNKNOWN
            ),
            "reasoning_continuation_native": _safe_enum(
                self.reasoning_continuation_native,
                _CONTINUATION_VALUES,
                KIND_UNKNOWN,
            ),
            "reasoning_continuation_json": _safe_enum(
                self.reasoning_continuation_json,
                _CONTINUATION_VALUES,
                KIND_UNKNOWN,
            ),
            "native_tools": _safe_enum(
                self.native_tools, _STATUS_VALUES, KIND_UNKNOWN
            ),
            "json_fallback": _safe_enum(
                self.json_fallback, _STATUS_VALUES, KIND_UNKNOWN
            ),
            "selected_protocol": _safe_enum(
                self.selected_protocol, _SELECTED_PROTOCOLS, "none"
            ),
            "source": _safe_enum(self.source, _SOURCE_VALUES, "absent"),
        }


def unknown_capability(alias=""):
    # type: (str) -> CapabilityEvidence
    safe_alias = ""
    if isinstance(alias, str) and _ALIAS_RE.match(alias):
        safe_alias = alias
    return CapabilityEvidence(alias=safe_alias)


def _safe_enum(value, allowed, default):
    # type: (object, frozenset, str) -> str
    if isinstance(value, str) and value in allowed:
        return value
    return default


def _require_alias(value, expected_alias=""):
    # type: (object, str) -> str
    if not isinstance(value, str) or not _ALIAS_RE.match(value):
        raise ValueError("capability evidence alias is missing or invalid")
    if expected_alias and value != expected_alias:
        raise ValueError("capability evidence alias does not match the selected model")
    return value


def _matrix_enum(matrix, key, allowed, default):
    # type: (Mapping[str, object], str, frozenset, str) -> str
    if key not in matrix or matrix.get(key) is None:
        return default
    value = matrix.get(key)
    if not isinstance(value, str) or value not in allowed:
        raise ValueError("capability evidence matrix value is invalid")
    return value


def _selected_protocol(value):
    # type: (object) -> str
    if value is None or value == "":
        return "none"
    if not isinstance(value, str) or value not in _SELECTED_PROTOCOLS:
        raise ValueError("capability evidence selected_protocol is invalid")
    return value


def _contains_forbidden_payload(node, depth=0):
    # type: (object, int) -> bool
    if depth > 8:
        return True
    if isinstance(node, Mapping):
        for key, value in node.items():
            if isinstance(key, str) and key.lower() in _FORBIDDEN_EVIDENCE_KEYS:
                # Probe call records may carry reasoning field metadata
                # ({present, field, value_type}) without raw text.
                if isinstance(value, str) and value.strip():
                    return True
                if key.lower() in (
                    "prompt",
                    "prompts",
                    "messages",
                    "tool_payload",
                    "tool_payloads",
                ) and value:
                    return True
            if _contains_forbidden_payload(value, depth + 1):
                return True
        return False
    if isinstance(node, (list, tuple)):
        for item in node:
            if _contains_forbidden_payload(item, depth + 1):
                return True
    return False


def parse_capability_evidence(payload, expected_alias=""):
    # type: (object, str) -> CapabilityEvidence
    """Parse a sanitized #30 capability report. Fail closed on defects."""
    if not isinstance(payload, Mapping):
        raise ValueError("capability evidence must be a JSON object")
    kind = payload.get("kind")
    if kind != "capability_probe":
        raise ValueError("capability evidence kind must be capability_probe")
    alias = _require_alias(payload.get("alias"), expected_alias=expected_alias)
    if _contains_forbidden_payload(payload):
        raise ValueError("capability evidence must not contain raw prompts or reasoning")
    matrix = payload.get("matrix")
    if not isinstance(matrix, Mapping):
        raise ValueError("capability evidence matrix is missing")
    return CapabilityEvidence(
        alias=alias,
        usage=_matrix_enum(matrix, "usage", _STATUS_VALUES, KIND_UNKNOWN),
        reasoning_field=_matrix_enum(
            matrix, "reasoning_field", _REASONING_FIELD_VALUES, KIND_UNKNOWN
        ),
        reasoning_continuation=_matrix_enum(
            matrix, "reasoning_continuation", _CONTINUATION_VALUES, KIND_UNKNOWN
        ),
        reasoning_continuation_native=_matrix_enum(
            matrix,
            "reasoning_continuation_native",
            _CONTINUATION_VALUES,
            KIND_UNKNOWN,
        ),
        reasoning_continuation_json=_matrix_enum(
            matrix,
            "reasoning_continuation_json",
            _CONTINUATION_VALUES,
            KIND_UNKNOWN,
        ),
        native_tools=_matrix_enum(
            matrix, "native_tools", _STATUS_VALUES, KIND_UNKNOWN
        ),
        json_fallback=_matrix_enum(
            matrix, "json_fallback", _STATUS_VALUES, KIND_UNKNOWN
        ),
        selected_protocol=_selected_protocol(payload.get("selected_protocol")),
        source="probe",
    )


def _read_capability_bytes(path):
    # type: (Any) -> bytes
    """Read a regular file with a hard size bound. Reject FIFO/non-regular."""
    path_s = str(path)
    flags = os.O_RDONLY
    if hasattr(os, "O_NOFOLLOW"):
        flags |= os.O_NOFOLLOW
    if hasattr(os, "O_NONBLOCK"):
        flags |= os.O_NONBLOCK
    try:
        fd = os.open(path_s, flags)
    except OSError as exc:
        if exc.errno in (errno.ELOOP, errno.EMLINK, errno.ENOENT, errno.ENOTDIR):
            raise ValueError("capability evidence must be a regular file")
        raise ValueError("capability evidence is not a readable regular file")
    try:
        try:
            info = os.fstat(fd)
        except OSError:
            raise ValueError("capability evidence is not a readable regular file")
        if not stat.S_ISREG(info.st_mode):
            raise ValueError("capability evidence must be a regular file")
        chunks = []  # type: List[bytes]
        remaining = MAX_CAPABILITY_EVIDENCE_BYTES + 1
        while remaining > 0:
            chunk = os.read(fd, remaining)
            if not chunk:
                break
            chunks.append(chunk)
            remaining -= len(chunk)
        raw = b"".join(chunks)
    finally:
        os.close(fd)
    if len(raw) > MAX_CAPABILITY_EVIDENCE_BYTES:
        raise ValueError("capability evidence exceeds size limit")
    return raw


def load_capability_evidence(path, expected_alias=""):
    # type: (Any, str) -> CapabilityEvidence
    """Bounded read of a trusted operator capability report."""
    if path is None:
        return unknown_capability(expected_alias)
    raw = _read_capability_bytes(path)
    try:
        payload = json.loads(raw.decode("utf-8"))
    except (ValueError, UnicodeDecodeError, RecursionError):
        raise ValueError("capability evidence is not valid JSON")
    return parse_capability_evidence(payload, expected_alias=expected_alias)


def select_capability_evidence_path(cli_path, configured_path):
    # type: (Any, Any) -> Tuple[Any, str]
    """Choose evidence path: explicit CLI override, then configured path.

    An explicit CLI path is returned even when it is later invalid; the
    caller must not fall back to the configured path.
    """
    if cli_path is not None:
        return cli_path, "cli"
    if configured_path is not None:
        return configured_path, "config"
    return None, "absent"


def load_selected_capability_evidence(cli_path, configured_path, expected_alias=""):
    # type: (Any, Any, str) -> CapabilityEvidence
    """Load the selected evidence file, or unknown when both paths are absent."""
    path, _source = select_capability_evidence_path(cli_path, configured_path)
    if path is None:
        return unknown_capability(expected_alias)
    return load_capability_evidence(path, expected_alias=expected_alias)


def sanitized_capability_status(evidence):
    # type: (CapabilityEvidence) -> str
    """Operator-safe status line. Never includes raw evidence or secrets."""
    public = evidence.public_dict()
    return (
        "alias={0} usage={1} native_tools={2} json_fallback={3} "
        "reasoning_continuation={4} source={5}".format(
            public.get("alias") or "-",
            public.get("usage") or KIND_UNKNOWN,
            public.get("native_tools") or KIND_UNKNOWN,
            public.get("json_fallback") or KIND_UNKNOWN,
            public.get("reasoning_continuation") or KIND_UNKNOWN,
            public.get("source") or "absent",
        )
    )


def usage_from_response(usage):
    # type: (object) -> Dict[str, Optional[int]]
    """Extract reported usage without fabricating zeros."""
    out = {
        "prompt_tokens": None,
        "completion_tokens": None,
        "total_tokens": None,
        "reasoning_tokens": None,
        "cached_tokens": None,
        "malformed": False,
    }  # type: Dict[str, Optional[int]]
    if usage is None:
        return out
    if not isinstance(usage, Usage):
        out["malformed"] = True  # type: ignore[assignment]
        return out
    for name in (
        "prompt_tokens",
        "completion_tokens",
        "total_tokens",
        "reasoning_tokens",
        "cached_tokens",
    ):
        value = getattr(usage, name, None)
        if value is None:
            continue
        parsed = _nonneg_int(value)
        if parsed is None:
            out["malformed"] = True  # type: ignore[assignment]
            out["prompt_tokens"] = None
            out["completion_tokens"] = None
            out["total_tokens"] = None
            out["reasoning_tokens"] = None
            out["cached_tokens"] = None
            return out
        out[name] = parsed
    return out


def reported_total(prompt, completion, total):
    # type: (Optional[int], Optional[int], Optional[int]) -> Optional[int]
    """Prefer gateway total. Do not add reasoning/cache subsets."""
    if total is not None:
        return total
    if prompt is not None and completion is not None:
        return prompt + completion
    return None


def conservative_accounted(reported, fallback):
    # type: (Optional[int], Optional[int]) -> Optional[int]
    if reported is not None:
        return reported
    return fallback


@dataclass
class CallRecord(object):
    """One LLM call. Identifiers only; never prompts, tools or reasoning."""

    alias: str = ""
    protocol: str = "none"
    call_index: int = 0
    # #79 recovery attempt (1-based) this call belongs to.
    attempt: int = 1
    tool_calls: int = 0
    tool_names: Tuple[str, ...] = ()
    elapsed_ms: Optional[int] = None
    finish_reason: str = ""
    request_id: str = ""
    actual_model: str = ""
    validation: str = ""
    failed: bool = False
    error_class: str = ""
    estimated_input_tokens: Optional[int] = None
    estimated_categories: Dict[str, int] = field(default_factory=dict)
    context_length: Optional[int] = None
    max_context_length: Optional[int] = None
    effective_context: Optional[int] = None
    output_reserve_tokens: Optional[int] = None
    margin_tokens: Optional[int] = None
    remaining_input_tokens: Optional[int] = None
    remaining_output_tokens: Optional[int] = None
    reported_prompt_tokens: Optional[int] = None
    reported_completion_tokens: Optional[int] = None
    reported_total_tokens: Optional[int] = None
    reported_reasoning_tokens: Optional[int] = None
    reported_cached_tokens: Optional[int] = None
    usage_malformed: bool = False
    accounted_input_tokens: Optional[int] = None
    accounted_output_tokens: Optional[int] = None
    sent_max_tokens: Optional[int] = None

    def public_dict(self, secrets_list=None):
        # type: (Optional[Sequence[str]]) -> Dict[str, object]
        return {
            "alias": self.alias,
            "protocol": self.protocol,
            "call_index": self.call_index,
            "attempt": self.attempt,
            "tool_calls": self.tool_calls,
            "tool_names": list(self.tool_names),
            "elapsed_ms": self.elapsed_ms,
            "finish_reason": public_identifier(
                self.finish_reason, secrets_list=secrets_list
            ),
            "request_id": public_identifier(
                self.request_id, secrets_list=secrets_list
            ),
            "actual_model": public_identifier(
                self.actual_model, secrets_list=secrets_list
            ),
            "validation": self.validation,
            "failed": self.failed,
            "error_class": self.error_class,
            "estimated_input_tokens": self.estimated_input_tokens,
            "estimated_categories": dict(self.estimated_categories),
            "context_length": self.context_length,
            "max_context_length": self.max_context_length,
            "effective_context": self.effective_context,
            "output_reserve_tokens": self.output_reserve_tokens,
            "margin_tokens": self.margin_tokens,
            "remaining_input_tokens": self.remaining_input_tokens,
            "remaining_output_tokens": self.remaining_output_tokens,
            "reported_prompt_tokens": self.reported_prompt_tokens,
            "reported_completion_tokens": self.reported_completion_tokens,
            "reported_total_tokens": self.reported_total_tokens,
            "reported_reasoning_tokens": self.reported_reasoning_tokens,
            "reported_cached_tokens": self.reported_cached_tokens,
            "usage_malformed": self.usage_malformed,
            "accounted_input_tokens": self.accounted_input_tokens,
            "accounted_output_tokens": self.accounted_output_tokens,
            "sent_max_tokens": self.sent_max_tokens,
        }


@dataclass
class TelemetrySnapshot(object):
    """Reusable sanitized telemetry for CLI, reports and later #53."""

    alias: str = ""
    protocol: str = "none"
    llm_calls: int = 0
    tool_calls: int = 0
    elapsed_ms: Optional[int] = None
    estimated_input_tokens: Optional[int] = None
    reported_prompt_tokens: Optional[int] = None
    reported_completion_tokens: Optional[int] = None
    reported_total_tokens: Optional[int] = None
    reported_reasoning_tokens: Optional[int] = None
    reported_cached_tokens: Optional[int] = None
    reported_complete: bool = False
    accounted_input_tokens: Optional[int] = None
    accounted_output_tokens: Optional[int] = None
    unknown_usage_calls: int = 0
    failed_calls: int = 0
    capability: Dict[str, str] = field(default_factory=dict)
    calls: Tuple[Dict[str, object], ...] = ()
    validation: str = ""
    # #79 sanitized per-attempt recovery records (allowlisted labels
    # and counters only; never prompts, bodies or tool payloads).
    recovery_attempts: Tuple[Dict[str, object], ...] = ()
    recovery_retries: int = 0

    def public_dict(self):
        # type: () -> Dict[str, object]
        return {
            "alias": self.alias,
            "protocol": self.protocol,
            "llm_calls": self.llm_calls,
            "tool_calls": self.tool_calls,
            "elapsed_ms": self.elapsed_ms,
            "estimated_input_tokens": self.estimated_input_tokens,
            "reported_prompt_tokens": self.reported_prompt_tokens,
            "reported_completion_tokens": self.reported_completion_tokens,
            "reported_total_tokens": self.reported_total_tokens,
            "reported_reasoning_tokens": self.reported_reasoning_tokens,
            "reported_cached_tokens": self.reported_cached_tokens,
            "reported_complete": self.reported_complete,
            "accounted_input_tokens": self.accounted_input_tokens,
            "accounted_output_tokens": self.accounted_output_tokens,
            "unknown_usage_calls": self.unknown_usage_calls,
            "failed_calls": self.failed_calls,
            "capability": dict(self.capability),
            "calls": [dict(item) for item in self.calls],
            "validation": self.validation,
            "recovery_attempts": [
                dict(item) for item in self.recovery_attempts
            ],
            "recovery_retries": self.recovery_retries,
        }


class TelemetrySession(object):
    """In-memory per-run telemetry. No extra LLM calls and no persistence."""

    def __init__(
        self,
        alias="",
        protocol="none",
        debug=False,
        emit=None,
        secrets_list=None,
        capability=None,
        clock=None,
        max_input_tokens=None,
        max_output_tokens=None,
    ):
        # type: (str, str, bool, Optional[Callable[[str], None]], Optional[Sequence[str]], Optional[CapabilityEvidence], Optional[Callable[[], float]], Optional[int], Optional[int]) -> None
        self.alias = alias if isinstance(alias, str) else ""
        self.protocol = protocol if isinstance(protocol, str) else "none"
        self.debug = bool(debug)
        self._emit = emit
        self._secrets = tuple(secrets_list or ())
        self.capability = capability if capability is not None else unknown_capability(self.alias)
        self._clock = clock if clock is not None else time.monotonic
        self._started = self._clock()
        self._calls = []  # type: List[CallRecord]
        self._tool_calls = 0
        self._tool_names = []  # type: List[str]
        self._open = None  # type: Optional[Dict[str, Any]]
        self.validation = ""
        self.max_input_tokens = max_input_tokens
        self.max_output_tokens = max_output_tokens
        self._context = {}  # type: Dict[str, Any]
        self._categories = {}  # type: Dict[str, int]
        # #79: current recovery attempt stamped on each call record,
        # plus one sanitized record per finished attempt. Cumulative
        # call/token/time accounting above is never reset by a retry.
        self.current_attempt = 1
        self._recovery_attempts = []  # type: List[Dict[str, object]]

    def set_budget_context(
        self,
        context_length=None,
        max_context_length=None,
        effective_context=None,
        output_reserve_tokens=None,
        margin_tokens=None,
        categories=None,
    ):
        # type: (...) -> None
        self._context = {
            "context_length": context_length,
            "max_context_length": max_context_length,
            "effective_context": effective_context,
            "output_reserve_tokens": output_reserve_tokens,
            "margin_tokens": margin_tokens,
        }
        if isinstance(categories, Mapping):
            cleaned = {}  # type: Dict[str, int]
            for key, value in categories.items():
                parsed = _nonneg_int(value)
                if isinstance(key, str) and parsed is not None:
                    cleaned[key] = parsed
            self._categories = cleaned

    def _write(self, line):
        # type: (str) -> None
        if self._emit is None:
            return
        text = redact_known(line, secrets_list=self._secrets)
        if not text.endswith("\n"):
            text = text + "\n"
        self._emit(text)

    def begin_call(
        self,
        estimated_input=None,
        sent_max_tokens=None,
        protocol=None,
    ):
        # type: (Optional[int], Optional[int], Optional[str]) -> int
        call_index = len(self._calls) + 1
        proto = protocol if isinstance(protocol, str) and protocol else self.protocol
        attempt = self.current_attempt
        if isinstance(attempt, bool) or not isinstance(attempt, int) or attempt < 1:
            attempt = 1
        self._open = {
            "call_index": call_index,
            "attempt": attempt,
            "started": self._clock(),
            "estimated_input": estimated_input,
            "sent_max_tokens": sent_max_tokens,
            "protocol": proto,
        }
        self._write(
            "review_progress: alias={0} protocol={1} call={2} waiting".format(
                self.alias or "-", proto, call_index
            )
        )
        return call_index

    def record_tools(self, names):
        # type: (Sequence[str]) -> None
        for name in names:
            if isinstance(name, str) and name:
                self._tool_names.append(name)
                self._tool_calls += 1
        if self._calls:
            last = self._calls[-1]
            last.tool_calls = self._tool_calls
            last.tool_names = tuple(self._tool_names)

    def _account_call(
        self,
        response_usage,
        estimated_input,
        sent_max_tokens,
        failed,
    ):
        # type: (object, Optional[int], Optional[int], bool) -> Dict[str, Any]
        parsed = usage_from_response(response_usage)
        malformed = bool(parsed.get("malformed"))
        prompt = None if malformed else parsed.get("prompt_tokens")
        completion = None if malformed else parsed.get("completion_tokens")
        total = None if malformed else reported_total(
            prompt, completion, parsed.get("total_tokens")
        )
        reasoning = None if malformed else parsed.get("reasoning_tokens")
        cached = None if malformed else parsed.get("cached_tokens")
        accounted_in = conservative_accounted(prompt, estimated_input)
        output_fallback = sent_max_tokens
        if output_fallback is None:
            output_fallback = self._context.get("output_reserve_tokens")
        accounted_out = conservative_accounted(completion, output_fallback)
        unknown = (
            failed
            or malformed
            or prompt is None
            or completion is None
            or total is None
        )
        return {
            "prompt": prompt,
            "completion": completion,
            "total": total,
            "reasoning": reasoning,
            "cached": cached,
            "malformed": malformed,
            "accounted_in": accounted_in,
            "accounted_out": accounted_out,
            "unknown": unknown,
        }

    def finish_call(
        self,
        response=None,
        failed=False,
        error_class="",
        tool_names=None,
    ):
        # type: (Any, bool, str, Optional[Sequence[str]]) -> CallRecord
        opened = self._open or {
            "call_index": len(self._calls) + 1,
            "started": self._clock(),
            "estimated_input": None,
            "sent_max_tokens": None,
            "protocol": self.protocol,
        }
        elapsed_ms = int((self._clock() - float(opened["started"])) * 1000)
        usage = getattr(response, "usage", None) if response is not None else None
        accounted = self._account_call(
            usage,
            opened.get("estimated_input"),
            opened.get("sent_max_tokens"),
            failed,
        )
        if tool_names:
            self.record_tools(tool_names)
        used_in = 0
        used_out = 0
        for item in self._calls:
            if item.accounted_input_tokens is not None:
                used_in += item.accounted_input_tokens
            if item.accounted_output_tokens is not None:
                used_out += item.accounted_output_tokens
        if accounted["accounted_in"] is not None:
            used_in += accounted["accounted_in"]
        if accounted["accounted_out"] is not None:
            used_out += accounted["accounted_out"]
        remaining_in = None
        remaining_out = None
        if self.max_input_tokens is not None:
            remaining_in = max(0, int(self.max_input_tokens) - used_in)
        if self.max_output_tokens is not None:
            remaining_out = max(0, int(self.max_output_tokens) - used_out)
        record = CallRecord(
            alias=self.alias,
            protocol=str(opened.get("protocol") or self.protocol),
            call_index=int(opened["call_index"]),
            attempt=int(opened.get("attempt") or 1),
            tool_calls=self._tool_calls,
            tool_names=tuple(self._tool_names),
            elapsed_ms=elapsed_ms,
            finish_reason=getattr(response, "finish_reason", "") or "",
            request_id=getattr(response, "request_id", "") or "",
            actual_model=getattr(response, "actual_model", "") or "",
            validation=self.validation,
            failed=bool(failed),
            error_class=error_class if isinstance(error_class, str) else "",
            estimated_input_tokens=opened.get("estimated_input"),
            estimated_categories=dict(self._categories),
            context_length=self._context.get("context_length"),
            max_context_length=self._context.get("max_context_length"),
            effective_context=self._context.get("effective_context"),
            output_reserve_tokens=self._context.get("output_reserve_tokens"),
            margin_tokens=self._context.get("margin_tokens"),
            remaining_input_tokens=remaining_in,
            remaining_output_tokens=remaining_out,
            reported_prompt_tokens=accounted["prompt"],
            reported_completion_tokens=accounted["completion"],
            reported_total_tokens=accounted["total"],
            reported_reasoning_tokens=accounted["reasoning"],
            reported_cached_tokens=accounted["cached"],
            usage_malformed=bool(accounted["malformed"]),
            accounted_input_tokens=accounted["accounted_in"],
            accounted_output_tokens=accounted["accounted_out"],
            sent_max_tokens=opened.get("sent_max_tokens"),
        )
        self._calls.append(record)
        self._open = None
        self._emit_call(record)
        return record

    def mark_validation(self, status):
        # type: (str) -> None
        self.validation = status if isinstance(status, str) else ""
        if self._calls:
            self._calls[-1].validation = self.validation

    # Allowlisted #79 recovery labels. Anything else is dropped so a
    # caller can never smuggle model text into telemetry.
    _RECOVERY_OUTCOMES = frozenset(
        {"completed", "failed", "incomplete", "stale"}
    )
    _RECOVERY_SHAPES = frozenset(
        {
            "",
            "none",
            "empty",
            "json_object",
            "json_array",
            "json_scalar",
            "fenced_json",
            "text",
        }
    )
    _RECOVERY_REASONS = frozenset(
        {
            "",
            "malformed_json",
            "empty_response",
            "incomplete_coverage",
            "output_length",
            "transient_http",
            "permanent",
            "budget_exhausted",
            "allowance_exhausted",
            "disabled",
        }
    )

    def record_recovery_attempt(
        self,
        attempt,
        outcome,
        reason="",
        will_retry=False,
        http_status=None,
        finish_reason="",
        validation_rule="",
        response_shape="",
        response_length=None,
        backoff_ms=0,
        llm_calls=None,
        accounted_input_tokens=None,
        accounted_output_tokens=None,
        elapsed_ms=None,
    ):
        # type: (...) -> Dict[str, object]
        """Record one sanitized recovery attempt (#79).

        Only allowlisted labels and non-negative counters are kept;
        identifiers pass through ``public_identifier`` redaction and
        no prompt/response/tool content is accepted at all.
        """
        def _counter(value):
            parsed = _nonneg_int(value)
            return parsed

        record = {
            "attempt": attempt
            if isinstance(attempt, int)
            and not isinstance(attempt, bool)
            and attempt >= 1
            else 1,
            "outcome": outcome
            if outcome in self._RECOVERY_OUTCOMES
            else "failed",
            "reason": reason if reason in self._RECOVERY_REASONS else "permanent",
            "will_retry": bool(will_retry),
            "http_status": http_status
            if isinstance(http_status, int)
            and not isinstance(http_status, bool)
            and 100 <= http_status <= 599
            else None,
            "finish_reason": public_identifier(
                finish_reason if isinstance(finish_reason, str) else "",
                secrets_list=self._secrets,
            ),
            "validation_rule": public_identifier(
                validation_rule if isinstance(validation_rule, str) else "",
                secrets_list=self._secrets,
            ),
            # Allowlisted shape label + byte length only (#79);
            # raw response content is never accepted here.
            "response_shape": response_shape
            if response_shape in self._RECOVERY_SHAPES
            else "",
            "response_length": _counter(response_length),
            "backoff_ms": _counter(backoff_ms) or 0,
            "llm_calls": _counter(llm_calls),
            "accounted_input_tokens": _counter(accounted_input_tokens),
            "accounted_output_tokens": _counter(accounted_output_tokens),
            "elapsed_ms": _counter(elapsed_ms),
        }  # type: Dict[str, object]
        self._recovery_attempts.append(record)
        self._write(
            "review_recovery: attempt={0} outcome={1} reason={2} "
            "will_retry={3} http_status={4} finish_reason={5} "
            "validation_rule={6} response_shape={9} "
            "response_length={10} backoff_ms={7} calls={8}".format(
                record["attempt"],
                record["outcome"],
                record["reason"] or "-",
                "true" if record["will_retry"] else "false",
                record["http_status"]
                if record["http_status"] is not None
                else "-",
                record["finish_reason"] or "-",
                record["validation_rule"] or "-",
                record["backoff_ms"],
                record["llm_calls"]
                if record["llm_calls"] is not None
                else "-",
                record["response_shape"] or "-",
                record["response_length"]
                if record["response_length"] is not None
                else "-",
            )
        )
        return record

    def _emit_call(self, record):
        # type: (CallRecord) -> None
        reported = token_display(record.reported_total_tokens)
        self._write(
            "review_call: alias={0} protocol={1} call={2} elapsed_ms={3} "
            "finish_reason={4} reported_total={5} failed={6}".format(
                record.alias or "-",
                record.protocol,
                record.call_index,
                record.elapsed_ms if record.elapsed_ms is not None else UNKNOWN_LABEL,
                public_identifier(record.finish_reason, secrets_list=self._secrets)
                or "-",
                reported,
                "true" if record.failed else "false",
            )
        )
        if not self.debug:
            return
        cats = record.estimated_categories
        self._write(
            "review_debug: call={0} tools={1} tool_names={2} request_id={3} "
            "validation={4} context_base={5} context_cap={6} context_effective={7} "
            "output_reserve={8} margin={9} estimated_input={10} "
            "est_instructions={11} est_diff={12} est_skills={13} est_source={14} "
            "est_history={15} est_tool_overhead={16} remaining_input={17} "
            "remaining_output={18} reported_prompt={19} reported_completion={20} "
            "reported_reasoning={21} reported_cached={22} accounted_input={23} "
            "accounted_output={24} capability_usage={25} reasoning_field={26} "
            "reasoning_continuation={27}".format(
                record.call_index,
                record.tool_calls,
                ",".join(record.tool_names) or "-",
                public_identifier(record.request_id, secrets_list=self._secrets)
                or "-",
                record.validation or "-",
                token_display(record.context_length),
                token_display(record.max_context_length),
                token_display(record.effective_context),
                token_display(record.output_reserve_tokens),
                token_display(record.margin_tokens),
                token_display(record.estimated_input_tokens, KIND_ESTIMATED),
                token_display(cats.get("instructions"), KIND_ESTIMATED),
                token_display(cats.get("diff"), KIND_ESTIMATED),
                token_display(cats.get("skills"), KIND_ESTIMATED),
                token_display(cats.get("source"), KIND_ESTIMATED),
                token_display(cats.get("history"), KIND_ESTIMATED),
                token_display(cats.get("tool_overhead"), KIND_ESTIMATED),
                token_display(record.remaining_input_tokens),
                token_display(record.remaining_output_tokens),
                token_display(record.reported_prompt_tokens, KIND_REPORTED),
                token_display(record.reported_completion_tokens, KIND_REPORTED),
                token_display(record.reported_reasoning_tokens, KIND_REPORTED),
                token_display(record.reported_cached_tokens, KIND_REPORTED),
                token_display(record.accounted_input_tokens),
                token_display(record.accounted_output_tokens),
                _safe_enum(self.capability.usage, _STATUS_VALUES, KIND_UNKNOWN),
                _safe_enum(
                    self.capability.reasoning_field,
                    _REASONING_FIELD_VALUES,
                    KIND_UNKNOWN,
                ),
                _safe_enum(
                    self.capability.reasoning_continuation,
                    _CONTINUATION_VALUES,
                    KIND_UNKNOWN,
                ),
            )
        )

    def snapshot(self):
        # type: () -> TelemetrySnapshot
        reported_prompt = 0
        reported_completion = 0
        reported_total_sum = 0
        reported_reasoning = 0
        reported_cached = 0
        prompt_complete = True
        completion_complete = True
        total_complete = True
        reasoning_seen = False
        cached_seen = False
        reasoning_complete = True
        cached_complete = True
        accounted_in = 0
        accounted_out = 0
        accounted_in_known = True
        accounted_out_known = True
        unknown_calls = 0
        failed_calls = 0
        estimated = 0
        estimated_known = True
        for item in self._calls:
            if item.failed:
                failed_calls += 1
            if (
                item.usage_malformed
                or item.reported_prompt_tokens is None
                or item.reported_completion_tokens is None
                or item.reported_total_tokens is None
            ):
                unknown_calls += 1
            if item.reported_prompt_tokens is None:
                prompt_complete = False
            else:
                reported_prompt += item.reported_prompt_tokens
            if item.reported_completion_tokens is None:
                completion_complete = False
            else:
                reported_completion += item.reported_completion_tokens
            if item.reported_total_tokens is None:
                total_complete = False
            else:
                reported_total_sum += item.reported_total_tokens
            if item.reported_reasoning_tokens is None:
                reasoning_complete = False
            else:
                reasoning_seen = True
                reported_reasoning += item.reported_reasoning_tokens
            if item.reported_cached_tokens is None:
                cached_complete = False
            else:
                cached_seen = True
                reported_cached += item.reported_cached_tokens
            if item.accounted_input_tokens is None:
                accounted_in_known = False
            else:
                accounted_in += item.accounted_input_tokens
            if item.accounted_output_tokens is None:
                accounted_out_known = False
            else:
                accounted_out += item.accounted_output_tokens
            if item.estimated_input_tokens is None:
                estimated_known = False
            else:
                estimated += item.estimated_input_tokens
        calls_n = len(self._calls)
        elapsed_ms = int((self._clock() - self._started) * 1000)
        return TelemetrySnapshot(
            alias=self.alias,
            protocol=self.protocol,
            llm_calls=calls_n,
            tool_calls=self._tool_calls,
            elapsed_ms=elapsed_ms,
            estimated_input_tokens=estimated if estimated_known and calls_n else None,
            reported_prompt_tokens=(
                reported_prompt if prompt_complete and calls_n else None
            ),
            reported_completion_tokens=(
                reported_completion if completion_complete and calls_n else None
            ),
            reported_total_tokens=(
                reported_total_sum if total_complete and calls_n else None
            ),
            # Subsets stay unknown unless every call reported them. Never
            # added to reported_total_tokens.
            reported_reasoning_tokens=(
                reported_reasoning
                if reasoning_seen and reasoning_complete and calls_n
                else None
            ),
            reported_cached_tokens=(
                reported_cached if cached_seen and cached_complete and calls_n else None
            ),
            reported_complete=bool(calls_n and total_complete and unknown_calls == 0),
            accounted_input_tokens=(
                accounted_in if accounted_in_known and calls_n else None
            ),
            accounted_output_tokens=(
                accounted_out if accounted_out_known and calls_n else None
            ),
            unknown_usage_calls=unknown_calls,
            failed_calls=failed_calls,
            capability=self.capability.public_dict(),
            calls=tuple(item.public_dict(secrets_list=self._secrets) for item in self._calls),
            validation=self.validation,
            recovery_attempts=tuple(
                dict(item) for item in self._recovery_attempts
            ),
            recovery_retries=sum(
                1 for item in self._recovery_attempts if item.get("will_retry")
            ),
        )

    def render_summary(self):
        # type: () -> str
        snap = self.snapshot()
        lines = [
            "review_usage: alias={0} protocol={1} calls={2} tools={3} "
            "elapsed_ms={4} estimated_input={5} reported_prompt={6} "
            "reported_completion={7} reported_total={8} "
            "reported_reasoning={9} reported_cached={10} "
            "accounted_input={11} accounted_output={12} "
            "unknown_usage_calls={13} failed_calls={14} validation={15}".format(
                snap.alias or "-",
                snap.protocol,
                snap.llm_calls,
                snap.tool_calls,
                snap.elapsed_ms if snap.elapsed_ms is not None else UNKNOWN_LABEL,
                token_display(snap.estimated_input_tokens, KIND_ESTIMATED),
                token_display(snap.reported_prompt_tokens, KIND_REPORTED),
                token_display(snap.reported_completion_tokens, KIND_REPORTED),
                token_display(snap.reported_total_tokens, KIND_REPORTED),
                token_display(snap.reported_reasoning_tokens, KIND_REPORTED),
                token_display(snap.reported_cached_tokens, KIND_REPORTED),
                token_display(snap.accounted_input_tokens),
                token_display(snap.accounted_output_tokens),
                snap.unknown_usage_calls,
                snap.failed_calls,
                snap.validation or "-",
            )
        ]
        if self.debug:
            cap = self.capability.public_dict()
            lines.append(
                "review_capability: alias={0} usage={1} reasoning_field={2} "
                "reasoning_continuation={3} native_tools={4} json_fallback={5} "
                "selected_protocol={6} source={7}".format(
                    cap.get("alias")
                    or (
                        snap.alias
                        if isinstance(snap.alias, str) and _ALIAS_RE.match(snap.alias)
                        else "-"
                    ),
                    cap.get("usage") or KIND_UNKNOWN,
                    cap.get("reasoning_field") or KIND_UNKNOWN,
                    cap.get("reasoning_continuation") or KIND_UNKNOWN,
                    cap.get("native_tools") or KIND_UNKNOWN,
                    cap.get("json_fallback") or KIND_UNKNOWN,
                    cap.get("selected_protocol") or "none",
                    cap.get("source") or "absent",
                )
            )
        return "\n".join(lines) + "\n"


def estimate_review_categories(
    system_prompt,
    requirements,
    diff,
    knowledge_items=(),
    source_text="",
    history_text="",
    tool_overhead_tokens=0,
):
    # type: (str, str, str, Sequence[Any], str, str, int) -> Dict[str, int]
    skills = 0
    for item in knowledge_items or ():
        # Count every supplied knowledge/skill body. After #48, skill
        # registry items are named skill/<id>/... or skills/catalog.json
        # and must be included when skills are supplied. The same items
        # are part of the adaptive prompt budget.
        skills += utf8_tokens(getattr(item, "content", "") or "")
    overhead = tool_overhead_tokens if _nonneg_int(tool_overhead_tokens) is not None else 0
    return {
        "instructions": utf8_tokens(system_prompt) + utf8_tokens(requirements),
        "diff": utf8_tokens(diff),
        "skills": skills,
        "source": utf8_tokens(source_text),
        "history": utf8_tokens(history_text),
        "tool_overhead": overhead,
    }
