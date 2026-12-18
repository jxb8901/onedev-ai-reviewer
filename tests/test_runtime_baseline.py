"""Synthetic tests for OAR-29 runtime / HTTPS / OpenAI-compatible baseline.

Offline only: fake openers, temp CA files, no live gateway or OneDev.
Never assert on real endpoints, model IDs or credentials.
"""

from __future__ import print_function

import io
import json
import os
import tempfile
import unittest
import urllib.error
from urllib.request import Request

from oar.config import ConfigError, parse_config
from oar.http import (
    HttpRedirectError,
    TlsConfigError,
    TlsSettings,
    build_opener,
    build_ssl_context,
    join_openai_chat_url,
    join_url,
    redact_secrets,
    request_json,
    validate_tls_settings,
)
from oar.llm import (
    MODEL_ALIASES,
    ChatRequest,
    EmptyResponseError,
    LLMHttpError,
    LLMTimeoutError,
    MalformedResponseError,
    Message,
    MockLLMClient,
    OpenAIClientConfig,
    OpenAICompatibleClient,
    TruncatedResponseError,
    doctor_probe,
    parse_chat_response,
)

SECRET = "synthetic-secret-value-oar29"


def _payload(**overrides):
    base = {
        "id": "req-synthetic-1",
        "model": "synthetic-actual-model",
        "choices": [
            {
                "message": {"role": "assistant", "content": "ok"},
                "finish_reason": "stop",
            }
        ],
        "usage": {
            "prompt_tokens": 3,
            "completion_tokens": 1,
            "total_tokens": 4,
        },
    }
    base.update(overrides)
    return base


class FakeResponse(object):
    def __init__(self, body, status=200, headers=None):
        self._buf = io.BytesIO(body)
        self.status = status
        self.headers = headers or {}
        self.closed = False

    def read(self, size=-1):
        return self._buf.read(size)

    def getcode(self):
        return self.status

    def close(self):
        self.closed = True

    def __enter__(self):
        return self

    def __exit__(self, *args):
        self.close()
        return None


class UrlJoinTests(unittest.TestCase):
    def test_openai_join_base_and_full(self):
        base = join_openai_chat_url("https://gateway.example.invalid/v1")
        self.assertEqual(
            base, "https://gateway.example.invalid/v1/chat/completions"
        )
        full = join_openai_chat_url(
            "https://gateway.example.invalid/v1/chat/completions"
        )
        self.assertEqual(full, base)
        # No duplicate /v1 when base already ends with chat/completions.
        self.assertNotIn("/v1/v1/", full)

    def test_openai_join_rejects_credentials_and_query(self):
        with self.assertRaises(ValueError):
            join_openai_chat_url(
                "https://user:pass@gateway.example.invalid/v1"
            )
        with self.assertRaises(ValueError):
            join_openai_chat_url("https://gateway.example.invalid/v1?x=1")

    def test_generic_join(self):
        self.assertEqual(
            join_url("https://onedev.example.invalid", "/~api/pulls"),
            "https://onedev.example.invalid/~api/pulls",
        )


class TlsSettingsTests(unittest.TestCase):
    def test_defaults_verify_true(self):
        settings = TlsSettings()
        self.assertTrue(settings.verify)
        self.assertFalse(settings.warns_insecure())
        ctx = build_ssl_context(settings)
        self.assertTrue(ctx.verify_mode)

    def test_custom_ca_and_conflict(self):
        with tempfile.NamedTemporaryFile(suffix=".pem") as handle:
            handle.write(b"-----BEGIN CERTIFICATE-----\nMIIB\n")
            handle.flush()
            settings = validate_tls_settings(
                verify=True, ca_file=handle.name
            )
            self.assertEqual(settings.ca_file, handle.name)
            with self.assertRaises(TlsConfigError):
                validate_tls_settings(verify=False, ca_file=handle.name)

    def test_verify_false_and_security_level_warn(self):
        settings = validate_tls_settings(
            verify=False, security_level=1
        )
        self.assertTrue(settings.warns_insecure())
        warnings = settings.warning_messages("llm")
        self.assertEqual(len(warnings), 2)
        self.assertTrue(any("verify=false" in w for w in warnings))
        self.assertTrue(any("security level" in w for w in warnings))
        # Independent contexts: building two openers must not share state.
        a = build_opener(TlsSettings(verify=True))
        b = build_opener(TlsSettings(verify=False))
        self.assertIsNot(a, b)


class AliasAndPaginationConfigTests(unittest.TestCase):
    def test_both_aliases_present(self):
        self.assertEqual(MODEL_ALIASES, ("qwen", "deepseek"))
        raw = {
            "version": 1,
            "default_model": "qwen",
            "models": {
                "qwen": {
                    "enabled": True,
                    "endpoint": "https://gateway.example.invalid/v1",
                    "api_key_env": "OAR_QWEN_API_KEY",
                },
                "deepseek": {
                    "enabled": True,
                    "endpoint": "https://gateway.example.invalid/v1",
                    "api_key_env": "OAR_DEEPSEEK_API_KEY",
                },
            },
        }
        config = parse_config(raw, source="test")
        self.assertEqual(config.models["qwen"].context_limit_tokens, 131072)
        self.assertEqual(config.models["qwen"].max_output_tokens, 16000)
        self.assertEqual(config.models["deepseek"].context_limit_tokens, 131072)

    def test_tls_conflict_rejected_in_config(self):
        raw = {
            "version": 1,
            "models": {"qwen": {"enabled": True}},
            "tls": {
                "llm": {"verify": False, "ca_file": "/tmp/synthetic-ca.pem"}
            },
        }
        with self.assertRaises(ConfigError):
            parse_config(raw, source="test")


class OpenAICompatibleClientTests(unittest.TestCase):
    def _client(self, handler, **kwargs):
        calls = []

        def opener(request, timeout=None):
            calls.append((request, timeout))
            return handler(request, timeout)

        cfg = OpenAIClientConfig(
            endpoint=kwargs.pop(
                "endpoint", "https://gateway.example.invalid/v1"
            ),
            api_key=SECRET,
            timeout_seconds=kwargs.pop("timeout_seconds", 5.0),
            **kwargs
        )
        return OpenAICompatibleClient(cfg, opener=opener), calls

    def test_both_aliases_via_request_model(self):
        for alias in MODEL_ALIASES:
            with self.subTest(alias=alias):

                def handler(request, timeout):
                    body = json.loads(request.data.decode("utf-8"))
                    self.assertEqual(body["stream"], False)
                    self.assertIn("Authorization", request.headers)
                    self.assertTrue(
                        request.headers["Authorization"].startswith("Bearer ")
                    )
                    self.assertNotIn(
                        SECRET, repr(OpenAICompatibleClient)
                    )
                    return FakeResponse(json.dumps(_payload()).encode())

                client, _ = self._client(handler)
                response = client.complete(
                    ChatRequest(
                        model=alias,
                        messages=(Message("user", "ping"),),
                        run_id="run-1",
                    )
                )
                self.assertEqual(response.mode, "live")
                self.assertEqual(response.finish_reason, "stop")

    def test_timeout_normalized(self):
        def handler(request, timeout):
            raise urllib.error.URLError(TimeoutError("timed out " + SECRET))

        client, calls = self._client(handler, timeout_seconds=2.5)
        with self.assertRaises(LLMTimeoutError) as ctx:
            client.complete(
                ChatRequest(
                    model="qwen",
                    messages=(Message("user", "ping"),),
                    run_id="run-1",
                )
            )
        self.assertNotIn(SECRET, str(ctx.exception))
        self.assertEqual(calls[0][1], 2.5)
        self.assertEqual(ctx.exception.timeout_seconds, 2.5)
        self.assertEqual(ctx.exception.retries, 0)
        self.assertIsNotNone(ctx.exception.elapsed_ms)
        self.assertIn(ctx.exception.timeout_kind, ("connect", "read", "unknown"))

    def test_redirect_rejected_no_credential_forward(self):
        def handler(request, timeout):
            raise urllib.error.HTTPError(
                url=request.full_url,
                code=302,
                msg="redirect",
                hdrs=None,
                fp=io.BytesIO(b""),
            )

        client, _ = self._client(handler)
        with self.assertRaises(LLMHttpError) as ctx:
            client.complete(
                ChatRequest(
                    model="qwen",
                    messages=(Message("user", "ping"),),
                    run_id="run-1",
                )
            )
        self.assertEqual(ctx.exception.http_status, 302)
        self.assertNotIn(SECRET, ctx.exception.diagnostic())

    def test_malformed_truncated_empty(self):
        def bad(body):
            def handler(request, timeout):
                return FakeResponse(body)

            return handler

        client, _ = self._client(bad(b"not-json-" + SECRET.encode()))
        with self.assertRaises(MalformedResponseError) as ctx:
            client.complete(
                ChatRequest(
                    model="qwen",
                    messages=(Message("user", "ping"),),
                    run_id="run-1",
                )
            )
        self.assertNotIn(SECRET, str(ctx.exception))

        truncated = json.dumps(
            _payload(
                choices=[
                    {
                        "message": {"content": "partial"},
                        "finish_reason": "length",
                    }
                ]
            )
        ).encode()
        client, _ = self._client(bad(truncated))
        with self.assertRaises(TruncatedResponseError):
            client.complete(
                ChatRequest(
                    model="qwen",
                    messages=(Message("user", "ping"),),
                    run_id="run-1",
                )
            )

        empty = json.dumps(
            _payload(
                choices=[
                    {"message": {"content": " "}, "finish_reason": "stop"}
                ]
            )
        ).encode()
        client, _ = self._client(bad(empty))
        with self.assertRaises(EmptyResponseError):
            client.complete(
                ChatRequest(
                    model="qwen",
                    messages=(Message("user", "ping"),),
                    run_id="run-1",
                )
            )

    def test_missing_usage_and_reasoning_separated(self):
        body = _payload()
        del body["usage"]
        body["choices"][0]["message"]["reasoning_content"] = "think quietly"
        response = parse_chat_response(body, requested_model="qwen", mode="live")
        self.assertIsNone(response.usage.total_tokens)
        self.assertEqual(response.content, "ok")
        self.assertEqual(response.reasoning, "think quietly")
        self.assertNotIn("think quietly", response.content)

    def test_redaction_helper(self):
        text = "Authorization: Bearer {0}".format(SECRET)
        self.assertNotIn(SECRET, redact_secrets(text, (SECRET,)))

    def test_doctor_live_transport_note(self):
        def handler(request, timeout):
            return FakeResponse(json.dumps(_payload()).encode())

        client, _ = self._client(handler)
        report = doctor_probe(client)
        self.assertTrue(report.ok)
        self.assertEqual(report.mode, "live")
        self.assertIn("unverified", report.render())


class OneDevPaginationOffsetCountTests(unittest.TestCase):
    def test_query_uses_offset_count(self):
        from oar.clients.onedev import (
            OneDevClient,
            OneDevClientConfig,
            OneDevCredentials,
        )

        seen = {}

        def opener(request, timeout=None):
            seen["url"] = request.full_url
            seen["auth"] = request.headers.get("Authorization", "")
            return FakeResponse(json.dumps([]).encode())

        client = OneDevClient(
            OneDevClientConfig(
                base_url="https://onedev.example.invalid",
                credentials=OneDevCredentials("bot", SECRET),
                verify_tls=True,
            ),
            opener=opener,
        )
        client.query_pull_requests("number is 1", offset=20, count=5)
        self.assertIn("offset=20", seen["url"])
        self.assertIn("count=5", seen["url"])
        self.assertNotIn(SECRET, seen["url"])


class IndependentTlsContextsTests(unittest.TestCase):
    def test_onedev_and_llm_tls_are_independent_in_config(self):
        raw = {
            "version": 1,
            "models": {"qwen": {"enabled": True}},
            "tls": {
                "onedev": {"verify": True},
                "llm": {"verify": False, "security_level": 1},
            },
        }
        config = parse_config(raw, source="test")
        self.assertTrue(config.tls.onedev_verify)
        self.assertFalse(config.tls.llm_verify)
        warnings = config.tls.warning_messages()
        self.assertTrue(any(w.startswith("llm:") for w in warnings))
        self.assertFalse(any(w.startswith("onedev:") for w in warnings))


class AdaptiveBudgetTests(unittest.TestCase):
    def test_sample_aliases_and_omitted_cap(self):
        from oar.budget import plan_adaptive_budget, unified_output_reserve

        raw = {
            "version": 1,
            "models": {
                "qwen": {
                    "enabled": True,
                    "context_length": 131072,
                    "max_context_length": 196608,
                    "server_context_limit": 262144,
                    "max_output_tokens": 16000,
                    "safety_margin_ratio": 0.15,
                },
                "deepseek": {
                    "enabled": True,
                    "context_length": 131072,
                    "max_context_length": 524288,
                    "server_context_limit": 1048576,
                    "max_output_tokens": 16000,
                    "safety_margin_ratio": 0.15,
                },
            },
        }
        config = parse_config(raw, source="test")
        self.assertEqual(config.models["qwen"].max_context_length, 196608)
        self.assertEqual(
            config.models["deepseek"].server_context_limit, 1048576
        )
        # Omitted cap: max defaults to context_length (no expansion).
        plain = parse_config(
            {
                "version": 1,
                "models": {
                    "qwen": {
                        "enabled": True,
                        "context_length": 8192,
                        "max_output_tokens": 100,
                        "safety_margin_ratio": 0.1,
                    }
                },
                "knowledge": {"reasoning_reserve_tokens": 0},
            },
            source="test",
        )
        self.assertEqual(plain.models["qwen"].max_context_length, 8192)
        reserve = unified_output_reserve(16000, 2048)
        self.assertEqual(reserve, 18048)
        plan = plan_adaptive_budget(
            1000,
            8192,
            max_context_length=8192,
            safety_margin_ratio=0.1,
            output_reserve_tokens=100,
        )
        self.assertTrue(plan.fits)
        self.assertFalse(plan.expanded)
        self.assertEqual(plan.effective_context, 8192)

    def test_decimal_exact_boundary_and_minimal_c(self):
        from decimal import Decimal

        from oar.budget import (
            ceil_div_exact,
            choose_effective_context,
            margin_tokens,
            plan_adaptive_budget,
        )

        # ceil((P+O)/(1-r)) via Decimal, not float.
        self.assertEqual(
            ceil_div_exact(800, Decimal("0.8")), 1000
        )
        self.assertEqual(margin_tokens(1000, Decimal("0.2")), 200)
        # Exact boundary at base: P=700, O=100, r=0.2 → P+O=800 = C*(1-r).
        c, expanded, fits, margin = choose_effective_context(
            700, 100, Decimal("0.2"), 1000, 2000
        )
        self.assertEqual(c, 1000)
        self.assertFalse(expanded)
        self.assertTrue(fits)
        self.assertEqual(margin, 200)
        self.assertEqual(700 + 100 + margin, c)
        # Minimal C above base: need ceil(1600/0.8)=2000.
        c2, expanded2, fits2, margin2 = choose_effective_context(
            1500, 100, Decimal("0.2"), 1000, 5000
        )
        self.assertEqual(c2, 2000)
        self.assertTrue(expanded2)
        self.assertTrue(fits2)
        self.assertEqual(1500 + 100 + margin2, c2)
        # Ratio that used to stress float: 0.15.
        plan = plan_adaptive_budget(
            100000,
            131072,
            max_context_length=196608,
            safety_margin_ratio=0.15,
            output_reserve_tokens=18048,
        )
        self.assertTrue(plan.fits)
        self.assertEqual(
            plan.estimated_input_tokens
            + plan.output_reserve_tokens
            + plan.margin_tokens,
            plan.effective_context
            if plan.estimated_input_tokens
            + plan.output_reserve_tokens
            + plan.margin_tokens
            <= plan.effective_context
            else plan.effective_context,
        )
        self.assertLessEqual(
            plan.estimated_input_tokens
            + plan.output_reserve_tokens
            + plan.margin_tokens,
            plan.effective_context,
        )

    def test_standalone_capacity_uses_cap_not_premature_base(self):
        from oar.budget import capacity_at_cap, plan_adaptive_budget
        from oar.knowledge import ContextBudget

        # Cap is 2x base; already_used alone must not collapse to base room.
        at_cap = capacity_at_cap(
            1000,
            max_context_length=2000,
            safety_margin_ratio=0.2,
            output_reserve_tokens=100,
            already_used=0,
        )
        # Room at cap: 2000 - 100 - ceil(2000*0.2)=400 → 1500.
        self.assertEqual(at_cap, 1500)
        premature = plan_adaptive_budget(
            0,
            1000,
            max_context_length=2000,
            safety_margin_ratio=0.2,
            output_reserve_tokens=100,
        )
        # Planning with P=0 stays at base; capacity_at_cap is larger.
        base_room = (
            premature.effective_context
            - premature.output_reserve_tokens
            - premature.margin_tokens
        )
        self.assertEqual(premature.effective_context, 1000)
        self.assertGreater(at_cap, base_room)
        budget = ContextBudget(
            context_limit_tokens=1000,
            max_context_length=2000,
            output_reserve_tokens=100,
            safety_margin_ratio=0.2,
        )
        self.assertEqual(budget.available_bytes(), 1500)

    def test_expansion_boundary_and_mandatory_overflow(self):
        from oar.budget import plan_adaptive_budget
        from oar.reviewer import (
            ExecutionStatus,
            ReviewEngine,
            ReviewInput,
            Verdict,
        )

        plan = plan_adaptive_budget(
            700,
            1000,
            max_context_length=2000,
            safety_margin_ratio=0.2,
            output_reserve_tokens=100,
        )
        self.assertTrue(plan.fits)
        self.assertFalse(plan.expanded)

        expanded = plan_adaptive_budget(
            1500,
            1000,
            max_context_length=5000,
            safety_margin_ratio=0.2,
            output_reserve_tokens=100,
        )
        self.assertTrue(expanded.fits)
        self.assertTrue(expanded.expanded)
        self.assertEqual(expanded.effective_context, 2000)

        overflow = plan_adaptive_budget(
            9000,
            1000,
            max_context_length=2000,
            safety_margin_ratio=0.2,
            output_reserve_tokens=100,
            pruned_optional=True,
        )
        self.assertFalse(overflow.fits)
        self.assertTrue(overflow.mandatory_overflow)

        class HugeLLM(object):
            def complete(self, request):
                raise AssertionError("LLM must not be called on overflow")

        engine = ReviewEngine(
            HugeLLM(),
            context_limit_tokens=200,
            max_context_length=200,
            output_reserve_tokens=50,
            safety_margin_ratio=0.15,
        )
        review = ReviewInput(
            project="p",
            pr_number=1,
            title="t",
            description="d" * 5000,
            source_sha="a" * 40,
            target_sha="b" * 40,
            merge_base_sha="c" * 40,
            diff="x" * 5000,
            changed_paths=("a.py",),
            diff_complete=True,
            diff_truncated=False,
            diff_empty=False,
            diff_byte_length=5000,
            diff_evidence_source="synthetic",
        )
        report = engine.run(review, model="qwen")
        self.assertIs(report.status, ExecutionStatus.INCOMPLETE)
        self.assertIs(report.verdict, Verdict.UNDETERMINED)
        self.assertIsNotNone(engine._last_budget)
        self.assertFalse(engine._last_budget.fits)
        diagnostics = report.render_diagnostics()
        self.assertIn("stage=context", diagnostics)
        self.assertIn("bound_kind=adaptive_budget", diagnostics)
        self.assertIn("reason=adaptive_budget:", diagnostics)
        self.assertIn("estimated_input_tokens=", diagnostics)
        self.assertIn("context_length=", diagnostics)
        self.assertIn("effective_context=", diagnostics)
        self.assertIn("max_context_length=", diagnostics)
        self.assertIn("output_reserve_tokens=", diagnostics)
        self.assertIn("safety_margin_ratio=", diagnostics)
        self.assertIn("fits=False", diagnostics)
        self.assertIsNotNone(report.diagnostics)
        stage = report.diagnostics.stages[-1]
        self.assertIn("estimated_input_tokens", stage.extra)
        self.assertIn(
            "estimated_input_tokens={0}".format(
                stage.extra["estimated_input_tokens"]
            ),
            diagnostics,
        )

    def test_unified_reserve_cross_validated_with_knowledge(self):
        # max_output alone would pass; + reasoning reserve must fail floor.
        with self.assertRaises(ConfigError) as ctx:
            parse_config(
                {
                    "version": 1,
                    "models": {
                        "qwen": {
                            "context_length": 1000,
                            "max_output_tokens": 700,
                            "safety_margin_ratio": 0.15,
                        }
                    },
                    "knowledge": {"reasoning_reserve_tokens": 200},
                },
                source="test",
            )
        self.assertIn("unified", str(ctx.exception).lower())
        # Null max_output uses default 16000 + reasoning against small context.
        with self.assertRaises(ConfigError):
            parse_config(
                {
                    "version": 1,
                    "models": {
                        "qwen": {
                            "context_length": 20000,
                            "max_output_tokens": None,
                            "safety_margin_ratio": 0.15,
                        }
                    },
                    "knowledge": {"reasoning_reserve_tokens": 2048},
                },
                source="test",
            )
        # Happy path with unified reserve.
        ok = parse_config(
            {
                "version": 1,
                "models": {
                    "qwen": {
                        "context_length": 131072,
                        "max_output_tokens": 16000,
                        "safety_margin_ratio": 0.15,
                    }
                },
                "knowledge": {"reasoning_reserve_tokens": 2048},
            },
            source="test",
        )
        self.assertEqual(ok.knowledge.reasoning_reserve_tokens, 2048)

    def test_invalid_adaptive_config_rejected(self):
        with self.assertRaises(ConfigError):
            parse_config(
                {
                    "version": 1,
                    "models": {
                        "qwen": {
                            "context_length": 1000,
                            "max_context_length": 500,
                            "max_output_tokens": 10,
                        }
                    },
                },
                source="test",
            )
        with self.assertRaises(ConfigError):
            parse_config(
                {
                    "version": 1,
                    "models": {
                        "qwen": {
                            "context_length": 1000,
                            "max_context_length": 2000,
                            "server_context_limit": 1500,
                            "max_output_tokens": 10,
                        }
                    },
                },
                source="test",
            )


class HttpTransportDetailTests(unittest.TestCase):
    def test_redirect_handler_returns_none(self):
        from oar.http import RejectRedirectHandler

        handler = RejectRedirectHandler()
        req = Request("https://gateway.example.invalid/v1/chat/completions")
        self.assertIsNone(
            handler.redirect_request(
                req,
                FakeResponse(b""),
                302,
                "Found",
                {},
                "https://evil.example.invalid/steal",
            )
        )

    def test_http_error_closed_and_status_preserved_on_oversize(self):
        from oar.http import HttpError

        closed = []

        class ClosingHTTPError(urllib.error.HTTPError):
            def close(self):
                closed.append(True)

        def opener(request, timeout=None):
            err = ClosingHTTPError(
                url=request.full_url,
                code=503,
                msg="unavailable",
                hdrs=None,
                fp=io.BytesIO(b"x" * 100),
            )
            raise err

        with self.assertRaises(HttpError) as ctx:
            request_json(
                "GET",
                "https://onedev.example.invalid/~api/version",
                opener,
                max_response_bytes=16,
                expect_json=False,
            )
        self.assertEqual(ctx.exception.http_status, 503)
        self.assertTrue(closed)

        # Success path: oversized body preserves status.
        def big_opener(request, timeout=None):
            return FakeResponse(b"y" * 100, status=201)

        with self.assertRaises(HttpError) as ctx2:
            request_json(
                "GET",
                "https://onedev.example.invalid/~api/version",
                big_opener,
                max_response_bytes=16,
                expect_json=False,
            )
        self.assertEqual(ctx2.exception.http_status, 201)

    def test_request_json_returns_actual_status(self):
        def opener(request, timeout=None):
            return FakeResponse(
                json.dumps({"ok": True}).encode(), status=201
            )

        result = request_json(
            "POST",
            "https://gateway.example.invalid/v1/chat/completions",
            opener,
            body={"ping": True},
        )
        self.assertEqual(result.status, 201)
        self.assertEqual(result.body, {"ok": True})


class LiveHttpToReviewE2ETests(unittest.TestCase):
    def test_live_transport_into_review_engine(self):
        from oar.llm import Usage
        from oar.reviewer import (
            ExecutionStatus,
            ReviewEngine,
            ReviewInput,
            Verdict,
        )

        review_body = {
            "version": 1,
            "summary": "Synthetic live-path review.",
            "coverage": "complete",
            "findings": [],
        }
        gateway = _payload(
            choices=[
                {
                    "message": {
                        "role": "assistant",
                        "content": json.dumps(review_body),
                    },
                    "finish_reason": "stop",
                }
            ]
        )
        # Missing usage is allowed.
        del gateway["usage"]

        def opener(request, timeout=None):
            return FakeResponse(json.dumps(gateway).encode(), status=200)

        client = OpenAICompatibleClient(
            OpenAIClientConfig(
                endpoint="https://gateway.example.invalid/v1",
                api_key=SECRET,
                max_output_tokens=16000,
            ),
            opener=opener,
        )
        engine = ReviewEngine(
            client,
            context_limit_tokens=131072,
            max_context_length=131072,
            output_reserve_tokens=18048,
            safety_margin_ratio=0.15,
        )
        diff_text = "diff --git a/x b/x\n"
        review = ReviewInput(
            project="demo",
            pr_number=29,
            title="synthetic",
            description="",
            source_sha="a" * 40,
            target_sha="b" * 40,
            merge_base_sha="c" * 40,
            diff=diff_text,
            changed_paths=("x",),
            diff_complete=True,
            diff_truncated=False,
            diff_empty=False,
            diff_byte_length=len(diff_text.encode("utf-8")),
            diff_evidence_source="synthetic",
        )
        report = engine.run(review, model="qwen")
        self.assertIs(report.status, ExecutionStatus.COMPLETED)
        self.assertEqual(report.mode, "live")
        self.assertIsInstance(report.usage, Usage)
        self.assertIsNone(report.usage.total_tokens)
        self.assertIs(report.verdict, Verdict.NO_FINDINGS)


class DoctorTlsWiringTests(unittest.TestCase):
    def test_doctor_onedev_uses_config_tls(self):
        from oar.doctor import check_onedev
        from oar.config import ServiceTlsConfig

        tls = ServiceTlsConfig(onedev_verify=False, onedev_security_level=1)
        result = check_onedev(
            connect=False,
            environ={
                "OAR_ONEDEV_URL": "https://onedev.example.invalid",
                "OAR_ONEDEV_USER": "bot",
                "OAR_ONEDEV_TOKEN": SECRET,
            },
            tls=tls,
        )
        self.assertTrue(result.ok)
        self.assertIn("WARN", result.detail)
        self.assertIn("verify=false", result.detail)


if __name__ == "__main__":
    unittest.main()

