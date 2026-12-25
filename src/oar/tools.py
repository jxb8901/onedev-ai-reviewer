"""Bounded read-only tool calling controller (#54).

Single-process stdlib controller shared by later skill tools (#55) and
V0.3 source tools. Reuses the existing LLM adapter and adaptive budget.
Native ``tools`` / ``tool_calls`` / ``tool`` messages and the explicit
JSON fallback are separate protocols: the controller never switches
silently.

Default review stays single-shot with protocol ``none``. Native and
JSON review protocols run only when trusted configuration selects one
explicitly. Live json/native still requires verified per-alias #30
evidence. The controller never switches protocols. Skill tools
(``get_skill`` / ``get_reference``) register on this shared registry.
This module does not run a shell, open arbitrary files or network
destinations, write, or load an agent framework.

Diagnostics keep tool names, safe call IDs, counters and budget numbers.
Raw prompts, tool arguments, tool results, reasoning and credentials are
not logged or persisted.
"""

from __future__ import print_function

import json
import math
import time
from typing import Any, Callable, Dict, List, Mapping, Optional, Sequence, Tuple

from oar.budget import BudgetConfigError, plan_adaptive_budget
from oar.compat import dataclass, field
from oar.diagnostics import ExecutionStatus, public_identifier
from oar.llm import (
    ChatRequest,
    ChatResponse,
    LLMClient,
    Message,
    ToolCall,
    Usage,
)

PROTOCOL_NONE = "none"
PROTOCOL_JSON = "json"
PROTOCOL_NATIVE = "native"
PROTOCOLS = frozenset({PROTOCOL_NONE, PROTOCOL_JSON, PROTOCOL_NATIVE})

# Default live/mock review protocol. Explicit profile tool_protocol may
# select json or native; the controller never switches silently.
LIVE_REVIEW_PROTOCOL = PROTOCOL_NONE

DEFAULT_MAX_LLM_CALLS = 4
DEFAULT_MAX_TOOL_CALLS = 4
DEFAULT_MAX_ROUNDS = 3
DEFAULT_MAX_TOTAL_SECONDS = 180.0
DEFAULT_MAX_RESULT_BYTES = 32 * 1024
DEFAULT_MAX_CUMULATIVE_INPUT_TOKENS = 262144
DEFAULT_MAX_CUMULATIVE_OUTPUT_TOKENS = 64000
DEFAULT_FINAL_OUTPUT_RESERVE_TOKENS = 4096
REQUEST_FRAMING_BYTES = 64
TOOLS_FRAMING_BYTES = 16

_TOOL_NAME_OK = frozenset(
    "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789._-"
)


class ToolControllerError(Exception):
    """Fail-closed controller error. Messages never carry tool payloads."""

    def __init__(
        self,
        message,
        *,
        status=ExecutionStatus.INCOMPLETE,
        reason="",
        protocol="",
        llm_calls=0,
        tool_calls=0,
        rounds=0,
        finish_reason="",
        request_id="",
        actual_model="",
        http_status=None,
    ):
        # type: (str, ExecutionStatus, str, str, int, int, str, str, str, Optional[int]) -> None
        super(ToolControllerError, self).__init__(message)
        self.stage = "tools"
        self.status = status
        self.reason = reason if isinstance(reason, str) else ""
        self.protocol = protocol if isinstance(protocol, str) else ""
        self.llm_calls = llm_calls
        self.tool_calls = tool_calls
        self.rounds = rounds if isinstance(rounds, int) and not isinstance(rounds, bool) and rounds >= 0 else 0
        self.finish_reason = finish_reason if isinstance(finish_reason, str) else ""
        self.request_id = request_id if isinstance(request_id, str) else ""
        self.actual_model = actual_model if isinstance(actual_model, str) else ""
        self.http_status = http_status

    def public_dict(self, secrets_list=None):
        # type: (Optional[Sequence[str]]) -> Dict[str, object]
        out = {
            "stage": self.stage,
            "status": self.status.value
            if hasattr(self.status, "value")
            else str(self.status),
            "reason": self.reason,
            "protocol": self.protocol,
            "llm_calls": self.llm_calls,
            "tool_calls": self.tool_calls,
            "rounds": self.rounds,
        }  # type: Dict[str, object]
        request_id = public_identifier(self.request_id, secrets_list=secrets_list)
        if request_id:
            out["request_id"] = request_id
        if self.finish_reason:
            out["finish_reason"] = public_identifier(
                self.finish_reason, secrets_list=secrets_list
            )
        if self.http_status is not None:
            out["http_status"] = self.http_status
        return out


@dataclass(frozen=True)
class ToolLimits(object):
    max_llm_calls: int = DEFAULT_MAX_LLM_CALLS
    max_tool_calls: int = DEFAULT_MAX_TOOL_CALLS
    max_rounds: int = DEFAULT_MAX_ROUNDS
    max_total_seconds: float = DEFAULT_MAX_TOTAL_SECONDS
    max_result_bytes: int = DEFAULT_MAX_RESULT_BYTES
    max_cumulative_input_tokens: int = DEFAULT_MAX_CUMULATIVE_INPUT_TOKENS
    max_cumulative_output_tokens: int = DEFAULT_MAX_CUMULATIVE_OUTPUT_TOKENS
    final_output_reserve_tokens: int = DEFAULT_FINAL_OUTPUT_RESERVE_TOKENS

    def __post_init__(self):
        # type: () -> None
        for name in (
            "max_llm_calls",
            "max_tool_calls",
            "max_result_bytes",
            "max_cumulative_input_tokens",
            "max_cumulative_output_tokens",
            "final_output_reserve_tokens",
        ):
            value = getattr(self, name)
            if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
                raise ValueError("{0} must be a positive integer".format(name))
        # max_rounds=0 is explicit: a final no-tool response only;
        # any tool turn fails the round budget without executing.
        if (
            isinstance(self.max_rounds, bool)
            or not isinstance(self.max_rounds, int)
            or self.max_rounds < 0
        ):
            raise ValueError("max_rounds must be a non-negative integer")
        if (
            isinstance(self.max_total_seconds, bool)
            or not isinstance(self.max_total_seconds, (int, float))
            or not math.isfinite(float(self.max_total_seconds))
            or float(self.max_total_seconds) <= 0
        ):
            raise ValueError("max_total_seconds must be a finite positive number")
        if self.final_output_reserve_tokens > self.max_cumulative_output_tokens:
            raise ValueError(
                "final_output_reserve_tokens must be <= max_cumulative_output_tokens"
            )


@dataclass(frozen=True)
class BudgetSettings(object):
    context_length: int
    max_context_length: Optional[int] = None
    server_context_limit: Optional[int] = None
    safety_margin_ratio: float = 0.15
    output_reserve_tokens: int = 4096


@dataclass(frozen=True)
class ToolSpec(object):
    name: str
    description: str
    parameters: Mapping[str, object] = field(repr=False)
    required: Tuple[str, ...] = ()
    allowed: Tuple[str, ...] = ()
    arg_types: Mapping[str, type] = field(default_factory=dict, repr=False)

    def __post_init__(self):
        # type: () -> None
        if not _valid_tool_name(self.name):
            raise ValueError("tool name is invalid")
        if not isinstance(self.description, str):
            raise ValueError("tool description must be a string")
        if not isinstance(self.parameters, Mapping):
            raise ValueError("tool parameters must be a mapping")
        if not isinstance(self.required, tuple) or not isinstance(self.allowed, tuple):
            raise ValueError("tool argument lists must be tuples")
        if not isinstance(self.arg_types, Mapping):
            raise ValueError("tool arg_types must be a mapping")

    def native_schema(self):
        # type: () -> Dict[str, object]
        return {
            "type": "function",
            "function": {
                "name": self.name,
                "description": self.description,
                "parameters": dict(self.parameters),
            },
        }


@dataclass(frozen=True)
class ControllerResult(object):
    response: ChatResponse
    protocol: str
    llm_calls: int
    tool_calls: int
    tool_names: Tuple[str, ...] = ()
    rounds: int = 0

    def public_dict(self, secrets_list=None):
        # type: (Optional[Sequence[str]]) -> Dict[str, object]
        return {
            "protocol": self.protocol,
            "llm_calls": self.llm_calls,
            "tool_calls": self.tool_calls,
            "rounds": self.rounds,
            "tool_names": list(self.tool_names),
            "finish_reason": public_identifier(
                self.response.finish_reason, secrets_list=secrets_list
            ),
            "request_id": public_identifier(
                self.response.request_id, secrets_list=secrets_list
            ),
        }


def _valid_tool_name(name):
    # type: (object) -> bool
    if not isinstance(name, str) or not name or len(name) > 64:
        return False
    return all(ch in _TOOL_NAME_OK for ch in name)


def estimate_messages_tokens(messages):
    # type: (Sequence[Message]) -> int
    """Conservative token estimate: one token per UTF-8 byte."""
    total = 0
    for message in messages:
        total += len(message.role.encode("utf-8"))
        total += len(message.content.encode("utf-8"))
        if message.tool_call_id:
            total += len(message.tool_call_id.encode("utf-8"))
        for call in message.tool_calls:
            total += len(call.id.encode("utf-8"))
            total += len(call.name.encode("utf-8"))
            total += len(call.arguments.encode("utf-8"))
        if message.reasoning:
            total += len(message.reasoning.encode("utf-8"))
    return total


def estimate_request_tokens(messages, tools=()):
    # type: (Sequence[Message], Sequence[Mapping[str, object]]) -> int
    """Estimate messages plus serialized native tools and request framing."""
    total = estimate_messages_tokens(messages) + REQUEST_FRAMING_BYTES
    if tools:
        encoded = json.dumps(
            [dict(item) for item in tools],
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
        ).encode("utf-8")
        total += len(encoded) + TOOLS_FRAMING_BYTES
    return total


def _canonical_arguments(arguments):
    # type: (Mapping[str, object]) -> str
    return json.dumps(arguments, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _reject_json_constant(name):
    # type: (str) -> object
    raise ValueError("nonstandard JSON constant: {0}".format(name))


def _no_duplicate_keys(pairs):
    # type: (List[Tuple[str, object]]) -> Dict[str, object]
    obj = {}  # type: Dict[str, object]
    for key, value in pairs:
        if key in obj:
            raise ValueError("duplicate object key")
        obj[key] = value
    return obj


def strict_json_loads(text):
    # type: (str) -> object
    return json.loads(
        text,
        object_pairs_hook=_no_duplicate_keys,
        parse_constant=_reject_json_constant,
    )


def _contains_nonfinite(value):
    # type: (object) -> bool
    if isinstance(value, float) and not math.isfinite(value):
        return True
    if isinstance(value, Mapping):
        return any(_contains_nonfinite(item) for item in value.values())
    if isinstance(value, list):
        return any(_contains_nonfinite(item) for item in value)
    return False


def _looks_like_tool_envelope(text):
    # type: (str) -> bool
    stripped = text.strip()
    if stripped.startswith("{") or stripped.startswith("["):
        return True
    return '"name"' in stripped or '"arguments"' in stripped


def parse_json_tool_request(content):
    # type: (object) -> Tuple[Optional[Dict[str, object]], str]
    """Return (request, error). ``request is None`` and error ``""`` means final content."""
    if not isinstance(content, str) or not content.strip():
        return None, ""
    text = content.strip()
    looks_tool = _looks_like_tool_envelope(text)
    if not looks_tool:
        return None, ""
    try:
        parsed = strict_json_loads(text)
    except (ValueError, RecursionError):
        return None, "malformed_json_tool"
    if not isinstance(parsed, Mapping):
        return None, "malformed_json_tool"
    if "name" not in parsed and "arguments" not in parsed:
        # Review-result JSON is a final response, not a tool request.
        return None, ""
    extra = [key for key in parsed.keys() if key not in ("name", "arguments")]
    if extra or "name" not in parsed or "arguments" not in parsed:
        return None, "malformed_json_tool"
    name = parsed.get("name")
    arguments = parsed.get("arguments")
    if not isinstance(name, str) or not name.strip():
        return None, "malformed_json_tool"
    if not isinstance(arguments, Mapping) or _contains_nonfinite(arguments):
        return None, "malformed_tool_arguments"
    return {"name": name.strip(), "arguments": dict(arguments)}, ""


class ToolRegistry(object):
    """Allowlisted read-only tools. Unknown names fail closed."""

    def __init__(self):
        # type: () -> None
        self._specs = {}  # type: Dict[str, ToolSpec]
        self._handlers = {}  # type: Dict[str, Callable[[Mapping[str, object]], str]]

    def register(self, spec, handler):
        # type: (ToolSpec, Callable[[Mapping[str, object]], str]) -> None
        if not isinstance(spec, ToolSpec):
            raise ValueError("tool spec is required")
        if spec.name in self._specs:
            raise ValueError("tool is already registered")
        if not callable(handler):
            raise ValueError("tool handler must be callable")
        self._specs[spec.name] = spec
        self._handlers[spec.name] = handler

    def names(self):
        # type: () -> Tuple[str, ...]
        return tuple(sorted(self._specs))

    def spec(self, name):
        # type: (str) -> Optional[ToolSpec]
        return self._specs.get(name)

    def native_tools(self):
        # type: () -> Tuple[Mapping[str, object], ...]
        return tuple(self._specs[name].native_schema() for name in self.names())

    def execute(self, name, arguments, max_result_bytes):
        # type: (str, Mapping[str, object], int) -> str
        spec = self._specs.get(name)
        if spec is None:
            raise ToolControllerError(
                "unknown tool",
                status=ExecutionStatus.FAILED,
                reason="unknown_tool",
            )
        if not isinstance(arguments, Mapping):
            raise ToolControllerError(
                "tool arguments are malformed",
                status=ExecutionStatus.FAILED,
                reason="malformed_tool_arguments",
            )
        extra = [key for key in arguments.keys() if key not in spec.allowed]
        missing = [key for key in spec.required if key not in arguments]
        if extra or missing:
            raise ToolControllerError(
                "tool arguments are malformed",
                status=ExecutionStatus.FAILED,
                reason="malformed_tool_arguments",
            )
        for key, expected in spec.arg_types.items():
            if key not in arguments:
                continue
            value = arguments[key]
            if expected is bool:
                if not isinstance(value, bool):
                    raise ToolControllerError(
                        "tool arguments are malformed",
                        status=ExecutionStatus.FAILED,
                        reason="malformed_tool_arguments",
                    )
            elif expected is int:
                if isinstance(value, bool) or not isinstance(value, int):
                    raise ToolControllerError(
                        "tool arguments are malformed",
                        status=ExecutionStatus.FAILED,
                        reason="malformed_tool_arguments",
                    )
            elif not isinstance(value, expected):
                raise ToolControllerError(
                    "tool arguments are malformed",
                    status=ExecutionStatus.FAILED,
                    reason="malformed_tool_arguments",
                )
        try:
            result = self._handlers[name](arguments)
        except ToolControllerError:
            raise
        except Exception as exc:
            raise ToolControllerError(
                "tool execution failed",
                status=ExecutionStatus.FAILED,
                reason="tool_execution_failed",
            ) from exc
        if not isinstance(result, str):
            raise ToolControllerError(
                "tool result is malformed",
                status=ExecutionStatus.FAILED,
                reason="malformed_tool_result",
            )
        encoded = result.encode("utf-8")
        if len(encoded) > max_result_bytes:
            raise ToolControllerError(
                "tool result exceeds size limit",
                status=ExecutionStatus.INCOMPLETE,
                reason="tool_result_overflow",
            )
        return result


class ToolController(object):
    """Bounded multi-turn loop. Protocol ``none`` is a single completion."""

    def __init__(
        self,
        llm,  # type: LLMClient
        protocol=PROTOCOL_NONE,  # type: str
        registry=None,  # type: Optional[ToolRegistry]
        limits=None,  # type: Optional[ToolLimits]
        budget=None,  # type: Optional[BudgetSettings]
        cancel_check=None,  # type: Optional[Callable[[], bool]]
        clock=None,  # type: Optional[Callable[[], float]]
        include_reasoning=False,  # type: bool
        model_max_output_tokens=None,  # type: Optional[int]
        telemetry=None,  # type: Optional[Any]
        capability=None,  # type: Optional[Any]
    ):
        # type: (...) -> None
        if protocol not in PROTOCOLS:
            raise ValueError("unsupported tool protocol")
        if not isinstance(include_reasoning, bool):
            raise ValueError("include_reasoning must be a boolean")
        if model_max_output_tokens is not None and (
            isinstance(model_max_output_tokens, bool)
            or not isinstance(model_max_output_tokens, int)
            or model_max_output_tokens <= 0
        ):
            raise ValueError("model_max_output_tokens must be a positive integer")
        self._llm = llm
        self._protocol = protocol
        self._registry = registry if registry is not None else ToolRegistry()
        self._limits = limits if limits is not None else ToolLimits()
        self._budget = budget
        self._cancel_check = cancel_check
        self._clock = clock if clock is not None else time.monotonic
        # Continuation stays off until per-alias verification (#30/#56).
        # Required continuation from sanitized #30 evidence enables it.
        required = False
        if capability is not None and hasattr(capability, "continuation_required"):
            required = bool(capability.continuation_required(protocol))
        self._include_reasoning = bool(include_reasoning or required)
        self._model_max_output_tokens = model_max_output_tokens
        self._telemetry = telemetry
        self._capability = capability
        self._rounds_used = 0

    @property
    def rounds_used(self):
        # type: () -> int
        """Actual tool rounds consumed by the current/last run."""
        return self._rounds_used

    @property
    def protocol(self):
        # type: () -> str
        return self._protocol

    def run(
        self,
        model,
        messages,
        run_id="",
        max_tokens=None,
        temperature=None,
    ):
        # type: (str, Sequence[Message], str, Optional[int], Optional[float]) -> ControllerResult
        if not isinstance(model, str) or not model.strip():
            raise ValueError("model must not be empty")
        history = list(messages)
        if not history or not all(isinstance(item, Message) for item in history):
            raise ValueError("messages must not be empty")

        # Explicit native/json with no tools is invalid; do not silently
        # downgrade to protocol none.
        if self._protocol in (PROTOCOL_JSON, PROTOCOL_NATIVE) and not self._registry.names():
            raise ToolControllerError(
                "explicit tool protocol requires a non-empty registry",
                status=ExecutionStatus.FAILED,
                reason="empty_registry",
                protocol=self._protocol,
            )

        # Default / live review: one completion, no tools offered.
        if self._protocol == PROTOCOL_NONE:
            request = ChatRequest(
                model=model,
                messages=tuple(history),
                run_id=run_id,
                max_tokens=max_tokens,
                temperature=temperature,
            )
            estimated_input = estimate_request_tokens(history, ())
            response = self._complete_with_telemetry(
                request,
                estimated_input=estimated_input,
                sent_max_tokens=max_tokens,
            )
            return ControllerResult(
                response=response,
                protocol=PROTOCOL_NONE,
                llm_calls=1,
                tool_calls=0,
            )

        model_cap = self._resolve_model_output_cap()
        if model_cap is None:
            raise ToolControllerError(
                "tool protocol requires a trusted model output cap",
                status=ExecutionStatus.FAILED,
                reason="missing_model_output_cap",
                protocol=self._protocol,
            )

        started = self._clock()
        llm_calls = 0
        tool_calls = 0
        rounds = 0
        self._rounds_used = 0
        input_used = 0
        output_used = 0
        seen_calls = set()  # type: set
        seen_ids = set()  # type: set
        executed_names = []  # type: List[str]
        tools_payload = (
            self._registry.native_tools()
            if self._protocol == PROTOCOL_NATIVE
            else ()
        )

        while True:
            self._guard_cancel_and_time(started, llm_calls, tool_calls)
            if llm_calls >= self._limits.max_llm_calls:
                raise self._fail(
                    "LLM call budget exhausted",
                    "llm_call_budget",
                    llm_calls,
                    tool_calls,
                )
            remaining_output = (
                self._limits.max_cumulative_output_tokens - output_used
            )
            send_max = min(model_cap, remaining_output)
            if max_tokens is not None:
                send_max = min(send_max, max_tokens)
            if send_max <= 0:
                raise self._fail(
                    "output token budget exhausted",
                    "output_token_budget",
                    llm_calls,
                    tool_calls,
                )

            estimated_input = estimate_request_tokens(history, tools_payload)
            if input_used + estimated_input > self._limits.max_cumulative_input_tokens:
                raise self._fail(
                    "input token budget exhausted",
                    "input_token_budget",
                    llm_calls,
                    tool_calls,
                )
            context_output_cap = self._plan_budget(
                estimated_input, llm_calls, tool_calls
            )
            if context_output_cap is not None:
                send_max = min(send_max, context_output_cap)
            if send_max <= 0:
                raise self._fail(
                    "output token budget exhausted",
                    "output_token_budget",
                    llm_calls,
                    tool_calls,
                )

            remaining_time = float(self._limits.max_total_seconds) - (
                self._clock() - started
            )
            if remaining_time <= 0:
                raise self._fail(
                    "tool controller timed out",
                    "timeout",
                    llm_calls,
                    tool_calls,
                )
            request = self._build_request(
                model,
                history,
                run_id,
                send_max,
                temperature,
                timeout_seconds=remaining_time,
            )
            response = self._complete_with_telemetry(
                request,
                estimated_input=estimated_input,
                sent_max_tokens=send_max,
            )
            llm_calls += 1
            self._guard_cancel_and_time(started, llm_calls, tool_calls)
            accounted_input = self._account_input(response, estimated_input)
            accounted_output = self._account_output(response, send_max)
            input_used += accounted_input
            output_used += accounted_output
            if (
                input_used > self._limits.max_cumulative_input_tokens
                or output_used > self._limits.max_cumulative_output_tokens
                or accounted_output > send_max
            ):
                raise self._fail(
                    "response exceeded the remaining token budget",
                    "response_budget_overflow",
                    llm_calls,
                    tool_calls,
                    response,
                )

            if self._is_native_tool_turn(response):
                if self._protocol != PROTOCOL_NATIVE:
                    raise self._fail(
                        "native tool calls are not enabled for this protocol",
                        "protocol_mismatch",
                        llm_calls,
                        tool_calls,
                        response,
                        status=ExecutionStatus.FAILED,
                    )
                self._reserve_final_before_tools(
                    started, llm_calls, tool_calls, rounds, output_used, response
                )
                rounds += 1
                self._rounds_used = rounds
                if rounds > self._limits.max_rounds:
                    raise self._fail(
                        "tool round budget exhausted",
                        "tool_round_budget",
                        llm_calls,
                        tool_calls,
                        response,
                    )
                parsed_calls = self._validate_native_calls(
                    response, seen_ids, llm_calls, tool_calls
                )
                history.append(self._assistant_native_message(response))
                for call, arguments in parsed_calls:
                    tool_calls = self._run_one_tool(
                        call.name,
                        arguments,
                        history,
                        seen_calls,
                        executed_names,
                        tool_calls,
                        llm_calls,
                        native_id=call.id,
                        started=started,
                    )
                continue

            if self._protocol == PROTOCOL_NATIVE and response.tool_calls:
                raise self._fail(
                    "native tool calls require finish_reason=tool_calls",
                    "malformed_tool_calls",
                    llm_calls,
                    tool_calls,
                    response,
                    status=ExecutionStatus.FAILED,
                )

            json_request, json_error = (None, "")
            if self._protocol == PROTOCOL_JSON:
                json_request, json_error = parse_json_tool_request(response.content)
                if json_error:
                    raise self._fail(
                        "JSON tool request is malformed",
                        json_error,
                        llm_calls,
                        tool_calls,
                        response,
                        status=ExecutionStatus.FAILED,
                    )
            elif self._protocol == PROTOCOL_NATIVE:
                probe, probe_error = parse_json_tool_request(response.content)
                if probe is not None or probe_error:
                    raise self._fail(
                        "JSON tool request is not enabled for this protocol",
                        "protocol_mismatch",
                        llm_calls,
                        tool_calls,
                        response,
                        status=ExecutionStatus.FAILED,
                    )

            if json_request is not None:
                self._reserve_final_before_tools(
                    started, llm_calls, tool_calls, rounds, output_used, response
                )
                rounds += 1
                self._rounds_used = rounds
                if rounds > self._limits.max_rounds:
                    raise self._fail(
                        "tool round budget exhausted",
                        "tool_round_budget",
                        llm_calls,
                        tool_calls,
                        response,
                    )
                history.append(self._assistant_json_message(response))
                tool_calls = self._run_one_tool(
                    str(json_request["name"]),
                    json_request["arguments"],  # type: ignore[arg-type]
                    history,
                    seen_calls,
                    executed_names,
                    tool_calls,
                    llm_calls,
                    native_id="",
                    started=started,
                )
                continue

            self._guard_cancel_and_time(started, llm_calls, tool_calls)
            return ControllerResult(
                response=response,
                protocol=self._protocol,
                llm_calls=llm_calls,
                tool_calls=tool_calls,
                tool_names=tuple(executed_names),
                rounds=rounds,
            )

    def _complete_with_telemetry(
        self,
        request,
        estimated_input=None,
        sent_max_tokens=None,
    ):
        # type: (ChatRequest, Optional[int], Optional[int]) -> ChatResponse
        """One adapter call. Telemetry never adds an extra LLM request."""
        telemetry = self._telemetry
        if telemetry is not None:
            telemetry.begin_call(
                estimated_input=estimated_input,
                sent_max_tokens=sent_max_tokens,
                protocol=self._protocol,
            )
        try:
            response = self._llm.complete(request)
        except Exception as exc:
            if telemetry is not None:
                telemetry.finish_call(
                    response=None,
                    failed=True,
                    error_class=type(exc).__name__,
                )
            raise
        if telemetry is not None:
            telemetry.finish_call(response=response, failed=False)
        return response

    def _resolve_model_output_cap(self):
        # type: () -> Optional[int]
        if self._model_max_output_tokens is not None:
            return self._model_max_output_tokens
        config = getattr(self._llm, "_config", None)
        value = getattr(config, "max_output_tokens", None) if config is not None else None
        if (
            isinstance(value, bool)
            or not isinstance(value, int)
            or value <= 0
        ):
            return None
        return value

    def _build_request(
        self,
        model,
        history,
        run_id,
        max_tokens,
        temperature,
        timeout_seconds=None,
    ):
        # type: (str, List[Message], str, Optional[int], Optional[float], Optional[float]) -> ChatRequest
        if self._protocol == PROTOCOL_NATIVE:
            return ChatRequest(
                model=model,
                messages=tuple(history),
                run_id=run_id,
                max_tokens=max_tokens,
                temperature=temperature,
                tools=self._registry.native_tools(),
                tool_choice="auto",
                accept_tool_calls=True,
                timeout_seconds=timeout_seconds,
            )
        return ChatRequest(
            model=model,
            messages=tuple(history),
            run_id=run_id,
            max_tokens=max_tokens,
            temperature=temperature,
            timeout_seconds=timeout_seconds,
        )

    def _reserve_final_before_tools(
        self, started, llm_calls, tool_calls, rounds, output_used, response
    ):
        # type: (float, int, int, int, int, ChatResponse) -> None
        self._guard_cancel_and_time(started, llm_calls, tool_calls)
        if llm_calls >= self._limits.max_llm_calls:
            raise self._fail(
                "final response budget exhausted",
                "final_response_reserve",
                llm_calls,
                tool_calls,
                response,
            )
        remaining_output = self._limits.max_cumulative_output_tokens - output_used
        if remaining_output < self._limits.final_output_reserve_tokens:
            raise self._fail(
                "final response budget exhausted",
                "final_response_reserve",
                llm_calls,
                tool_calls,
                response,
            )
        if rounds + 1 > self._limits.max_rounds:
            raise self._fail(
                "tool round budget exhausted",
                "tool_round_budget",
                llm_calls,
                tool_calls,
                response,
            )

    def _is_native_tool_turn(self, response):
        # type: (ChatResponse) -> bool
        return bool(response.tool_calls) or response.finish_reason == "tool_calls"

    def _validate_native_calls(self, response, seen_ids, llm_calls, tool_calls):
        # type: (ChatResponse, set, int, int) -> List[Tuple[ToolCall, Dict[str, object]]]
        if response.finish_reason != "tool_calls" or not response.tool_calls:
            raise self._fail(
                "native tool calls are malformed",
                "malformed_tool_calls",
                llm_calls,
                tool_calls,
                response,
                status=ExecutionStatus.FAILED,
            )
        parsed = []  # type: List[Tuple[ToolCall, Dict[str, object]]]
        pending = tool_calls
        for call in response.tool_calls:
            if call.id in seen_ids:
                raise self._fail(
                    "tool call id is duplicated",
                    "duplicate_tool_call_id",
                    llm_calls,
                    pending,
                    response,
                    status=ExecutionStatus.FAILED,
                )
            seen_ids.add(call.id)
            pending += 1
            if pending > self._limits.max_tool_calls:
                raise self._fail(
                    "tool call budget exhausted",
                    "tool_call_budget",
                    llm_calls,
                    pending,
                    response,
                )
            try:
                arguments = strict_json_loads(call.arguments)
            except (ValueError, RecursionError):
                raise self._fail(
                    "tool arguments are malformed",
                    "malformed_tool_arguments",
                    llm_calls,
                    pending,
                    response,
                    status=ExecutionStatus.FAILED,
                )
            if not isinstance(arguments, dict) or _contains_nonfinite(arguments):
                raise self._fail(
                    "tool arguments are malformed",
                    "malformed_tool_arguments",
                    llm_calls,
                    pending,
                    response,
                    status=ExecutionStatus.FAILED,
                )
            parsed.append((call, arguments))
        return parsed

    def _run_one_tool(
        self,
        name,
        arguments,
        history,
        seen_calls,
        executed_names,
        tool_calls,
        llm_calls,
        native_id,
        started,
    ):
        # type: (str, Mapping[str, object], List[Message], set, List[str], int, int, str, float) -> int
        # Handlers are synchronous and cannot be preempted; cancellation and
        # the deadline are checked immediately before and after each handler.
        self._guard_cancel_and_time(started, llm_calls, tool_calls)
        fingerprint = name + "\n" + _canonical_arguments(arguments)
        if fingerprint in seen_calls:
            raise self._fail(
                "repeated tool call",
                "repeated_tool_call",
                llm_calls,
                tool_calls,
                status=ExecutionStatus.FAILED,
            )
        tool_calls += 1
        if tool_calls > self._limits.max_tool_calls:
            raise self._fail(
                "tool call budget exhausted",
                "tool_call_budget",
                llm_calls,
                tool_calls,
            )
        try:
            result = self._registry.execute(
                name, arguments, self._limits.max_result_bytes
            )
        except ToolControllerError as exc:
            exc.protocol = self._protocol
            exc.llm_calls = llm_calls
            exc.tool_calls = tool_calls
            exc.rounds = self._rounds_used
            raise
        self._guard_cancel_and_time(started, llm_calls, tool_calls)
        seen_calls.add(fingerprint)
        executed_names.append(name)
        if self._telemetry is not None:
            self._telemetry.record_tools((name,))
        if self._protocol == PROTOCOL_NATIVE:
            history.append(
                Message(role="tool", content=result, tool_call_id=native_id)
            )
        else:
            history.append(
                Message(
                    role="user",
                    content="Tool result for {0}: {1}".format(name, result),
                )
            )
        return tool_calls

    def _assistant_native_message(self, response):
        # type: (ChatResponse) -> Message
        reasoning = None
        reasoning_field = None
        if self._include_reasoning and response.reasoning:
            reasoning = response.reasoning
            reasoning_field = response.reasoning_field or "reasoning_content"
        return Message(
            role="assistant",
            content=response.content if isinstance(response.content, str) else "",
            tool_calls=response.tool_calls,
            reasoning=reasoning,
            reasoning_field=reasoning_field,
        )

    def _assistant_json_message(self, response):
        # type: (ChatResponse) -> Message
        reasoning = None
        reasoning_field = None
        if self._include_reasoning and response.reasoning:
            reasoning = response.reasoning
            reasoning_field = response.reasoning_field or "reasoning_content"
        return Message(
            role="assistant",
            content=response.content,
            reasoning=reasoning,
            reasoning_field=reasoning_field,
        )

    def _plan_budget(self, estimated_input, llm_calls, tool_calls):
        # type: (int, int, int) -> Optional[int]
        if self._budget is None:
            return None
        try:
            plan = plan_adaptive_budget(
                estimated_input,
                self._budget.context_length,
                max_context_length=self._budget.max_context_length,
                server_context_limit=self._budget.server_context_limit,
                safety_margin_ratio=self._budget.safety_margin_ratio,
                output_reserve_tokens=self._budget.output_reserve_tokens,
            )
        except BudgetConfigError as exc:
            raise ToolControllerError(
                "adaptive budget configuration is invalid",
                status=ExecutionStatus.FAILED,
                reason="invalid_budget",
                protocol=self._protocol,
                llm_calls=llm_calls,
                tool_calls=tool_calls,
                rounds=self._rounds_used,
            ) from exc
        if not plan.fits:
            raise self._fail(
                "mandatory context exceeds the configured cap",
                "mandatory_overflow",
                llm_calls,
                tool_calls,
            )
        return plan.output_reserve_tokens

    def _guard_cancel_and_time(self, started, llm_calls, tool_calls):
        # type: (float, int, int) -> None
        if self._cancel_check is not None and self._cancel_check():
            raise self._fail(
                "tool controller cancelled",
                "cancelled",
                llm_calls,
                tool_calls,
            )
        elapsed = self._clock() - started
        if elapsed >= float(self._limits.max_total_seconds):
            raise self._fail(
                "tool controller timed out",
                "timeout",
                llm_calls,
                tool_calls,
            )

    def _account_input(self, response, estimated):
        # type: (ChatResponse, int) -> int
        usage = response.usage if isinstance(response.usage, Usage) else Usage()
        if usage.prompt_tokens is not None:
            return usage.prompt_tokens
        return estimated

    def _account_output(self, response, sent_max_tokens):
        # type: (ChatResponse, int) -> int
        usage = response.usage if isinstance(response.usage, Usage) else Usage()
        if usage.completion_tokens is not None:
            return usage.completion_tokens
        return sent_max_tokens

    def _fail(
        self,
        message,
        reason,
        llm_calls,
        tool_calls,
        response=None,
        status=ExecutionStatus.INCOMPLETE,
    ):
        # type: (str, str, int, int, Optional[ChatResponse], ExecutionStatus) -> ToolControllerError
        finish_reason = ""
        request_id = ""
        actual_model = ""
        if response is not None:
            finish_reason = response.finish_reason
            request_id = response.request_id
            actual_model = response.actual_model
        return ToolControllerError(
            message,
            status=status,
            reason=reason,
            protocol=self._protocol,
            llm_calls=llm_calls,
            tool_calls=tool_calls,
            rounds=self._rounds_used,
            finish_reason=finish_reason,
            request_id=request_id,
            actual_model=actual_model,
        )
