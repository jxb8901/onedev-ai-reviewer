"""LLM observability and debug CLI tests (#56). Synthetic fixtures only."""

from __future__ import print_function

import io
import json
import os
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

from oar.cli import main
from oar.llm import (
    ChatRequest,
    ChatResponse,
    MalformedResponseError,
    Message,
    MockLLMClient,
    Usage,
    parse_chat_response,
)
from oar.reviewer import ReviewEngine, ReviewInput
from oar.telemetry import (
    MAX_CAPABILITY_EVIDENCE_BYTES,
    CapabilityEvidence,
    TelemetrySession,
    load_capability_evidence,
    parse_capability_evidence,
    reasoning_display_allowed,
    sanitize_reasoning_text,
)
from oar.tools import PROTOCOL_NATIVE, ToolController, ToolLimits, ToolRegistry, ToolSpec

SRC = "a" * 40
TGT = "b" * 40
BASE = "c" * 40
DIFF = "diff --git a/app.py b/app.py\n+print('synthetic')\n"
SECRET = "synthetic-telemetry-secret-value"
REASONING = "synthetic hidden chain of thought"
PROMPT_SENTINEL = "PROMPT_SENTINEL_SHOULD_NOT_LEAK"
TOOL_SENTINEL = "TOOL_PAYLOAD_SENTINEL_SHOULD_NOT_LEAK"


def make_input(**overrides):
    values = dict(
        project="group/name",
        pr_number=7,
        title="Synthetic change",
        description="Synthetic description.",
        source_sha=SRC,
        target_sha=TGT,
        merge_base_sha=BASE,
        diff=DIFF,
        changed_paths=("app.py",),
        requirements="Must not break synthetic behaviour.",
        diff_complete=True,
        diff_byte_length=len(DIFF.encode()),
        diff_evidence_source="synthetic-test-evidence",
    )
    values.update(overrides)
    return ReviewInput(**values)


def result_json():
    return json.dumps(
        {
            "version": 1,
            "summary": "Synthetic summary.",
            "coverage": "complete",
            "findings": [],
        }
    )


def mock_cli_args(diff_file, extra=None):
    args = [
        "review",
        "--mode",
        "mock",
        "--project",
        "group/name",
        "--pr-number",
        "7",
        "--source-sha",
        SRC,
        "--target-sha",
        TGT,
        "--merge-base-sha",
        BASE,
        "--diff-file",
        str(diff_file),
        "--changed-path",
        "app.py",
        "--diff-complete",
    ]
    if extra:
        args.extend(extra)
    return args


class ScriptedClient(object):
    mode = "mock"

    def __init__(self, response=None, error=None):
        self.response = response
        self.error = error
        self.requests = []

    def complete(self, request):
        self.requests.append(request)
        if self.error is not None:
            raise self.error
        return self.response


def _response(
    content,
    *,
    model="qwen",
    usage=None,
    reasoning=None,
    request_id="req-1",
):
    return ChatResponse(
        content=content,
        requested_model=model,
        actual_model="mock:" + model,
        finish_reason="stop",
        usage=Usage() if usage is None else usage,
        request_id=request_id,
        latency_ms=1,
        mode="mock",
        reasoning=reasoning,
        reasoning_field="reasoning_content" if reasoning else None,
    )


class FakeTTY(io.StringIO):
    def isatty(self):
        return True


def capability_payload(alias="qwen", **matrix):
    body = {
        "short_completion": "verified_supported",
        "native_tools": "unknown",
        "json_fallback": "unknown",
        "reasoning_field": "present",
        "reasoning_continuation": "unknown",
        "reasoning_continuation_native": "unknown",
        "reasoning_continuation_json": "unknown",
        "usage": "verified_supported",
    }
    body.update(matrix)
    return {
        "kind": "capability_probe",
        "alias": alias,
        "selected_protocol": "none",
        "matrix": body,
    }


class TelemetryUnitTests(unittest.TestCase):
    def test_missing_usage_is_unknown_not_zero(self):
        session = TelemetrySession(alias="qwen")
        session.begin_call(estimated_input=11, sent_max_tokens=16)
        session.finish_call(response=_response(result_json(), usage=Usage()))
        snap = session.snapshot()
        self.assertIsNone(snap.reported_total_tokens)
        self.assertIsNone(snap.reported_prompt_tokens)
        self.assertEqual(snap.unknown_usage_calls, 1)
        self.assertEqual(snap.accounted_input_tokens, 11)
        self.assertEqual(snap.accounted_output_tokens, 16)
        self.assertIn("reported_total=unknown", session.render_summary())
        self.assertNotIn("reported_total=reported:0", session.render_summary())

    def test_malformed_usage_is_unknown_and_conservative(self):
        session = TelemetrySession(alias="deepseek")
        session.begin_call(estimated_input=9, sent_max_tokens=8)
        bad = Usage(prompt_tokens=-1, completion_tokens=1, total_tokens=0)
        session.finish_call(response=_response(result_json(), model="deepseek", usage=bad))
        snap = session.snapshot()
        self.assertTrue(snap.calls[0]["usage_malformed"])
        self.assertIsNone(snap.reported_total_tokens)
        self.assertEqual(snap.accounted_input_tokens, 9)
        self.assertEqual(snap.accounted_output_tokens, 8)

    def test_reasoning_and_cache_subsets_are_not_double_counted(self):
        session = TelemetrySession(alias="qwen")
        session.begin_call(estimated_input=20, sent_max_tokens=16)
        usage = Usage(
            prompt_tokens=10,
            completion_tokens=5,
            total_tokens=15,
            reasoning_tokens=4,
            cached_tokens=3,
        )
        session.finish_call(response=_response(result_json(), usage=usage))
        snap = session.snapshot()
        self.assertEqual(snap.reported_total_tokens, 15)
        self.assertEqual(snap.reported_reasoning_tokens, 4)
        self.assertEqual(snap.reported_cached_tokens, 3)
        self.assertEqual(snap.accounted_input_tokens, 10)
        self.assertEqual(snap.accounted_output_tokens, 5)

    def test_cumulative_unknown_if_any_call_missing_usage(self):
        session = TelemetrySession(alias="qwen")
        session.begin_call(estimated_input=4, sent_max_tokens=8)
        session.finish_call(
            response=_response(
                result_json(), usage=Usage(2, 2, 4), request_id="req-1"
            )
        )
        session.begin_call(estimated_input=5, sent_max_tokens=8)
        session.finish_call(
            response=_response(result_json(), usage=Usage(), request_id="req-2")
        )
        snap = session.snapshot()
        self.assertEqual(snap.llm_calls, 2)
        self.assertIsNone(snap.reported_total_tokens)
        self.assertEqual(snap.unknown_usage_calls, 1)
        self.assertEqual(snap.accounted_input_tokens, 2 + 5)
        self.assertEqual(snap.accounted_output_tokens, 2 + 8)

    def test_failed_call_accounted_conservatively(self):
        session = TelemetrySession(alias="qwen")
        session.begin_call(estimated_input=7, sent_max_tokens=9)
        session.finish_call(failed=True, error_class="LLMTimeoutError")
        snap = session.snapshot()
        self.assertEqual(snap.failed_calls, 1)
        self.assertIsNone(snap.reported_total_tokens)
        self.assertEqual(snap.accounted_input_tokens, 7)
        self.assertEqual(snap.accounted_output_tokens, 9)

    def test_snapshot_never_stores_reasoning_or_prompts(self):
        session = TelemetrySession(alias="qwen")
        session.begin_call(estimated_input=3, sent_max_tokens=4)
        session.finish_call(
            response=_response(result_json(), usage=Usage(1, 1, 2), reasoning=REASONING)
        )
        blob = json.dumps(session.snapshot().public_dict())
        self.assertNotIn(REASONING, blob)
        self.assertNotIn(PROMPT_SENTINEL, blob)
        self.assertNotIn("reasoning_content", blob)

    def test_capability_evidence_rejects_raw_reasoning(self):
        payload = capability_payload()
        payload["reasoning"] = REASONING
        with self.assertRaises(ValueError):
            parse_capability_evidence(payload, expected_alias="qwen")

    def test_capability_alias_mismatch_fails_closed(self):
        with self.assertRaises(ValueError):
            parse_capability_evidence(capability_payload("qwen"), expected_alias="deepseek")

    def test_reasoning_display_requires_debug_tty_and_not_ci(self):
        tty = FakeTTY()
        self.assertFalse(
            reasoning_display_allowed(True, True, stream=io.StringIO(), environ={})
        )
        self.assertFalse(
            reasoning_display_allowed(True, True, stream=tty, environ={"CI": "true"})
        )
        self.assertFalse(
            reasoning_display_allowed(False, True, stream=tty, environ={})
        )
        self.assertTrue(
            reasoning_display_allowed(True, True, stream=tty, environ={})
        )

    def test_sanitize_reasoning_redacts_secrets_and_controls(self):
        text = "hello {0} \x1b[31mred".format(SECRET)
        cleaned = sanitize_reasoning_text(text, secrets_list=(SECRET,))
        self.assertNotIn(SECRET, cleaned)
        self.assertNotIn("\x1b", cleaned)


class ReviewTelemetryTests(unittest.TestCase):
    def test_single_shot_records_one_call_for_both_aliases(self):
        for alias in ("qwen", "deepseek"):
            with self.subTest(alias=alias):
                llm = MockLLMClient(content=result_json())
                report = ReviewEngine(llm).run(make_input(), model=alias)
                self.assertEqual(len(llm.requests), 1)
                self.assertEqual(report.telemetry.llm_calls, 1)
                self.assertEqual(report.telemetry.tool_calls, 0)
                self.assertEqual(report.telemetry.protocol, "none")
                self.assertEqual(report.telemetry.alias, alias)
                self.assertIsNotNone(report.telemetry.reported_total_tokens)
                blob = json.dumps(report.telemetry.public_dict())
                self.assertNotIn(DIFF, blob)
                self.assertNotIn(report.summary, blob)

    def test_missing_usage_review_stays_unknown(self):
        client = ScriptedClient(_response(result_json(), usage=Usage()))
        report = ReviewEngine(client).run(make_input(), model="qwen")
        self.assertEqual(len(client.requests), 1)
        self.assertIsNone(report.usage.total_tokens)
        self.assertIsNone(report.telemetry.reported_total_tokens)
        self.assertEqual(report.telemetry.unknown_usage_calls, 1)
        self.assertIsNotNone(report.telemetry.accounted_input_tokens)

    def test_malformed_gateway_usage_fails_and_accounts_unknown(self):
        payload = {
            "id": "chatcmpl-synthetic",
            "model": "synthetic-qwen",
            "choices": [
                {
                    "finish_reason": "stop",
                    "message": {"role": "assistant", "content": result_json()},
                }
            ],
            "usage": {"prompt_tokens": -1, "completion_tokens": 1, "total_tokens": 0},
        }
        with self.assertRaises(MalformedResponseError):
            parse_chat_response(payload, requested_model="qwen")
        err = MalformedResponseError("gateway usage metadata is incomplete or invalid")
        client = ScriptedClient(error=err)
        report = ReviewEngine(client).run(make_input(), model="qwen")
        self.assertEqual(len(client.requests), 1)
        self.assertEqual(report.telemetry.failed_calls, 1)
        self.assertIsNone(report.telemetry.reported_total_tokens)

    def test_reasoning_not_copied_onto_report_or_result(self):
        seen = []

        def capture(text):
            seen.append(text)

        client = ScriptedClient(
            _response(result_json(), usage=Usage(3, 2, 5), reasoning=REASONING)
        )
        report = ReviewEngine(client, on_reasoning=capture).run(
            make_input(), model="qwen"
        )
        self.assertEqual(seen, [REASONING])
        rendered = report.render_result() + report.render()
        self.assertNotIn(REASONING, rendered)
        self.assertNotIn(REASONING, json.dumps(report.telemetry.public_dict()))
        self.assertFalse(hasattr(report, "reasoning"))

    def test_required_continuation_from_capability_evidence(self):
        evidence = parse_capability_evidence(
            capability_payload(
                reasoning_continuation_native="required",
                native_tools="verified_supported",
            )
        )
        registry = ToolRegistry()
        registry.register(
            ToolSpec(
                name="echo_nonce",
                description="synthetic",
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
            lambda arguments: "nonce-ok",
        )
        first = ChatResponse(
            content="",
            requested_model="qwen",
            actual_model="mock:qwen",
            finish_reason="tool_calls",
            usage=Usage(4, 2, 6),
            request_id="req-tool",
            latency_ms=1,
            mode="mock",
            reasoning=REASONING,
            reasoning_field="reasoning_content",
            tool_calls=(),
        )
        # Use a native tool call via parse path in controller tests below.
        from oar.llm import ToolCall

        first = ChatResponse(
            content="",
            requested_model="qwen",
            actual_model="mock:qwen",
            finish_reason="tool_calls",
            usage=Usage(4, 2, 6),
            request_id="req-tool",
            latency_ms=1,
            mode="mock",
            reasoning=REASONING,
            reasoning_field="reasoning_content",
            tool_calls=(
                ToolCall(id="call-1", name="echo_nonce", arguments='{"nonce":"abc"}'),
            ),
        )
        final = _response(result_json(), usage=Usage(5, 2, 7), request_id="req-final")
        client = ScriptedClient()
        client.responses = [first, final]
        client.requests = []

        def complete(request):
            client.requests.append(request)
            return client.responses.pop(0)

        client.complete = complete
        session = TelemetrySession(alias="qwen", protocol=PROTOCOL_NATIVE)
        controller = ToolController(
            client,
            protocol=PROTOCOL_NATIVE,
            registry=registry,
            limits=ToolLimits(),
            model_max_output_tokens=32,
            capability=evidence,
            telemetry=session,
        )
        result = controller.run(
            model="qwen",
            messages=(Message("user", "synthetic"),),
            run_id="run-1",
        )
        self.assertEqual(result.llm_calls, 2)
        self.assertEqual(len(client.requests), 2)
        continued = client.requests[1].messages[1]
        self.assertEqual(continued.reasoning, REASONING)
        snap = session.snapshot()
        self.assertEqual(snap.llm_calls, 2)
        self.assertEqual(snap.tool_calls, 1)
        self.assertNotIn(REASONING, json.dumps(snap.public_dict()))

    def test_unknown_capability_does_not_enable_continuation(self):
        evidence = CapabilityEvidence(alias="qwen")
        registry = ToolRegistry()
        registry.register(
            ToolSpec(
                name="echo_nonce",
                description="synthetic",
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
            lambda arguments: TOOL_SENTINEL,
        )
        from oar.llm import ToolCall

        first = ChatResponse(
            content="",
            requested_model="deepseek",
            actual_model="mock:deepseek",
            finish_reason="tool_calls",
            usage=Usage(4, 2, 6),
            request_id="req-tool",
            latency_ms=1,
            mode="mock",
            reasoning=REASONING,
            reasoning_field="reasoning_content",
            tool_calls=(
                ToolCall(id="call-1", name="echo_nonce", arguments='{"nonce":"abc"}'),
            ),
        )
        final = _response(
            result_json(), model="deepseek", usage=Usage(5, 2, 7), request_id="req-final"
        )
        responses = [first, final]
        requests = []

        class Client(object):
            mode = "mock"

            def complete(self, request):
                requests.append(request)
                return responses.pop(0)

        controller = ToolController(
            Client(),
            protocol=PROTOCOL_NATIVE,
            registry=registry,
            model_max_output_tokens=32,
            capability=evidence,
        )
        controller.run(
            model="deepseek",
            messages=(Message("user", "synthetic"),),
        )
        continued = requests[1].messages[1]
        self.assertIsNone(continued.reasoning)


class CliTelemetryTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.diff = Path(tmp.name) / "synthetic.patch"
        self.diff.write_text(DIFF, encoding="utf-8")

    def _run(self, extra=None, stderr=None):
        out = io.StringIO()
        err = stderr if stderr is not None else io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            code = main(mock_cli_args(self.diff, extra=extra))
        return code, out.getvalue(), err.getvalue() if stderr is None else err.getvalue()

    def test_default_progress_and_usage_on_stderr_stdout_isolated(self):
        code, out, err = self._run()
        self.assertEqual(code, 0)
        self.assertIn("status: COMPLETED", out)
        self.assertNotIn("review_usage:", out)
        self.assertNotIn("review_debug:", out)
        self.assertNotIn("review_progress:", out)
        self.assertIn("review_progress:", err)
        self.assertIn("review_usage:", err)
        self.assertIn("protocol=none", err)
        self.assertNotIn("review_debug:", err)
        self.assertNotIn(DIFF, out)
        self.assertNotIn(REASONING, err)

    def test_debug_emits_per_call_fields_without_payloads(self):
        code, out, err = self._run(extra=["--debug", "--model", "deepseek"])
        self.assertEqual(code, 0)
        self.assertNotIn("review_debug:", out)
        self.assertIn("review_debug:", err)
        self.assertIn("est_instructions=", err)
        self.assertIn("est_diff=", err)
        self.assertIn("context_base=", err)
        self.assertIn("capability_usage=unknown", err)
        self.assertNotIn(DIFF, err)
        self.assertNotIn("Synthetic summary.", err)

    def test_show_reasoning_requires_debug(self):
        code, out, err = self._run(extra=["--show-reasoning"])
        self.assertEqual(code, 2)
        self.assertIn("--show-reasoning requires --debug", err)
        self.assertEqual(out, "")

    def _run_with_reasoning(self, extra, stderr=None, environ=None):
        def factory(content="Synthetic mock response.", **kwargs):
            return MockLLMClient(content=content, reasoning=REASONING)

        out = io.StringIO()
        err = stderr if stderr is not None else io.StringIO()
        env_patch = mock.patch.dict(os.environ, environ or {}, clear=False)
        with env_patch, mock.patch("oar.cli.MockLLMClient", side_effect=factory):
            with redirect_stdout(out), redirect_stderr(err):
                code = main(mock_cli_args(self.diff, extra=extra))
        return code, out.getvalue(), err.getvalue()

    def test_show_reasoning_suppressed_on_non_tty_and_ci(self):
        code, out, err = self._run_with_reasoning(["--debug", "--show-reasoning"])
        self.assertEqual(code, 0)
        self.assertIn("review_reasoning: suppressed", err)
        self.assertNotIn(REASONING, err)
        self.assertNotIn(REASONING, out)

        with mock.patch.dict(os.environ, {"CI": "true"}):
            code, out, err = self._run_with_reasoning(
                ["--debug", "--show-reasoning"], stderr=FakeTTY()
            )
        self.assertEqual(code, 0)
        self.assertIn("review_reasoning: suppressed", err)
        self.assertNotIn(REASONING, err)

    def test_show_reasoning_on_trusted_tty(self):
        cleared = {
            "CI": "",
            "GITHUB_ACTIONS": "",
            "CONTINUOUS_INTEGRATION": "",
            "BUILD_ID": "",
            "BUILD_NUMBER": "",
            "JENKINS_URL": "",
            "TF_BUILD": "",
        }
        tty = FakeTTY()
        code, out, err = self._run_with_reasoning(
            ["--debug", "--show-reasoning"], stderr=tty, environ=cleared
        )
        self.assertEqual(code, 0)
        self.assertIn("review_reasoning:", err)
        self.assertIn(REASONING, err)
        self.assertNotIn(REASONING, out)
        self.assertNotIn("status: COMPLETED", err)

    def test_capability_evidence_consumed_for_both_aliases(self):
        tmp = Path(self.diff).parent
        for alias in ("qwen", "deepseek"):
            path = tmp / (alias + "-capability.json")
            path.write_text(
                json.dumps(capability_payload(alias=alias, usage="unknown")),
                encoding="utf-8",
            )
            code, out, err = self._run(
                extra=[
                    "--debug",
                    "--model",
                    alias,
                    "--capability-evidence",
                    str(path),
                ]
            )
            self.assertEqual(code, 0, err)
            self.assertIn("review_capability:", err)
            self.assertIn("usage=unknown", err)
            self.assertIn("source=probe", err)
            self.assertNotIn("review_capability:", out)

    def test_capability_evidence_with_reasoning_rejected(self):
        path = Path(self.diff).parent / "bad-capability.json"
        payload = capability_payload()
        payload["matrix"]["reasoning_content"] = REASONING
        path.write_text(json.dumps(payload), encoding="utf-8")
        code, out, err = self._run(
            extra=["--capability-evidence", str(path)]
        )
        self.assertEqual(code, 2)
        self.assertIn("must not contain raw prompts or reasoning", err)
        self.assertNotIn(REASONING, err)

    def test_debug_skill_category_counts_supplied_registry(self):
        repo = Path(__file__).resolve().parents[1]
        skill_root = repo / "samples" / "skills"
        skill_body = (skill_root / "always-on" / "SKILL.md").read_text(
            encoding="utf-8"
        )
        code, out, err = self._run(
            extra=[
                "--debug",
                "--skill-root",
                str(skill_root),
                "--skill-mandatory",
                "always-on",
            ]
        )
        self.assertEqual(code, 0, err)
        self.assertNotIn("est_skills=", out)
        match = None
        for line in err.splitlines():
            if "est_skills=" in line:
                match = line
                break
        self.assertIsNotNone(match)
        token = [
            part for part in match.split() if part.startswith("est_skills=")
        ][0]
        value = int(token.split(":", 1)[1])
        self.assertGreaterEqual(value, len(skill_body.encode("utf-8")))
        self.assertIn("est_instructions=", match)
        inst = [
            part for part in match.split() if part.startswith("est_instructions=")
        ][0]
        self.assertGreater(int(inst.split(":", 1)[1]), 0)
        self.assertNotIn(skill_body.strip(), err)

        code0, _out0, err0 = self._run(extra=["--debug"])
        self.assertEqual(code0, 0, err0)
        base_line = [line for line in err0.splitlines() if "est_skills=" in line][0]
        base_skills = int(
            [
                part
                for part in base_line.split()
                if part.startswith("est_skills=")
            ][0].split(":", 1)[1]
        )
        self.assertGreater(value, base_skills)
        skill_input = [
            part
            for part in match.split()
            if part.startswith("estimated_input=")
        ][0]
        base_input = [
            part
            for part in base_line.split()
            if part.startswith("estimated_input=")
        ][0]
        self.assertGreater(
            int(skill_input.split(":", 1)[1]),
            int(base_input.split(":", 1)[1]),
        )

    def test_load_capability_evidence_round_trip(self):
        path = Path(self.diff).parent / "ok.json"
        path.write_text(json.dumps(capability_payload()), encoding="utf-8")
        evidence = load_capability_evidence(path, expected_alias="qwen")
        self.assertEqual(evidence.usage, "verified_supported")
        self.assertEqual(evidence.source, "probe")
        payload = capability_payload()
        payload["calls"] = [
            {
                "step": "short_completion",
                "reasoning": {
                    "present": True,
                    "field": "reasoning_content",
                    "value_type": "str",
                },
            }
        ]
        parsed = parse_capability_evidence(payload, expected_alias="qwen")
        self.assertEqual(parsed.reasoning_field, "present")

    def test_real_probe_report_schema_is_accepted(self):
        report = {
            "kind": "capability_probe",
            "ok": True,
            "run_id": "probe-run",
            "alias": "deepseek",
            "model_revision": None,
            "actual_model": "synthetic-actual-model",
            "selected_protocol": "native_tools",
            "matrix": {
                "short_completion": "verified_supported",
                "native_tools": "verified_supported",
                "json_fallback": "verified_supported",
                "reasoning_field": "absent",
                "reasoning_continuation": "unknown",
                "reasoning_continuation_native": "unknown",
                "reasoning_continuation_json": "unknown",
                "usage": "verified_supported",
            },
            "evidence": [],
            "calls": [
                {
                    "step": "short_completion",
                    "reasoning": {
                        "present": False,
                        "field": None,
                        "value_type": None,
                    },
                }
            ],
            "budget": {"usage_complete": True},
            "config_mutated": False,
            "model_switched": False,
            "automatic_probe": False,
            "streaming": False,
            "error_code": None,
            "note": "Opt-in synthetic probe only.",
        }
        parsed = parse_capability_evidence(report, expected_alias="deepseek")
        self.assertEqual(parsed.selected_protocol, "native_tools")
        self.assertEqual(parsed.native_tools, "verified_supported")
        public = parsed.public_dict()
        self.assertEqual(public["selected_protocol"], "native_tools")
        self.assertNotIn("synthetic-actual-model", json.dumps(public))

        failed = dict(report)
        failed["ok"] = False
        failed["selected_protocol"] = None
        failed["alias"] = "qwen"
        parsed_failed = parse_capability_evidence(failed, expected_alias="qwen")
        self.assertEqual(parsed_failed.selected_protocol, "none")

    def test_malicious_capability_values_are_rejected_and_not_emitted(self):
        payload = capability_payload()
        payload["matrix"]["usage"] = "verified_supported\n" + SECRET
        with self.assertRaises(ValueError):
            parse_capability_evidence(payload, expected_alias="qwen")
        payload = capability_payload()
        payload["selected_protocol"] = "native_tools\n" + SECRET
        with self.assertRaises(ValueError):
            parse_capability_evidence(payload, expected_alias="qwen")
        payload = capability_payload()
        payload["alias"] = "qwen\n" + SECRET
        with self.assertRaises(ValueError):
            parse_capability_evidence(payload, expected_alias="qwen")

        path = Path(self.diff).parent / "malicious-capability.json"
        path.write_text(json.dumps(payload), encoding="utf-8")
        code, out, err = self._run(
            extra=["--debug", "--capability-evidence", str(path)]
        )
        self.assertEqual(code, 2)
        self.assertNotIn(SECRET, err)
        self.assertNotIn(SECRET, out)
        self.assertNotIn("review_capability:", err)

        session = TelemetrySession(
            alias="qwen",
            debug=True,
            capability=CapabilityEvidence(
                alias="qwen\n" + SECRET,
                usage="verified_supported\n" + SECRET,
                selected_protocol="native_tools " + SECRET,
                source="probe",
            ),
        )
        rendered = session.render_summary()
        public = json.dumps(session.snapshot().public_dict())
        self.assertNotIn(SECRET, rendered)
        self.assertNotIn(SECRET, public)
        self.assertIn("usage=unknown", rendered)
        self.assertIn("selected_protocol=none", rendered)

    def test_load_capability_evidence_rejects_oversized_path_and_fifo(self):
        oversized = Path(self.diff).parent / "oversized.json"
        oversized.write_bytes(b"{" + b"a" * (MAX_CAPABILITY_EVIDENCE_BYTES + 8))
        with self.assertRaises(ValueError) as oversized_ctx:
            load_capability_evidence(oversized, expected_alias="qwen")
        self.assertIn("exceeds size limit", str(oversized_ctx.exception))

        fifo = Path(self.diff).parent / "capability.fifo"
        os.mkfifo(str(fifo))
        with self.assertRaises(ValueError) as fifo_ctx:
            load_capability_evidence(fifo, expected_alias="qwen")
        self.assertIn("regular file", str(fifo_ctx.exception))

        directory = Path(self.diff).parent / "capability-dir"
        directory.mkdir()
        with self.assertRaises(ValueError):
            load_capability_evidence(directory, expected_alias="qwen")

    def test_review_help_keeps_skill_and_debug_flags(self):
        out = io.StringIO()
        with redirect_stdout(out):
            try:
                main(["review", "--help"])
            except SystemExit as exc:
                self.assertEqual(exc.code, 0)
        help_text = out.getvalue()
        for flag in (
            "--debug",
            "--show-reasoning",
            "--capability-evidence",
            "--skill-root",
            "--skill-mandatory",
            "--skill-optional",
            "--profile",
            "--instructions-file",
        ):
            self.assertIn(flag, help_text)
        self.assertNotIn("--language", help_text)

    def _debug_field(self, err, name):
        line = None
        for candidate in err.splitlines():
            if "review_debug:" in candidate and (name + "=") in candidate:
                line = candidate
                break
        self.assertIsNotNone(line, err)
        token = [
            part for part in line.split() if part.startswith(name + "=")
        ][0]
        return int(token.split(":", 1)[1])

    def _write_profile_config(
        self,
        root,
        *,
        default_model="qwen",
        profile_model="deepseek",
        instructions=None,
        skills=None,
    ):
        profiles = root / "profiles"
        profiles.mkdir()
        if instructions:
            (profiles / "java-service-instructions.md").write_text(
                instructions, encoding="utf-8"
            )
        profile = {
            "version": 1,
            "id": "java-service",
            "default_model": profile_model,
            "focus": "Check synthetic resource cleanup.",
            "tool_protocol": "none",
        }
        if instructions:
            profile["instructions_file"] = "java-service-instructions.md"
        if skills is not None:
            profile["skills"] = skills
        (profiles / "java-service.json").write_text(
            json.dumps(profile, indent=2) + "\n", encoding="utf-8"
        )
        config_path = root / "config.json"
        config_path.write_text(
            json.dumps(
                {
                    "version": 1,
                    "default_model": default_model,
                    "models": {
                        "qwen": {"enabled": True},
                        "deepseek": {"enabled": True},
                    },
                    "profiles": {
                        "root": str(profiles),
                        "default": "java-service",
                    },
                },
                indent=2,
            )
            + "\n",
            encoding="utf-8",
        )
        return config_path

    def test_profile_selected_model_must_match_capability_alias(self):
        root = Path(self.diff).parent
        config_path = self._write_profile_config(root)
        qwen_evidence = root / "qwen-capability.json"
        qwen_evidence.write_text(
            json.dumps(capability_payload(alias="qwen")), encoding="utf-8"
        )
        deepseek_evidence = root / "deepseek-capability.json"
        deepseek_evidence.write_text(
            json.dumps(capability_payload(alias="deepseek")), encoding="utf-8"
        )
        env = {"OAR_MODEL": ""}
        with mock.patch.dict(os.environ, env, clear=False):
            os.environ.pop("OAR_MODEL", None)
            code, out, err = self._run(
                extra=[
                    "--config",
                    str(config_path),
                    "--capability-evidence",
                    str(qwen_evidence),
                ]
            )
            self.assertEqual(code, 2, err)
            self.assertIn("does not match the selected model", err)
            self.assertEqual(out, "")
            self.assertNotIn("review_usage:", err)

            code, out, err = self._run(
                extra=[
                    "--debug",
                    "--config",
                    str(config_path),
                    "--capability-evidence",
                    str(deepseek_evidence),
                ]
            )
            self.assertEqual(code, 0, err)
            self.assertIn("model_alias: deepseek (selection: profile-default)", err)
            self.assertIn("review_capability:", err)
            self.assertIn("alias=deepseek", err)

            code, out, err = self._run(
                extra=[
                    "--config",
                    str(config_path),
                    "--model",
                    "qwen",
                    "--capability-evidence",
                    str(qwen_evidence),
                ]
            )
            self.assertEqual(code, 0, err)

            live_out = io.StringIO()
            live_err = io.StringIO()
            with redirect_stdout(live_out), redirect_stderr(live_err):
                live_code = main(
                    [
                        "review",
                        "--project",
                        "group/name",
                        "--pr-number",
                        "7",
                        "--config",
                        str(config_path),
                        "--capability-evidence",
                        str(qwen_evidence),
                    ]
                )
            self.assertEqual(live_code, 2, live_err.getvalue())
            self.assertIn(
                "does not match the selected model", live_err.getvalue()
            )
            self.assertEqual(live_out.getvalue(), "")

    def test_profile_instructions_and_skills_count_in_telemetry_and_budget(self):
        root = Path(self.diff).parent
        skill_root = Path(__file__).resolve().parents[1] / "samples" / "skills"
        skill_body = (skill_root / "always-on" / "SKILL.md").read_text(
            encoding="utf-8"
        )
        instructions = (
            "Prefer explicit synthetic error handling and bounded retries.\n"
        )
        config_path = self._write_profile_config(
            root,
            profile_model="qwen",
            instructions=instructions,
            skills={
                "roots": [str(skill_root)],
                "mandatory": ["always-on"],
            },
        )
        env = {"OAR_MODEL": ""}
        with mock.patch.dict(os.environ, env, clear=False):
            os.environ.pop("OAR_MODEL", None)
            code0, _out0, err0 = self._run(extra=["--debug"])
            self.assertEqual(code0, 0, err0)
            code, out, err = self._run(
                extra=["--debug", "--config", str(config_path)]
            )
        self.assertEqual(code, 0, err)
        self.assertIn("review_profile: java-service (selection: default)", err)
        self.assertIn("review_instructions: profile", err)
        self.assertNotIn(instructions.strip(), err)
        self.assertNotIn(skill_body.strip(), err)
        self.assertNotIn(instructions.strip(), out)
        self.assertGreater(
            self._debug_field(err, "est_instructions"),
            self._debug_field(err0, "est_instructions"),
        )
        self.assertGreaterEqual(
            self._debug_field(err, "est_skills"),
            len(skill_body.encode("utf-8")),
        )
        self.assertGreater(
            self._debug_field(err, "est_skills"),
            self._debug_field(err0, "est_skills"),
        )
        self.assertGreater(
            self._debug_field(err, "estimated_input"),
            self._debug_field(err0, "estimated_input"),
        )


class SubsetParseTests(unittest.TestCase):
    def test_adapter_records_subsets_without_changing_total(self):
        payload = {
            "id": "chatcmpl-synthetic",
            "model": "synthetic-qwen",
            "choices": [
                {
                    "finish_reason": "stop",
                    "message": {
                        "role": "assistant",
                        "content": result_json(),
                        "reasoning_content": REASONING,
                    },
                }
            ],
            "usage": {
                "prompt_tokens": 10,
                "completion_tokens": 6,
                "total_tokens": 16,
                "completion_tokens_details": {"reasoning_tokens": 4},
                "prompt_tokens_details": {"cached_tokens": 2},
            },
        }
        response = parse_chat_response(payload, requested_model="qwen")
        self.assertEqual(response.usage.total_tokens, 16)
        self.assertEqual(response.usage.reasoning_tokens, 4)
        self.assertEqual(response.usage.cached_tokens, 2)
        self.assertEqual(response.reasoning, REASONING)
        self.assertNotIn(REASONING, response.content)
