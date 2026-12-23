"""Bounded tool controller tests (#54). Synthetic clients only."""

from __future__ import print_function

import json
import unittest

from oar.diagnostics import ExecutionStatus
from oar.llm import (
    ChatRequest,
    ChatResponse,
    LLMTimeoutError,
    Message,
    ToolCall,
    Usage,
    parse_chat_response,
)
from oar.reviewer import ReviewEngine, ReviewInput
from oar.tools import (
    LIVE_REVIEW_PROTOCOL,
    PROTOCOL_JSON,
    PROTOCOL_NATIVE,
    PROTOCOL_NONE,
    BudgetSettings,
    ToolController,
    ToolControllerError,
    ToolLimits,
    ToolRegistry,
    ToolSpec,
)


SECRET = "synthetic-tool-secret-value"
SRC = "a" * 40
TGT = "b" * 40
BASE = "c" * 40


def _usage():
    return Usage(8, 4, 12)


def _response(
    content,
    *,
    model="qwen",
    finish_reason="stop",
    tool_calls=(),
    reasoning=None,
    request_id="req-1",
):
    return ChatResponse(
        content=content,
        requested_model=model,
        actual_model="mock:" + model,
        finish_reason=finish_reason,
        usage=_usage(),
        request_id=request_id,
        latency_ms=1,
        mode="mock",
        reasoning=reasoning,
        tool_calls=tool_calls,
        reasoning_field="reasoning_content" if reasoning else None,
    )


class ScriptedClient(object):
    mode = "mock"

    def __init__(self, responses):
        self._responses = list(responses)
        self.requests = []

    def complete(self, request):
        self.requests.append(request)
        if not self._responses:
            raise AssertionError("unexpected extra LLM call")
        item = self._responses.pop(0)
        if isinstance(item, Exception):
            raise item
        return item


def _echo_registry(secret_result=False):
    registry = ToolRegistry()

    def handler(arguments):
        nonce = arguments["nonce"]
        if secret_result:
            return json.dumps({"nonce": nonce, "secret": SECRET}, sort_keys=True)
        return json.dumps({"nonce": nonce, "ok": True}, sort_keys=True)

    registry.register(
        ToolSpec(
            name="echo_nonce",
            description="Return the supplied nonce.",
            parameters={
                "type": "object",
                "properties": {"nonce": {"type": "string"}},
                "required": ["nonce"],
                "additionalProperties": False,
            },
            required=("nonce",),
            allowed=("nonce",),
            arg_types={"nonce": str},
        ),
        handler,
    )
    return registry


def _native_call(nonce="n1", call_id="call_1"):
    return ToolCall(
        id=call_id,
        name="echo_nonce",
        arguments=json.dumps({"nonce": nonce}, sort_keys=True),
    )


class ToolControllerTests(unittest.TestCase):
    def test_live_review_protocol_stays_none(self):
        self.assertEqual(LIVE_REVIEW_PROTOCOL, PROTOCOL_NONE)

    def test_single_shot_when_no_tool_needed(self):
        client = ScriptedClient([_response("final-answer")])
        registry = _echo_registry()
        result = ToolController(
            client, protocol=PROTOCOL_NATIVE, registry=registry
        ).run("qwen", (Message("user", "review this"),), run_id="r1")
        self.assertEqual(result.llm_calls, 1)
        self.assertEqual(result.tool_calls, 0)
        self.assertEqual(result.response.content, "final-answer")
        self.assertEqual(len(client.requests), 1)
        self.assertTrue(client.requests[0].tools)
        self.assertTrue(client.requests[0].accept_tool_calls)

    def test_protocol_none_makes_one_call_without_tools(self):
        client = ScriptedClient([_response("plain")])
        result = ToolController(
            client, protocol=PROTOCOL_NONE, registry=_echo_registry()
        ).run("deepseek", (Message("user", "hello"),))
        self.assertEqual(result.protocol, PROTOCOL_NONE)
        self.assertEqual(result.llm_calls, 1)
        self.assertEqual(client.requests[0].tools, ())
        self.assertFalse(client.requests[0].accept_tool_calls)

    def test_native_round_trip_both_aliases(self):
        for alias in ("qwen", "deepseek"):
            with self.subTest(alias=alias):
                client = ScriptedClient(
                    [
                        _response(
                            "",
                            model=alias,
                            finish_reason="tool_calls",
                            tool_calls=(_native_call(),),
                            request_id="req-tool",
                        ),
                        _response("done", model=alias, request_id="req-final"),
                    ]
                )
                result = ToolController(
                    client, protocol=PROTOCOL_NATIVE, registry=_echo_registry()
                ).run(alias, (Message("user", "use the tool"),), run_id="run")
                self.assertEqual(result.llm_calls, 2)
                self.assertEqual(result.tool_calls, 1)
                self.assertEqual(result.tool_names, ("echo_nonce",))
                self.assertEqual(result.response.content, "done")
                second = client.requests[1]
                roles = [item.role for item in second.messages]
                self.assertEqual(roles, ["user", "assistant", "tool"])
                self.assertEqual(second.messages[2].tool_call_id, "call_1")
                self.assertTrue(second.tools)

    def test_json_round_trip_both_aliases(self):
        for alias in ("qwen", "deepseek"):
            with self.subTest(alias=alias):
                client = ScriptedClient(
                    [
                        _response(
                            json.dumps(
                                {"name": "echo_nonce", "arguments": {"nonce": "n1"}}
                            ),
                            model=alias,
                        ),
                        _response("done", model=alias),
                    ]
                )
                result = ToolController(
                    client, protocol=PROTOCOL_JSON, registry=_echo_registry()
                ).run(alias, (Message("user", "use the tool"),))
                self.assertEqual(result.llm_calls, 2)
                self.assertEqual(result.tool_calls, 1)
                self.assertEqual(client.requests[0].tools, ())
                self.assertFalse(client.requests[0].accept_tool_calls)
                self.assertEqual(client.requests[1].messages[-1].role, "user")
                self.assertIn("Tool result for echo_nonce", client.requests[1].messages[-1].content)

    def test_no_silent_protocol_switch(self):
        native_client = ScriptedClient(
            [
                _response(
                    json.dumps({"name": "echo_nonce", "arguments": {"nonce": "n1"}})
                )
            ]
        )
        with self.assertRaises(ToolControllerError) as ctx:
            ToolController(
                native_client, protocol=PROTOCOL_NATIVE, registry=_echo_registry()
            ).run("qwen", (Message("user", "x"),))
        self.assertEqual(ctx.exception.reason, "protocol_mismatch")
        self.assertEqual(len(native_client.requests), 1)

        json_client = ScriptedClient(
            [
                _response(
                    "",
                    finish_reason="tool_calls",
                    tool_calls=(_native_call(),),
                )
            ]
        )
        with self.assertRaises(ToolControllerError) as ctx:
            ToolController(
                json_client, protocol=PROTOCOL_JSON, registry=_echo_registry()
            ).run("qwen", (Message("user", "x"),))
        self.assertEqual(ctx.exception.reason, "protocol_mismatch")
        self.assertEqual(len(json_client.requests), 1)

    def test_unknown_tool_fails_closed(self):
        client = ScriptedClient(
            [
                _response(
                    json.dumps({"name": "not_allowed", "arguments": {"nonce": "n1"}})
                )
            ]
        )
        with self.assertRaises(ToolControllerError) as ctx:
            ToolController(
                client, protocol=PROTOCOL_JSON, registry=_echo_registry()
            ).run("qwen", (Message("user", "x"),))
        self.assertEqual(ctx.exception.reason, "unknown_tool")
        self.assertIs(ctx.exception.status, ExecutionStatus.FAILED)

    def test_malformed_arguments_fail_closed(self):
        client = ScriptedClient(
            [
                _response(
                    "",
                    finish_reason="tool_calls",
                    tool_calls=(
                        ToolCall(
                            id="call_1",
                            name="echo_nonce",
                            arguments=json.dumps({"nonce": "n1", "extra": "no"}),
                        ),
                    ),
                )
            ]
        )
        with self.assertRaises(ToolControllerError) as ctx:
            ToolController(
                client, protocol=PROTOCOL_NATIVE, registry=_echo_registry()
            ).run("qwen", (Message("user", "x"),))
        self.assertEqual(ctx.exception.reason, "malformed_tool_arguments")

    def test_malformed_json_tool_fails_closed(self):
        client = ScriptedClient(
            [_response(json.dumps({"name": "echo_nonce", "arguments": "bad"}))]
        )
        with self.assertRaises(ToolControllerError) as ctx:
            ToolController(
                client, protocol=PROTOCOL_JSON, registry=_echo_registry()
            ).run("qwen", (Message("user", "x"),))
        self.assertEqual(ctx.exception.reason, "malformed_tool_arguments")

    def test_repeated_tool_call_fails_closed(self):
        payload = json.dumps({"name": "echo_nonce", "arguments": {"nonce": "n1"}})
        client = ScriptedClient(
            [_response(payload), _response(payload), _response("done")]
        )
        with self.assertRaises(ToolControllerError) as ctx:
            ToolController(
                client, protocol=PROTOCOL_JSON, registry=_echo_registry()
            ).run("qwen", (Message("user", "x"),))
        self.assertEqual(ctx.exception.reason, "repeated_tool_call")
        self.assertEqual(len(client.requests), 2)

    def test_tool_call_budget_overflow(self):
        client = ScriptedClient(
            [
                _response(
                    "",
                    finish_reason="tool_calls",
                    tool_calls=(
                        _native_call("a", "call_1"),
                        _native_call("b", "call_2"),
                    ),
                )
            ]
        )
        limits = ToolLimits(max_tool_calls=1, max_llm_calls=4, max_rounds=3)
        with self.assertRaises(ToolControllerError) as ctx:
            ToolController(
                client,
                protocol=PROTOCOL_NATIVE,
                registry=_echo_registry(),
                limits=limits,
            ).run("qwen", (Message("user", "x"),))
        self.assertEqual(ctx.exception.reason, "tool_call_budget")
        self.assertIs(ctx.exception.status, ExecutionStatus.INCOMPLETE)

    def test_final_response_reserve(self):
        client = ScriptedClient(
            [
                _response(
                    "",
                    finish_reason="tool_calls",
                    tool_calls=(_native_call(),),
                )
            ]
        )
        limits = ToolLimits(max_llm_calls=1, max_tool_calls=4, max_rounds=3)
        with self.assertRaises(ToolControllerError) as ctx:
            ToolController(
                client,
                protocol=PROTOCOL_NATIVE,
                registry=_echo_registry(),
                limits=limits,
            ).run("qwen", (Message("user", "x"),))
        self.assertEqual(ctx.exception.reason, "final_response_reserve")
        self.assertEqual(len(client.requests), 1)

    def test_timeout_before_call(self):
        ticks = [0.0, 200.0]

        def clock():
            if ticks:
                return ticks.pop(0)
            return 200.0

        client = ScriptedClient([_response("unused")])
        limits = ToolLimits(max_total_seconds=30.0)
        with self.assertRaises(ToolControllerError) as ctx:
            ToolController(
                client,
                protocol=PROTOCOL_JSON,
                registry=_echo_registry(),
                limits=limits,
                clock=clock,
            ).run("qwen", (Message("user", "x"),))
        self.assertEqual(ctx.exception.reason, "timeout")
        self.assertEqual(client.requests, [])

    def test_cancellation_stops_before_call(self):
        client = ScriptedClient([_response("unused")])
        with self.assertRaises(ToolControllerError) as ctx:
            ToolController(
                client,
                protocol=PROTOCOL_JSON,
                registry=_echo_registry(),
                cancel_check=lambda: True,
            ).run("qwen", (Message("user", "x"),))
        self.assertEqual(ctx.exception.reason, "cancelled")
        self.assertEqual(client.requests, [])

    def test_llm_timeout_propagates(self):
        client = ScriptedClient(
            [LLMTimeoutError("timed out", run_id="r", model="qwen")]
        )
        with self.assertRaises(LLMTimeoutError):
            ToolController(
                client, protocol=PROTOCOL_JSON, registry=_echo_registry()
            ).run("qwen", (Message("user", "x"),))

    def test_tool_result_overflow_is_incomplete(self):
        registry = ToolRegistry()

        def handler(arguments):
            return "x" * 64

        registry.register(
            ToolSpec(
                name="echo_nonce",
                description="big",
                parameters={"type": "object"},
                required=("nonce",),
                allowed=("nonce",),
                arg_types={"nonce": str},
            ),
            handler,
        )
        client = ScriptedClient(
            [_response(json.dumps({"name": "echo_nonce", "arguments": {"nonce": "n"}}))]
        )
        limits = ToolLimits(max_result_bytes=16)
        with self.assertRaises(ToolControllerError) as ctx:
            ToolController(
                client, protocol=PROTOCOL_JSON, registry=registry, limits=limits
            ).run("qwen", (Message("user", "x"),))
        self.assertEqual(ctx.exception.reason, "tool_result_overflow")
        self.assertIs(ctx.exception.status, ExecutionStatus.INCOMPLETE)

    def test_mandatory_overflow_skips_llm_call(self):
        client = ScriptedClient([_response("unused")])
        budget = BudgetSettings(
            context_length=32,
            max_context_length=32,
            safety_margin_ratio=0.0,
            output_reserve_tokens=8,
        )
        huge = "m" * 200
        with self.assertRaises(ToolControllerError) as ctx:
            ToolController(
                client,
                protocol=PROTOCOL_JSON,
                registry=_echo_registry(),
                budget=budget,
            ).run("qwen", (Message("user", huge),))
        self.assertEqual(ctx.exception.reason, "mandatory_overflow")
        self.assertEqual(client.requests, [])

    def test_public_diagnostics_redact_payloads(self):
        client = ScriptedClient(
            [
                _response(
                    json.dumps({"name": "echo_nonce", "arguments": {"nonce": "n1"}})
                ),
                _response("final " + SECRET),
            ]
        )
        result = ToolController(
            client,
            protocol=PROTOCOL_JSON,
            registry=_echo_registry(secret_result=True),
        ).run("qwen", (Message("user", "secret prompt " + SECRET),))
        public = json.dumps(result.public_dict(secrets_list=(SECRET,)))
        self.assertNotIn(SECRET, public)
        self.assertNotIn("secret prompt", public)
        self.assertIn("echo_nonce", public)
        error = ToolControllerError(
            "tool execution failed",
            reason="tool_execution_failed",
            protocol=PROTOCOL_JSON,
            request_id="req-" + SECRET,
        )
        dumped = json.dumps(error.public_dict(secrets_list=(SECRET,)))
        self.assertNotIn(SECRET, dumped)

    def test_reasoning_not_in_public_result(self):
        client = ScriptedClient(
            [
                _response(
                    "",
                    finish_reason="tool_calls",
                    tool_calls=(_native_call(),),
                    reasoning="hidden-reasoning-" + SECRET,
                ),
                _response("done"),
            ]
        )
        result = ToolController(
            client,
            protocol=PROTOCOL_NATIVE,
            registry=_echo_registry(),
            include_reasoning=True,
        ).run("qwen", (Message("user", "x"),))
        public = json.dumps(result.public_dict())
        self.assertNotIn("hidden-reasoning", public)
        self.assertNotIn(SECRET, public)
        self.assertEqual(
            client.requests[1].messages[1].reasoning,
            "hidden-reasoning-" + SECRET,
        )

    def test_review_engine_stays_single_shot(self):
        review_json = json.dumps(
            {
                "version": 1,
                "summary": "Synthetic summary.",
                "coverage": "complete",
                "findings": [],
            }
        )
        diff = "diff --git a/app.py b/app.py\n+print('synthetic')\n"
        client = ScriptedClient([_response(review_json)])
        engine = ReviewEngine(client)
        report = engine.run(
            ReviewInput(
                project="group/name",
                pr_number=7,
                title="Synthetic change",
                description="desc",
                source_sha=SRC,
                target_sha=TGT,
                merge_base_sha=BASE,
                diff=diff,
                changed_paths=("app.py",),
                diff_complete=True,
                diff_truncated=False,
                diff_evidence_source="synthetic-test-evidence",
                diff_byte_length=len(diff.encode("utf-8")),
            ),
            model="qwen",
        )
        self.assertEqual(len(client.requests), 1)
        self.assertEqual(client.requests[0].tools, ())
        self.assertFalse(client.requests[0].accept_tool_calls)
        self.assertEqual(report.status.value, "COMPLETED")
        self.assertEqual(report.verdict.value, "NO_FINDINGS")


class AdapterToolParseTests(unittest.TestCase):
    def test_default_parser_still_rejects_tool_calls(self):
        payload = {
            "id": "chatcmpl-1",
            "model": "synthetic-model",
            "choices": [
                {
                    "finish_reason": "tool_calls",
                    "message": {
                        "role": "assistant",
                        "content": None,
                        "tool_calls": [
                            {
                                "id": "call_1",
                                "type": "function",
                                "function": {
                                    "name": "echo_nonce",
                                    "arguments": "{\"nonce\":\"n1\"}",
                                },
                            }
                        ],
                    },
                }
            ],
        }
        with self.assertRaises(Exception):
            parse_chat_response(payload, requested_model="qwen")
        parsed = parse_chat_response(
            payload, requested_model="qwen", accept_tool_calls=True
        )
        self.assertEqual(parsed.finish_reason, "tool_calls")
        self.assertEqual(parsed.tool_calls[0].name, "echo_nonce")
        self.assertEqual(parsed.content, "")

    def test_default_request_body_omits_tools(self):
        request = ChatRequest(
            model="qwen", messages=(Message("user", "hi"),), run_id="r"
        )
        from oar.llm import serialize_chat_request

        body = serialize_chat_request(request)
        self.assertNotIn("tools", body)
        self.assertNotIn("tool_choice", body)


if __name__ == "__main__":
    unittest.main()
