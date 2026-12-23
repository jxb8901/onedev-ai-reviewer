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


def _extract_nonce(body):
    blob = json.dumps(body)
    marker = "oarprobe"
    idx = blob.find(marker)
    if idx < 0:
        return ""
    return blob[idx : idx + 20]


class ScriptedGateway(object):
    """Deterministic chat/completions fake for both aliases."""

    def __init__(self, mode="native_ok", usage=None, reasoning=None):
        self.mode = mode
        self.usage = usage
        self.reasoning = reasoning
        self.bodies = []
        self.calls = 0

    def __call__(self, request, timeout=None):
        self.calls += 1
        raw = request.data or b"{}"
        body = json.loads(raw.decode("utf-8"))
        self.bodies.append(body)
        nonce = _extract_nonce(body)
        url = request.full_url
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
            if self.mode == "native_unsupported_json_ok":
                raise _http_error(url, 400, b'{"error":"tools unsupported"}')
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
            if self.mode == "reasoning_required":
                assistant = [
                    m
                    for m in messages
                    if isinstance(m, dict) and m.get("role") == "assistant"
                ][-1]
                if "reasoning_content" not in assistant:
                    payload = _payload(
                        content="missing continuation",
                        finish_reason="stop",
                        usage=self.usage,
                    )
                    return FakeResponse(json.dumps(payload).encode("utf-8"))
            if self.mode == "bad_tool_result_id":
                payload = _payload(content="nope", finish_reason="stop")
                return FakeResponse(json.dumps(payload).encode("utf-8"))
            payload = _payload(
                content=nonce,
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
            )
            return FakeResponse(json.dumps(payload).encode("utf-8"))

        if "single JSON object" in user_text and assistant_present:
            payload = _payload(
                content=nonce,
                finish_reason="stop",
                usage=self.usage,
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
                raise _http_error(request.full_url, 400)
            return original(request, timeout)

        gateway.mode = "json_unsupported"
        config = load_config(str(self.config_path))
        report = run_capability_probe(
            config, "qwen", self._budget(), opener=mixed
        )
        self.assertFalse(report["ok"])
        self.assertEqual(report["matrix"]["native_tools"], VERIFIED_UNSUPPORTED)
        self.assertEqual(report["matrix"]["json_fallback"], VERIFIED_UNSUPPORTED)
        self.assertIsNone(report["selected_protocol"])

    def test_reasoning_required_optional_unknown(self):
        config = load_config(str(self.config_path))
        required = ScriptedGateway(
            mode="reasoning_required", reasoning=REASONING_SECRET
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
        self.assertFalse(parsed["automatic_increase"])
        self.assertFalse(parsed["config_mutated"])
        self.assertEqual(gateway.calls, 1)
        self._assert_no_secrets(out, err)
        self._assert_config_untouched()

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
