"""LLM gateway adapter interface, mock, and OpenAI-compatible client.

Model-independent request/response interface (ADR-004, ADR-018). The mock
client is deterministic and synthetic. ``SimulatedGatewayClient`` exercises
the parser through an injected transport. ``OpenAICompatibleClient`` is the
single non-streaming POST ``chat/completions`` adapter (OAR-29): shared
urllib transport, independent LLM TLS context, Bearer token from the
environment per alias, configurable full endpoint or base (no duplicate
``/v1``). Responses labelled ``mode="live"`` mean the live transport path
was used; they are **not** a claim that the enterprise gateway contract or
limits were verified (that remains #13 manual acceptance).

Diagnostics first (ADR-008): errors preserve stage, run ID, requested
and actual model, gateway request ID, finish reason and HTTP status where
available, with identifier values kept exact on the error object for
trusted local diagnostics. Original exceptions are chained as ``__cause__``
so trusted local tooling keeps the cause and stack. Public summaries
(``diagnostic()``, doctor render) use fixed safe messages and
display-escaped, length-bounded identifiers; that escaping only prevents
log forging/control characters -- it is not secret redaction, so public
reports must still not be built from untrusted identifier values.
Prompt/response content is hidden from dataclass reprs. Credentials are
never accepted into config JSON, never logged, and never forwarded across
origins (redirects are rejected).
"""

from typing import Any, Callable, Dict, List, Mapping, Optional, Sequence, Tuple, Union

import hashlib
import http.client
import json
import math
import re
import time
import urllib.error
from oar.compat import Protocol, dataclass, field

# Configurable aliases (architecture: Models and profiles). Actual gateway
# model IDs behind these aliases are unknown until internal probes run.
MODEL_ALIASES = ("qwen", "deepseek")

# Hard bound on a gateway payload; anything larger is rejected, never
# silently truncated (ADR-006).
MAX_RESPONSE_BYTES = 1000000

# Success/metadata policy: only an explicit normal stop with actual model
# and request ID is a success. Usage is optional (OAR-29). Every other
# finish reason (length, content_filter, tool_calls, unknown values) is an
# error; truncated/empty/malformed results are never success.
# ``tool_calls`` is accepted only when the caller opts in (controller #54).
SUCCESS_FINISH_REASONS = frozenset({"stop"})
TOOL_CALL_FINISH_REASONS = frozenset({"tool_calls"})
_REASONING_FIELDS = frozenset({"reasoning_content", "reasoning"})

# "live" labels the OpenAI-compatible transport path only — not verified
# enterprise contract evidence (#13).
RESPONSE_MODES = frozenset({"mock", "simulated", "live"})

# Initial configurable targets (unverified service limits).
DEFAULT_CONTEXT_LIMIT_TOKENS = 131072
DEFAULT_MAX_OUTPUT_TOKENS = 16000
DEFAULT_REASONING_RESERVE_TOKENS = 2048

_IDENTIFIER_UNSAFE = re.compile(r"[^A-Za-z0-9._:/-]")


def _display_identifier(value: object) -> str:
    """Escape an identifier for a single-line public summary, bounded.

    This is display escaping only (no control characters or log forging);
    it does NOT redact secrets and must not be relied on for that. Exact
    values remain available on error/response objects for trusted local
    diagnostics.
    """
    if not isinstance(value, str):
        return ""
    return _IDENTIFIER_UNSAFE.sub("?", value)[:64]


@dataclass(frozen=True)
class ToolCall:
    """One native tool call. Arguments stay out of reprs/logs."""

    id: str
    name: str
    arguments: str = field(repr=False)

    def __post_init__(self) -> None:
        if not isinstance(self.id, str) or not self.id.strip():
            raise ValueError("tool call id must not be empty")
        if not isinstance(self.name, str) or not self.name.strip():
            raise ValueError("tool call name must not be empty")
        if not isinstance(self.arguments, str):
            raise ValueError("tool call arguments must be a string")


@dataclass(frozen=True)
class Message:
    role: str
    # Prompt content must never appear in reprs/logs.
    content: str = field(repr=False)
    tool_call_id: Optional[str] = None
    tool_calls: Tuple[ToolCall, ...] = ()
    # Transient continuation only; never persisted or published (#54/#56).
    reasoning: Optional[str] = field(default=None, repr=False)
    reasoning_field: Optional[str] = None

    def __post_init__(self) -> None:
        if not isinstance(self.role, str) or not self.role.strip():
            raise ValueError("message role must not be empty")
        if not isinstance(self.content, str):
            raise ValueError("message content must be a string")
        if self.tool_call_id is not None and (
            not isinstance(self.tool_call_id, str) or not self.tool_call_id.strip()
        ):
            raise ValueError("tool_call_id must be a non-empty string or null")
        if not isinstance(self.tool_calls, tuple) or not all(
            isinstance(item, ToolCall) for item in self.tool_calls
        ):
            raise ValueError("tool_calls must be a tuple of ToolCall")
        if self.reasoning is not None and not isinstance(self.reasoning, str):
            raise ValueError("reasoning must be a string or null")
        if self.reasoning_field is not None and self.reasoning_field not in _REASONING_FIELDS:
            raise ValueError("reasoning_field must be reasoning_content or reasoning")


@dataclass(frozen=True)
class ChatRequest:
    """One completion request. ``model`` is an alias or gateway model ID."""

    model: str
    messages: Tuple[Message, ...] = field(repr=False)
    run_id: str = ""
    max_tokens: Optional[int] = None
    temperature: Optional[float] = None
    tools: Tuple[Mapping[str, object], ...] = field(default=(), repr=False)
    tool_choice: Optional[str] = None
    accept_tool_calls: bool = False
    timeout_seconds: Optional[float] = None

    def __post_init__(self) -> None:
        if not isinstance(self.model, str) or not self.model.strip():
            raise ValueError("model must not be empty")
        if not isinstance(self.run_id, str):
            raise ValueError("run_id must be a string")
        if not self.messages or not all(isinstance(m, Message) for m in self.messages):
            raise ValueError("messages must not be empty")
        if self.max_tokens is not None and (
            isinstance(self.max_tokens, bool)
            or not isinstance(self.max_tokens, int)
            or self.max_tokens <= 0
        ):
            raise ValueError("max_tokens must be a positive integer")
        if self.temperature is not None and (
            isinstance(self.temperature, bool)
            or not isinstance(self.temperature, (int, float))
            or not math.isfinite(self.temperature)
        ):
            raise ValueError("temperature must be a finite number")
        if not isinstance(self.tools, tuple) or not all(
            isinstance(item, Mapping) for item in self.tools
        ):
            raise ValueError("tools must be a tuple of mappings")
        if self.tool_choice is not None and (
            not isinstance(self.tool_choice, str) or not self.tool_choice.strip()
        ):
            raise ValueError("tool_choice must be a non-empty string or null")
        if not isinstance(self.accept_tool_calls, bool):
            raise ValueError("accept_tool_calls must be a boolean")
        if self.timeout_seconds is not None and (
            isinstance(self.timeout_seconds, bool)
            or not isinstance(self.timeout_seconds, (int, float))
            or not math.isfinite(float(self.timeout_seconds))
            or float(self.timeout_seconds) <= 0
        ):
            raise ValueError("timeout_seconds must be a finite positive number")


@dataclass(frozen=True)
class Usage:
    prompt_tokens: Optional[int] = None
    completion_tokens: Optional[int] = None
    total_tokens: Optional[int] = None
    # Gateway-reported subsets. Display/accounting only; never added to totals.
    reasoning_tokens: Optional[int] = None
    cached_tokens: Optional[int] = None


@dataclass(frozen=True)
class ChatResponse:
    # Response content must never appear in reprs/logs.
    content: str = field(repr=False)
    requested_model: str = ""
    actual_model: str = ""
    finish_reason: str = ""
    usage: Usage = field(default_factory=Usage)
    request_id: str = ""
    latency_ms: Optional[int] = None
    # mock / simulated / live (transport path label; live != verified).
    mode: str = "simulated"
    # Provider reasoning text when present; never mixed into content.
    reasoning: Optional[str] = field(default=None, repr=False)
    tool_calls: Tuple[ToolCall, ...] = ()
    reasoning_field: Optional[str] = None

    def __post_init__(self) -> None:
        if self.mode not in RESPONSE_MODES:
            raise ValueError("unsupported response mode: {0!r}".format(self.mode))
        if not isinstance(self.tool_calls, tuple) or not all(
            isinstance(item, ToolCall) for item in self.tool_calls
        ):
            raise ValueError("tool_calls must be a tuple of ToolCall")


class LLMError(Exception):
    """Base error carrying exact diagnostic context, never credentials.

    Identifier fields hold the exact values for trusted local diagnostics
    (correlation IDs must not be corrupted). Callers must pass fixed, safe
    messages: raw exception text, endpoint URLs and response bodies do not
    belong in public reports. ``diagnostic()`` is the public summary: it
    display-escapes and bounds identifiers, which prevents log forging but
    is not secret redaction.
    """

    stage = "llm"

    def __init__(
        self,
        message: str,
        *,
        run_id: str = "",
        model: str = "",
        actual_model: str = "",
        request_id: str = "",
        finish_reason: str = "",
        http_status: Optional[int] = None,
        timeout_seconds: Optional[float] = None,
        elapsed_ms: Optional[int] = None,
        timeout_kind: str = "",
        retries: Optional[int] = None,
    ) -> None:
        super().__init__(message)
        self.run_id = run_id if isinstance(run_id, str) else ""
        self.model = model if isinstance(model, str) else ""
        self.actual_model = actual_model if isinstance(actual_model, str) else ""
        self.request_id = request_id if isinstance(request_id, str) else ""
        self.finish_reason = finish_reason if isinstance(finish_reason, str) else ""
        self.http_status = http_status
        self.timeout_seconds = (
            float(timeout_seconds)
            if (
                timeout_seconds is not None
                and not isinstance(timeout_seconds, bool)
                and isinstance(timeout_seconds, (int, float))
                and math.isfinite(float(timeout_seconds))
                and float(timeout_seconds) > 0
            )
            else None
        )
        self.elapsed_ms = (
            int(elapsed_ms)
            if (
                elapsed_ms is not None
                and not isinstance(elapsed_ms, bool)
                and isinstance(elapsed_ms, int)
                and elapsed_ms >= 0
            )
            else None
        )
        kind = timeout_kind if isinstance(timeout_kind, str) else ""
        kind = kind.strip().lower()
        if kind not in ("", "connect", "read", "unknown"):
            kind = "unknown"
        self.timeout_kind = kind
        self.retries = (
            int(retries)
            if (
                retries is not None
                and not isinstance(retries, bool)
                and isinstance(retries, int)
                and retries >= 0
            )
            else None
        )

    def diagnostic(self, secrets_list=None):
        # type: (Optional[Sequence[str]]) -> str
        """Compact public diagnostic fields.

        Redact known secrets **before** display escaping / truncation so a
        credential that shares punctuation with identifiers cannot leave a
        transformed or length-truncated fragment.
        """
        from oar.diagnostics import public_identifier

        secrets = secrets_list
        parts = [f"stage={self.stage}", f"error={type(self).__name__}"]
        for name in ("run_id", "model", "actual_model", "request_id", "finish_reason"):
            value = public_identifier(
                getattr(self, name), secrets_list=secrets
            )
            if value:
                parts.append(f"{name}={value}")
        if self.http_status is not None:
            parts.append(f"http_status={self.http_status}")
        if self.timeout_seconds is not None:
            parts.append("timeout_seconds={0}".format(self.timeout_seconds))
        if self.elapsed_ms is not None:
            parts.append("elapsed_ms={0}".format(self.elapsed_ms))
        if self.timeout_kind:
            parts.append("timeout_kind={0}".format(self.timeout_kind))
        if self.retries is not None:
            parts.append("retries={0}".format(self.retries))
        return " ".join(parts)

    def public_dict(self):
        # type: () -> Dict[str, object]
        out = {
            "stage": self.stage,
            "error": type(self).__name__,
        }  # type: Dict[str, object]
        if self.http_status is not None:
            out["http_status"] = self.http_status
        if self.finish_reason:
            out["finish_reason"] = self.finish_reason
        if self.timeout_seconds is not None:
            out["timeout_seconds"] = self.timeout_seconds
        if self.elapsed_ms is not None:
            out["elapsed_ms"] = self.elapsed_ms
        if self.timeout_kind:
            out["timeout_kind"] = self.timeout_kind
        if self.retries is not None:
            out["retries"] = self.retries
        return out


class MalformedResponseError(LLMError):
    stage = "llm.parse"


class EmptyResponseError(LLMError):
    stage = "llm.parse"


class TruncatedResponseError(LLMError):
    """Output hit the token limit (finish_reason=length); never a success."""

    stage = "llm.parse"


class UnexpectedFinishReasonError(LLMError):
    """Finish reason other than an explicit normal stop; never a success."""

    stage = "llm.parse"


class LLMTimeoutError(LLMError):
    stage = "llm.transport"


class LLMHttpError(LLMError):
    stage = "llm.transport"


class LLMTransportError(LLMError):
    stage = "llm.transport"


class GatewayNotVerifiedError(LLMError):
    """Live use attempted before the gateway protocol was verified."""

    stage = "llm.config"


class LLMClient(Protocol):
    mode: str

    def complete(self, request: ChatRequest) -> ChatResponse:
        ...


class MockLLMClient:
    """Deterministic synthetic client. No network, no credentials."""

    mode = "mock"

    def __init__(
        self,
        content: str = "Synthetic mock response.",
        *,
        finish_reason: str = "stop",
        error: Optional[LLMError] = None,
        reasoning: Optional[str] = None,
    ) -> None:
        self._content = content
        self._finish_reason = finish_reason
        self._error = error
        self._reasoning = reasoning
        self.requests: List[ChatRequest] = []

    def complete(self, request: ChatRequest) -> ChatResponse:
        self.requests.append(request)
        if self._error is not None:
            raise self._error
        ctx = {
            "run_id": request.run_id,
            "model": request.model,
            "finish_reason": self._finish_reason,
        }
        if self._finish_reason == "length":
            raise TruncatedResponseError(
                "mock response truncated (finish_reason=length)", **ctx
            )
        if self._finish_reason not in SUCCESS_FINISH_REASONS:
            raise UnexpectedFinishReasonError(
                "mock response did not finish normally", **ctx
            )
        if not self._content.strip():
            raise EmptyResponseError("mock response content is empty", **ctx)
        prompt_tokens = sum(len(m.content.split()) for m in request.messages)
        completion_tokens = len(self._content.split())
        digest = hashlib.sha256(
            (request.model + "\n" + "\n".join(m.content for m in request.messages)).encode()
        ).hexdigest()[:12]
        return ChatResponse(
            content=self._content,
            requested_model=request.model,
            actual_model=f"mock:{request.model}",
            finish_reason=self._finish_reason,
            usage=Usage(prompt_tokens, completion_tokens, prompt_tokens + completion_tokens),
            request_id=f"mock-{digest}",
            latency_ms=0,
            mode="mock",
            reasoning=self._reasoning,
            reasoning_field=(
                "reasoning_content"
                if isinstance(self._reasoning, str) and self._reasoning.strip()
                else None
            ),
        )


def _optional_nonneg_int(value):
    # type: (object) -> Optional[int]
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        return None
    return value


def _optional_usage_subsets(usage_raw):
    # type: (Mapping[str, object]) -> Tuple[Optional[int], Optional[int]]
    """Capture reasoning/cache subsets. Invalid subsets stay unknown."""
    reasoning = None  # type: Optional[int]
    cached = None  # type: Optional[int]
    details = usage_raw.get("completion_tokens_details")
    if isinstance(details, Mapping) and "reasoning_tokens" in details:
        reasoning = _optional_nonneg_int(details.get("reasoning_tokens"))
    prompt_details = usage_raw.get("prompt_tokens_details")
    cached_raw = None  # type: object
    if isinstance(prompt_details, Mapping) and "cached_tokens" in prompt_details:
        cached_raw = prompt_details.get("cached_tokens")
    elif "cached_tokens" in usage_raw:
        cached_raw = usage_raw.get("cached_tokens")
    elif "cache_read_input_tokens" in usage_raw:
        cached_raw = usage_raw.get("cache_read_input_tokens")
    if cached_raw is not None:
        cached = _optional_nonneg_int(cached_raw)
    return reasoning, cached


def _optional_usage(usage_raw: object, ctx: Mapping[str, object]) -> Usage:
    """Parse usage when present; missing usage is allowed (OAR-29).

    When the object is present, fields that appear must be non-negative
    ints; incomplete/invalid values are rejected rather than fabricated.
    Reasoning and cache subsets are recorded separately and are not
    added to prompt/completion/total.
    """
    if usage_raw is None:
        return Usage()
    if not isinstance(usage_raw, Mapping):
        raise MalformedResponseError(
            "gateway usage metadata is incomplete or invalid", **ctx
        )
    if not usage_raw:
        return Usage()
    values = {}  # type: Dict[str, Optional[int]]
    for name in ("prompt_tokens", "completion_tokens", "total_tokens"):
        if name not in usage_raw:
            values[name] = None
            continue
        value = usage_raw.get(name)
        if isinstance(value, bool) or not isinstance(value, int) or value < 0:
            raise MalformedResponseError(
                "gateway usage metadata is incomplete or invalid", **ctx
            )
        values[name] = value
    reasoning, cached = _optional_usage_subsets(usage_raw)
    values["reasoning_tokens"] = reasoning
    values["cached_tokens"] = cached
    return Usage(**values)


def _extract_reasoning(message: Mapping[str, object]) -> Optional[str]:
    """Separate provider reasoning from assistant content when present."""
    _field, text = _extract_reasoning_field(message)
    return text


def _extract_reasoning_field(message: Mapping[str, object]):
    # type: (Mapping[str, object]) -> Tuple[Optional[str], Optional[str]]
    for key in ("reasoning_content", "reasoning"):
        value = message.get(key)
        if isinstance(value, str) and value.strip():
            return key, value
    return None, None


def serialize_message(message):
    # type: (Message) -> Dict[str, object]
    """Serialize one chat message. Default role/content shape is unchanged."""
    body = {"role": message.role, "content": message.content}  # type: Dict[str, object]
    if message.tool_call_id:
        body["tool_call_id"] = message.tool_call_id
    if message.tool_calls:
        body["tool_calls"] = [
            {
                "id": call.id,
                "type": "function",
                "function": {"name": call.name, "arguments": call.arguments},
            }
            for call in message.tool_calls
        ]
    if message.reasoning and message.reasoning_field in _REASONING_FIELDS:
        body[message.reasoning_field] = message.reasoning
    return body


def serialize_chat_request(request, model_name=None, default_max_tokens=None):
    # type: (ChatRequest, Optional[str], Optional[int]) -> Dict[str, object]
    """Build a non-streaming chat/completions body. Tools only when requested."""
    body = {
        "model": model_name or request.model,
        "messages": [serialize_message(item) for item in request.messages],
    }  # type: Dict[str, object]
    max_tokens = request.max_tokens
    if max_tokens is None:
        max_tokens = default_max_tokens
    if max_tokens is not None:
        body["max_tokens"] = max_tokens
    if request.temperature is not None:
        body["temperature"] = request.temperature
    if request.tools:
        body["tools"] = [dict(item) for item in request.tools]
        body["tool_choice"] = request.tool_choice or "auto"
    return body


def parse_native_tool_calls(message, ctx):
    # type: (object, Mapping[str, object]) -> Tuple[ToolCall, ...]
    """Parse native tool_calls. Fail closed on any defect."""
    if not isinstance(message, Mapping):
        raise MalformedResponseError("gateway choice has no message", **ctx)
    raw_calls = message.get("tool_calls")
    if raw_calls is None or raw_calls == []:
        raise MalformedResponseError("gateway tool_calls are missing", **ctx)
    if not isinstance(raw_calls, Sequence) or isinstance(raw_calls, (str, bytes)):
        raise MalformedResponseError("gateway tool_calls are malformed", **ctx)
    parsed = []  # type: List[ToolCall]
    seen = set()
    for item in raw_calls:
        if not isinstance(item, Mapping):
            raise MalformedResponseError("gateway tool_calls are malformed", **ctx)
        call_id = item.get("id")
        if not isinstance(call_id, str) or not call_id.strip():
            raise MalformedResponseError("gateway tool call id is missing", **ctx)
        if call_id in seen:
            raise MalformedResponseError("gateway tool call id is duplicated", **ctx)
        seen.add(call_id)
        call_type = item.get("type")
        if call_type not in (None, "function"):
            raise MalformedResponseError("gateway tool call type is unsupported", **ctx)
        function = item.get("function")
        if isinstance(function, Mapping):
            name = function.get("name")
            arguments = function.get("arguments")
        else:
            name = item.get("name")
            arguments = item.get("arguments")
        if not isinstance(name, str) or not name.strip():
            raise MalformedResponseError("gateway tool call name is missing", **ctx)
        if isinstance(arguments, Mapping):
            arguments = json.dumps(arguments, ensure_ascii=False, sort_keys=True)
        if not isinstance(arguments, str):
            raise MalformedResponseError(
                "gateway tool call arguments are malformed", **ctx
            )
        parsed.append(ToolCall(id=call_id.strip(), name=name.strip(), arguments=arguments))
    return tuple(parsed)


def parse_chat_response(
    payload: Union[bytes, str, Mapping[str, object]],
    *,
    requested_model: str,
    run_id: str = "",
    mode: str = "simulated",
    latency_ms: Optional[int] = None,
    http_status: Optional[int] = None,
    accept_tool_calls: bool = False,
) -> ChatResponse:
    """Parse an OpenAI-compatible-shaped chat completion payload.

    This shape is an unverified assumption for the enterprise gateway; see
    docs/llm-gateway.md. Success requires finish_reason ``stop``, a
    non-empty actual model and a request ID. Usage is optional; when
    present it must be valid. Reasoning fields are separated from content.
    Malformed, empty, truncated or otherwise unfinished results raise
    instead of being treated as success (ADR-006). Attribution metadata is
    never fabricated from the request.

    ``accept_tool_calls`` is opt-in for the bounded controller (#54).
    Single-shot review and doctor probes keep the default fail-closed
    policy: ``finish_reason=tool_calls`` is not success.
    """
    if mode not in RESPONSE_MODES:
        raise ValueError("unsupported response mode: {0!r}".format(mode))
    if latency_ms is not None and (
        isinstance(latency_ms, bool) or not isinstance(latency_ms, int) or latency_ms < 0
    ):
        raise ValueError("latency_ms must be a non-negative integer")
    ctx = {
        "run_id": run_id,
        "model": requested_model,
        "http_status": http_status,
    }  # type: Dict[str, object]
    if isinstance(payload, (bytes, str)):
        if len(payload) > MAX_RESPONSE_BYTES:
            raise MalformedResponseError("gateway response exceeds size limit", **ctx)
        try:
            payload = json.loads(payload)
        except (ValueError, UnicodeDecodeError, RecursionError) as exc:
            raise MalformedResponseError(
                "gateway response is not valid JSON", **ctx
            ) from exc
    if not isinstance(payload, Mapping):
        raise MalformedResponseError("gateway response is not a JSON object", **ctx)
    request_id = payload.get("id")
    if not isinstance(request_id, str) or not request_id.strip():
        raise MalformedResponseError("gateway response has no request ID", **ctx)
    ctx["request_id"] = request_id
    actual_model = payload.get("model")
    if not isinstance(actual_model, str) or not actual_model.strip():
        raise MalformedResponseError(
            "gateway response does not identify the actual model", **ctx
        )
    ctx["actual_model"] = actual_model
    choices = payload.get("choices")
    if not isinstance(choices, Sequence) or isinstance(choices, (str, bytes)) or not choices:
        raise MalformedResponseError("gateway response has no choices", **ctx)
    choice = choices[0]
    if not isinstance(choice, Mapping):
        raise MalformedResponseError("gateway choice is not an object", **ctx)
    finish_reason = choice.get("finish_reason")
    if not isinstance(finish_reason, str) or not finish_reason:
        raise MalformedResponseError("gateway choice has no finish_reason", **ctx)
    ctx["finish_reason"] = finish_reason
    if finish_reason == "length":
        raise TruncatedResponseError(
            "gateway response truncated (finish_reason=length)", **ctx
        )
    message = choice.get("message")
    tool_calls = ()  # type: Tuple[ToolCall, ...]
    if accept_tool_calls and finish_reason in TOOL_CALL_FINISH_REASONS:
        tool_calls = parse_native_tool_calls(message, ctx)
        content = message.get("content") if isinstance(message, Mapping) else None
        if content is None:
            content = ""
        if not isinstance(content, str):
            raise MalformedResponseError(
                "gateway choice has no message content", **ctx
            )
    else:
        if finish_reason not in SUCCESS_FINISH_REASONS:
            raise UnexpectedFinishReasonError(
                "gateway response did not finish normally", **ctx
            )
        content = message.get("content") if isinstance(message, Mapping) else None
        if not isinstance(content, str):
            raise MalformedResponseError(
                "gateway choice has no message content", **ctx
            )
        if not content.strip():
            raise EmptyResponseError("gateway response content is empty", **ctx)
        if accept_tool_calls and isinstance(message, Mapping) and message.get("tool_calls"):
            raise MalformedResponseError(
                "gateway returned tool_calls with a non-tool finish reason", **ctx
            )
    reasoning_field, reasoning = (
        _extract_reasoning_field(message)
        if isinstance(message, Mapping)
        else (None, None)
    )
    usage = _optional_usage(payload.get("usage"), ctx)
    return ChatResponse(
        content=content,
        requested_model=requested_model,
        actual_model=actual_model,
        finish_reason=finish_reason,
        usage=usage,
        request_id=request_id,
        latency_ms=latency_ms,
        mode=mode,
        reasoning=reasoning,
        tool_calls=tool_calls,
        reasoning_field=reasoning_field,
    )


# Simulated transport seam for tests: (request body, timeout) -> (status,
# response body). It receives no URL, headers or credentials, and there is
# no real network implementation in this module.
SimulatedTransport = Callable[[bytes, float], Tuple[int, bytes]]


def _is_timeout(exc: BaseException) -> bool:
    from oar.http import is_timeout_exception

    return is_timeout_exception(exc)


class SimulatedGatewayClient:
    """Parser exercised through an injected simulated transport.

    This is not a live adapter: it has no endpoint, no credentials and no
    network code path, and its responses are labelled ``mode="simulated"``
    so simulated evidence can never pass as live evidence. A genuine live
    adapter requires the internal gateway contract to be verified first
    (endpoint/HTTPS/redirect policy included) in a follow-up change.
    """

    mode = "simulated"

    def __init__(
        self,
        *,
        transport: SimulatedTransport,
        timeout_seconds: float = 60.0,
    ) -> None:
        if (
            isinstance(timeout_seconds, bool)
            or not isinstance(timeout_seconds, (int, float))
            or not math.isfinite(timeout_seconds)
            or timeout_seconds <= 0
        ):
            raise ValueError("timeout_seconds must be a finite positive number")
        self._transport = transport
        self._timeout = float(timeout_seconds)

    def __repr__(self) -> str:
        return f"SimulatedGatewayClient(timeout_seconds={self._timeout!r})"

    def complete(self, request: ChatRequest) -> ChatResponse:
        ctx = {"run_id": request.run_id, "model": request.model}
        body_obj = serialize_chat_request(request)
        started = time.monotonic()
        timeout = self._timeout
        if request.timeout_seconds is not None:
            timeout = min(timeout, float(request.timeout_seconds))
        try:
            # Single attempt only — no automatic retries on timeout/transport.
            result = self._transport(
                json.dumps(body_obj).encode(), timeout
            )
        except Exception as exc:
            # Normalize to a fixed public message (never echo raw exception
            # text there) but chain the original as __cause__ so trusted
            # local diagnostics keep the cause and stack.
            if _is_timeout(exc):
                from oar.http import classify_timeout_kind

                raise LLMTimeoutError(
                    "gateway request timed out",
                    timeout_seconds=timeout,
                    elapsed_ms=int((time.monotonic() - started) * 1000),
                    timeout_kind=classify_timeout_kind(exc),
                    retries=0,
                    **ctx,
                ) from exc
            if isinstance(exc, http.client.HTTPException):
                raise LLMTransportError(
                    "gateway HTTP transport failed", **ctx
                ) from exc
            raise LLMTransportError("gateway transport failed", **ctx) from exc
        latency_ms = int((time.monotonic() - started) * 1000)
        if (
            not isinstance(result, tuple)
            or len(result) != 2
            or isinstance(result[0], bool)
            or not isinstance(result[0], int)
            or not isinstance(result[1], (bytes, str))
        ):
            raise LLMTransportError("gateway transport returned an invalid result", **ctx)
        status, raw = result
        if len(raw) > MAX_RESPONSE_BYTES:
            raise MalformedResponseError(
                "gateway response exceeds size limit", http_status=status, **ctx
            )
        if not 200 <= status < 300:
            # Body may echo sensitive content; report status only. Redirects
            # (3xx) are errors, never followed.
            raise LLMHttpError(
                "gateway returned a non-success HTTP status",
                http_status=status,
                **ctx,
            )
        return parse_chat_response(
            raw,
            requested_model=request.model,
            run_id=request.run_id,
            mode="simulated",
            latency_ms=latency_ms,
            http_status=status,
            accept_tool_calls=bool(request.accept_tool_calls or request.tools),
        )


@dataclass(frozen=True)
class OpenAIClientConfig(object):
    """Trusted settings for the OpenAI-compatible adapter (OAR-29)."""

    endpoint: str
    api_key: str = field(repr=False)
    timeout_seconds: float = 60.0
    model_id: Optional[str] = None
    max_output_tokens: int = DEFAULT_MAX_OUTPUT_TOKENS
    context_limit_tokens: int = DEFAULT_CONTEXT_LIMIT_TOKENS
    verify_tls: bool = True
    ca_file: Optional[str] = None
    tls_security_level: Optional[int] = None
    user_agent: str = "oar-llm-client/0.1"
    # Optional provider-specific reasoning parameters only after verification.
    reasoning_params: Optional[Mapping[str, object]] = None

    def __post_init__(self) -> None:
        from oar.http import join_openai_chat_url, validate_tls_settings

        if not isinstance(self.endpoint, str) or not self.endpoint.strip():
            raise ValueError("endpoint must be a non-empty https URL")
        # Validate join early (rejects credentials/query/duplicate traps).
        object.__setattr__(
            self, "_chat_url", join_openai_chat_url(self.endpoint.strip())
        )
        if not isinstance(self.api_key, str) or not self.api_key:
            raise ValueError("api_key must be a non-empty string")
        if (
            isinstance(self.timeout_seconds, bool)
            or not isinstance(self.timeout_seconds, (int, float))
            or not math.isfinite(float(self.timeout_seconds))
            or float(self.timeout_seconds) <= 0
        ):
            raise ValueError("timeout_seconds must be a finite positive number")
        for name, value in (
            ("max_output_tokens", self.max_output_tokens),
            ("context_limit_tokens", self.context_limit_tokens),
        ):
            if (
                isinstance(value, bool)
                or not isinstance(value, int)
                or not 1 <= value <= 10000000
            ):
                raise ValueError(
                    "{0} must be a positive integer".format(name)
                )
        tls = validate_tls_settings(
            verify=self.verify_tls,
            ca_file=self.ca_file,
            security_level=self.tls_security_level,
        )
        object.__setattr__(self, "_tls", tls)
        if self.reasoning_params is not None and not isinstance(
            self.reasoning_params, Mapping
        ):
            raise ValueError("reasoning_params must be a mapping or null")

    @property
    def chat_url(self):
        return self._chat_url

    @property
    def tls(self):
        return self._tls

    def redacted_summary(self):
        # type: () -> Dict[str, object]
        return {
            "endpoint": self.endpoint,
            "chat_url_path": "/chat/completions",
            "api_key": "<redacted>",
            "timeout_seconds": self.timeout_seconds,
            "model_id": self.model_id,
            "max_output_tokens": self.max_output_tokens,
            "context_limit_tokens": self.context_limit_tokens,
            "verify_tls": self.verify_tls,
            "ca_file": self.ca_file,
            "tls_security_level": self.tls_security_level,
            "reasoning_params": (
                sorted(self.reasoning_params.keys())
                if isinstance(self.reasoning_params, Mapping)
                else None
            ),
        }


class OpenAICompatibleClient(object):
    """Single non-streaming OpenAI-compatible chat/completions adapter.

    Uses the shared urllib transport with an independent LLM SSL context.
    Does not call ``/models``. Redirects are rejected so Bearer tokens are
    never forwarded across origins. ``mode`` on responses is ``live`` for
    the transport path only — not verified gateway acceptance.
    """

    mode = "live"

    def __init__(
        self,
        config,  # type: OpenAIClientConfig
        opener=None,  # type: Optional[Any]
    ):
        # type: (...) -> None
        from oar.http import build_opener

        self._config = config
        self._opener = opener or build_opener(config.tls)
        self._secrets = (config.api_key,)

    def __repr__(self):
        # type: () -> str
        return "OpenAICompatibleClient(timeout_seconds={0!r}, verify_tls={1!r})".format(
            self._config.timeout_seconds, self._config.verify_tls
        )

    def complete(self, request):
        # type: (ChatRequest) -> ChatResponse
        from oar.http import (
            HttpError,
            HttpRedirectError,
            HttpTimeoutError,
            request_json,
        )

        ctx = {"run_id": request.run_id, "model": request.model}
        model_name = self._config.model_id or request.model
        body_obj = serialize_chat_request(
            request,
            model_name=model_name,
            default_max_tokens=self._config.max_output_tokens,
        )
        body_obj["stream"] = False
        if self._config.reasoning_params:
            # Only operator-approved keys after verification; still data.
            for key, value in self._config.reasoning_params.items():
                if key in body_obj:
                    continue
                body_obj[key] = value
        status, raw, latency_ms = self._post_chat_raw(
            body_obj,
            run_id=request.run_id,
            requested_model=request.model,
            timeout_seconds=request.timeout_seconds,
        )
        return parse_chat_response(
            raw,
            requested_model=request.model,
            run_id=request.run_id,
            mode="live",
            latency_ms=latency_ms,
            http_status=status,
            accept_tool_calls=bool(request.accept_tool_calls or request.tools),
        )

    def post_chat_json(
        self, body_obj, run_id="", requested_model="", timeout_seconds=None
    ):
        # type: (Mapping[str, object], str, str, Optional[float]) -> Tuple[int, Mapping[str, object], int]
        """POST a non-streaming chat body and return parsed JSON.

        Used by the opt-in capability probe (#30). Does not apply the
        review success policy (``finish_reason=stop`` and non-empty
        content). Never streams. Never retries. Never calls ``/models``.
        """
        if not isinstance(body_obj, Mapping):
            raise ValueError("chat body must be a mapping")
        payload = dict(body_obj)
        payload["stream"] = False
        if "model" not in payload or not payload.get("model"):
            payload["model"] = self._config.model_id or requested_model
        if self._config.reasoning_params:
            for key, value in self._config.reasoning_params.items():
                if key in payload:
                    continue
                payload[key] = value
        status, raw, latency_ms = self._post_chat_raw(
            body_obj=payload,
            run_id=run_id,
            requested_model=requested_model or str(payload.get("model") or ""),
            timeout_seconds=timeout_seconds,
        )
        ctx = {
            "run_id": run_id,
            "model": requested_model,
            "http_status": status,
        }
        if len(raw) > MAX_RESPONSE_BYTES:
            raise MalformedResponseError(
                "gateway response exceeds size limit", **ctx
            )
        try:
            parsed = json.loads(raw)
        except (ValueError, UnicodeDecodeError, RecursionError) as exc:
            raise MalformedResponseError(
                "gateway response is not valid JSON", **ctx
            ) from exc
        if not isinstance(parsed, Mapping):
            raise MalformedResponseError(
                "gateway response is not a JSON object", **ctx
            )
        return status, parsed, latency_ms

    def _post_chat_raw(
        self, body_obj, run_id="", requested_model="", timeout_seconds=None
    ):
        # type: (Mapping[str, object], str, str, Optional[float]) -> Tuple[int, bytes, int]
        """Single non-streaming POST; returns status, raw body, latency."""
        from oar.http import (
            HttpError,
            HttpRedirectError,
            HttpTimeoutError,
            request_json,
        )

        ctx = {"run_id": run_id, "model": requested_model}
        headers = {
            "Accept": "application/json",
            "Content-Type": "application/json",
            "User-Agent": self._config.user_agent,
            "Authorization": "Bearer {0}".format(self._config.api_key),
        }
        started = time.monotonic()
        configured_timeout = float(self._config.timeout_seconds)
        if timeout_seconds is not None:
            if (
                isinstance(timeout_seconds, bool)
                or not isinstance(timeout_seconds, (int, float))
                or not math.isfinite(float(timeout_seconds))
                or float(timeout_seconds) <= 0
            ):
                raise ValueError("timeout_seconds must be a finite positive number")
            configured_timeout = min(configured_timeout, float(timeout_seconds))

        def _timeout_kwargs(exc):
            # type: (BaseException) -> Dict[str, object]
            from oar.http import classify_timeout_kind

            elapsed_ms = int((time.monotonic() - started) * 1000)
            kind = getattr(exc, "timeout_kind", None)
            if not isinstance(kind, str) or not kind:
                kind = classify_timeout_kind(exc)
            timeout_s = getattr(exc, "timeout_s", None)
            if timeout_s is None:
                timeout_s = configured_timeout
            elapsed = getattr(exc, "elapsed_ms", None)
            if (
                elapsed is None
                or isinstance(elapsed, bool)
                or not isinstance(elapsed, int)
            ):
                elapsed = elapsed_ms
            return {
                "timeout_seconds": float(timeout_s),
                "elapsed_ms": int(elapsed),
                "timeout_kind": kind,
                "retries": 0,
            }

        try:
            # Raw bytes: let parse_chat_response own JSON/malformed handling
            # so a 200 with bad JSON is MalformedResponseError, not HTTP.
            # Preserve the actual HTTP status from the shared transport.
            # Single attempt only — no automatic retries on timeout/transport.
            result = request_json(
                "POST",
                self._config.chat_url,
                self._opener,
                headers=headers,
                body=body_obj,
                timeout_s=configured_timeout,
                max_response_bytes=MAX_RESPONSE_BYTES,
                expect_json=False,
                stage="llm.transport",
            )
            status = int(result.status)
            raw = result.body
        except HttpTimeoutError as exc:
            raise LLMTimeoutError(
                "gateway request timed out", **dict(ctx, **_timeout_kwargs(exc))
            ) from exc
        except HttpRedirectError as exc:
            raise LLMHttpError(
                "gateway returned a non-success HTTP status",
                http_status=exc.http_status,
                **ctx,
            ) from exc
        except HttpError as exc:
            if exc.http_status is not None:
                raise LLMHttpError(
                    "gateway returned a non-success HTTP status",
                    http_status=exc.http_status,
                    **ctx,
                ) from exc
            if _is_timeout(exc) or (
                getattr(exc, "__cause__", None) is not None
                and _is_timeout(exc.__cause__)
            ):
                raise LLMTimeoutError(
                    "gateway request timed out",
                    **dict(ctx, **_timeout_kwargs(exc)),
                ) from exc
            raise LLMTransportError("gateway transport failed", **ctx) from exc
        except Exception as exc:
            if _is_timeout(exc):
                raise LLMTimeoutError(
                    "gateway request timed out",
                    **dict(ctx, **_timeout_kwargs(exc)),
                ) from exc
            if isinstance(exc, http.client.HTTPException):
                raise LLMTransportError(
                    "gateway HTTP transport failed", **ctx
                ) from exc
            raise LLMTransportError("gateway transport failed", **ctx) from exc
        latency_ms = int((time.monotonic() - started) * 1000)
        return status, raw, latency_ms


# Doctor live/synthetic probe budget: bounded, model-aware, one request.
# Does not change review-engine max_tokens policy.
DOCTOR_PROBE_MAX_TOKENS_CAP = 2048


def resolve_doctor_probe_max_tokens(
    configured_max_output_tokens=None,  # type: Optional[int]
    client=None,  # type: Optional[Any]
):
    # type: (...) -> int
    """Return ``min(2048, configured max_output_tokens)`` for doctor only.

    Prefer an explicit configured cap, then the client's
    ``OpenAIClientConfig.max_output_tokens``, else the adapter default.
    Review budgets are unchanged.
    """
    configured = configured_max_output_tokens
    if configured is None and client is not None:
        cfg = getattr(client, "_config", None)
        if cfg is not None:
            value = getattr(cfg, "max_output_tokens", None)
            if (
                isinstance(value, int)
                and not isinstance(value, bool)
                and value > 0
            ):
                configured = value
    if configured is None:
        configured = DEFAULT_MAX_OUTPUT_TOKENS
    if (
        isinstance(configured, bool)
        or not isinstance(configured, int)
        or configured <= 0
    ):
        raise ValueError("configured max_output_tokens must be a positive int")
    return min(DOCTOR_PROBE_MAX_TOKENS_CAP, configured)


@dataclass(frozen=True)
class DoctorReport:
    mode: str  # "mock", "simulated", "live" or "unverified"
    ok: bool
    detail: str
    actual_model: str = ""
    finish_reason: str = ""
    request_id: str = ""
    usage: Usage = field(default_factory=Usage)
    request_max_tokens: Optional[int] = None
    http_status: Optional[int] = None
    latency_ms: Optional[int] = None
    reasoning_present: bool = False
    trusted_diagnostic: str = ""
    # Known secrets for render/detail paths (never printed; redact-only).
    _secrets: Tuple[str, ...] = field(default=(), repr=False, compare=False)

    def render(self) -> str:
        from oar.diagnostics import public_identifier, safe_message

        secrets = self._secrets
        lines = [
            "llm doctor: mode={0} ok={1}".format(
                self.mode, str(self.ok).lower()
            ),
            "detail: {0}".format(
                safe_message(self.detail, secrets_list=secrets, limit=240)
            ),
        ]
        if self.request_max_tokens is not None:
            lines.append(
                "request_max_tokens: {0}".format(self.request_max_tokens)
            )
        if self.actual_model:
            lines.append(
                "actual_model: {0}".format(
                    public_identifier(
                        self.actual_model, secrets_list=secrets
                    )
                )
            )
        if self.finish_reason:
            lines.append(
                "finish_reason: {0}".format(
                    public_identifier(
                        self.finish_reason, secrets_list=secrets
                    )
                )
            )
        if self.request_id:
            lines.append(
                "request_id: {0}".format(
                    public_identifier(
                        self.request_id, secrets_list=secrets
                    )
                )
            )
        if self.http_status is not None:
            lines.append("http_status: {0}".format(self.http_status))
        if self.latency_ms is not None:
            lines.append("latency_ms: {0}".format(self.latency_ms))
        if self.usage.total_tokens is not None:
            lines.append(
                "usage_total_tokens: {0}".format(self.usage.total_tokens)
            )
            if self.usage.prompt_tokens is not None:
                lines.append(
                    "usage_prompt_tokens: {0}".format(self.usage.prompt_tokens)
                )
            if self.usage.completion_tokens is not None:
                lines.append(
                    "usage_completion_tokens: {0}".format(
                        self.usage.completion_tokens
                    )
                )
        elif self.mode == "live":
            lines.append("usage_total_tokens: unavailable")
        lines.append(
            "reasoning_present: {0}".format(
                "true" if self.reasoning_present else "false"
            )
        )
        # trusted_diagnostic is for local operator tooling / check detail;
        # keep it off the default public render to avoid raw exception text.
        if self.mode in ("mock", "simulated"):
            lines.append(
                "note: {0} evidence only; no gateway was contacted".format(
                    self.mode
                )
            )
        elif self.mode == "live":
            lines.append(
                "note: live probe transport success is not full gateway "
                "contract acceptance (consumes tokens); enterprise limits "
                "and schemas remain unverified (#13)"
            )
        return "\n".join(lines)


def format_llm_diagnostic(
    exc,  # type: BaseException
    client=None,  # type: Optional[Any]
    secrets_list=None,  # type: Optional[Sequence[str]]
    prompts=None,  # type: Optional[Sequence[str]]
    debug=False,  # type: bool
):
    # type: (...) -> str
    """Trusted local LLM transport/parse diagnostic (redacted)."""
    from oar.diagnostics import (
        expand_credential_secrets,
        format_cause_chain,
        format_cause_summary,
        public_identifier,
        redact_known,
        trusted_text,
    )

    api_key = ""
    cfg = getattr(client, "_config", None) if client is not None else None
    if cfg is not None:
        key = getattr(cfg, "api_key", None)
        if isinstance(key, str) and key:
            api_key = key
    secrets_t = expand_credential_secrets(
        secrets_list=secrets_list, api_key=api_key
    )
    lines = []  # type: List[str]
    if isinstance(exc, LLMError):
        lines.append(
            "llm_error: {0} stage={1}".format(
                type(exc).__name__, exc.stage
            )
        )
        # LLMError messages are caller-supplied; public/trusted doctor
        # output uses diagnostic() fields only — never raw str(exc).
        lines.append(
            "diagnostic: {0}".format(
                exc.diagnostic(secrets_list=secrets_t)
            )
        )
        if exc.http_status is not None:
            lines.append("http_status: {0}".format(exc.http_status))
        if exc.finish_reason:
            lines.append(
                "finish_reason: {0}".format(
                    public_identifier(
                        exc.finish_reason, secrets_list=secrets_t
                    )
                )
            )
        if exc.actual_model:
            lines.append(
                "actual_model: {0}".format(
                    public_identifier(
                        exc.actual_model, secrets_list=secrets_t
                    )
                )
            )
        if exc.request_id:
            lines.append(
                "request_id: {0}".format(
                    public_identifier(
                        exc.request_id, secrets_list=secrets_t
                    )
                )
            )
        if getattr(exc, "timeout_seconds", None) is not None:
            lines.append(
                "timeout_seconds: {0}".format(exc.timeout_seconds)
            )
        if getattr(exc, "elapsed_ms", None) is not None:
            lines.append("elapsed_ms: {0}".format(exc.elapsed_ms))
        if getattr(exc, "timeout_kind", None):
            lines.append("timeout_kind: {0}".format(exc.timeout_kind))
        if getattr(exc, "retries", None) is not None:
            lines.append("retries: {0}".format(exc.retries))
    else:
        lines.append(
            "error: {0}".format(
                trusted_text(
                    "{0}: {1}".format(type(exc).__name__, exc),
                    secrets_list=secrets_t,
                )
            )
        )
    if cfg is not None:
        endpoint = getattr(cfg, "endpoint", None) or getattr(cfg, "chat_url", None)
        if endpoint:
            lines.append(
                "endpoint: {0}".format(
                    redact_known(str(endpoint), secrets_list=secrets_t)
                )
            )
        lines.append("method: POST")
        cfg_timeout = getattr(cfg, "timeout_seconds", None)
        if cfg_timeout is not None and getattr(
            exc, "timeout_seconds", None
        ) is None:
            lines.append("timeout_seconds: {0}".format(cfg_timeout))
        verify = getattr(cfg, "verify_tls", None)
        ca_file = getattr(cfg, "ca_file", None)
        level = getattr(cfg, "tls_security_level", None)
        tls_bits = []
        if verify is not None:
            tls_bits.append("verify={0}".format(verify))
        if ca_file:
            tls_bits.append("ca_file={0}".format(ca_file))
        if level is not None:
            tls_bits.append("security_level={0}".format(level))
        if tls_bits:
            lines.append("tls: {0}".format(" ".join(tls_bits)))
    cause = getattr(exc, "__cause__", None)
    summary = format_cause_summary(
        cause, secrets_list=secrets_t, prompts=prompts
    )
    if summary:
        lines.append("cause: {0}".format(summary))
    if debug:
        chain = format_cause_chain(
            exc, secrets_list=secrets_t, prompts=prompts
        )
        if chain:
            lines.append("traceback:")
            lines.append(chain)
    return redact_known(
        "\n".join(lines), secrets_list=secrets_t, prompts=prompts
    )


def doctor_probe(
    client,  # type: LLMClient
    model="qwen",  # type: str
    run_id="doctor",  # type: str
    max_output_tokens=None,  # type: Optional[int]
    debug=False,  # type: bool
):
    # type: (...) -> DoctorReport
    """Send one synthetic ping and report mock/simulated vs live honestly.

    Uses a bounded model-aware ``max_tokens`` budget (never the hardcoded
    16-token probe). One request only; length failures stay failed
    (no retry/fallback). Review budgets are not modified.
    """
    from oar.diagnostics import expand_credential_secrets

    effective_max = resolve_doctor_probe_max_tokens(
        max_output_tokens, client=client
    )
    # Client credential context before any diagnostic formatting/truncation.
    api_key = ""
    cfg = getattr(client, "_config", None)
    if cfg is not None:
        key = getattr(cfg, "api_key", None)
        if isinstance(key, str) and key:
            api_key = key
    secrets = expand_credential_secrets(api_key=api_key)
    request = ChatRequest(
        model=model,
        messages=(Message("user", "Reply with the single word: ok"),),
        run_id=run_id,
        max_tokens=effective_max,
    )
    try:
        response = client.complete(request)
    except GatewayNotVerifiedError as exc:
        return DoctorReport(
            mode="unverified",
            ok=False,
            detail="gateway protocol is not verified [{0}]".format(
                exc.diagnostic(secrets_list=secrets)
            ),
            request_max_tokens=effective_max,
            trusted_diagnostic=format_llm_diagnostic(
                exc, client=client, secrets_list=secrets, debug=debug
            ),
            _secrets=secrets,
        )
    except LLMError as exc:
        # Public summary only; exact IDs stay on the error object and the
        # chained cause remains available to trusted local diagnostics.
        # Redact known secrets before display escape/truncation in detail.
        return DoctorReport(
            mode=getattr(client, "mode", "simulated"),
            ok=False,
            detail="probe failed [{0}]".format(
                exc.diagnostic(secrets_list=secrets)
            ),
            request_id=exc.request_id,
            actual_model=exc.actual_model,
            finish_reason=exc.finish_reason,
            http_status=exc.http_status,
            request_max_tokens=effective_max,
            trusted_diagnostic=format_llm_diagnostic(
                exc, client=client, secrets_list=secrets, debug=debug
            ),
            _secrets=secrets,
        )
    return DoctorReport(
        mode=response.mode,
        ok=True,
        detail="synthetic ping completed",
        actual_model=response.actual_model,
        finish_reason=response.finish_reason,
        request_id=response.request_id,
        usage=response.usage,
        request_max_tokens=effective_max,
        latency_ms=response.latency_ms,
        http_status=200 if response.mode == "live" else None,
        reasoning_present=bool(
            isinstance(response.reasoning, str) and response.reasoning.strip()
        ),
        _secrets=secrets,
    )


def build_openai_client(
    model,  # type: Any
    tls,  # type: Any
    environ=None,  # type: Optional[Mapping[str, str]]
    opener=None,  # type: Optional[Any]
    timeout_seconds=None,  # type: Optional[float]
):
    # type: (...) -> OpenAICompatibleClient
    """Build a live-transport client from trusted model + TLS settings.

    Credentials are read from the named environment variable. Insecure TLS
    settings emit stderr warnings. Never accepts PR content as configuration.
    Optional ``timeout_seconds`` overrides the model timeout for a bounded
    probe run; it does not mutate trusted configuration.
    """
    import os
    import sys

    from oar.config import ConfigError

    env = os.environ if environ is None else environ
    if not model.endpoint:
        raise ConfigError(
            "model {0!r} has no endpoint configured for live transport".format(
                model.alias
            )
        )
    api_key = model.secret_from_env(env)
    if not api_key:
        raise ConfigError(
            "model {0!r} has no api_key_env for live transport".format(
                model.alias
            )
        )
    llm_tls = tls.llm_settings()
    for warning in llm_tls.warning_messages("llm"):
        sys.stderr.write("WARNING: {0}\n".format(warning))
    max_out = model.max_output_tokens if model.max_output_tokens else 16000
    context = (
        model.context_limit_tokens if model.context_limit_tokens else 131072
    )
    cfg = OpenAIClientConfig(
        endpoint=model.endpoint,
        api_key=api_key,
        timeout_seconds=(
            float(model.timeout_seconds)
            if timeout_seconds is None
            else float(timeout_seconds)
        ),
        model_id=model.model_id,
        max_output_tokens=max_out,
        context_limit_tokens=context,
        verify_tls=llm_tls.verify,
        ca_file=llm_tls.ca_file,
        tls_security_level=llm_tls.security_level,
    )
    return OpenAICompatibleClient(cfg, opener=opener)
