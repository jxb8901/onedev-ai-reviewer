"""Tests for the LLM gateway adapter and mock client (OAR-03).

Offline and synthetic only: injected simulated transports, no network, no
real gateway, no credentials.
"""

import http.client
import io
import json
import math
import ssl
import unittest
import urllib.error
from contextlib import redirect_stderr, redirect_stdout

from oar.cli import main
from oar.llm import (
    DOCTOR_PROBE_MAX_TOKENS_CAP,
    MAX_RESPONSE_BYTES,
    ChatRequest,
    ChatResponse,
    EmptyResponseError,
    GatewayNotVerifiedError,
    LLMError,
    LLMHttpError,
    LLMTimeoutError,
    LLMTransportError,
    MalformedResponseError,
    Message,
    MockLLMClient,
    OpenAIClientConfig,
    OpenAICompatibleClient,
    SimulatedGatewayClient,
    TruncatedResponseError,
    UnexpectedFinishReasonError,
    doctor_probe,
    format_llm_diagnostic,
    parse_chat_response,
    resolve_doctor_probe_max_tokens,
)

SECRET = "synthetic-secret-value"


def request(model="qwen", **kwargs):
    return ChatRequest(
        model=model,
        messages=(Message("user", "synthetic ping"),),
        run_id="run-1",
        **kwargs,
    )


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


def simulated(transport, **kwargs):
    return SimulatedGatewayClient(transport=transport, **kwargs)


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

    def test_mock_empty_truncated_and_unexpected_finish_raise(self):
        with self.assertRaises(EmptyResponseError):
            MockLLMClient("  ").complete(request())
        with self.assertRaises(TruncatedResponseError) as ctx:
            MockLLMClient("partial", finish_reason="length").complete(request())
        self.assertEqual(ctx.exception.finish_reason, "length")
        for reason in ("content_filter", "tool_calls", "unknown_reason"):
            with self.subTest(reason=reason):
                with self.assertRaises(UnexpectedFinishReasonError):
                    MockLLMClient("partial", finish_reason=reason).complete(request())


class RequestValidationTest(unittest.TestCase):
    def test_blank_model_and_messages_rejected(self):
        with self.assertRaises(ValueError):
            request(model="  ")
        with self.assertRaises(ValueError):
            ChatRequest(model="qwen", messages=())

    def test_max_tokens_must_be_positive_int(self):
        for bad in (0, -1, 1.5, True, "16"):
            with self.subTest(bad=bad):
                with self.assertRaises(ValueError):
                    request(max_tokens=bad)
        request(max_tokens=16)  # valid

    def test_temperature_must_be_finite(self):
        for bad in (math.inf, -math.inf, math.nan, True, "0.5"):
            with self.subTest(bad=bad):
                with self.assertRaises(ValueError):
                    request(temperature=bad)
        request(temperature=0.0)  # valid

    def test_timeout_must_be_finite_positive(self):
        for bad in (0, -1, math.inf, math.nan, True):
            with self.subTest(bad=bad):
                with self.assertRaises(ValueError):
                    simulated(lambda body, timeout: (200, b"{}"), timeout_seconds=bad)


class ParseResponseTest(unittest.TestCase):
    def test_parse_captures_model_usage_finish_and_request_id(self):
        response = parse_chat_response(payload(), requested_model="qwen", run_id="run-1")
        self.assertEqual(response.content, "ok")
        self.assertEqual(response.actual_model, "synthetic-actual-model")
        self.assertEqual(response.finish_reason, "stop")
        self.assertEqual(response.request_id, "req-synthetic-1")
        self.assertEqual(response.usage.total_tokens, 4)
        self.assertEqual(response.mode, "simulated")

    def test_live_mode_labels_transport_path(self):
        response = parse_chat_response(
            payload(), requested_model="qwen", mode="live"
        )
        self.assertEqual(response.mode, "live")
        live = ChatResponse(content="ok", mode="live", actual_model="x", request_id="r")
        self.assertEqual(live.mode, "live")

    def test_malformed_json_does_not_echo_payload(self):
        with self.assertRaises(MalformedResponseError) as ctx:
            parse_chat_response(b"not json " + SECRET.encode(), requested_model="qwen")
        self.assertNotIn(SECRET, str(ctx.exception))
        self.assertNotIn(SECRET, ctx.exception.diagnostic())
        # Original parser error chained for trusted local diagnostics.
        self.assertIsInstance(ctx.exception.__cause__, ValueError)

    def test_deeply_nested_json_normalized(self):
        nested = ("[" * 10000 + "]" * 10000).encode()
        with self.assertRaises(MalformedResponseError) as ctx:
            parse_chat_response(nested, requested_model="qwen")
        self.assertIsInstance(ctx.exception.__cause__, RecursionError)

    def test_malformed_missing_choices_and_content(self):
        with self.assertRaises(MalformedResponseError):
            parse_chat_response(payload(choices=[]), requested_model="qwen")
        bad = payload(choices=[{"message": {}, "finish_reason": "stop"}])
        with self.assertRaises(MalformedResponseError):
            parse_chat_response(bad, requested_model="qwen")

    def test_missing_actual_model_is_never_fabricated(self):
        for overrides in ({"model": None}, {"model": ""}, {"model": "  "}):
            with self.subTest(overrides=overrides):
                with self.assertRaises(MalformedResponseError):
                    parse_chat_response(payload(**overrides), requested_model="qwen")
        without = payload()
        del without["model"]
        with self.assertRaises(MalformedResponseError):
            parse_chat_response(without, requested_model="qwen")

    def test_missing_request_id_rejected(self):
        for overrides in ({"id": None}, {"id": ""}, {"id": 123}):
            with self.subTest(overrides=overrides):
                with self.assertRaises(MalformedResponseError):
                    parse_chat_response(payload(**overrides), requested_model="qwen")

    def test_missing_usage_allowed_invalid_usage_rejected(self):
        # OAR-29: usage is optional; missing/empty is success with empty Usage.
        for usage in (None, {}):
            with self.subTest(usage=usage):
                response = parse_chat_response(
                    payload(usage=usage), requested_model="qwen"
                )
                self.assertIsNone(response.usage.total_tokens)
        without = payload()
        del without["usage"]
        response = parse_chat_response(without, requested_model="qwen")
        self.assertIsNone(response.usage.prompt_tokens)
        # Partial usage (some fields present) is allowed; present fields
        # must be valid non-negative ints.
        partial = parse_chat_response(
            payload(usage={"prompt_tokens": 3, "completion_tokens": 1}),
            requested_model="qwen",
        )
        self.assertEqual(partial.usage.prompt_tokens, 3)
        self.assertIsNone(partial.usage.total_tokens)
        bad_usages = [
            {"prompt_tokens": -1, "completion_tokens": 1, "total_tokens": 0},
            {"prompt_tokens": 3, "completion_tokens": 1, "total_tokens": -4},
            {"prompt_tokens": 3.0, "completion_tokens": 1, "total_tokens": 4},
            {"prompt_tokens": True, "completion_tokens": 1, "total_tokens": 4},
        ]
        for usage in bad_usages:
            with self.subTest(usage=usage):
                with self.assertRaises(MalformedResponseError):
                    parse_chat_response(payload(usage=usage), requested_model="qwen")

    def test_empty_content(self):
        empty = payload(choices=[{"message": {"content": " "}, "finish_reason": "stop"}])
        with self.assertRaises(EmptyResponseError):
            parse_chat_response(empty, requested_model="qwen")

    def test_truncated_is_not_success(self):
        truncated = payload(
            choices=[{"message": {"content": "partial"}, "finish_reason": "length"}]
        )
        with self.assertRaises(TruncatedResponseError) as ctx:
            parse_chat_response(
                truncated, requested_model="qwen", run_id="run-1", http_status=200
            )
        self.assertEqual(ctx.exception.request_id, "req-synthetic-1")
        self.assertEqual(ctx.exception.finish_reason, "length")
        self.assertEqual(ctx.exception.http_status, 200)
        self.assertEqual(ctx.exception.actual_model, "synthetic-actual-model")
        self.assertIn("run_id=run-1", ctx.exception.diagnostic())
        self.assertIn("finish_reason=length", ctx.exception.diagnostic())
        self.assertIn("http_status=200", ctx.exception.diagnostic())

    def test_non_stop_finish_reasons_are_not_success(self):
        for reason in ("content_filter", "tool_calls", "end_turn", "mystery"):
            with self.subTest(reason=reason):
                bad = payload(
                    choices=[
                        {"message": {"content": "ok"}, "finish_reason": reason}
                    ]
                )
                with self.assertRaises(UnexpectedFinishReasonError) as ctx:
                    parse_chat_response(bad, requested_model="qwen", http_status=201)
                self.assertEqual(ctx.exception.finish_reason, reason)
                self.assertEqual(ctx.exception.http_status, 201)

    def test_oversized_payload_rejected(self):
        with self.assertRaises(MalformedResponseError):
            parse_chat_response(
                b"x" * (MAX_RESPONSE_BYTES + 1), requested_model="qwen"
            )


class SimulatedAdapterTest(unittest.TestCase):
    def test_simulated_transport_is_labelled_simulated_not_live(self):
        seen = {}

        def transport(body, timeout):
            seen["body"] = json.loads(body)
            seen["timeout"] = timeout
            return 200, json.dumps(payload()).encode()

        client = simulated(transport, timeout_seconds=5)
        response = client.complete(request())
        self.assertEqual(response.mode, "simulated")
        self.assertEqual(client.mode, "simulated")
        self.assertEqual(seen["body"]["model"], "qwen")
        self.assertEqual(seen["timeout"], 5.0)
        # No endpoint/credential surface exists to leak.
        self.assertNotIn(SECRET, repr(client))

    def test_non_2xx_statuses_are_errors_including_redirects(self):
        for status in (301, 302, 400, 503):
            with self.subTest(status=status):
                client = simulated(lambda body, timeout, s=status: (s, b"detail " + SECRET.encode()))
                with self.assertRaises(LLMHttpError) as ctx:
                    client.complete(request())
                self.assertEqual(ctx.exception.http_status, status)
                self.assertNotIn(SECRET, str(ctx.exception))
                self.assertNotIn(SECRET, ctx.exception.diagnostic())

    def test_simulated_parse_failure_records_http_status_and_finish(self):
        body = json.dumps(
            payload(
                choices=[
                    {"message": {"content": "ok"}, "finish_reason": "content_filter"}
                ]
            )
        ).encode()
        client = simulated(lambda body_, timeout: (200, body))
        with self.assertRaises(UnexpectedFinishReasonError) as ctx:
            client.complete(request())
        self.assertEqual(ctx.exception.http_status, 200)
        self.assertEqual(ctx.exception.finish_reason, "content_filter")
        self.assertEqual(ctx.exception.request_id, "req-synthetic-1")

    def test_oversized_transport_body_rejected(self):
        client = simulated(lambda body, timeout: (200, b"x" * (MAX_RESPONSE_BYTES + 1)))
        with self.assertRaises(MalformedResponseError):
            client.complete(request())

    def test_invalid_transport_result_normalized(self):
        for result in (None, (200,), ("200", b"{}"), (200, 123)):
            with self.subTest(result=result):
                client = simulated(lambda body, timeout, r=result: r)
                with self.assertRaises(LLMTransportError):
                    client.complete(request())

    def test_timeouts_normalized_without_raw_text(self):
        errors = [
            TimeoutError(SECRET),
            urllib.error.URLError(TimeoutError(SECRET)),
            urllib.error.URLError("timed out " + SECRET),
        ]
        for error in errors:
            with self.subTest(error=type(error).__name__):
                def transport(body, timeout, e=error):
                    raise e

                with self.assertRaises(LLMTimeoutError) as ctx:
                    simulated(transport, timeout_seconds=5).complete(request())
                self.assertNotIn(SECRET, str(ctx.exception))
                self.assertNotIn(SECRET, ctx.exception.diagnostic())
                self.assertIs(ctx.exception.__cause__, error)
                self.assertEqual(ctx.exception.timeout_seconds, 5.0)
                self.assertIsNotNone(ctx.exception.elapsed_ms)
                self.assertEqual(ctx.exception.retries, 0)
                self.assertIn(
                    ctx.exception.timeout_kind, ("connect", "read", "unknown")
                )
                self.assertIn("timeout_seconds=5.0", ctx.exception.diagnostic())
                self.assertIn("retries=0", ctx.exception.diagnostic())
                public = ctx.exception.public_dict()
                self.assertEqual(public.get("timeout_seconds"), 5.0)
                self.assertEqual(public.get("retries"), 0)

    def test_timeout_kind_connect_vs_read_when_signalled(self):
        from oar.http import classify_timeout_kind

        self.assertEqual(
            classify_timeout_kind(TimeoutError("connect timed out")),
            "connect",
        )
        self.assertEqual(
            classify_timeout_kind(
                urllib.error.URLError(TimeoutError("The read operation timed out"))
            ),
            "read",
        )
        self.assertEqual(
            classify_timeout_kind(TimeoutError("timed out")),
            "unknown",
        )

        def transport(body, timeout):
            raise TimeoutError("Connection timed out to gateway")

        with self.assertRaises(LLMTimeoutError) as ctx:
            simulated(transport, timeout_seconds=7).complete(request())
        self.assertEqual(ctx.exception.timeout_kind, "connect")
        self.assertEqual(ctx.exception.timeout_seconds, 7.0)
        self.assertEqual(ctx.exception.retries, 0)

    def test_http_and_transport_errors_normalized_without_raw_text(self):
        errors = [
            http.client.RemoteDisconnected(SECRET),
            urllib.error.URLError(SECRET),
            OSError(SECRET),
            RuntimeError(SECRET),
        ]
        for error in errors:
            with self.subTest(error=type(error).__name__):
                def transport(body, timeout, e=error):
                    raise e

                with self.assertRaises(LLMTransportError) as ctx:
                    simulated(transport).complete(request())
                self.assertNotIn(SECRET, str(ctx.exception))
                self.assertNotIn(SECRET, ctx.exception.diagnostic())
                self.assertIs(ctx.exception.__cause__, error)


class DiagnosticsSafetyTest(unittest.TestCase):
    def test_exact_identifiers_preserved_display_escaping_not_redaction(self):
        # Exact correlation IDs stay on the object for trusted local
        # diagnostics; diagnostic() display-escapes/bounds them. Pass
        # secrets_list to redact before escaping/truncation.
        long_id = "req/" + "x" * 200
        error = LLMError(
            "fixed message",
            run_id="run " + SECRET + "\nforged=1",
            model="qwen?key=" + SECRET,
            actual_model="actual model/with spaces",
            request_id=long_id,
            finish_reason="content_filter",
            http_status=503,
        )
        self.assertEqual(error.run_id, "run " + SECRET + "\nforged=1")
        self.assertEqual(error.model, "qwen?key=" + SECRET)
        self.assertEqual(error.actual_model, "actual model/with spaces")
        self.assertEqual(error.request_id, long_id)
        self.assertEqual(error.finish_reason, "content_filter")
        diagnostic = error.diagnostic()
        self.assertNotIn("\n", diagnostic)
        self.assertIn("finish_reason=content_filter", diagnostic)
        self.assertIn("http_status=503", diagnostic)
        for part in diagnostic.split(" "):
            self.assertLessEqual(len(part.split("=", 1)[-1]), 64)
        redacted = error.diagnostic(secrets_list=(SECRET,))
        self.assertNotIn(SECRET, redacted)
        # Long secret with punctuation: redact before truncate.
        long_secret = "tok/" + ("s" * 80)
        long_err = LLMError(
            "fixed",
            request_id="id-" + long_secret + "-tail",
            model="m",
        )
        out = long_err.diagnostic(secrets_list=(long_secret,))
        self.assertNotIn(long_secret, out)
        self.assertNotIn("ssssssss", out)

    def test_prompt_and_response_hidden_from_reprs(self):
        req = ChatRequest(
            model="qwen", messages=(Message("user", SECRET),), run_id="run-1"
        )
        self.assertNotIn(SECRET, repr(req))
        self.assertNotIn(SECRET, repr(req.messages[0]))
        response = parse_chat_response(
            payload(
                choices=[
                    {"message": {"content": SECRET}, "finish_reason": "stop"}
                ]
            ),
            requested_model="qwen",
        )
        self.assertNotIn(SECRET, repr(response))


class DoctorTest(unittest.TestCase):
    def test_doctor_mock_is_labelled_mock(self):
        report = doctor_probe(MockLLMClient(), model="deepseek")
        self.assertTrue(report.ok)
        self.assertEqual(report.mode, "mock")
        self.assertIn("mock evidence only", report.render())
        self.assertEqual(report.actual_model, "mock:deepseek")
        self.assertEqual(report.request_max_tokens, DOCTOR_PROBE_MAX_TOKENS_CAP)
        self.assertIn("request_max_tokens: {0}".format(DOCTOR_PROBE_MAX_TOKENS_CAP), report.render())

    def test_doctor_simulated_is_labelled_simulated(self):
        client = simulated(lambda body, timeout: (200, json.dumps(payload()).encode()))
        report = doctor_probe(client)
        self.assertTrue(report.ok)
        self.assertEqual(report.mode, "simulated")
        self.assertIn("simulated evidence only", report.render())

    def test_doctor_error_detail_has_no_raw_exception_text(self):
        client = MockLLMClient(error=LLMError(SECRET, run_id="run-1", model="qwen"))
        report = doctor_probe(client)
        self.assertFalse(report.ok)
        self.assertNotIn(SECRET, report.render())

    def test_doctor_unverified(self):
        client = MockLLMClient(
            error=GatewayNotVerifiedError("not verified", run_id="doctor", model="qwen")
        )
        report = doctor_probe(client)
        self.assertFalse(report.ok)
        self.assertEqual(report.mode, "unverified")

    def test_doctor_probe_budget_respects_configured_cap(self):
        self.assertEqual(resolve_doctor_probe_max_tokens(512), 512)
        self.assertEqual(resolve_doctor_probe_max_tokens(16000), DOCTOR_PROBE_MAX_TOKENS_CAP)
        client = MockLLMClient()
        report = doctor_probe(client, max_output_tokens=512)
        self.assertEqual(report.request_max_tokens, 512)
        self.assertEqual(client.requests[0].max_tokens, 512)

    def test_doctor_probe_reasoning_success_and_one_call(self):
        calls = {"n": 0}

        def transport(body, timeout):
            calls["n"] += 1
            data = json.loads(body.decode("utf-8"))
            self.assertEqual(data["max_tokens"], DOCTOR_PROBE_MAX_TOKENS_CAP)
            return (
                200,
                json.dumps(
                    payload(
                        choices=[
                            {
                                "message": {
                                    "role": "assistant",
                                    "content": "ok",
                                    "reasoning_content": "thinking",
                                },
                                "finish_reason": "stop",
                            }
                        ]
                    )
                ).encode(),
            )

        report = doctor_probe(simulated(transport))
        self.assertTrue(report.ok)
        self.assertTrue(report.reasoning_present)
        self.assertEqual(calls["n"], 1)
        self.assertIn("simulated evidence only", report.render())
        self.assertIn("request_max_tokens: {0}".format(DOCTOR_PROBE_MAX_TOKENS_CAP), report.render())

    def test_doctor_probe_length_failure_no_retry(self):
        calls = {"n": 0}

        def transport(body, timeout):
            calls["n"] += 1
            return (
                200,
                json.dumps(
                    payload(
                        choices=[
                            {
                                "message": {"role": "assistant", "content": "partial"},
                                "finish_reason": "length",
                            }
                        ]
                    )
                ).encode(),
            )

        report = doctor_probe(simulated(transport), max_output_tokens=128)
        self.assertFalse(report.ok)
        self.assertEqual(report.finish_reason, "length")
        self.assertEqual(report.request_max_tokens, 128)
        self.assertEqual(calls["n"], 1)
        self.assertIn("TruncatedResponseError", report.trusted_diagnostic)

    def test_doctor_probe_tls_failure_redacts_secrets(self):
        def opener(request, timeout=None):
            raise urllib.error.URLError(
                ssl.SSLError("certificate verify failed " + SECRET)
            )

        client = OpenAICompatibleClient(
            OpenAIClientConfig(
                endpoint="https://gateway.example.invalid/v1",
                api_key=SECRET,
                model_id="synthetic-model",
                max_output_tokens=4096,
                verify_tls=True,
            ),
            opener=opener,
        )
        report = doctor_probe(client, debug=True)
        self.assertFalse(report.ok)
        rendered = report.render()
        self.assertNotIn(SECRET, rendered)
        self.assertIn("tls: verify=True", report.trusted_diagnostic)
        self.assertIn("method: POST", report.trusted_diagnostic)
        self.assertIn("traceback:", report.trusted_diagnostic)
        self.assertEqual(report.request_max_tokens, DOCTOR_PROBE_MAX_TOKENS_CAP)

    def test_doctor_probe_redacts_long_punctuated_credential_before_truncate(self):
        # Jeff P1: diagnostic()/render must redact before display escape
        # and 64-char truncation, or a punctuated >64 API key fragment
        # can survive in doctor detail / request_id / actual_model.
        long_secret = "sk/" + ("a" * 80) + ".tail"
        err = LLMTransportError(
            "gateway transport failed",
            run_id="r",
            model="qwen",
            actual_model="mdl-" + long_secret,
            request_id="req-" + long_secret + "-end",
        )
        err.__cause__ = OSError("Authorization: Bearer " + long_secret)

        class BoomClient(object):
            mode = "live"

            def __init__(self):
                self._config = OpenAIClientConfig(
                    endpoint="https://gateway.example.invalid/v1",
                    api_key=long_secret,
                    model_id="synthetic-model",
                    max_output_tokens=4096,
                    verify_tls=True,
                )

            def complete(self, request):
                raise err

        report = doctor_probe(BoomClient())
        self.assertFalse(report.ok)
        self.assertIn("probe failed", report.detail)
        self.assertNotIn(long_secret, report.detail)
        self.assertNotIn("aaaaaaaa", report.detail)
        rendered = report.render()
        self.assertNotIn(long_secret, rendered)
        self.assertNotIn("aaaaaaaa", rendered)
        from oar.doctor import _llm_check_detail

        # report._secrets alone must be enough (no separate secrets_list).
        check = _llm_check_detail(report)
        self.assertNotIn(long_secret, check)
        self.assertNotIn("aaaaaaaa", check)
        self.assertIn("probe failed", check)

    def test_format_llm_diagnostic_never_emits_authorization(self):
        exc = LLMTransportError("gateway transport failed", run_id="r", model="qwen")
        exc.__cause__ = urllib.error.URLError("Authorization: Bearer " + SECRET)
        text = format_llm_diagnostic(exc, secrets_list=[SECRET], debug=True)
        self.assertNotIn(SECRET, text)
        self.assertNotIn("Bearer " + SECRET, text)

    def test_cli_doctor_mock_and_live(self):
        stdout = io.StringIO()
        with redirect_stdout(stdout):
            self.assertEqual(main(["doctor", "--llm", "mock"]), 0)
        self.assertIn("mode=mock", stdout.getvalue())
        self.assertIn("not full OneDev/gateway contract acceptance", stdout.getvalue())
        stdout = io.StringIO()
        with redirect_stdout(stdout):
            self.assertEqual(main(["doctor"]), 2)
        text = stdout.getvalue()
        self.assertIn("mode=live", text)
        self.assertNotIn("mode=mock", text)

    def test_cli_doctor_blank_model_is_clean_error_exit_2(self):
        stdout, stderr = io.StringIO(), io.StringIO()
        with redirect_stdout(stdout), redirect_stderr(stderr):
            self.assertEqual(main(["doctor", "--llm", "mock", "--model", "  "]), 2)
        combined = stdout.getvalue() + stderr.getvalue()
        self.assertIn("--model must not be empty", combined)
        self.assertNotIn("Traceback", combined)


if __name__ == "__main__":
    unittest.main()
