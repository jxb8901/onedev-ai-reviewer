"""Tests for the LLM gateway adapter and mock client (OAR-03).

Offline and synthetic only: injected transports, no network, no real
gateway, no credentials.
"""

import io
import json
import unittest
from contextlib import redirect_stdout

from oar.cli import main
from oar.llm import (
    ChatRequest,
    EmptyResponseError,
    GatewayNotVerifiedError,
    LLMHttpError,
    LLMTimeoutError,
    MalformedResponseError,
    Message,
    MockLLMClient,
    OpenAICompatibleClient,
    TruncatedResponseError,
    doctor_probe,
    parse_chat_response,
)


def request(model="qwen"):
    return ChatRequest(model=model, messages=(Message("user", "synthetic ping"),), run_id="run-1")


def payload(**overrides):
    base = {
        "id": "req-synthetic-1",
        "model": "synthetic-actual-model",
        "choices": [
            {"message": {"role": "assistant", "content": "ok"}, "finish_reason": "stop"}
        ],
        "usage": {"prompt_tokens": 3, "completion_tokens": 1, "total_tokens": 4},
    }
    base.update(overrides)
    return base


class MockClientTest(unittest.TestCase):
    def test_mock_response_captures_attribution(self):
        response = MockLLMClient("synthetic answer").complete(request())
        self.assertEqual(response.mode, "mock")
        self.assertEqual(response.requested_model, "qwen")
        self.assertEqual(response.actual_model, "mock:qwen")
        self.assertEqual(response.finish_reason, "stop")
        self.assertTrue(response.request_id.startswith("mock-"))
        self.assertEqual(response.usage.total_tokens, 4)

    def test_mock_is_deterministic(self):
        client = MockLLMClient()
        self.assertEqual(
            client.complete(request()).request_id,
            client.complete(request()).request_id,
        )

    def test_mock_empty_and_truncated_raise(self):
        with self.assertRaises(EmptyResponseError):
            MockLLMClient("  ").complete(request())
        with self.assertRaises(TruncatedResponseError):
            MockLLMClient("partial", finish_reason="length").complete(request())


class ParseResponseTest(unittest.TestCase):
    def test_parse_captures_model_usage_finish_and_request_id(self):
        response = parse_chat_response(payload(), requested_model="qwen", run_id="run-1")
        self.assertEqual(response.content, "ok")
        self.assertEqual(response.actual_model, "synthetic-actual-model")
        self.assertEqual(response.finish_reason, "stop")
        self.assertEqual(response.request_id, "req-synthetic-1")
        self.assertEqual(response.usage.total_tokens, 4)

    def test_malformed_json(self):
        with self.assertRaises(MalformedResponseError):
            parse_chat_response(b"not json", requested_model="qwen")

    def test_malformed_missing_choices(self):
        with self.assertRaises(MalformedResponseError):
            parse_chat_response(payload(choices=[]), requested_model="qwen")

    def test_malformed_missing_content(self):
        bad = payload(choices=[{"message": {}, "finish_reason": "stop"}])
        with self.assertRaises(MalformedResponseError):
            parse_chat_response(bad, requested_model="qwen")

    def test_empty_content(self):
        empty = payload(
            choices=[{"message": {"content": " "}, "finish_reason": "stop"}]
        )
        with self.assertRaises(EmptyResponseError):
            parse_chat_response(empty, requested_model="qwen")

    def test_truncated_is_not_success(self):
        truncated = payload(
            choices=[{"message": {"content": "partial"}, "finish_reason": "length"}]
        )
        with self.assertRaises(TruncatedResponseError) as ctx:
            parse_chat_response(truncated, requested_model="qwen", run_id="run-1")
        self.assertEqual(ctx.exception.request_id, "req-synthetic-1")
        self.assertIn("run_id=run-1", ctx.exception.diagnostic())


class LiveAdapterGateTest(unittest.TestCase):
    def test_unverified_adapter_fails_closed_without_network(self):
        calls = []

        def opener(*args):
            calls.append(args)
            return 200, b"{}"

        client = OpenAICompatibleClient(
            endpoint="https://gateway.invalid/v1/chat", opener=opener
        )
        with self.assertRaises(GatewayNotVerifiedError):
            client.complete(request())
        self.assertEqual(calls, [])

    def test_verified_adapter_with_injected_transport(self):
        seen = {}

        def opener(url, headers, body, timeout):
            seen["url"] = url
            seen["body"] = json.loads(body)
            seen["auth"] = headers.get("Authorization")
            return 200, json.dumps(payload()).encode()

        client = OpenAICompatibleClient(
            endpoint="https://gateway.invalid/v1/chat",
            api_key="synthetic-key",
            verified=True,
            opener=opener,
        )
        response = client.complete(request())
        self.assertEqual(response.mode, "live")
        self.assertEqual(seen["body"]["model"], "qwen")
        self.assertEqual(seen["auth"], "Bearer synthetic-key")
        self.assertNotIn("synthetic-key", repr(client))

    def test_http_error_preserves_status_without_body(self):
        def opener(*args):
            return 503, b"synthetic upstream detail"

        client = OpenAICompatibleClient(
            endpoint="https://gateway.invalid/v1/chat", verified=True, opener=opener
        )
        with self.assertRaises(LLMHttpError) as ctx:
            client.complete(request())
        self.assertEqual(ctx.exception.http_status, 503)
        self.assertNotIn("upstream detail", str(ctx.exception))

    def test_timeout(self):
        def opener(*args):
            raise TimeoutError("synthetic timeout")

        client = OpenAICompatibleClient(
            endpoint="https://gateway.invalid/v1/chat",
            timeout_seconds=5,
            verified=True,
            opener=opener,
        )
        with self.assertRaises(LLMTimeoutError):
            client.complete(request())


class DoctorTest(unittest.TestCase):
    def test_doctor_mock_is_labelled_mock(self):
        report = doctor_probe(MockLLMClient(), model="deepseek")
        self.assertTrue(report.ok)
        self.assertEqual(report.mode, "mock")
        self.assertIn("mock evidence only", report.render())
        self.assertEqual(report.actual_model, "mock:deepseek")

    def test_doctor_unverified_live(self):
        client = OpenAICompatibleClient(endpoint="https://gateway.invalid/v1/chat")
        report = doctor_probe(client)
        self.assertFalse(report.ok)
        self.assertEqual(report.mode, "unverified")

    def test_cli_doctor_mock_and_live(self):
        stdout = io.StringIO()
        with redirect_stdout(stdout):
            self.assertEqual(main(["doctor"]), 0)
        self.assertIn("mode=mock", stdout.getvalue())
        stdout = io.StringIO()
        with redirect_stdout(stdout):
            self.assertEqual(main(["doctor", "--llm", "live"]), 2)
        self.assertIn("mode=unverified", stdout.getvalue())


if __name__ == "__main__":
    unittest.main()
