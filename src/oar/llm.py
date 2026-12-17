"""LLM gateway adapter interface and mock client (OAR-03).

Model-independent request/response interface (ADR-004, ADR-018). The mock
client is deterministic and synthetic. A live adapter exists only behind an
explicit ``verified`` gate: the enterprise gateway protocol, model IDs and
context limits are unverified, so nothing here claims a verified contract
and no network call is made unless a caller both supplies an endpoint and
asserts the protocol was verified by internal probes.

Diagnostics first (ADR-008): errors preserve stage, run ID, requested
model, gateway request ID and HTTP status where available. Credentials are
never included in errors, reprs or reports.
"""

from __future__ import annotations

import hashlib
import json
import time
import urllib.error
import urllib.request
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Protocol

# Configurable aliases (architecture: Models and profiles). Actual gateway
# model IDs behind these aliases are unknown until internal probes run.
MODEL_ALIASES = ("qwen", "deepseek")


@dataclass(frozen=True)
class Message:
    role: str
    content: str


@dataclass(frozen=True)
class ChatRequest:
    """One completion request. ``model`` is an alias or gateway model ID."""

    model: str
    messages: tuple[Message, ...]
    run_id: str = ""
    max_tokens: int | None = None
    temperature: float | None = None

    def __post_init__(self) -> None:
        if not self.model.strip():
            raise ValueError("model must not be empty")
        if not self.messages:
            raise ValueError("messages must not be empty")
        if self.max_tokens is not None and self.max_tokens <= 0:
            raise ValueError("max_tokens must be positive")


@dataclass(frozen=True)
class Usage:
    prompt_tokens: int | None = None
    completion_tokens: int | None = None
    total_tokens: int | None = None


@dataclass(frozen=True)
class ChatResponse:
    content: str
    requested_model: str
    actual_model: str
    finish_reason: str
    usage: Usage = field(default_factory=Usage)
    request_id: str = ""
    latency_ms: int | None = None
    # "mock" or "live": mock evidence must never pass as live evidence.
    mode: str = "live"


class LLMError(Exception):
    """Base error carrying diagnostic context, never credentials."""

    stage = "llm"

    def __init__(
        self,
        message: str,
        *,
        run_id: str = "",
        model: str = "",
        request_id: str = "",
        http_status: int | None = None,
    ) -> None:
        super().__init__(message)
        self.run_id = run_id
        self.model = model
        self.request_id = request_id
        self.http_status = http_status

    def diagnostic(self) -> str:
        parts = [f"stage={self.stage}", f"error={type(self).__name__}"]
        if self.run_id:
            parts.append(f"run_id={self.run_id}")
        if self.model:
            parts.append(f"model={self.model}")
        if self.request_id:
            parts.append(f"request_id={self.request_id}")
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
        if self._finish_reason == "length":
            raise TruncatedResponseError(
                "mock response truncated (finish_reason=length)",
                run_id=request.run_id,
                model=request.model,
            )
        if not self._content.strip():
            raise EmptyResponseError(
                "mock response content is empty",
                run_id=request.run_id,
                model=request.model,
            )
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


def _as_int(value: object) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) else None


def parse_chat_response(
    payload: bytes | str | Mapping[str, object],
    *,
    requested_model: str,
    run_id: str = "",
    mode: str = "live",
    latency_ms: int | None = None,
) -> ChatResponse:
    """Parse an OpenAI-compatible-shaped chat completion payload.

    This shape is an unverified assumption for the enterprise gateway; see
    docs/llm-gateway.md. Malformed, empty and truncated results raise
    instead of being treated as success (ADR-006).
    """
    ctx = {"run_id": run_id, "model": requested_model}
    if isinstance(payload, (bytes, str)):
        try:
            payload = json.loads(payload)
        except (ValueError, UnicodeDecodeError) as exc:
            raise MalformedResponseError(
                f"gateway response is not valid JSON: {exc}", **ctx
            ) from exc
    if not isinstance(payload, Mapping):
        raise MalformedResponseError("gateway response is not a JSON object", **ctx)
    request_id = payload.get("id") if isinstance(payload.get("id"), str) else ""
    ctx["request_id"] = request_id
    choices = payload.get("choices")
    if not isinstance(choices, Sequence) or isinstance(choices, (str, bytes)) or not choices:
        raise MalformedResponseError("gateway response has no choices", **ctx)
    choice = choices[0]
    if not isinstance(choice, Mapping):
        raise MalformedResponseError("gateway choice is not an object", **ctx)
    finish_reason = choice.get("finish_reason")
    if not isinstance(finish_reason, str) or not finish_reason:
        raise MalformedResponseError("gateway choice has no finish_reason", **ctx)
    message = choice.get("message")
    content = message.get("content") if isinstance(message, Mapping) else None
    if not isinstance(content, str):
        raise MalformedResponseError("gateway choice has no message content", **ctx)
    if finish_reason == "length":
        raise TruncatedResponseError(
            "gateway response truncated (finish_reason=length)", **ctx
        )
    if not content.strip():
        raise EmptyResponseError("gateway response content is empty", **ctx)
    usage_raw = payload.get("usage")
    usage = Usage()
    if isinstance(usage_raw, Mapping):
        usage = Usage(
            prompt_tokens=_as_int(usage_raw.get("prompt_tokens")),
            completion_tokens=_as_int(usage_raw.get("completion_tokens")),
            total_tokens=_as_int(usage_raw.get("total_tokens")),
        )
    actual_model = payload.get("model")
    return ChatResponse(
        content=content,
        requested_model=requested_model,
        actual_model=actual_model if isinstance(actual_model, str) and actual_model else requested_model,
        finish_reason=finish_reason,
        usage=usage,
        request_id=request_id,
        latency_ms=latency_ms,
        mode=mode,
    )


# Transport seam for tests: (url, headers, body, timeout) -> (status, body).
Opener = Callable[[str, Mapping[str, str], bytes, float], tuple[int, bytes]]


def _urllib_opener(url: str, headers: Mapping[str, str], body: bytes, timeout: float) -> tuple[int, bytes]:
    request = urllib.request.Request(url, data=body, headers=dict(headers), method="POST")
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            return response.status, response.read()
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read()


class OpenAICompatibleClient:
    """Live adapter, gated on protocol verification.

    ``verified`` must only be set after internal probes confirm the gateway
    protocol, model IDs and limits. Without it, every call fails closed
    with GatewayNotVerifiedError and no network traffic occurs.
    """

    mode = "live"

    def __init__(
        self,
        *,
        endpoint: str,
        api_key: str = "",
        timeout_seconds: float = 60.0,
        verified: bool = False,
        opener: Opener | None = None,
    ) -> None:
        self._endpoint = endpoint
        self._api_key = api_key
        self._timeout = timeout_seconds
        self._verified = verified
        self._opener = opener or _urllib_opener

    def __repr__(self) -> str:  # never leak the credential
        return f"OpenAICompatibleClient(endpoint={self._endpoint!r}, verified={self._verified})"

    def complete(self, request: ChatRequest) -> ChatResponse:
        ctx = {"run_id": request.run_id, "model": request.model}
        if not self._verified:
            raise GatewayNotVerifiedError(
                "gateway protocol is not verified; live adapter is disabled", **ctx
            )
        body_obj: dict[str, object] = {
            "model": request.model,
            "messages": [{"role": m.role, "content": m.content} for m in request.messages],
        }
        if request.max_tokens is not None:
            body_obj["max_tokens"] = request.max_tokens
        if request.temperature is not None:
            body_obj["temperature"] = request.temperature
        headers = {"Content-Type": "application/json"}
        if self._api_key:
            headers["Authorization"] = f"Bearer {self._api_key}"
        started = time.monotonic()
        try:
            status, raw = self._opener(
                self._endpoint, headers, json.dumps(body_obj).encode(), self._timeout
            )
        except TimeoutError as exc:
            raise LLMTimeoutError(
                f"gateway request timed out after {self._timeout}s", **ctx
            ) from exc
        except OSError as exc:  # URLError is an OSError subclass
            raise LLMTransportError(f"gateway transport failed: {exc}", **ctx) from exc
        latency_ms = int((time.monotonic() - started) * 1000)
        if status >= 400:
            # Body may echo sensitive content; report status only.
            raise LLMHttpError(
                f"gateway returned HTTP {status}", http_status=status, **ctx
            )
        return parse_chat_response(
            raw,
            requested_model=request.model,
            run_id=request.run_id,
            mode="live",
            latency_ms=latency_ms,
        )


@dataclass(frozen=True)
class DoctorReport:
    mode: str  # "mock", "live" or "unverified"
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
            lines.append(f"actual_model: {self.actual_model}")
        if self.finish_reason:
            lines.append(f"finish_reason: {self.finish_reason}")
        if self.request_id:
            lines.append(f"request_id: {self.request_id}")
        if self.usage.total_tokens is not None:
            lines.append(f"usage_total_tokens: {self.usage.total_tokens}")
        if self.mode == "mock":
            lines.append("note: mock evidence only; no gateway was contacted")
        return "\n".join(lines)


def doctor_probe(client: LLMClient, *, model: str = "qwen", run_id: str = "doctor") -> DoctorReport:
    """Send one synthetic ping and report mock vs live honestly."""
    request = ChatRequest(
        model=model,
        messages=(Message("user", "Reply with the single word: ok"),),
        run_id=run_id,
        max_tokens=16,
    )
    try:
        response = client.complete(request)
    except GatewayNotVerifiedError as exc:
        return DoctorReport(mode="unverified", ok=False, detail=str(exc))
    except LLMError as exc:
        return DoctorReport(
            mode=getattr(client, "mode", "live"),
            ok=False,
            detail=f"{exc} [{exc.diagnostic()}]",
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
