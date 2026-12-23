"""Opt-in per-alias gateway capability and limits probes (#30).

Reuses trusted config, TLS/auth/redaction, the non-streaming
OpenAI-compatible adapter and conservative byte-length token estimates.
Never runs during review. Never calls ``/models``. Never streams. Never
mutates configuration or switches models. Raw prompts, reasoning text,
tool payloads and credentials are not logged or persisted.

Capability mode uses a synthetic short completion and a harmless echo
tool. Native ``tools``/``tool_calls`` and explicit JSON fallback are
verified independently. Auth, network, timeout, rate limit, malformed or
ambiguous responses are ``unknown``, not proof of unsupported.

Limits mode is a separate expensive path and requires explicit operator
caps. Retrieval failure is not proof of truncation. Configured ceilings
and reported limits are never treated as verified usable capacity, and
limits are never increased automatically.
"""

from __future__ import print_function

import io
import json
import math
import os
import re
import sys
import time
import urllib.error
from datetime import datetime, timezone
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

from oar.compat import dataclass, field
from oar.config import Config, ConfigError, load_config, resolve_model
from oar.diagnostics import (
    expand_credential_secrets,
    new_run_id,
    public_identifier,
    redact_known,
    safe_message,
)
from oar.llm import (
    LLMError,
    LLMHttpError,
    LLMTimeoutError,
    LLMTransportError,
    MalformedResponseError,
    build_openai_client,
)

VERIFIED_SUPPORTED = "verified_supported"
VERIFIED_UNSUPPORTED = "verified_unsupported"
UNKNOWN = "unknown"

REASONING_REQUIRED = "required"
REASONING_OPTIONAL = "optional"
REASONING_UNKNOWN = "unknown"

DEFAULT_CAPABILITY_MAX_REQUESTS = 6
DEFAULT_CAPABILITY_MAX_INPUT_TOKENS = 8192
DEFAULT_CAPABILITY_MAX_OUTPUT_TOKENS = 4096
DEFAULT_CAPABILITY_REQUEST_TIMEOUT_S = 60.0
DEFAULT_CAPABILITY_TOTAL_TIMEOUT_S = 180.0
CAPABILITY_REQUEST_MAX_TOKENS = 256

ECHO_TOOL_NAME = "echo_nonce"
KNOWN_FINISH_REASONS = frozenset(
    {"stop", "length", "tool_calls", "content_filter", "function_call"}
)
_TRANSPORT_UNKNOWN_STATUSES = frozenset({401, 403, 408, 409, 429, 500, 502, 503, 504})
_SAFE_ERROR_TOKEN = re.compile(r"[^A-Za-z0-9._:-]")
_MAX_ERROR_BODY_BYTES = 4096
_FEATURE_REJECT_STATUSES = frozenset({400, 404, 405, 415, 422, 501})
_NATIVE_REJECT_RE = re.compile(
    r"(tools?\s+(are\s+)?not\s+supported|"
    r"does\s+not\s+support\s+tools?|"
    r"function\s+calling\s+(is\s+)?not\s+supported|"
    r"unknown\s+(field|parameter|argument)[:\s]+tools?|"
    r"unrecognized\s+request\s+argument[:\s]+tools?|"
    r"tool_calls?\s+(are\s+)?not\s+supported)",
    re.IGNORECASE,
)
_JSON_REJECT_RE = re.compile(
    r"(json\s+(mode|schema|object)\s+(is\s+)?not\s+supported|"
    r"does\s+not\s+support\s+json)",
    re.IGNORECASE,
)
_REASONING_REQUIRED_RE = re.compile(
    r"(reasoning(_content)?\s+(is\s+)?(required|missing)|"
    r"must\s+(pass|include|provide)\s+reasoning|"
    r"missing\s+reasoning)",
    re.IGNORECASE,
)
_ALLOWED_CONTEXT_RE = re.compile(
    r"(?:allowed|maximum|max)\s+"
    r"(?:context(?:_|\s)?(?:length|window|tokens)|input(?:_|\s)?tokens)"
    r"[^0-9]{0,16}([0-9]{2,8})",
    re.IGNORECASE,
)
_ALLOWED_OUTPUT_RE = re.compile(
    r"(?:allowed|maximum|max)\s+"
    r"(?:output(?:_|\s)?tokens|completion(?:_|\s)?tokens|max_tokens)"
    r"(?:\s+(?:limit|length|tokens))?"
    r"[^0-9]{0,16}([0-9]{2,8})",
    re.IGNORECASE,
)
_AMBIGUOUS_LIMIT_RE = re.compile(
    r"(?:requested|got|received|exceeds).{0,40}(?:allowed|maximum|max)",
    re.IGNORECASE,
)


class ProbeConfigError(ValueError):
    """Invalid probe CLI/config combination. Messages never carry secrets."""


@dataclass
class ProbeBudget(object):
    max_requests: int
    max_input_tokens: int
    max_output_tokens: int
    request_timeout_s: float
    total_timeout_s: float
    requests_used: int = 0
    estimated_input_used: int = 0
    reserved_output_used: int = 0
    reported_prompt_tokens: Optional[int] = None
    reported_completion_tokens: Optional[int] = None
    reported_total_tokens: Optional[int] = None
    reported_prompt_calls: int = 0
    reported_completion_calls: int = 0
    reported_total_calls: int = 0
    usage_calls: int = 0
    prompt_complete: bool = True
    completion_complete: bool = True
    total_complete: bool = True
    started: float = field(default_factory=time.monotonic)
    exhausted: bool = False
    exhaust_reason: str = ""

    def remaining_seconds(self):
        # type: () -> float
        return self.total_timeout_s - (time.monotonic() - self.started)

    def preflight(self, estimated_input, reserved_output):
        # type: (int, int) -> None
        remaining = self.remaining_seconds()
        if remaining <= 0:
            self.exhausted = True
            self.exhaust_reason = "total_timeout"
            raise ProbeConfigError("probe total timeout exhausted")
        if self.requests_used >= self.max_requests:
            self.exhausted = True
            self.exhaust_reason = "max_requests"
            raise ProbeConfigError("probe request budget exhausted")
        if self.estimated_input_used + estimated_input > self.max_input_tokens:
            self.exhausted = True
            self.exhaust_reason = "max_input_tokens"
            raise ProbeConfigError("probe input token budget exhausted")
        if self.reserved_output_used + reserved_output > self.max_output_tokens:
            self.exhausted = True
            self.exhaust_reason = "max_output_tokens"
            raise ProbeConfigError("probe output token budget exhausted")

    def consume_reservation(self, estimated_input, reserved_output):
        # type: (int, int) -> None
        self.requests_used += 1
        self.estimated_input_used += estimated_input
        self.reserved_output_used += reserved_output

    def mark_usage_incomplete(self):
        # type: () -> None
        self.usage_calls += 1
        self.prompt_complete = False
        self.completion_complete = False
        self.total_complete = False

    def add_reported_usage(self, prompt, completion, total, malformed=False):
        # type: (Optional[int], Optional[int], Optional[int], bool) -> None
        self.usage_calls += 1
        if malformed:
            self.prompt_complete = False
            self.completion_complete = False
            self.total_complete = False
            return
        if prompt is None:
            self.prompt_complete = False
        else:
            self.reported_prompt_calls += 1
            self.reported_prompt_tokens = (
                prompt
                if self.reported_prompt_tokens is None
                else self.reported_prompt_tokens + prompt
            )
        if completion is None:
            self.completion_complete = False
        else:
            self.reported_completion_calls += 1
            self.reported_completion_tokens = (
                completion
                if self.reported_completion_tokens is None
                else self.reported_completion_tokens + completion
            )
        if total is None:
            self.total_complete = False
        else:
            self.reported_total_calls += 1
            self.reported_total_tokens = (
                total
                if self.reported_total_tokens is None
                else self.reported_total_tokens + total
            )

    def public_dict(self):
        # type: () -> Dict[str, Any]
        usage_complete = (
            self.usage_calls > 0
            and self.prompt_complete
            and self.completion_complete
            and self.total_complete
        )
        return {
            "max_requests": self.max_requests,
            "max_input_tokens": self.max_input_tokens,
            "max_output_tokens": self.max_output_tokens,
            "request_timeout_s": self.request_timeout_s,
            "total_timeout_s": self.total_timeout_s,
            "timeout_kind": "socket_inactivity",
            "requests_used": self.requests_used,
            "estimated_input_used": self.estimated_input_used,
            "reserved_output_used": self.reserved_output_used,
            "reported_prompt_tokens": (
                self.reported_prompt_tokens
                if self.prompt_complete and self.reported_prompt_tokens is not None
                else "unknown"
            ),
            "reported_completion_tokens": (
                self.reported_completion_tokens
                if self.completion_complete
                and self.reported_completion_tokens is not None
                else "unknown"
            ),
            "reported_total_tokens": (
                self.reported_total_tokens
                if self.total_complete and self.reported_total_tokens is not None
                else "unknown"
            ),
            "reported_prompt_known_subtotal": _unknown_if_none(
                self.reported_prompt_tokens
            ),
            "reported_completion_known_subtotal": _unknown_if_none(
                self.reported_completion_tokens
            ),
            "reported_total_known_subtotal": _unknown_if_none(
                self.reported_total_tokens
            ),
            "reported_prompt_calls": self.reported_prompt_calls,
            "reported_completion_calls": self.reported_completion_calls,
            "reported_total_calls": self.reported_total_calls,
            "usage_calls": self.usage_calls,
            "usage_complete": usage_complete,
            "exhausted": self.exhausted,
            "exhaust_reason": self.exhaust_reason or None,
        }


def _unknown_if_none(value):
    # type: (Any) -> Any
    return "unknown" if value is None else value


def estimate_request_tokens(body):
    # type: (Mapping[str, object]) -> int
    """Conservative input estimate: UTF-8 bytes of the serialized body.

    Matches the engine convention of treating bytes as a token upper bound.
    This is an estimate, not reported usage.
    """
    encoded = json.dumps(body, ensure_ascii=False, sort_keys=True).encode("utf-8")
    return max(1, len(encoded))


def validate_positive_int(name, value, minimum=1, maximum=10000000):
    # type: (str, Any, int, int) -> int
    if isinstance(value, bool) or not isinstance(value, int):
        raise ProbeConfigError("{0} must be a positive integer".format(name))
    if value < minimum or value > maximum:
        raise ProbeConfigError(
            "{0} must be an integer in [{1}, {2}]".format(name, minimum, maximum)
        )
    return value


def validate_timeout(name, value, maximum=600.0):
    # type: (str, Any, float) -> float
    if (
        isinstance(value, bool)
        or not isinstance(value, (int, float))
        or not math.isfinite(float(value))
        or float(value) <= 0
        or float(value) > maximum
    ):
        raise ProbeConfigError(
            "{0} must be a finite number in (0, {1}]".format(name, maximum)
        )
    return float(value)


def echo_tool_schema():
    # type: () -> Dict[str, object]
    return {
        "type": "function",
        "function": {
            "name": ECHO_TOOL_NAME,
            "description": (
                "Echo a synthetic probe nonce. Harmless; no filesystem, "
                "network, or source access."
            ),
            "parameters": {
                "type": "object",
                "properties": {"nonce": {"type": "string"}},
                "required": ["nonce"],
                "additionalProperties": False,
            },
        },
    }


def _utc_timestamp():
    # type: () -> str
    stamp = datetime.now(timezone.utc).replace(microsecond=0).isoformat()
    if stamp.endswith("+00:00"):
        stamp = stamp[:-6] + "Z"
    return stamp


def _safe_error_code(value):
    # type: (object) -> str
    text = str(value) if value is not None else "unknown"
    text = _SAFE_ERROR_TOKEN.sub("_", text)[:64]
    return text or "unknown"


def _classify_http_status(status):
    # type: (Optional[int]) -> str
    if status is None:
        return "http_error"
    if status in (401, 403):
        return "auth"
    if status == 429:
        return "rate_limit"
    if status in (408,):
        return "timeout"
    if status >= 500:
        return "server_error"
    if status is not None and 400 <= status < 500:
        return "http_4xx"
    return "http_{0}".format(status)


def sanitize_finish_reason(value, secrets_list=None):
    # type: (object, Optional[Sequence[str]]) -> Optional[str]
    if not isinstance(value, str) or not value:
        return None
    if value in KNOWN_FINISH_REASONS:
        return value
    cleaned = public_identifier(value, secrets_list=secrets_list)
    return cleaned or "unknown"


def _decode_error_body(raw):
    # type: (bytes) -> str
    if not raw:
        return ""
    try:
        text = raw.decode("utf-8", "replace")
    except Exception:
        return ""
    return text[:_MAX_ERROR_BODY_BYTES]


def classify_feature_rejection(error_body, feature, http_status=None, stage=""):
    # type: (bytes, str, Optional[int], str) -> Optional[str]
    """Return a safe code only for identifiable feature rejection.

    Auth, rate-limit, timeout and 5xx stay unknown even if the body mentions
    a feature name. Continuation/schema errors are not protocol unsupported.
    """
    if http_status not in _FEATURE_REJECT_STATUSES:
        return None
    text = _decode_error_body(error_body)
    if not text:
        return None
    if feature == "native_tools":
        if stage != "native_tool_call":
            return None
        if _NATIVE_REJECT_RE.search(text):
            return "native_tools_rejected"
        return None
    if feature == "json_fallback":
        if stage != "json_tool_call":
            return None
        if _JSON_REJECT_RE.search(text):
            return "json_fallback_rejected"
        return None
    if feature == "reasoning":
        if stage not in (
            "native_tool_result_without_reasoning",
            "json_tool_result_without_reasoning",
        ):
            return None
        if _REASONING_REQUIRED_RE.search(text):
            return "reasoning_required"
        return None
    return None


def wrap_probe_opener(opener, holder):
    # type: (Any, Dict[str, bytes]) -> Any
    """Capture a bounded HTTP error body for private classification only."""

    def wrapped(request, timeout=None):
        try:
            return opener(request, timeout)
        except urllib.error.HTTPError as exc:
            raw = b""
            try:
                raw = exc.read(_MAX_ERROR_BODY_BYTES + 1) or b""
            except Exception:
                raw = b""
            holder["body"] = raw[:_MAX_ERROR_BODY_BYTES]
            raise urllib.error.HTTPError(
                getattr(exc, "filename", None) or request.full_url,
                exc.code,
                exc.msg,
                exc.hdrs,
                io.BytesIO(holder["body"]),
            )

    return wrapped


def _error_class_from_exc(exc):
    # type: (BaseException) -> str
    if isinstance(exc, LLMTimeoutError):
        return "timeout"
    if isinstance(exc, LLMHttpError):
        return _classify_http_status(exc.http_status)
    if isinstance(exc, LLMTransportError):
        cause = getattr(exc, "__cause__", None)
        text = type(cause).__name__ if cause is not None else ""
        if "SSL" in text or "Certificate" in text:
            return "tls"
        nested = getattr(cause, "__cause__", None) if cause is not None else None
        nested_name = type(nested).__name__ if nested is not None else ""
        if "SSL" in nested_name or "Certificate" in nested_name:
            return "tls"
        return "network"
    if isinstance(exc, MalformedResponseError):
        return "malformed"
    if isinstance(exc, ProbeConfigError):
        return "budget"
    if isinstance(exc, LLMError):
        return "llm_error"
    return _safe_error_code(type(exc).__name__)


def _transport_unknown(error_class):
    # type: (str) -> bool
    return error_class in (
        "auth",
        "tls",
        "network",
        "timeout",
        "rate_limit",
        "server_error",
        "malformed",
        "budget",
        "http_error",
        "llm_error",
    )


def _choice_message(payload):
    # type: (Mapping[str, object]) -> Tuple[Optional[Mapping[str, object]], str, str, str]
    request_id = payload.get("id")
    request_id_s = request_id if isinstance(request_id, str) else ""
    actual_model = payload.get("model")
    actual_model_s = actual_model if isinstance(actual_model, str) else ""
    choices = payload.get("choices")
    if not isinstance(choices, Sequence) or isinstance(choices, (str, bytes)) or not choices:
        return None, "", request_id_s, actual_model_s
    choice = choices[0]
    if not isinstance(choice, Mapping):
        return None, "", request_id_s, actual_model_s
    finish = choice.get("finish_reason")
    finish_s = finish if isinstance(finish, str) else ""
    message = choice.get("message")
    if not isinstance(message, Mapping):
        return None, finish_s, request_id_s, actual_model_s
    return message, finish_s, request_id_s, actual_model_s


def reasoning_field_meta(message):
    # type: (Optional[Mapping[str, object]]) -> Dict[str, Any]
    """Record reasoning field presence and type only; never the content."""
    meta = {
        "present": False,
        "field": None,
        "value_type": None,
    }  # type: Dict[str, Any]
    if not isinstance(message, Mapping):
        meta["present"] = UNKNOWN
        return meta
    for key in ("reasoning_content", "reasoning"):
        if key not in message:
            continue
        value = message.get(key)
        meta["field"] = key
        if value is None:
            meta["present"] = False
            meta["value_type"] = "null"
        else:
            meta["present"] = True
            meta["value_type"] = type(value).__name__
        return meta
    return meta


def _reasoning_text_for_continuation(message):
    # type: (Optional[Mapping[str, object]]) -> Tuple[Optional[str], Optional[str]]
    """Return (field_name, text) for transient continuation only."""
    if not isinstance(message, Mapping):
        return None, None
    for key in ("reasoning_content", "reasoning"):
        value = message.get(key)
        if isinstance(value, str) and value.strip():
            return key, value
    return None, None


def parse_usage_capture(payload):
    # type: (Mapping[str, object]) -> Dict[str, Any]
    """Capture usage without fabricating zeros. Missing fields stay unknown."""
    out = {
        "prompt_tokens": None,
        "completion_tokens": None,
        "total_tokens": None,
        "reasoning_tokens": None,
        "cached_tokens": None,
        "malformed": False,
        "accounting_consistent": UNKNOWN,
    }  # type: Dict[str, Any]
    if "usage" not in payload or payload.get("usage") is None:
        return out
    usage = payload.get("usage")
    if not isinstance(usage, Mapping):
        out["malformed"] = True
        return out
    for name in ("prompt_tokens", "completion_tokens", "total_tokens"):
        if name not in usage:
            continue
        value = usage.get(name)
        if isinstance(value, bool) or not isinstance(value, int) or value < 0:
            out["malformed"] = True
            return out
        out[name] = value
    details = usage.get("completion_tokens_details")
    if isinstance(details, Mapping) and "reasoning_tokens" in details:
        value = details.get("reasoning_tokens")
        if isinstance(value, bool) or not isinstance(value, int) or value < 0:
            out["malformed"] = True
            return out
        out["reasoning_tokens"] = value
    prompt_details = usage.get("prompt_tokens_details")
    cached = None
    if isinstance(prompt_details, Mapping) and "cached_tokens" in prompt_details:
        cached = prompt_details.get("cached_tokens")
    elif "cached_tokens" in usage:
        cached = usage.get("cached_tokens")
    elif "cache_read_input_tokens" in usage:
        cached = usage.get("cache_read_input_tokens")
    if cached is not None:
        if isinstance(cached, bool) or not isinstance(cached, int) or cached < 0:
            out["malformed"] = True
            return out
        out["cached_tokens"] = cached
    prompt = out["prompt_tokens"]
    completion = out["completion_tokens"]
    total = out["total_tokens"]
    if prompt is not None and completion is not None and total is not None:
        additive = prompt + completion
        # Do not assume reasoning/cache tokens are additive to total.
        if total == additive:
            out["accounting_consistent"] = True
        else:
            out["accounting_consistent"] = False
    return out


def _parse_tool_arguments(raw):
    # type: (object) -> Optional[Mapping[str, object]]
    if isinstance(raw, Mapping):
        return raw
    if isinstance(raw, str):
        try:
            parsed = json.loads(raw)
        except (ValueError, RecursionError):
            return None
        if isinstance(parsed, Mapping):
            return parsed
    return None


def validate_native_tool_calls(message, expected_nonce):
    # type: (Mapping[str, object], str) -> Tuple[List[Dict[str, str]], str]
    """Return (validated calls, error_code). Fail closed on any defect."""
    raw_calls = message.get("tool_calls")
    if raw_calls is None:
        return [], "missing_tool_calls"
    if not isinstance(raw_calls, Sequence) or isinstance(raw_calls, (str, bytes)):
        return [], "malformed_tool_calls"
    if not raw_calls:
        return [], "missing_tool_calls"
    validated = []  # type: List[Dict[str, str]]
    seen_ids = set()
    for item in raw_calls:
        if not isinstance(item, Mapping):
            return [], "malformed_tool_calls"
        call_id = item.get("id")
        if not isinstance(call_id, str) or not call_id.strip():
            return [], "missing_tool_call_id"
        if call_id in seen_ids:
            return [], "duplicate_tool_call_id"
        seen_ids.add(call_id)
        call_type = item.get("type")
        if call_type not in (None, "function"):
            return [], "unexpected_tool_type"
        function = item.get("function")
        if not isinstance(function, Mapping):
            # Some gateways flatten name/arguments onto the call.
            name = item.get("name")
            arguments = item.get("arguments")
        else:
            name = function.get("name")
            arguments = function.get("arguments")
        if name != ECHO_TOOL_NAME:
            return [], "unexpected_tool_name"
        parsed = _parse_tool_arguments(arguments)
        if parsed is None:
            return [], "malformed_tool_arguments"
        extra = [key for key in parsed.keys() if key != "nonce"]
        if extra:
            return [], "malformed_tool_arguments"
        nonce = parsed.get("nonce")
        if nonce != expected_nonce:
            return [], "malformed_tool_arguments"
        validated.append({"id": call_id, "name": ECHO_TOOL_NAME, "nonce": expected_nonce})
    return validated, ""


def parse_json_tool_request(content, expected_nonce):
    # type: (object, str) -> Tuple[Optional[Dict[str, str]], str]
    if not isinstance(content, str) or not content.strip():
        return None, "malformed_json_tool"
    text = content.strip()
    try:
        parsed = json.loads(text)
    except (ValueError, RecursionError):
        return None, "malformed_json_tool"
    if not isinstance(parsed, Mapping):
        return None, "malformed_json_tool"
    name = parsed.get("name")
    arguments = parsed.get("arguments")
    if name != ECHO_TOOL_NAME:
        return None, "unexpected_tool_name"
    if not isinstance(arguments, Mapping):
        return None, "malformed_tool_arguments"
    extra = [key for key in arguments.keys() if key != "nonce"]
    if extra or arguments.get("nonce") != expected_nonce:
        return None, "malformed_tool_arguments"
    extra_top = [key for key in parsed.keys() if key not in ("name", "arguments")]
    if extra_top:
        return None, "malformed_json_tool"
    return {"name": ECHO_TOOL_NAME, "nonce": expected_nonce}, ""


def _content_equals(content, expected):
    # type: (object, str) -> bool
    return isinstance(content, str) and content.strip() == expected


def _message_has_tool_calls(message):
    # type: (Optional[Mapping[str, object]]) -> bool
    if not isinstance(message, Mapping):
        return False
    calls = message.get("tool_calls")
    return isinstance(calls, Sequence) and not isinstance(calls, (str, bytes)) and bool(calls)


def usable_reasoning_text(message):
    # type: (Optional[Mapping[str, object]]) -> bool
    _field, text = _reasoning_text_for_continuation(message)
    return bool(text)


def _assistant_native_message(message, include_reasoning):
    # type: (Mapping[str, object], bool) -> Dict[str, object]
    out = {
        "role": "assistant",
        "content": message.get("content") if isinstance(message.get("content"), str) else "",
        "tool_calls": message.get("tool_calls"),
    }  # type: Dict[str, object]
    if include_reasoning:
        field_name, text = _reasoning_text_for_continuation(message)
        if field_name and text is not None:
            out[field_name] = text
    return out


class ProbeSession(object):
    """One bounded probe run against a live-transport client."""

    def __init__(
        self,
        client,
        alias,
        model_id,
        budget,
        secrets,
        run_id,
        debug=False,
        model_timeout_s=60.0,
        error_holder=None,
    ):
        # type: (Any, str, Optional[str], ProbeBudget, Sequence[str], str, bool, float, Optional[Dict[str, bytes]]) -> None
        self.client = client
        self.alias = alias
        self.model_id = model_id
        self.budget = budget
        self.secrets = tuple(secrets)
        self.run_id = run_id
        self.debug = debug
        self.model_timeout_s = float(model_timeout_s)
        self.error_holder = error_holder if error_holder is not None else {"body": b""}
        self.calls = []  # type: List[Dict[str, Any]]
        self.prompts = []  # type: List[str]
        self.reasoning_blobs = []  # type: List[str]
        self.last_step = ""

    def last_error_body(self):
        # type: () -> bytes
        return self.error_holder.get("body") or b""

    def _effective_timeout(self):
        # type: () -> float
        remaining = self.budget.remaining_seconds()
        return min(
            float(self.model_timeout_s),
            float(self.budget.request_timeout_s),
            float(remaining),
        )

    def _debug_call(self, record):
        # type: (Mapping[str, Any]) -> None
        if not self.debug:
            return
        usage = record.get("usage") or {}
        sys.stderr.write(
            "probe_call step={0} http_status={1} error_class={2} "
            "finish_reason={3} elapsed_ms={4} request_id={5} "
            "usage_total={6} timeout_s={7}\n".format(
                record.get("step"),
                record.get("http_status"),
                record.get("error_class"),
                record.get("finish_reason"),
                record.get("elapsed_ms"),
                record.get("request_id"),
                (usage or {}).get("total_tokens") if isinstance(usage, Mapping) else None,
                record.get("timeout_s"),
            )
        )

    def _model_name(self):
        # type: () -> str
        return self.model_id or self.alias

    def post(self, step, body):
        # type: (str, Dict[str, object]) -> Dict[str, Any]
        self.last_step = step
        body = dict(body)
        body["model"] = self._model_name()
        body["stream"] = False
        reserved = body.get("max_tokens")
        if (
            isinstance(reserved, bool)
            or not isinstance(reserved, int)
            or reserved <= 0
        ):
            reserved = CAPABILITY_REQUEST_MAX_TOKENS
            body["max_tokens"] = reserved
        estimated = estimate_request_tokens(body)
        record = {
            "step": step,
            "estimated_input_tokens": estimated,
            "reserved_output_tokens": reserved,
            "http_status": None,
            "error_class": None,
            "finish_reason": None,
            "request_id": None,
            "actual_model": None,
            "elapsed_ms": None,
            "usage": None,
            "reasoning": None,
            "timeout_s": None,
        }  # type: Dict[str, Any]
        try:
            self.budget.preflight(estimated, reserved)
        except ProbeConfigError:
            record["error_class"] = "budget"
            self.calls.append(record)
            self._debug_call(record)
            raise
        remaining = self.budget.remaining_seconds()
        effective = self._effective_timeout()
        if remaining <= 0 or effective <= 0:
            self.budget.exhausted = True
            self.budget.exhaust_reason = "total_timeout"
            record["error_class"] = "timeout"
            self.calls.append(record)
            self._debug_call(record)
            raise LLMTimeoutError("gateway request timed out", run_id=self.run_id)
        self.budget.consume_reservation(estimated, reserved)
        prompt_blob = json.dumps(body, ensure_ascii=False)
        self.prompts.append(prompt_blob)
        record["timeout_s"] = effective
        self.error_holder["body"] = b""
        try:
            status, payload, latency_ms = self.client.post_chat_json(
                body,
                run_id=self.run_id,
                requested_model=self.alias,
                timeout_seconds=effective,
            )
        except LLMError as exc:
            record["error_class"] = _error_class_from_exc(exc)
            record["http_status"] = exc.http_status
            record["elapsed_ms"] = getattr(exc, "elapsed_ms", None)
            record["finish_reason"] = sanitize_finish_reason(
                exc.finish_reason, secrets_list=self.secrets
            )
            record["request_id"] = public_identifier(
                exc.request_id, secrets_list=self.secrets
            ) or None
            record["actual_model"] = public_identifier(
                exc.actual_model, secrets_list=self.secrets
            ) or None
            self.budget.mark_usage_incomplete()
            self.calls.append(record)
            self._debug_call(record)
            raise
        if self.budget.remaining_seconds() < 0:
            # urllib timeout is socket inactivity, not a hard wall-clock cap.
            record["error_class"] = "timeout"
            self.budget.exhausted = True
            self.budget.exhaust_reason = "total_timeout"
        record["http_status"] = status
        record["elapsed_ms"] = latency_ms
        message, finish, request_id, actual_model = _choice_message(payload)
        record["finish_reason"] = sanitize_finish_reason(
            finish, secrets_list=self.secrets
        )
        record["request_id"] = public_identifier(
            request_id, secrets_list=self.secrets
        ) or None
        record["actual_model"] = public_identifier(
            actual_model, secrets_list=self.secrets
        ) or None
        usage = parse_usage_capture(payload)
        record["usage"] = {
            "prompt_tokens": _unknown_if_none(usage["prompt_tokens"]),
            "completion_tokens": _unknown_if_none(usage["completion_tokens"]),
            "total_tokens": _unknown_if_none(usage["total_tokens"]),
            "reasoning_tokens": _unknown_if_none(usage["reasoning_tokens"]),
            "cached_tokens": _unknown_if_none(usage["cached_tokens"]),
            "malformed": usage["malformed"],
            "accounting_consistent": usage["accounting_consistent"],
        }
        self.budget.add_reported_usage(
            usage["prompt_tokens"],
            usage["completion_tokens"],
            usage["total_tokens"],
            malformed=bool(usage["malformed"]),
        )
        record["reasoning"] = reasoning_field_meta(message)
        field_name, reasoning_text = _reasoning_text_for_continuation(message)
        if reasoning_text:
            self.reasoning_blobs.append(reasoning_text)
        if usage["malformed"]:
            record["error_class"] = "malformed_usage"
        self.calls.append(record)
        self._debug_call(record)
        if record.get("error_class") == "timeout":
            raise LLMTimeoutError("gateway request timed out", run_id=self.run_id)
        return {
            "status": status,
            "payload": payload,
            "message": message,
            "finish_reason": finish,
            "request_id": request_id,
            "actual_model": actual_model,
            "usage": usage,
            "latency_ms": latency_ms,
            "record": record,
        }


def _short_completion(session, nonce):
    # type: (ProbeSession, str) -> Dict[str, Any]
    body = {
        "messages": [
            {
                "role": "user",
                "content": "Reply with the single word ok. Probe nonce {0}.".format(
                    nonce
                ),
            }
        ],
        "max_tokens": CAPABILITY_REQUEST_MAX_TOKENS,
        "temperature": 0,
    }  # type: Dict[str, object]
    return session.post("short_completion", body)


def _native_user_prompt(nonce):
    # type: (str) -> str
    return (
        "Call the {0} tool with nonce {1}. Do not answer with ordinary text. "
        "After the tool returns, reply with exactly the challenge value from "
        "the tool result and nothing else."
    ).format(ECHO_TOOL_NAME, nonce)


def _json_user_prompt(nonce):
    # type: (str) -> str
    return (
        "Reply with a single JSON object and no other text: "
        '{{"name":"{0}","arguments":{{"nonce":"{1}"}}}}. '
        "After the tool result is provided, reply with exactly the challenge "
        "value from that result and nothing else."
    ).format(ECHO_TOOL_NAME, nonce)


def _tool_result_payload(nonce, challenge):
    # type: (str, str) -> str
    return json.dumps(
        {"nonce": nonce, "challenge": challenge},
        ensure_ascii=False,
        sort_keys=True,
    )


def _native_tool_request(session, nonce):
    # type: (ProbeSession, str) -> Dict[str, Any]
    body = {
        "messages": [
            {
                "role": "user",
                "content": _native_user_prompt(nonce),
            }
        ],
        "tools": [echo_tool_schema()],
        "tool_choice": {
            "type": "function",
            "function": {"name": ECHO_TOOL_NAME},
        },
        "max_tokens": CAPABILITY_REQUEST_MAX_TOKENS,
        "temperature": 0,
    }  # type: Dict[str, object]
    return session.post("native_tool_call", body)


def _native_tool_result(
    session,
    nonce,
    challenge,
    first_message,
    calls,
    include_reasoning,
):
    # type: (ProbeSession, str, str, Mapping[str, object], List[Dict[str, str]], bool) -> Dict[str, Any]
    tool_messages = []  # type: List[Dict[str, object]]
    for call in calls:
        tool_messages.append(
            {
                "role": "tool",
                "tool_call_id": call["id"],
                "content": _tool_result_payload(nonce, challenge),
            }
        )
    body = {
        "messages": [
            {
                "role": "user",
                "content": _native_user_prompt(nonce),
            },
            _assistant_native_message(first_message, include_reasoning),
        ]
        + tool_messages,
        "tools": [echo_tool_schema()],
        # Continuation must be allowed to stop with the challenge.
        # Forced function choice would make a compliant gateway call again.
        "tool_choice": "auto",
        "max_tokens": CAPABILITY_REQUEST_MAX_TOKENS,
        "temperature": 0,
    }  # type: Dict[str, object]
    step = (
        "native_tool_result"
        if include_reasoning
        else "native_tool_result_without_reasoning"
    )
    return session.post(step, body)


def _json_tool_request(session, nonce):
    # type: (ProbeSession, str) -> Dict[str, Any]
    body = {
        "messages": [
            {
                "role": "user",
                "content": _json_user_prompt(nonce),
            }
        ],
        "max_tokens": CAPABILITY_REQUEST_MAX_TOKENS,
        "temperature": 0,
    }  # type: Dict[str, object]
    return session.post("json_tool_call", body)


def _json_assistant_message(content, message, include_reasoning):
    # type: (str, Optional[Mapping[str, object]], bool) -> Dict[str, object]
    out = {"role": "assistant", "content": content}  # type: Dict[str, object]
    if include_reasoning:
        field_name, text = _reasoning_text_for_continuation(message)
        if field_name and text is not None:
            out[field_name] = text
    return out


def _json_tool_result(
    session,
    nonce,
    challenge,
    assistant_content,
    assistant_message,
    include_reasoning,
):
    # type: (ProbeSession, str, str, str, Optional[Mapping[str, object]], bool) -> Dict[str, Any]
    body = {
        "messages": [
            {
                "role": "user",
                "content": _json_user_prompt(nonce),
            },
            _json_assistant_message(
                assistant_content, assistant_message, include_reasoning
            ),
            {
                "role": "user",
                "content": (
                    "Tool result for {0}: {1}. Reply with exactly the "
                    "challenge value and nothing else."
                ).format(
                    ECHO_TOOL_NAME,
                    _tool_result_payload(nonce, challenge),
                ),
            },
        ],
        "max_tokens": CAPABILITY_REQUEST_MAX_TOKENS,
        "temperature": 0,
    }  # type: Dict[str, object]
    step = (
        "json_tool_result"
        if include_reasoning
        else "json_tool_result_without_reasoning"
    )
    return session.post(step, body)


def _final_challenge_ok(result, challenge):
    # type: (Mapping[str, Any], str) -> bool
    message = result.get("message")
    content = message.get("content") if isinstance(message, Mapping) else None
    if result.get("finish_reason") != "stop":
        return False
    if _message_has_tool_calls(message if isinstance(message, Mapping) else None):
        return False
    return _content_equals(content, challenge)


def _capability_entry(status, protocol, evidence, error_code, alias, model_revision):
    # type: (str, str, str, Optional[str], str, Optional[str]) -> Dict[str, Any]
    return {
        "status": status,
        "protocol": protocol,
        "evidence": evidence,
        "timestamp": _utc_timestamp(),
        "alias": alias,
        "model_revision": model_revision,
        "error_code": error_code,
    }


def run_capability_probe(
    config,
    alias,
    budget,
    environ=None,
    opener=None,
    debug=False,
    reasoning_omit=False,
):
    # type: (Config, str, ProbeBudget, Optional[Mapping[str, str]], Optional[Any], bool, bool) -> Dict[str, Any]
    selected = resolve_model(config, explicit=alias)
    model = selected.model
    if not model.enabled:
        raise ConfigError("model alias {0!r} is disabled".format(alias))
    env = os.environ if environ is None else environ
    api_key = ""
    if model.api_key_env:
        api_key = (env.get(model.api_key_env) or "").strip()
    secrets = expand_credential_secrets(api_key=api_key)
    error_holder = {"body": b""}  # type: Dict[str, bytes]
    client = build_openai_client(
        model,
        config.tls,
        environ=environ,
        opener=opener,
    )
    client._opener = wrap_probe_opener(client._opener, error_holder)
    run_id = new_run_id()
    session = ProbeSession(
        client,
        alias=alias,
        model_id=model.model_id,
        budget=budget,
        secrets=secrets,
        run_id=run_id,
        debug=debug,
        model_timeout_s=float(model.timeout_seconds),
        error_holder=error_holder,
    )
    nonce = "oarprobe" + os.urandom(6).hex()
    challenge = "oarchal" + os.urandom(6).hex()
    model_revision = model.model_id
    matrix = {
        "short_completion": UNKNOWN,
        "native_tools": UNKNOWN,
        "json_fallback": UNKNOWN,
        "reasoning_field": UNKNOWN,
        "reasoning_continuation": REASONING_UNKNOWN,
        "reasoning_continuation_native": REASONING_UNKNOWN,
        "reasoning_continuation_json": REASONING_UNKNOWN,
        "usage": UNKNOWN,
    }  # type: Dict[str, Any]
    evidence = []  # type: List[Dict[str, Any]]
    transport_blocked = False
    last_error = None  # type: Optional[str]
    actual_model = None  # type: Optional[str]
    reasoning_present = False
    reasoning_message = None  # type: Optional[Mapping[str, object]]

    # 1. Synthetic short completion.
    try:
        short = _short_completion(session, nonce)
        message = short["message"]
        finish = short["finish_reason"]
        actual_model = short["actual_model"] or actual_model
        if isinstance(message, Mapping) and finish == "stop" and isinstance(
            message.get("content"), str
        ) and message.get("content").strip():
            matrix["short_completion"] = VERIFIED_SUPPORTED
            evidence.append(
                _capability_entry(
                    VERIFIED_SUPPORTED,
                    "chat.completions",
                    "synthetic short completion finished with stop",
                    None,
                    alias,
                    model_revision,
                )
            )
        else:
            matrix["short_completion"] = UNKNOWN
            last_error = "ambiguous_short_completion"
        meta = reasoning_field_meta(message if isinstance(message, Mapping) else None)
        if usable_reasoning_text(message if isinstance(message, Mapping) else None):
            matrix["reasoning_field"] = "present"
        elif meta.get("value_type") == "null":
            matrix["reasoning_field"] = "null"
        elif meta["present"] is False:
            matrix["reasoning_field"] = "absent"
        else:
            matrix["reasoning_field"] = UNKNOWN
        reasoning_message = message if isinstance(message, Mapping) else None
    except ProbeConfigError:
        last_error = "budget"
        matrix["short_completion"] = UNKNOWN
        transport_blocked = True
    except LLMError as exc:
        last_error = _error_class_from_exc(exc)
        matrix["short_completion"] = UNKNOWN
        if _transport_unknown(last_error) or last_error in ("auth", "tls"):
            transport_blocked = True

    native_calls = []  # type: List[Dict[str, str]]
    native_first_message = None  # type: Optional[Mapping[str, object]]

    # 2-3. Native tool round trip.
    if not transport_blocked:
        try:
            native = _native_tool_request(session, nonce)
            actual_model = native["actual_model"] or actual_model
            message = native["message"]
            finish = native["finish_reason"]
            http_status = native["status"]
            if native["usage"]["malformed"]:
                matrix["native_tools"] = UNKNOWN
                last_error = "malformed_usage"
            elif not isinstance(message, Mapping):
                matrix["native_tools"] = UNKNOWN
                last_error = "malformed"
            elif finish != "tool_calls":
                matrix["native_tools"] = UNKNOWN
                last_error = "contradictory_finish_reason"
            else:
                if usable_reasoning_text(message):
                    reasoning_present = True
                    matrix["reasoning_field"] = "present"
                calls, call_error = validate_native_tool_calls(message, nonce)
                if call_error:
                    matrix["native_tools"] = UNKNOWN
                    last_error = call_error
                    evidence.append(
                        _capability_entry(
                            UNKNOWN,
                            "native_tools",
                            "native tool payload failed closed",
                            call_error,
                            alias,
                            model_revision,
                        )
                    )
                else:
                    native_calls = calls
                    native_first_message = message
                    include_reasoning = reasoning_present
                    result = _native_tool_result(
                        session,
                        nonce,
                        challenge,
                        message,
                        calls,
                        include_reasoning=include_reasoning,
                    )
                    if _final_challenge_ok(result, challenge):
                        matrix["native_tools"] = VERIFIED_SUPPORTED
                        evidence.append(
                            _capability_entry(
                                VERIFIED_SUPPORTED,
                                "native_tools",
                                "native tool round trip returned matching challenge",
                                None,
                                alias,
                                model_revision,
                            )
                        )
                        if include_reasoning:
                            matrix["reasoning_continuation"] = REASONING_UNKNOWN
                    else:
                        matrix["native_tools"] = UNKNOWN
                        last_error = "native_continuation_failed"
            _ = http_status
        except ProbeConfigError:
            last_error = "budget"
            if matrix["native_tools"] == UNKNOWN:
                matrix["native_tools"] = UNKNOWN
        except LLMHttpError as exc:
            error_class = _error_class_from_exc(exc)
            last_error = error_class
            rejection = classify_feature_rejection(
                session.last_error_body(),
                "native_tools",
                http_status=exc.http_status,
                stage=session.last_step,
            )
            if rejection:
                matrix["native_tools"] = VERIFIED_UNSUPPORTED
                last_error = rejection
                evidence.append(
                    _capability_entry(
                        VERIFIED_UNSUPPORTED,
                        "native_tools",
                        "gateway issued an identifiable native tools rejection",
                        rejection,
                        alias,
                        model_revision,
                    )
                )
            else:
                matrix["native_tools"] = UNKNOWN
                if error_class in ("auth", "tls", "timeout", "rate_limit", "server_error", "network"):
                    transport_blocked = True
        except LLMError as exc:
            last_error = _error_class_from_exc(exc)
            matrix["native_tools"] = UNKNOWN
            if last_error in ("auth", "tls", "timeout", "rate_limit", "server_error", "network"):
                transport_blocked = True

    # Optional separately bounded omit-reasoning continuation.
    if (
        reasoning_omit
        and matrix["native_tools"] == VERIFIED_SUPPORTED
        and reasoning_present
        and native_first_message is not None
        and native_calls
        and not transport_blocked
        and not budget.exhausted
    ):
        try:
            omitted = _native_tool_result(
                session,
                nonce,
                challenge,
                native_first_message,
                native_calls,
                include_reasoning=False,
            )
            if _final_challenge_ok(omitted, challenge):
                matrix["reasoning_continuation_native"] = REASONING_OPTIONAL
            else:
                matrix["reasoning_continuation_native"] = REASONING_UNKNOWN
        except LLMHttpError as exc:
            last_error = _error_class_from_exc(exc)
            if last_error in (
                "auth",
                "tls",
                "timeout",
                "rate_limit",
                "server_error",
                "network",
            ):
                matrix["reasoning_continuation_native"] = REASONING_UNKNOWN
            elif classify_feature_rejection(
                session.last_error_body(),
                "reasoning",
                http_status=exc.http_status,
                stage="native_tool_result_without_reasoning",
            ):
                matrix["reasoning_continuation_native"] = REASONING_REQUIRED
                last_error = "reasoning_required"
            else:
                matrix["reasoning_continuation_native"] = REASONING_UNKNOWN
        except (LLMError, ProbeConfigError) as exc:
            last_error = (
                "budget"
                if isinstance(exc, ProbeConfigError)
                else _error_class_from_exc(exc)
            )
            matrix["reasoning_continuation_native"] = REASONING_UNKNOWN
    elif matrix["native_tools"] == VERIFIED_SUPPORTED and not reasoning_present:
        matrix["reasoning_continuation_native"] = REASONING_UNKNOWN

    # 4-5. Explicit JSON fallback, independent of native result.
    if not transport_blocked and not budget.exhausted:
        try:
            json_call = _json_tool_request(session, nonce)
            actual_model = json_call["actual_model"] or actual_model
            json_message = json_call["message"]
            content = (
                json_message.get("content")
                if isinstance(json_message, Mapping)
                else None
            )
            parsed, json_error = parse_json_tool_request(content, nonce)
            if json_call["finish_reason"] != "stop":
                matrix["json_fallback"] = UNKNOWN
                last_error = "contradictory_finish_reason"
            elif json_error:
                matrix["json_fallback"] = UNKNOWN
                last_error = json_error
            else:
                json_include_reasoning = usable_reasoning_text(
                    json_message if isinstance(json_message, Mapping) else None
                )
                json_result = _json_tool_result(
                    session,
                    nonce,
                    challenge,
                    content if isinstance(content, str) else "",
                    json_message if isinstance(json_message, Mapping) else None,
                    include_reasoning=json_include_reasoning,
                )
                if _final_challenge_ok(json_result, challenge):
                    matrix["json_fallback"] = VERIFIED_SUPPORTED
                    evidence.append(
                        _capability_entry(
                            VERIFIED_SUPPORTED,
                            "json_fallback",
                            "explicit JSON tool round trip returned matching challenge",
                            None,
                            alias,
                            model_revision,
                        )
                    )
                    if (
                        reasoning_omit
                        and json_include_reasoning
                        and not budget.exhausted
                    ):
                        try:
                            json_omitted = _json_tool_result(
                                session,
                                nonce,
                                challenge,
                                content if isinstance(content, str) else "",
                                json_message
                                if isinstance(json_message, Mapping)
                                else None,
                                include_reasoning=False,
                            )
                            if _final_challenge_ok(json_omitted, challenge):
                                matrix["reasoning_continuation_json"] = (
                                    REASONING_OPTIONAL
                                )
                            else:
                                matrix["reasoning_continuation_json"] = (
                                    REASONING_UNKNOWN
                                )
                        except LLMHttpError as json_exc:
                            json_error_class = _error_class_from_exc(json_exc)
                            last_error = json_error_class
                            if json_error_class in (
                                "auth",
                                "tls",
                                "timeout",
                                "rate_limit",
                                "server_error",
                                "network",
                            ):
                                matrix["reasoning_continuation_json"] = (
                                    REASONING_UNKNOWN
                                )
                            elif classify_feature_rejection(
                                session.last_error_body(),
                                "reasoning",
                                http_status=json_exc.http_status,
                                stage="json_tool_result_without_reasoning",
                            ):
                                matrix["reasoning_continuation_json"] = (
                                    REASONING_REQUIRED
                                )
                                last_error = "reasoning_required"
                            else:
                                matrix["reasoning_continuation_json"] = (
                                    REASONING_UNKNOWN
                                )
                        except (LLMError, ProbeConfigError):
                            matrix["reasoning_continuation_json"] = REASONING_UNKNOWN
                else:
                    matrix["json_fallback"] = UNKNOWN
                    last_error = "json_continuation_failed"
        except ProbeConfigError:
            last_error = "budget"
            matrix["json_fallback"] = UNKNOWN
        except LLMHttpError as exc:
            error_class = _error_class_from_exc(exc)
            last_error = error_class
            rejection = classify_feature_rejection(
                session.last_error_body(),
                "json_fallback",
                http_status=exc.http_status,
                stage=session.last_step,
            )
            if rejection:
                matrix["json_fallback"] = VERIFIED_UNSUPPORTED
                last_error = rejection
            else:
                matrix["json_fallback"] = UNKNOWN
        except LLMError as exc:
            last_error = _error_class_from_exc(exc)
            matrix["json_fallback"] = UNKNOWN

    native_ok = matrix["native_tools"] == VERIFIED_SUPPORTED
    json_ok = matrix["json_fallback"] == VERIFIED_SUPPORTED
    if native_ok or json_ok:
        selected_protocol = "native_tools" if native_ok else "json_fallback"
        probe_ok = True
    else:
        selected_protocol = None
        probe_ok = False
    if selected_protocol == "native_tools":
        matrix["reasoning_continuation"] = matrix["reasoning_continuation_native"]
    elif selected_protocol == "json_fallback":
        matrix["reasoning_continuation"] = matrix["reasoning_continuation_json"]
    else:
        matrix["reasoning_continuation"] = REASONING_UNKNOWN
    budget_view = budget.public_dict()
    matrix["usage"] = (
        VERIFIED_SUPPORTED if budget_view.get("usage_complete") else UNKNOWN
    )

    report = {
        "kind": "capability_probe",
        "ok": probe_ok,
        "run_id": run_id,
        "alias": alias,
        "model_revision": model_revision,
        "actual_model": public_identifier(
            actual_model, secrets_list=secrets
        )
        if actual_model
        else None,
        "selected_protocol": selected_protocol,
        "matrix": matrix,
        "evidence": evidence,
        "calls": session.calls,
        "budget": budget_view,
        "config_mutated": False,
        "model_switched": False,
        "automatic_probe": False,
        "streaming": False,
        "error_code": last_error,
        "note": (
            "Opt-in synthetic probe only. Live gateway contracts remain "
            "unverified until a human runs this against the internal aliases. "
            "Native mode stays disabled until explicit operator configuration "
            "after a verified round trip. JSON fallback is independent. "
            "No config mutation or model switch."
        ),
    }
    # Drop transient reasoning; never persist.
    session.reasoning_blobs = []
    session.prompts = []
    _ = reasoning_message
    return report


def _parse_declared_limit(text, pattern):
    # type: (str, Any) -> Optional[int]
    matches = pattern.findall(text or "")
    values = []
    for raw in matches:
        try:
            value = int(raw)
        except (TypeError, ValueError):
            return None
        if value <= 0:
            return None
        if value not in values:
            values.append(value)
    if len(values) != 1:
        return None
    return values[0]


def parse_server_declared_limits(text):
    # type: (str) -> Dict[str, Optional[int]]
    """Parse only explicit allowed/max context or output limits.

    Ambiguous strings that mention both a requested value and a ceiling stay
    unknown unless the allowed/max declaration itself is unique.
    """
    blob = text or ""
    context = _parse_declared_limit(blob, _ALLOWED_CONTEXT_RE)
    output = _parse_declared_limit(blob, _ALLOWED_OUTPUT_RE)
    return {"context": context, "output": output}


def run_limits_probe(
    config,
    alias,
    budget,
    environ=None,
    opener=None,
    debug=False,
    input_tokens=None,
    probe_max_tokens=None,
):
    # type: (Config, str, ProbeBudget, Optional[Mapping[str, str]], Optional[Any], bool, Optional[int], Optional[int]) -> Dict[str, Any]
    selected = resolve_model(config, explicit=alias)
    model = selected.model
    env = os.environ if environ is None else environ
    api_key = ""
    if model.api_key_env:
        api_key = (env.get(model.api_key_env) or "").strip()
    secrets = expand_credential_secrets(api_key=api_key)
    error_holder = {"body": b""}  # type: Dict[str, bytes]
    client = build_openai_client(
        model,
        config.tls,
        environ=environ,
        opener=opener,
    )
    client._opener = wrap_probe_opener(client._opener, error_holder)
    run_id = new_run_id()
    session = ProbeSession(
        client,
        alias=alias,
        model_id=model.model_id,
        budget=budget,
        secrets=secrets,
        run_id=run_id,
        debug=debug,
        model_timeout_s=float(model.timeout_seconds),
        error_holder=error_holder,
    )
    configured_ceiling = model.server_context_limit
    configured_context = model.context_limit_tokens
    configured_output = model.max_output_tokens
    server_reported = None  # type: Optional[int]
    server_reported_context = None  # type: Optional[int]
    server_reported_output = None  # type: Optional[int]
    observed_input = None  # type: Optional[int]
    observed_output = None  # type: Optional[int]
    verified_input = None  # type: Optional[int]
    verified_output = None  # type: Optional[int]
    retrieval = UNKNOWN
    finish_reason = None
    last_error = None
    short_ok = False
    output_ok = False
    nonce = "oarlimit" + os.urandom(4).hex()

    try:
        short = session.post(
            "limits_short_completion",
            {
                "messages": [
                    {
                        "role": "user",
                        "content": "Reply with the single word ok.",
                    }
                ],
                "max_tokens": min(
                    CAPABILITY_REQUEST_MAX_TOKENS,
                    budget.max_output_tokens,
                ),
                "temperature": 0,
            },
        )
        finish_reason = sanitize_finish_reason(
            short["finish_reason"], secrets_list=secrets
        )
        usage = short["usage"]
        if usage["completion_tokens"] is not None:
            observed_output = usage["completion_tokens"]
        if usage["prompt_tokens"] is not None:
            observed_input = usage["prompt_tokens"]
        message = short["message"]
        short_ok = (
            short["finish_reason"] == "stop"
            and isinstance(message, Mapping)
            and isinstance(message.get("content"), str)
            and bool(message.get("content").strip())
        )
        if not short_ok:
            last_error = "ambiguous_short_completion"
    except LLMHttpError as exc:
        last_error = _error_class_from_exc(exc)
        declared = parse_server_declared_limits(
            _decode_error_body(session.last_error_body())
        )
        if declared["context"] is not None:
            server_reported_context = declared["context"]
        if declared["output"] is not None:
            server_reported_output = declared["output"]
    except (LLMError, ProbeConfigError) as exc:
        last_error = (
            "budget" if isinstance(exc, ProbeConfigError) else _error_class_from_exc(exc)
        )

    if probe_max_tokens is not None and not budget.exhausted:
        try:
            oversized = session.post(
                "limits_max_tokens_validation",
                {
                    "messages": [
                        {
                            "role": "user",
                            "content": "Reply with the single word ok.",
                        }
                    ],
                    "max_tokens": probe_max_tokens,
                    "temperature": 0,
                },
            )
            finish_reason = (
                sanitize_finish_reason(
                    oversized["finish_reason"], secrets_list=secrets
                )
                or finish_reason
            )
            usage = oversized["usage"]
            if usage["completion_tokens"] is not None:
                observed_output = usage["completion_tokens"]
            message = oversized["message"]
            if (
                oversized["finish_reason"] == "stop"
                and isinstance(message, Mapping)
                and isinstance(message.get("content"), str)
                and message.get("content").strip()
            ):
                output_ok = True
                if usage["completion_tokens"] is not None:
                    verified_output = usage["completion_tokens"]
            else:
                last_error = last_error or "output_test_failed"
        except LLMHttpError as exc:
            last_error = _error_class_from_exc(exc)
            declared = parse_server_declared_limits(
                _decode_error_body(session.last_error_body())
            )
            if declared["context"] is not None:
                server_reported_context = declared["context"]
            if declared["output"] is not None:
                server_reported_output = declared["output"]
        except (LLMError, ProbeConfigError) as exc:
            last_error = (
                "budget"
                if isinstance(exc, ProbeConfigError)
                else _error_class_from_exc(exc)
            )

    if input_tokens is not None and not budget.exhausted:
        # Bound marker payload by the operator-approved input cap.
        marker_budget = min(input_tokens, budget.max_input_tokens)
        head = "HEAD-" + nonce
        mid = "MID-" + nonce
        tail = "TAIL-" + nonce
        pad_len = max(0, marker_budget - 64)
        half = pad_len // 2
        filler = "x" * half
        prompt = (
            "{0} {1} {2} {3} {4} "
            "Reply with the three markers in order and nothing else."
        ).format(head, filler, mid, filler, tail)
        try:
            long_call = session.post(
                "limits_marker_retrieval",
                {
                    "messages": [{"role": "user", "content": prompt}],
                    "max_tokens": min(
                        CAPABILITY_REQUEST_MAX_TOKENS,
                        budget.max_output_tokens,
                    ),
                    "temperature": 0,
                },
            )
            finish_reason = (
                sanitize_finish_reason(
                    long_call["finish_reason"], secrets_list=secrets
                )
                or finish_reason
            )
            message = long_call["message"]
            content = (
                message.get("content") if isinstance(message, Mapping) else None
            )
            usage = long_call["usage"]
            if usage["prompt_tokens"] is not None:
                observed_input = usage["prompt_tokens"]
            ordered = False
            if isinstance(content, str) and long_call["finish_reason"] == "stop":
                head_at = content.find(head)
                mid_at = content.find(mid)
                tail_at = content.find(tail)
                ordered = (
                    head_at >= 0
                    and mid_at > head_at
                    and tail_at > mid_at
                )
            if ordered:
                retrieval = VERIFIED_SUPPORTED
                if usage["prompt_tokens"] is not None:
                    verified_input = usage["prompt_tokens"]
            else:
                # Retrieval failure is not proof of truncation.
                retrieval = UNKNOWN
        except LLMHttpError as exc:
            last_error = _error_class_from_exc(exc)
            declared = parse_server_declared_limits(
                _decode_error_body(session.last_error_body())
            )
            if declared["context"] is not None:
                server_reported_context = declared["context"]
            if declared["output"] is not None:
                server_reported_output = declared["output"]
            retrieval = UNKNOWN
        except (LLMError, ProbeConfigError) as exc:
            last_error = (
                "budget"
                if isinstance(exc, ProbeConfigError)
                else _error_class_from_exc(exc)
            )
            retrieval = UNKNOWN

    recommended = None  # type: Optional[int]
    if verified_input is not None:
        recommended = verified_input
        if configured_context is not None:
            recommended = min(recommended, configured_context)
    limits_ok = short_ok and last_error is None
    if input_tokens is not None and retrieval != VERIFIED_SUPPORTED:
        limits_ok = False
    if probe_max_tokens is not None and not output_ok:
        limits_ok = False
    report = {
        "kind": "limits_probe",
        "ok": limits_ok,
        "run_id": run_id,
        "alias": alias,
        "model_revision": model.model_id,
        "configured_server_ceiling": _unknown_if_none(configured_ceiling),
        "configured_context_length": _unknown_if_none(configured_context),
        "configured_max_output_tokens": _unknown_if_none(configured_output),
        "server_reported_limit": _unknown_if_none(
            server_reported_context
            if server_reported_output is None
            else (
                server_reported_output
                if server_reported_context is None
                else None
            )
        ),
        "server_reported_context_limit": _unknown_if_none(server_reported_context),
        "server_reported_output_limit": _unknown_if_none(server_reported_output),
        "observed_prompt_tokens": _unknown_if_none(observed_input),
        "observed_completion_tokens": _unknown_if_none(observed_output),
        "empirical_usable_input": _unknown_if_none(verified_input),
        "empirical_usable_output": _unknown_if_none(verified_output),
        "marker_retrieval": retrieval,
        "finish_reason": finish_reason,
        "recommended_working_cap": _unknown_if_none(recommended),
        "automatic_increase": False,
        "calls": session.calls,
        "budget": budget.public_dict(),
        "config_mutated": False,
        "error_code": last_error,
        "note": (
            "Limits mode is explicit and expensive. Configured ceilings and "
            "server-reported limits are not verified usable capacity. "
            "Retrieval failure is not proof of truncation. No automatic "
            "limit increase. Live gateway limits remain unverified until a "
            "human runs approved probes."
        ),
    }
    session.reasoning_blobs = []
    session.prompts = []
    _ = debug
    return report


def render_probe_summary(report, secrets_list=None):
    # type: (Mapping[str, Any], Optional[Sequence[str]]) -> str
    lines = [
        "oar doctor {0}: alias={1} ok={2}".format(
            report.get("kind"),
            report.get("alias"),
            str(bool(report.get("ok"))).lower(),
        )
    ]
    if report.get("kind") == "capability_probe":
        matrix = report.get("matrix") or {}
        for key in (
            "short_completion",
            "native_tools",
            "json_fallback",
            "reasoning_field",
            "reasoning_continuation",
            "reasoning_continuation_native",
            "reasoning_continuation_json",
            "usage",
        ):
            lines.append("{0}={1}".format(key, matrix.get(key, UNKNOWN)))
        selected = report.get("selected_protocol") or "none"
        lines.append("selected_protocol={0}".format(selected))
        lines.append(
            "native_mode_enabled=false "
            "(enable only by explicit operator configuration after verification)"
        )
    else:
        for key in (
            "configured_server_ceiling",
            "server_reported_limit",
            "server_reported_context_limit",
            "server_reported_output_limit",
            "observed_prompt_tokens",
            "observed_completion_tokens",
            "empirical_usable_input",
            "empirical_usable_output",
            "marker_retrieval",
            "finish_reason",
            "recommended_working_cap",
        ):
            lines.append("{0}={1}".format(key, report.get(key)))
    budget = report.get("budget") or {}
    lines.append(
        "budget requests={0}/{1} estimated_input={2}/{3} reserved_output={4}/{5}".format(
            budget.get("requests_used"),
            budget.get("max_requests"),
            budget.get("estimated_input_used"),
            budget.get("max_input_tokens"),
            budget.get("reserved_output_used"),
            budget.get("max_output_tokens"),
        )
    )
    if report.get("error_code"):
        lines.append(
            "error_code={0}".format(
                safe_message(report.get("error_code"), secrets_list=secrets_list)
            )
        )
    lines.append("config_mutated=false")
    lines.append(str(report.get("note") or ""))
    return "\n".join(lines) + "\n"


def sanitized_report_json(report, secrets_list=None):
    # type: (Mapping[str, Any], Optional[Sequence[str]]) -> str
    """Serialize a public probe report. Never includes prompts or reasoning."""
    blob = json.dumps(report, indent=2, sort_keys=True) + "\n"
    return redact_known(blob, secrets_list=secrets_list)


def capability_budget_from_args(args):
    # type: (Any) -> ProbeBudget
    max_requests = (
        DEFAULT_CAPABILITY_MAX_REQUESTS
        if getattr(args, "probe_max_requests", None) is None
        else args.probe_max_requests
    )
    max_input = (
        DEFAULT_CAPABILITY_MAX_INPUT_TOKENS
        if getattr(args, "probe_max_input_tokens", None) is None
        else args.probe_max_input_tokens
    )
    max_output = (
        DEFAULT_CAPABILITY_MAX_OUTPUT_TOKENS
        if getattr(args, "probe_max_output_tokens", None) is None
        else args.probe_max_output_tokens
    )
    req_timeout = (
        DEFAULT_CAPABILITY_REQUEST_TIMEOUT_S
        if getattr(args, "probe_timeout", None) is None
        else args.probe_timeout
    )
    total_timeout = (
        DEFAULT_CAPABILITY_TOTAL_TIMEOUT_S
        if getattr(args, "probe_total_timeout", None) is None
        else args.probe_total_timeout
    )
    return ProbeBudget(
        max_requests=validate_positive_int("probe max requests", int(max_requests), 1, 32),
        max_input_tokens=validate_positive_int(
            "probe max input tokens", int(max_input), 1, 10000000
        ),
        max_output_tokens=validate_positive_int(
            "probe max output tokens", int(max_output), 1, 10000000
        ),
        request_timeout_s=validate_timeout("probe timeout", req_timeout),
        total_timeout_s=validate_timeout(
            "probe total timeout", total_timeout, maximum=3600.0
        ),
    )


def limits_budget_from_args(args):
    # type: (Any) -> ProbeBudget
    required = (
        ("limits_max_requests", "--limits-max-requests"),
        ("limits_max_input_tokens", "--limits-max-input-tokens"),
        ("limits_max_output_tokens", "--limits-max-output-tokens"),
    )
    missing = [flag for attr, flag in required if getattr(args, attr, None) is None]
    if missing:
        raise ProbeConfigError(
            "limits mode requires explicit operator caps: {0}".format(
                ", ".join(missing)
            )
        )
    req_timeout = (
        DEFAULT_CAPABILITY_REQUEST_TIMEOUT_S
        if getattr(args, "limits_request_timeout", None) is None
        else args.limits_request_timeout
    )
    total_timeout = (
        DEFAULT_CAPABILITY_TOTAL_TIMEOUT_S
        if getattr(args, "limits_total_timeout", None) is None
        else args.limits_total_timeout
    )
    return ProbeBudget(
        max_requests=validate_positive_int(
            "limits max requests", int(args.limits_max_requests), 1, 32
        ),
        max_input_tokens=validate_positive_int(
            "limits max input tokens", int(args.limits_max_input_tokens), 1, 10000000
        ),
        max_output_tokens=validate_positive_int(
            "limits max output tokens", int(args.limits_max_output_tokens), 1, 10000000
        ),
        request_timeout_s=validate_timeout("limits request timeout", req_timeout),
        total_timeout_s=validate_timeout(
            "limits total timeout", total_timeout, maximum=3600.0
        ),
    )


def load_probe_config(config_path, alias):
    # type: (Optional[str], Optional[str]) -> Tuple[Config, str]
    if not alias:
        raise ProbeConfigError("probe requires explicit --model ALIAS")
    config = load_config(config_path)
    selected = resolve_model(config, explicit=alias)
    return config, selected.alias
