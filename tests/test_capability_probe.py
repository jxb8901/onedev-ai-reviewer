"""Synthetic HTTP fixtures for #30 capability and limits probes.

Offline only: injected openers, fictional endpoints, no live gateway.
"""

from __future__ import print_function

import hashlib
import io
import json
import os
import ssl
import tempfile
import unittest
import urllib.error
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path

from oar.capability_probe import (
    UNKNOWN,
    VERIFIED_SUPPORTED,
    VERIFIED_UNSUPPORTED,
    ProbeBudget,
    run_capability_probe,
)
from oar.cli import main
from oar.config import load_config
import oar.cli as cli_mod

REPO_ROOT = Path(__file__).resolve().parents[1]
SECRET = "synthetic-probe-secret-value"
REASONING_SECRET = "synthetic-reasoning-must-not-leak"
ALIASES = ("qwen", "deepseek")
ENV_KEYS = {
    "qwen": "OAR_QWEN_API_KEY",
    "deepseek": "OAR_DEEPSEEK_API_KEY",
}


class FakeResponse(object):
    def __init__(self, body, status=200):
        self._buf = io.BytesIO(body)
        self.status = status

    def read(self, size=-1):
        return self._buf.read(size)

    def getcode(self):
        return self.status

    def close(self):
        return None


def _http_error(url, code, body=b'{"error":"synthetic"}'):
    return urllib.error.HTTPError(
        url=url,
        code=code,
        msg="error",
        hdrs=None,
        fp=io.BytesIO(body),
    )


def _payload(
    content="ok",
    finish_reason="stop",
    tool_calls=None,
    usage=None,
    reasoning=None,
    request_id="req-probe-1",
    model="synthetic-actual-model",
):
    message = {"role": "assistant", "content": content}
    if tool_calls is not None:
        message["tool_calls"] = tool_calls
        if content is None:
            message["content"] = None
    if reasoning is not None:
        message["reasoning_content"] = reasoning
    payload = {
        "id": request_id,
        "model": model,
        "choices": [{"message": message, "finish_reason": finish_reason}],
    }
    if usage is not False:
        payload["usage"] = usage or {
            "prompt_tokens": 12,
            "completion_tokens": 4,
            "total_tokens": 16,
        }
    return payload


def _extract_token(body, marker, length):
    blob = json.dumps(body)
    idx = blob.find(marker)
    if idx < 0:
        return ""
    return blob[idx : idx + length]


def _extract_nonce(body):
    return _extract_token(body, "oarprobe", 20)


def _extract_challenge(body):
    return _extract_token(body, "oarchal", 19)


class ScriptedGateway(object):
    """Deterministic chat/completions fake for both aliases."""

    def __init__(self, mode="native_ok", usage=None, reasoning=None):
        self.mode = mode
        self.usage = usage
        self.reasoning = reasoning
        self.bodies = []
        self.calls = 0
        self.timeouts = []
        self.last_timeout = None

    def __call__(self, request, timeout=None):
        self.calls += 1
        raw = request.data or b"{}"
        body = json.loads(raw.decode("utf-8"))
        self.bodies.append(body)
        self.timeouts.append(timeout)
        nonce = _extract_nonce(body)
        challenge = _extract_challenge(body)
        url = request.full_url
        self.last_timeout = timeout
        if self.mode == "auth":
            raise _http_error(url, 401)
        if self.mode == "rate_limit":
            raise _http_error(url, 429)
        if self.mode == "server_error":
            raise _http_error(url, 503)
        if self.mode == "timeout":
            raise urllib.error.URLError(TimeoutError("timed out"))
        if self.mode == "tls":
            raise urllib.error.URLError(
                ssl.SSLError("certificate verify failed " + SECRET)
            )
        if self.mode == "generic_400" and "tools" in body:
            raise _http_error(url, 400, b'{"error":"synthetic"}')
        if self.mode == "native_unsupported_json_ok" and "tools" in body:
            raise _http_error(
                url, 400, b'{"error":{"message":"tools are not supported"}}'
            )
        if self.mode == "native_continue_400":
            messages = body.get("messages") or []
            if any(isinstance(m, dict) and m.get("role") == "tool" for m in messages):
                raise _http_error(url, 400, b'{"error":"synthetic"}')
        if self.mode == "rate_limit_tools_body" and "tools" in body:
            raise _http_error(
                url, 429, b'{"error":{"message":"tool_choice rate limited"}}'
            )
        if self.mode == "server_error_tools_body" and "tools" in body:
            raise _http_error(
                url, 503, b'{"error":{"message":"tool_choice unavailable"}}'
            )
        if self.mode == "invalid_tool_choice" and "tools" in body:
            raise _http_error(
                url, 400, b'{"error":{"message":"invalid tool_choice value"}}'
            )
        messages_now = body.get("messages") or []
        has_tool_role = any(
            isinstance(m, dict) and m.get("role") == "tool" for m in messages_now
        )
        forced = body.get("tool_choice")
        if (
            has_tool_role
            and isinstance(forced, dict)
            and forced.get("type") == "function"
        ):
            payload = _payload(
                content=None,
                finish_reason="tool_calls",
                tool_calls=[
                    {
                        "id": "call_forced",
                        "type": "function",
                        "function": {
                            "name": "echo_nonce",
                            "arguments": json.dumps({"nonce": nonce}),
                        },
                    }
                ],
                usage=self.usage,
                reasoning=self.reasoning,
            )
            return FakeResponse(json.dumps(payload).encode("utf-8"))
        if self.mode == "reasoning_required_http":
            messages = body.get("messages") or []
            assistants = [
                m
                for m in messages
                if isinstance(m, dict) and m.get("role") == "assistant"
            ]
            if assistants and "reasoning_content" not in assistants[-1]:
                raise _http_error(
                    url,
                    400,
                    b'{"error":{"message":"reasoning_content is required"}}',
                )
        messages = body.get("messages") or []
        has_tools = "tools" in body
        has_tool_role = any(
            isinstance(m, dict) and m.get("role") == "tool" for m in messages
        )
        user_text = " ".join(
            m.get("content") or ""
            for m in messages
            if isinstance(m, dict) and m.get("role") == "user"
        )
        assistant_present = any(
            isinstance(m, dict) and m.get("role") == "assistant" for m in messages
        )

        if has_tools and not has_tool_role:
            if self.mode == "missing_tool_id":
                payload = _payload(
                    content=None,
                    finish_reason="tool_calls",
                    tool_calls=[
                        {
                            "type": "function",
                            "function": {
                                "name": "echo_nonce",
                                "arguments": json.dumps({"nonce": nonce}),
                            },
                        }
                    ],
                    usage=self.usage,
                    reasoning=self.reasoning,
                )
                return FakeResponse(json.dumps(payload).encode("utf-8"))
            if self.mode == "malformed_tool_args":
                payload = _payload(
                    content=None,
                    finish_reason="tool_calls",
                    tool_calls=[
                        {
                            "id": "call_1",
                            "type": "function",
                            "function": {
                                "name": "echo_nonce",
                                "arguments": json.dumps(
                                    {"nonce": nonce, "extra": "nope"}
                                ),
                            },
                        }
                    ],
                    usage=self.usage,
                    reasoning=self.reasoning,
                )
                return FakeResponse(json.dumps(payload).encode("utf-8"))
            calls = [
                {
                    "id": "call_1",
                    "type": "function",
                    "function": {
                        "name": "echo_nonce",
                        "arguments": json.dumps({"nonce": nonce}),
                    },
                }
            ]
            if self.mode == "multi_tool":
                calls.append(
                    {
                        "id": "call_2",
                        "type": "function",
                        "function": {
                            "name": "echo_nonce",
                            "arguments": json.dumps({"nonce": nonce}),
                        },
                    }
                )
            payload = _payload(
                content=None,
                finish_reason="tool_calls",
                tool_calls=calls,
                usage=self.usage,
                reasoning=self.reasoning,
            )
            return FakeResponse(json.dumps(payload).encode("utf-8"))

        if has_tool_role:
            if self.mode == "echo_old_nonce":
                payload = _payload(
                    content=nonce,
                    finish_reason="stop",
                    usage=self.usage,
                    reasoning=self.reasoning,
                )
                return FakeResponse(json.dumps(payload).encode("utf-8"))
            if self.mode == "truncated_final":
                payload = _payload(
                    content=challenge,
                    finish_reason="length",
                    usage=self.usage,
                    reasoning=self.reasoning,
                )
                return FakeResponse(json.dumps(payload).encode("utf-8"))
            if self.mode == "contradictory_final":
                payload = _payload(
                    content=challenge,
                    finish_reason="tool_calls",
                    tool_calls=[
                        {
                            "id": "call_final",
                            "type": "function",
                            "function": {
                                "name": "echo_nonce",
                                "arguments": json.dumps({"nonce": nonce}),
                            },
                        }
                    ],
                    usage=self.usage,
                )
                return FakeResponse(json.dumps(payload).encode("utf-8"))
            if self.mode == "ignore_tool_result":
                payload = _payload(
                    content="ignored",
                    finish_reason="stop",
                    usage=self.usage,
                )
                return FakeResponse(json.dumps(payload).encode("utf-8"))
            payload = _payload(
                content=challenge,
                finish_reason="stop",
                usage=self.usage,
                reasoning=self.reasoning,
            )
            return FakeResponse(json.dumps(payload).encode("utf-8"))

        if "single JSON object" in user_text and not assistant_present:
            if self.mode == "json_unsupported":
                payload = _payload(
                    content="I cannot do that",
                    finish_reason="stop",
                    usage=self.usage,
                )
                return FakeResponse(json.dumps(payload).encode("utf-8"))
            payload = _payload(
                content=json.dumps(
                    {"name": "echo_nonce", "arguments": {"nonce": nonce}}
                ),
                finish_reason="stop",
                usage=self.usage,
                reasoning=self.reasoning,
            )
            return FakeResponse(json.dumps(payload).encode("utf-8"))

        if "single JSON object" in user_text and assistant_present:
            if self.mode == "echo_old_nonce":
                payload = _payload(content=nonce, finish_reason="stop", usage=self.usage)
                return FakeResponse(json.dumps(payload).encode("utf-8"))
            if self.mode == "ignore_tool_result":
                payload = _payload(content="ignored", finish_reason="stop", usage=self.usage)
                return FakeResponse(json.dumps(payload).encode("utf-8"))
            if self.mode == "truncated_final":
                payload = _payload(
                    content=challenge, finish_reason="length", usage=self.usage
                )
                return FakeResponse(json.dumps(payload).encode("utf-8"))
            if self.mode == "contradictory_final":
                payload = _payload(
                    content=challenge,
                    finish_reason="tool_calls",
                    usage=self.usage,
                )
                return FakeResponse(json.dumps(payload).encode("utf-8"))
            payload = _payload(
                content=challenge,
                finish_reason="stop",
                usage=self.usage,
                reasoning=self.reasoning,
            )
            return FakeResponse(json.dumps(payload).encode("utf-8"))

        payload = _payload(
            content="ok",
            finish_reason="stop",
            usage=self.usage,
            reasoning=self.reasoning,
        )
        return FakeResponse(json.dumps(payload).encode("utf-8"))


class CapabilityProbeTests(unittest.TestCase):
    def setUp(self):
        self._env_backup = dict(os.environ)
        os.environ["OAR_QWEN_API_KEY"] = SECRET
        os.environ["OAR_DEEPSEEK_API_KEY"] = SECRET
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.config_path = Path(self.tmp.name) / "config.json"
        raw = json.loads(
            (REPO_ROOT / "config.example.json").read_text(encoding="utf-8")
        )
        raw["models"]["deepseek"]["enabled"] = True
        self.config_path.write_text(
            json.dumps(raw, indent=2) + "\n", encoding="utf-8"
        )
        self.config_digest = hashlib.sha256(self.config_path.read_bytes()).hexdigest()
        cli_mod._PROBE_OPENER_FOR_TESTS = None

    def tearDown(self):
        os.environ.clear()
        os.environ.update(self._env_backup)
        cli_mod._PROBE_OPENER_FOR_TESTS = None

    def _budget(self, **kwargs):
        values = dict(
            max_requests=6,
            max_input_tokens=8192,
            max_output_tokens=4096,
            request_timeout_s=5.0,
            total_timeout_s=30.0,
        )
        values.update(kwargs)
        return ProbeBudget(**values)

    def _run_cli(self, argv):
        stdout = io.StringIO()
        stderr = io.StringIO()
        with redirect_stdout(stdout), redirect_stderr(stderr):
            code = main(argv)
        return code, stdout.getvalue(), stderr.getvalue()

    def _assert_config_untouched(self):
        digest = hashlib.sha256(self.config_path.read_bytes()).hexdigest()
        self.assertEqual(digest, self.config_digest)

    def _assert_no_secrets(self, *blobs):
        joined = "\n".join(blobs)
        self.assertNotIn(SECRET, joined)
        self.assertNotIn(REASONING_SECRET, joined)
        self.assertNotIn("Reply with the single word", joined)
        self.assertNotIn("Bearer ", joined)

    def test_successful_native_round_trip_both_aliases(self):
        for alias in ALIASES:
            with self.subTest(alias=alias):
                gateway = ScriptedGateway(mode="native_ok")
                config = load_config(str(self.config_path))
                report = run_capability_probe(
                    config, alias, self._budget(), opener=gateway
                )
                self.assertTrue(report["ok"], report)
                self.assertEqual(
                    report["matrix"]["native_tools"], VERIFIED_SUPPORTED
                )
                self.assertEqual(
                    report["matrix"]["json_fallback"], VERIFIED_SUPPORTED
                )
                self.assertEqual(report["selected_protocol"], "native_tools")
                continue_bodies = [
                    body
                    for body in gateway.bodies
                    if any(
                        isinstance(m, dict) and m.get("role") == "tool"
                        for m in body.get("messages") or []
                    )
                ]
                self.assertTrue(continue_bodies)
                self.assertEqual(continue_bodies[0].get("tool_choice"), "auto")
                self.assertIn("tools", continue_bodies[0])
                self.assertFalse(report["config_mutated"])
                self.assertFalse(report["model_switched"])
                self.assertGreaterEqual(gateway.calls, 5)
                self.assertLessEqual(gateway.calls, 6)
                self._assert_config_untouched()

    def test_unsupported_native_successful_json_both_aliases(self):
        for alias in ALIASES:
            with self.subTest(alias=alias):
                gateway = ScriptedGateway(mode="native_unsupported_json_ok")
                config = load_config(str(self.config_path))
                report = run_capability_probe(
                    config, alias, self._budget(), opener=gateway
                )
                self.assertTrue(report["ok"], report)
                self.assertEqual(
                    report["matrix"]["native_tools"], VERIFIED_UNSUPPORTED
                )
                self.assertEqual(
                    report["matrix"]["json_fallback"], VERIFIED_SUPPORTED
                )
                self.assertEqual(report["selected_protocol"], "json_fallback")

    def test_native_unsupported_does_not_imply_json(self):
        gateway = ScriptedGateway(mode="json_unsupported")
        # Force native unsupported by rejecting tools, JSON returns prose.
        original = gateway.__call__

        def mixed(request, timeout=None):
            body = json.loads((request.data or b"{}").decode("utf-8"))
            if "tools" in body:
                raise _http_error(
                    request.full_url,
                    400,
                    b'{"error":{"message":"tools are not supported"}}',
                )
            return original(request, timeout)

        gateway.mode = "json_unsupported"
        config = load_config(str(self.config_path))
        report = run_capability_probe(
            config, "qwen", self._budget(), opener=mixed
        )
        self.assertFalse(report["ok"])
        self.assertEqual(report["matrix"]["native_tools"], VERIFIED_UNSUPPORTED)
        self.assertEqual(report["matrix"]["json_fallback"], UNKNOWN)
        self.assertIsNone(report["selected_protocol"])

    def test_reasoning_required_optional_unknown(self):
        config = load_config(str(self.config_path))
        required = ScriptedGateway(
            mode="reasoning_required_http", reasoning=REASONING_SECRET
        )
        report = run_capability_probe(
            config,
            "qwen",
            self._budget(max_requests=8, max_input_tokens=16384),
            opener=required,
            reasoning_omit=True,
        )
        self.assertEqual(report["matrix"]["reasoning_field"], "present")
        self.assertEqual(report["matrix"]["reasoning_continuation"], "required")
        blob = json.dumps(report)
        self.assertNotIn(REASONING_SECRET, blob)

        optional = ScriptedGateway(mode="native_ok", reasoning=REASONING_SECRET)
        report = run_capability_probe(
            config,
            "deepseek",
            self._budget(max_requests=8, max_input_tokens=16384),
            opener=optional,
            reasoning_omit=True,
        )
        self.assertEqual(report["matrix"]["reasoning_continuation"], "optional")

        unknown = ScriptedGateway(mode="native_ok", reasoning=REASONING_SECRET)
        report = run_capability_probe(
            config, "qwen", self._budget(), opener=unknown, reasoning_omit=False
        )
        self.assertEqual(report["matrix"]["reasoning_field"], "present")
        self.assertEqual(report["matrix"]["reasoning_continuation"], "unknown")

    def test_missing_and_malformed_usage(self):
        config = load_config(str(self.config_path))
        missing = ScriptedGateway(mode="native_ok", usage=False)
        report = run_capability_probe(
            config, "qwen", self._budget(), opener=missing
        )
        self.assertEqual(report["matrix"]["usage"], UNKNOWN)
        usage = report["calls"][0]["usage"]
        self.assertEqual(usage["prompt_tokens"], "unknown")
        self.assertEqual(usage["total_tokens"], "unknown")
        self.assertNotEqual(usage["prompt_tokens"], 0)

        malformed = ScriptedGateway(
            mode="native_ok",
            usage={"prompt_tokens": "nope", "completion_tokens": 1, "total_tokens": 2},
        )
        report = run_capability_probe(
            config, "qwen", self._budget(), opener=malformed
        )
        self.assertEqual(report["calls"][0]["usage"]["malformed"], True)
        self.assertEqual(report["matrix"]["native_tools"], UNKNOWN)

    def test_auth_tls_429_timeout_5xx_are_unknown(self):
        config = load_config(str(self.config_path))
        for mode in ("auth", "tls", "rate_limit", "timeout", "server_error"):
            with self.subTest(mode=mode):
                gateway = ScriptedGateway(mode=mode)
                report = run_capability_probe(
                    config, "qwen", self._budget(), opener=gateway
                )
                self.assertFalse(report["ok"])
                self.assertEqual(report["matrix"]["native_tools"], UNKNOWN)
                self.assertEqual(report["matrix"]["json_fallback"], UNKNOWN)
                self.assertNotEqual(
                    report["matrix"]["native_tools"], VERIFIED_UNSUPPORTED
                )
                self.assertEqual(gateway.calls, 1)

    def test_invalid_tool_id_and_args_fail_closed(self):
        config = load_config(str(self.config_path))
        for mode in ("missing_tool_id", "malformed_tool_args"):
            with self.subTest(mode=mode):
                gateway = ScriptedGateway(mode=mode)
                report = run_capability_probe(
                    config, "qwen", self._budget(), opener=gateway
                )
                self.assertEqual(report["matrix"]["native_tools"], UNKNOWN)
                self.assertNotEqual(
                    report["matrix"]["native_tools"], VERIFIED_UNSUPPORTED
                )

    def test_multiple_tool_calls_round_trip(self):
        gateway = ScriptedGateway(mode="multi_tool")
        config = load_config(str(self.config_path))
        report = run_capability_probe(
            config, "qwen", self._budget(), opener=gateway
        )
        self.assertEqual(report["matrix"]["native_tools"], VERIFIED_SUPPORTED)
        tool_bodies = [
            body
            for body in gateway.bodies
            if any(
                isinstance(m, dict) and m.get("role") == "tool"
                for m in body.get("messages") or []
            )
        ]
        self.assertTrue(tool_bodies)
        ids = [
            m.get("tool_call_id")
            for m in tool_bodies[0]["messages"]
            if m.get("role") == "tool"
        ]
        self.assertEqual(sorted(ids), ["call_1", "call_2"])

    def test_budget_exhaustion_stops_without_retry(self):
        gateway = ScriptedGateway(mode="native_ok")
        config = load_config(str(self.config_path))
        report = run_capability_probe(
            config, "qwen", self._budget(max_requests=1), opener=gateway
        )
        self.assertEqual(gateway.calls, 1)
        self.assertTrue(report["budget"]["exhausted"])
        self.assertEqual(report["budget"]["exhaust_reason"], "max_requests")
        self.assertEqual(report["matrix"]["native_tools"], UNKNOWN)

    def test_cli_json_no_secret_or_config_mutation(self):
        gateway = ScriptedGateway(mode="native_ok", reasoning=REASONING_SECRET)
        cli_mod._PROBE_OPENER_FOR_TESTS = gateway
        code, out, err = self._run_cli(
            [
                "doctor",
                "--probe-capabilities",
                "--model",
                "qwen",
                "--config",
                str(self.config_path),
                "--json",
            ]
        )
        self.assertEqual(code, 0, err + out)
        self.assertIn("native_tools=verified_supported", err)
        parsed = json.loads(out)
        self.assertEqual(parsed["alias"], "qwen")
        self.assertFalse(parsed["config_mutated"])
        self._assert_no_secrets(out, err)
        self._assert_config_untouched()

    def test_cli_requires_model_and_limits_caps(self):
        code, out, err = self._run_cli(
            ["doctor", "--probe-capabilities", "--config", str(self.config_path)]
        )
        self.assertEqual(code, 2)
        self.assertIn("--model", err)
        code, out, err = self._run_cli(
            [
                "doctor",
                "--probe-limits",
                "--model",
                "qwen",
                "--config",
                str(self.config_path),
            ]
        )
        self.assertEqual(code, 2)
        self.assertIn("explicit operator caps", err)
        code, out, err = self._run_cli(
            [
                "doctor",
                "--probe-capabilities",
                "--probe-limits",
                "--model",
                "qwen",
                "--config",
                str(self.config_path),
            ]
        )
        self.assertEqual(code, 2)
        code, out, err = self._run_cli(
            [
                "doctor",
                "--probe-capabilities",
                "--llm",
                "mock",
                "--model",
                "qwen",
                "--config",
                str(self.config_path),
            ]
        )
        self.assertEqual(code, 2)

    def test_limits_mode_short_probe_with_explicit_caps(self):
        gateway = ScriptedGateway(mode="native_ok")
        cli_mod._PROBE_OPENER_FOR_TESTS = gateway
        code, out, err = self._run_cli(
            [
                "doctor",
                "--probe-limits",
                "--model",
                "deepseek",
                "--config",
                str(self.config_path),
                "--limits-max-requests",
                "2",
                "--limits-max-input-tokens",
                "4096",
                "--limits-max-output-tokens",
                "1024",
                "--json",
            ]
        )
        self.assertEqual(code, 0, err + out)
        parsed = json.loads(out)
        self.assertEqual(parsed["kind"], "limits_probe")
        self.assertEqual(parsed["configured_server_ceiling"], 1048576)
        self.assertEqual(parsed["server_reported_limit"], "unknown")
        self.assertEqual(parsed["empirical_usable_input"], "unknown")
        self.assertEqual(parsed["empirical_usable_output"], "unknown")
        self.assertEqual(parsed["recommended_working_cap"], "unknown")
        self.assertNotEqual(parsed["observed_prompt_tokens"], "unknown")
        self.assertFalse(parsed["automatic_increase"])
        self.assertFalse(parsed["config_mutated"])
        self.assertEqual(gateway.calls, 1)
        self._assert_no_secrets(out, err)
        self._assert_config_untouched()

    def test_generic_400_is_unknown_not_unsupported(self):
        gateway = ScriptedGateway(mode="generic_400")
        config = load_config(str(self.config_path))
        report = run_capability_probe(
            config, "qwen", self._budget(), opener=gateway
        )
        self.assertEqual(report["matrix"]["native_tools"], UNKNOWN)
        self.assertNotEqual(report["matrix"]["native_tools"], VERIFIED_UNSUPPORTED)

    def test_native_continuation_400_is_unknown(self):
        gateway = ScriptedGateway(mode="native_continue_400")
        config = load_config(str(self.config_path))
        report = run_capability_probe(
            config, "qwen", self._budget(), opener=gateway
        )
        self.assertEqual(report["matrix"]["native_tools"], UNKNOWN)

    def test_false_positive_negatives_are_not_supported(self):
        config = load_config(str(self.config_path))
        for mode in (
            "echo_old_nonce",
            "ignore_tool_result",
            "truncated_final",
            "contradictory_final",
        ):
            with self.subTest(mode=mode):
                gateway = ScriptedGateway(mode=mode)
                report = run_capability_probe(
                    config, "qwen", self._budget(), opener=gateway
                )
                self.assertNotEqual(
                    report["matrix"]["native_tools"], VERIFIED_SUPPORTED
                )
                self.assertNotEqual(
                    report["matrix"]["json_fallback"], VERIFIED_SUPPORTED
                )

    def test_omit_wrong_answer_is_unknown_not_required(self):
        gateway = ScriptedGateway(
            mode="ignore_tool_result", reasoning=REASONING_SECRET
        )
        # First continuation must succeed so omit can run; use a wrapper.
        inner = ScriptedGateway(mode="native_ok", reasoning=REASONING_SECRET)
        state = {"continues": 0}

        def opener(request, timeout=None):
            body = json.loads((request.data or b"{}").decode("utf-8"))
            messages = body.get("messages") or []
            if any(isinstance(m, dict) and m.get("role") == "tool" for m in messages):
                state["continues"] += 1
                if state["continues"] > 1:
                    return gateway(request, timeout)
            return inner(request, timeout)

        config = load_config(str(self.config_path))
        report = run_capability_probe(
            config,
            "qwen",
            self._budget(max_requests=8, max_input_tokens=16384),
            opener=opener,
            reasoning_omit=True,
        )
        self.assertEqual(report["matrix"]["native_tools"], VERIFIED_SUPPORTED)
        self.assertEqual(report["matrix"]["reasoning_continuation"], UNKNOWN)

    def test_null_reasoning_is_not_usable(self):
        gateway = ScriptedGateway(mode="native_ok", reasoning=None)

        def opener(request, timeout=None):
            response = gateway(request, timeout)
            raw = response.read()
            payload = json.loads(raw.decode("utf-8"))
            payload["choices"][0]["message"]["reasoning_content"] = None
            return FakeResponse(json.dumps(payload).encode("utf-8"))

        config = load_config(str(self.config_path))
        report = run_capability_probe(
            config,
            "qwen",
            self._budget(max_requests=8, max_input_tokens=16384),
            opener=opener,
            reasoning_omit=True,
        )
        self.assertEqual(report["matrix"]["reasoning_field"], "null")
        self.assertEqual(report["matrix"]["reasoning_continuation"], UNKNOWN)

    def test_mixed_usage_keeps_total_unknown(self):
        inner = ScriptedGateway(mode="native_ok")
        state = {"n": 0}

        def opener(request, timeout=None):
            state["n"] += 1
            response = inner(request, timeout)
            raw = response.read()
            payload = json.loads(raw.decode("utf-8"))
            if state["n"] == 1:
                payload["usage"] = {
                    "prompt_tokens": 0,
                    "completion_tokens": 0,
                    "total_tokens": 0,
                }
            else:
                payload.pop("usage", None)
            return FakeResponse(json.dumps(payload).encode("utf-8"))

        config = load_config(str(self.config_path))
        report = run_capability_probe(
            config, "qwen", self._budget(), opener=opener
        )
        self.assertEqual(report["budget"]["reported_total_tokens"], "unknown")
        self.assertEqual(report["budget"]["reported_total_known_subtotal"], 0)
        self.assertFalse(report["budget"]["usage_complete"])
        self.assertEqual(report["matrix"]["usage"], UNKNOWN)

    def test_debug_emits_per_call_stderr_without_secrets(self):
        gateway = ScriptedGateway(mode="native_ok", reasoning=REASONING_SECRET)
        cli_mod._PROBE_OPENER_FOR_TESTS = gateway
        code, out, err = self._run_cli(
            [
                "doctor",
                "--probe-capabilities",
                "--model",
                "qwen",
                "--config",
                str(self.config_path),
                "--debug",
                "--json",
            ]
        )
        self.assertEqual(code, 0, err + out)
        self.assertIn("probe_call step=short_completion", err)
        self.assertIn("probe_call step=native_tool_call", err)
        self.assertNotIn("probe_call", out)
        json.loads(out)
        self._assert_no_secrets(out, err)
        self.assertEqual(gateway.calls, len(gateway.bodies))

    def test_limits_finish_reason_sanitized_everywhere(self):
        dirty = "stop\n" + SECRET + "\x00injected"

        def opener(request, timeout=None):
            payload = _payload(content="ok", finish_reason=dirty)
            return FakeResponse(json.dumps(payload).encode("utf-8"))

        cli_mod._PROBE_OPENER_FOR_TESTS = opener
        out_path = Path(self.tmp.name) / "limits.json"
        code, out, err = self._run_cli(
            [
                "doctor",
                "--probe-limits",
                "--model",
                "qwen",
                "--config",
                str(self.config_path),
                "--limits-max-requests",
                "1",
                "--limits-max-input-tokens",
                "4096",
                "--limits-max-output-tokens",
                "1024",
                "--json",
                "--debug",
                "--output",
                str(out_path),
            ]
        )
        blob = out + err + out_path.read_text(encoding="utf-8")
        self.assertNotIn(SECRET, blob)
        self.assertNotIn("\x00", blob)
        self.assertNotIn(dirty, blob)
        parsed = json.loads(out)
        self.assertNotEqual(parsed.get("finish_reason"), dirty)

    def test_request_timeout_respects_remaining_budget(self):
        gateway = ScriptedGateway(mode="native_ok")
        config = load_config(str(self.config_path))
        report = run_capability_probe(
            config,
            "qwen",
            self._budget(request_timeout_s=5.0, total_timeout_s=5.0),
            opener=gateway,
        )
        self.assertTrue(gateway.timeouts)
        for value in gateway.timeouts:
            self.assertLessEqual(value, 5.0)
        self.assertGreaterEqual(report["budget"]["requests_used"], 1)

    def test_limits_marker_failure_keeps_usable_unknown(self):
        def opener(request, timeout=None):
            body = json.loads((request.data or b"{}").decode("utf-8"))
            text = json.dumps(body)
            if "HEAD-" in text:
                payload = _payload(
                    content="no markers",
                    finish_reason="stop",
                    usage={
                        "prompt_tokens": 80,
                        "completion_tokens": 3,
                        "total_tokens": 83,
                    },
                )
            else:
                payload = _payload(content="ok", finish_reason="stop")
            return FakeResponse(json.dumps(payload).encode("utf-8"))

        cli_mod._PROBE_OPENER_FOR_TESTS = opener
        code, out, err = self._run_cli(
            [
                "doctor",
                "--probe-limits",
                "--model",
                "qwen",
                "--config",
                str(self.config_path),
                "--limits-max-requests",
                "2",
                "--limits-max-input-tokens",
                "4096",
                "--limits-max-output-tokens",
                "1024",
                "--limits-input-tokens",
                "128",
                "--json",
            ]
        )
        parsed = json.loads(out)
        self.assertEqual(parsed["marker_retrieval"], UNKNOWN)
        self.assertEqual(parsed["empirical_usable_input"], "unknown")
        self.assertEqual(parsed["recommended_working_cap"], "unknown")
        self.assertEqual(parsed["observed_prompt_tokens"], 80)
        self.assertNotEqual(code, 0)

    def test_feature_rejection_respects_status_and_stage(self):
        config = load_config(str(self.config_path))
        for mode in (
            "rate_limit_tools_body",
            "server_error_tools_body",
            "invalid_tool_choice",
            "native_continue_400",
        ):
            with self.subTest(mode=mode):
                gateway = ScriptedGateway(mode=mode)
                report = run_capability_probe(
                    config, "qwen", self._budget(), opener=gateway
                )
                self.assertEqual(report["matrix"]["native_tools"], UNKNOWN)
                self.assertNotEqual(
                    report["matrix"]["native_tools"], VERIFIED_UNSUPPORTED
                )

    def test_reasoning_results_bound_to_selected_protocol(self):
        config = load_config(str(self.config_path))
        native = ScriptedGateway(mode="native_ok", reasoning=REASONING_SECRET)
        json_gw = ScriptedGateway(mode="native_ok", reasoning=REASONING_SECRET)
        state = {"native_omit": 0}

        def mixed(request, timeout=None):
            body = json.loads((request.data or b"{}").decode("utf-8"))
            messages = body.get("messages") or []
            tool_role = any(
                isinstance(m, dict) and m.get("role") == "tool" for m in messages
            )
            assistant = [
                m
                for m in messages
                if isinstance(m, dict) and m.get("role") == "assistant"
            ]
            if tool_role and assistant and "reasoning_content" not in assistant[-1]:
                state["native_omit"] += 1
                payload = _payload(content="nope", finish_reason="stop")
                return FakeResponse(json.dumps(payload).encode("utf-8"))
            if "tools" in body or tool_role:
                return native(request, timeout)
            return json_gw(request, timeout)

        report = run_capability_probe(
            config,
            "qwen",
            self._budget(max_requests=8, max_input_tokens=16384),
            opener=mixed,
            reasoning_omit=True,
        )
        self.assertEqual(report["selected_protocol"], "native_tools")
        self.assertEqual(report["matrix"]["reasoning_continuation_native"], UNKNOWN)
        self.assertEqual(report["matrix"]["reasoning_continuation_json"], "optional")
        self.assertEqual(report["matrix"]["reasoning_continuation"], UNKNOWN)

        required = ScriptedGateway(
            mode="reasoning_required_http", reasoning=REASONING_SECRET
        )
        report = run_capability_probe(
            config,
            "qwen",
            self._budget(max_requests=6, max_input_tokens=16384),
            opener=required,
            reasoning_omit=True,
        )
        self.assertEqual(report["selected_protocol"], "native_tools")
        self.assertEqual(report["matrix"]["reasoning_continuation_native"], "required")
        self.assertEqual(report["matrix"]["reasoning_continuation_json"], UNKNOWN)
        self.assertEqual(report["matrix"]["reasoning_continuation"], "required")

    def test_limits_parser_ignores_rejected_request_value(self):
        from oar.capability_probe import parse_server_declared_limits

        parsed = parse_server_declared_limits(
            "max_tokens 65536 exceeds allowed maximum 8192"
        )
        self.assertIsNone(parsed["context"])
        self.assertIsNone(parsed["output"])
        declared = parse_server_declared_limits(
            "requested max_tokens 65536 exceeds allowed maximum output tokens 8192"
        )
        self.assertEqual(declared["output"], 8192)
        self.assertNotEqual(declared["output"], 65536)

        def opener(request, timeout=None):
            raise _http_error(
                request.full_url,
                400,
                b'{"error":{"message":"max_tokens 65536 exceeds allowed maximum 8192"}}',
            )

        cli_mod._PROBE_OPENER_FOR_TESTS = opener
        code, out, err = self._run_cli(
            [
                "doctor",
                "--probe-limits",
                "--model",
                "qwen",
                "--config",
                str(self.config_path),
                "--limits-max-requests",
                "1",
                "--limits-max-input-tokens",
                "4096",
                "--limits-max-output-tokens",
                "1024",
                "--json",
            ]
        )
        parsed_report = json.loads(out)
        self.assertEqual(parsed_report["server_reported_limit"], "unknown")
        self.assertEqual(parsed_report["server_reported_output_limit"], "unknown")
        self.assertNotEqual(parsed_report["server_reported_limit"], 65536)
        _ = code
        _ = err

    def test_output_cannot_overwrite_config_or_existing_report(self):
        gateway = ScriptedGateway(mode="native_ok")
        cli_mod._PROBE_OPENER_FOR_TESTS = gateway
        code, out, err = self._run_cli(
            [
                "doctor",
                "--probe-capabilities",
                "--model",
                "qwen",
                "--config",
                str(self.config_path),
                "--output",
                str(self.config_path),
            ]
        )
        self.assertEqual(code, 2)
        self.assertIn("trusted config", err)
        self.assertEqual(gateway.calls, 0)
        self._assert_config_untouched()

        existing = Path(self.tmp.name) / "existing-report.json"
        existing.write_text("{}\n", encoding="utf-8")
        code, out, err = self._run_cli(
            [
                "doctor",
                "--probe-capabilities",
                "--model",
                "qwen",
                "--config",
                str(self.config_path),
                "--output",
                str(existing),
            ]
        )
        self.assertEqual(code, 2)
        self.assertIn("already exists", err)
        self.assertEqual(gateway.calls, 0)
        self.assertEqual(existing.read_text(encoding="utf-8"), "{}\n")

    def test_output_exclusive_create_survives_mid_probe_race(self):
        target = Path(self.tmp.name) / "race-report.json"
        original = b"keep-me\n"

        def racing_file(request, timeout=None):
            if not target.exists():
                target.write_bytes(original)
            return ScriptedGateway(mode="native_ok")(request, timeout)

        cli_mod._PROBE_OPENER_FOR_TESTS = racing_file
        code, out, err = self._run_cli(
            [
                "doctor",
                "--probe-capabilities",
                "--model",
                "qwen",
                "--config",
                str(self.config_path),
                "--output",
                str(target),
            ]
        )
        self.assertEqual(code, 2, err + out)
        self.assertEqual(target.read_bytes(), original)
        self.assertEqual(
            hashlib.sha256(target.read_bytes()).hexdigest(),
            hashlib.sha256(original).hexdigest(),
        )

        link = Path(self.tmp.name) / "race-link.json"
        config_digest = hashlib.sha256(self.config_path.read_bytes()).hexdigest()

        def racing_symlink(request, timeout=None):
            if not link.exists() and not link.is_symlink():
                link.symlink_to(self.config_path)
            return ScriptedGateway(mode="native_ok")(request, timeout)

        cli_mod._PROBE_OPENER_FOR_TESTS = racing_symlink
        code, out, err = self._run_cli(
            [
                "doctor",
                "--probe-capabilities",
                "--model",
                "qwen",
                "--config",
                str(self.config_path),
                "--output",
                str(link),
            ]
        )
        self.assertEqual(code, 2, err + out)
        self.assertEqual(
            hashlib.sha256(self.config_path.read_bytes()).hexdigest(),
            config_digest,
        )
        self._assert_config_untouched()

    def test_cross_mode_flags_are_rejected_before_gateway(self):
        gateway = ScriptedGateway(mode="native_ok")
        cli_mod._PROBE_OPENER_FOR_TESTS = gateway
        capability_cases = (
            ["--limits-request-timeout", "5"],
            ["--limits-total-timeout", "9"],
        )
        for extra in capability_cases:
            with self.subTest(mode="capabilities", flag=extra[0]):
                code, out, err = self._run_cli(
                    [
                        "doctor",
                        "--probe-capabilities",
                        "--model",
                        "qwen",
                        "--config",
                        str(self.config_path),
                    ]
                    + extra
                )
                self.assertEqual(code, 2, err + out)
                self.assertEqual(gateway.calls, 0)
        limits_cases = (
            ["--probe-max-requests", "3"],
            ["--probe-max-input-tokens", "100"],
            ["--probe-max-output-tokens", "100"],
            ["--probe-timeout", "5"],
            ["--probe-total-timeout", "9"],
            ["--probe-reasoning-omit"],
        )
        for extra in limits_cases:
            with self.subTest(mode="limits", flag=extra[0]):
                code, out, err = self._run_cli(
                    [
                        "doctor",
                        "--probe-limits",
                        "--model",
                        "qwen",
                        "--config",
                        str(self.config_path),
                        "--limits-max-requests",
                        "1",
                        "--limits-max-input-tokens",
                        "4096",
                        "--limits-max-output-tokens",
                        "1024",
                    ]
                    + extra
                )
                self.assertEqual(code, 2, err + out)
                self.assertEqual(gateway.calls, 0)

    def test_review_does_not_auto_probe(self):
        help_out = io.StringIO()
        with redirect_stdout(help_out):
            try:
                main(["review", "--help"])
            except SystemExit:
                pass
        text = help_out.getvalue()
        self.assertNotIn("probe-capabilities", text)
        self.assertNotIn("probe-limits", text)


if __name__ == "__main__":
    unittest.main()
