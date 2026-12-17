"""LLM gateway adapter interface and mock client (OAR-03).

Model-independent request/response interface (ADR-004, ADR-018). The mock
client is deterministic and synthetic. There is deliberately **no real
network transport** in this module: the enterprise gateway protocol, model
IDs and context limits are unverified, so a caller-supplied boolean must not
be able to enable live calls or label simulated evidence as live. The
OpenAI-compatible-shaped parser is exercised only through an injected
simulated transport (``mode="simulated"``); genuine live mode stays
unavailable until internal probes verify the contract and a real adapter
is added in a follow-up change.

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
never accepted, stored or reported here.
"""

from __future__ import annotations

import hashlib
import http.client
import json
import math
import re
import time
import urllib.error
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Protocol

# Configurable aliases (architecture: Models and profiles). Actual gateway
# model IDs behind these aliases are unknown until internal probes run.
MODEL_ALIASES = ("qwen", "deepseek")

# Hard bound on a gateway payload; anything larger is rejected, never
# silently truncated (ADR-006).
MAX_RESPONSE_BYTES = 1_000_000

# Success/metadata policy: only an explicit normal stop with complete
# attribution metadata is a success. Every other finish reason (length,
# content_filter, tool_calls, unknown values) is an error, and missing
# actual model / request ID / usage is rejected rather than fabricated.
SUCCESS_FINISH_REASONS = frozenset({"stop"})

# Modes a response may carry today. "live" is intentionally absent: no
# genuine live transport exists yet, so nothing may claim it.
RESPONSE_MODES = frozenset({"mock", "simulated"})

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
class Message:
    role: str
    # Prompt content must never appear in reprs/logs.
    content: str = field(repr=False)

    def __post_init__(self) -> None:
        if not isinstance(self.role, str) or not self.role.strip():
            raise ValueError("message role must not be empty")
        if not isinstance(self.content, str):
            raise ValueError("message content must be a string")


@dataclass(frozen=True)
class ChatRequest:
    """One completion request. ``model`` is an alias or gateway model ID."""

    model: str
    messages: tuple[Message, ...] = field(repr=False)
    run_id: str = ""
    max_tokens: int | None = None
    temperature: float | None = None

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


@dataclass(frozen=True)
class Usage:
    prompt_tokens: int | None = None
    completion_tokens: int | None = None
    total_tokens: int | None = None


@dataclass(frozen=True)
class ChatResponse:
    # Response content must never appear in reprs/logs.
    content: str = field(repr=False)
    requested_model: str = ""
    actual_model: str = ""
    finish_reason: str = ""
    usage: Usage = field(default_factory=Usage)
    request_id: str = ""
    latency_ms: int | None = None
    # "mock" or "simulated" only; "live" cannot be claimed yet.
    mode: str = "simulated"

    def __post_init__(self) -> None:
        if self.mode not in RESPONSE_MODES:
            raise ValueError(f"unsupported response mode: {self.mode!r}")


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
        http_status: int | None = None,
    ) -> None:
        super().__init__(message)
        self.run_id = run_id if isinstance(run_id, str) else ""
        self.model = model if isinstance(model, str) else ""
        self.actual_model = actual_model if isinstance(actual_model, str) else ""
        self.request_id = request_id if isinstance(request_id, str) else ""
        self.finish_reason = finish_reason if isinstance(finish_reason, str) else ""
        self.http_status = http_status

    def diagnostic(self) -> str:
        parts = [f"stage={self.stage}", f"error={type(self).__name__}"]
        for name in ("run_id", "model", "actual_model", "request_id", "finish_reason"):
            value = _display_identifier(getattr(self, name))
            if value:
                parts.append(f"{name}={value}")
        if self.http_status is not None:
            parts.append(f"http_status={self.http_status}")
        return " ".join(parts)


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
        error: LLMError | None = None,
    ) -> None:
        self._content = content
        self._finish_reason = finish_reason
        self._error = error
        self.requests: list[ChatRequest] = []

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
        )


def _required_usage(usage_raw: object, ctx: Mapping[str, object]) -> Usage:
    if not isinstance(usage_raw, Mapping):
        raise MalformedResponseError("gateway response has no usage metadata", **ctx)
    values: dict[str, int] = {}
    for name in ("prompt_tokens", "completion_tokens", "total_tokens"):
        value = usage_raw.get(name)
        if isinstance(value, bool) or not isinstance(value, int) or value < 0:
            raise MalformedResponseError(
                "gateway usage metadata is incomplete or invalid", **ctx
            )
        values[name] = value
    return Usage(**values)


def parse_chat_response(
    payload: bytes | str | Mapping[str, object],
    *,
    requested_model: str,
    run_id: str = "",
    mode: str = "simulated",
    latency_ms: int | None = None,
    http_status: int | None = None,
) -> ChatResponse:
    """Parse an OpenAI-compatible-shaped chat completion payload.

    This shape is an unverified assumption for the enterprise gateway; see
    docs/llm-gateway.md. Success requires finish_reason ``stop``, a
    non-empty actual model, a request ID and complete non-negative usage;
    malformed, empty, truncated or otherwise unfinished results raise
    instead of being treated as success (ADR-006). Attribution metadata is
    never fabricated from the request.
    """
    if mode not in RESPONSE_MODES:
        raise ValueError(f"unsupported response mode: {mode!r}")
    if latency_ms is not None and (
        isinstance(latency_ms, bool) or not isinstance(latency_ms, int) or latency_ms < 0
    ):
        raise ValueError("latency_ms must be a non-negative integer")
    ctx: dict[str, object] = {
        "run_id": run_id,
        "model": requested_model,
        "http_status": http_status,
    }
    if isinstance(payload, (bytes, str)):
        if len(payload) > MAX_RESPONSE_BYTES:
            raise MalformedResponseError("gateway response exceeds size limit", **ctx)
        try:
            payload = json.loads(payload)
        except (ValueError, UnicodeDecodeError, RecursionError) as exc:
            # Fixed public message (parser detail can quote payload content);
            # chain the cause for trusted local diagnostics.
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
    if finish_reason not in SUCCESS_FINISH_REASONS:
        raise UnexpectedFinishReasonError(
            "gateway response did not finish normally", **ctx
        )
    message = choice.get("message")
    content = message.get("content") if isinstance(message, Mapping) else None
    if not isinstance(content, str):
        raise MalformedResponseError("gateway choice has no message content", **ctx)
    if not content.strip():
        raise EmptyResponseError("gateway response content is empty", **ctx)
    usage = _required_usage(payload.get("usage"), ctx)
    return ChatResponse(
        content=content,
        requested_model=requested_model,
        actual_model=actual_model,
        finish_reason=finish_reason,
        usage=usage,
        request_id=request_id,
        latency_ms=latency_ms,
        mode=mode,
    )


# Simulated transport seam for tests: (request body, timeout) -> (status,
# response body). It receives no URL, headers or credentials, and there is
# no real network implementation in this module.
SimulatedTransport = Callable[[bytes, float], tuple[int, bytes]]


def _is_timeout(exc: BaseException) -> bool:
    if isinstance(exc, TimeoutError):  # includes socket.timeout
        return True
    if isinstance(exc, urllib.error.URLError):
        return isinstance(exc.reason, TimeoutError) or "timed out" in str(
            exc.reason
        ).lower()
    return False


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
        body_obj: dict[str, object] = {
            "model": request.model,
            "messages": [{"role": m.role, "content": m.content} for m in request.messages],
        }
        if request.max_tokens is not None:
            body_obj["max_tokens"] = request.max_tokens
        if request.temperature is not None:
            body_obj["temperature"] = request.temperature
        started = time.monotonic()
        try:
            result = self._transport(
                json.dumps(body_obj).encode(), self._timeout
            )
        except Exception as exc:
            # Normalize to a fixed public message (never echo raw exception
            # text there) but chain the original as __cause__ so trusted
            # local diagnostics keep the cause and stack.
            if _is_timeout(exc):
                raise LLMTimeoutError("gateway request timed out", **ctx) from exc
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
        )


@dataclass(frozen=True)
class DoctorReport:
    mode: str  # "mock", "simulated" or "unverified"
    ok: bool
    detail: str
    actual_model: str = ""
    finish_reason: str = ""
    request_id: str = ""
    usage: Usage = field(default_factory=Usage)

    def render(self) -> str:
        lines = [
            f"llm doctor: mode={self.mode} ok={str(self.ok).lower()}",
            f"detail: {self.detail}",
        ]
        if self.actual_model:
            lines.append(f"actual_model: {_display_identifier(self.actual_model)}")
        if self.finish_reason:
            lines.append(f"finish_reason: {_display_identifier(self.finish_reason)}")
        if self.request_id:
            lines.append(f"request_id: {_display_identifier(self.request_id)}")
        if self.usage.total_tokens is not None:
            lines.append(f"usage_total_tokens: {self.usage.total_tokens}")
        if self.mode in ("mock", "simulated"):
            lines.append(
                f"note: {self.mode} evidence only; no gateway was contacted"
            )
        return "\n".join(lines)


def doctor_probe(client: LLMClient, *, model: str = "qwen", run_id: str = "doctor") -> DoctorReport:
    """Send one synthetic ping and report mock/simulated vs live honestly."""
    request = ChatRequest(
        model=model,
        messages=(Message("user", "Reply with the single word: ok"),),
        run_id=run_id,
        max_tokens=16,
    )
    try:
        response = client.complete(request)
    except GatewayNotVerifiedError as exc:
        return DoctorReport(
            mode="unverified",
            ok=False,
            detail=f"gateway protocol is not verified [{exc.diagnostic()}]",
        )
    except LLMError as exc:
        # Public summary only; exact IDs stay on the error object and the
        # chained cause remains available to trusted local diagnostics.
        return DoctorReport(
            mode=getattr(client, "mode", "simulated"),
            ok=False,
            detail=f"probe failed [{exc.diagnostic()}]",
            request_id=exc.request_id,
        )
    return DoctorReport(
        mode=response.mode,
        ok=True,
        detail="synthetic ping completed",
        actual_model=response.actual_model,
        finish_reason=response.finish_reason,
        request_id=response.request_id,
        usage=response.usage,
    )
