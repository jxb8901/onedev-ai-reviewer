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

    def read(self, size=-1):
        return self._buf.read(size)

    def getcode(self):
        return self.status

    def __enter__(self):
        return self

    def __exit__(self, *args):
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


if __name__ == "__main__":
    unittest.main()
