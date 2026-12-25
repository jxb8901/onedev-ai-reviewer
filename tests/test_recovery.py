"""Issue #79 bounded review recovery. Synthetic data only, mock LLM."""

from __future__ import print_function

import json
import tempfile
import time
import unittest
from unittest import mock
from pathlib import Path

from oar.config import (
    MAX_RECOVERY_RETRIES,
    ConfigError,
    RecoveryConfig,
    builtin_config,
    parse_config,
)
from oar.diagnostics import ExecutionStatus
from oar.llm import (
    ChatResponse,
    LLMHttpError,
    LLMTimeoutError,
    MalformedResponseError,
    Usage,
)
from oar.reviewer import (
    PublishReceipt,
    ReviewEngine,
    ReviewInput,
    unwrap_single_json_fence,
)
from oar.skills import SkillKnowledgeProvider, SkillSpec
from oar import tools as tools_module
from oar.reviewer import _RecoveryBudget
from oar.tools import PROTOCOL_JSON

SRC = "a" * 40
TGT = "b" * 40
BASE = "c" * 40
DIFF = "diff --git a/app.py b/app.py\n+print('synthetic')\n"
REPO_ROOT = Path(__file__).resolve().parents[1]


def make_input(**overrides):
    values = dict(
        project="group/name",
        pr_number=7,
        title="Synthetic change",
        description="desc",
        source_sha=SRC,
        target_sha=TGT,
        merge_base_sha=BASE,
        diff=DIFF,
        changed_paths=("app.py",),
        requirements="Must not break synthetic behaviour.",
        diff_complete=True,
        diff_byte_length=len(DIFF.encode("utf-8")),
        diff_evidence_source="synthetic-test-evidence",
    )
    values.update(overrides)
    return ReviewInput(**values)


def result_json(findings=None, **overrides):
    payload = {
        "version": 1,
        "summary": "Synthetic summary.",
        "coverage": "complete",
        "findings": findings or [],
    }
    payload.update(overrides)
    return json.dumps(payload)


def incomplete_json():
    return result_json(
        coverage="incomplete",
        coverage_reason="model_unable_to_review_all_supplied_diff",
    )


FINDING = {
    "severity": "major",
    "path": "app.py",
    "line": 1,
    "message": "Synthetic defect.",
    "evidence": "Added line prints synthetic text.",
}


class ScriptedClient(object):
    """Each item: str content, (content, finish, usage), or exception."""

    mode = "mock"

    def __init__(self, items):
        self._items = list(items)
        self.requests = []

    def complete(self, request):
        self.requests.append(request)
        if not self._items:
            raise AssertionError("unexpected extra LLM call")
        item = self._items.pop(0)
        if isinstance(item, Exception):
            raise item
        if isinstance(item, tuple):
            content, finish, usage = item
        else:
            content, finish, usage = item, "stop", Usage(10, 5, 15)
        return ChatResponse(
            content=content,
            requested_model=request.model,
            actual_model="mock:" + request.model,
            finish_reason=finish,
            usage=usage,
            request_id="req-{0}".format(len(self.requests)),
            mode="mock",
        )


class RecordingPublisher(object):
    def __init__(self, error=None):
        self.calls = []
        self.error = error

    def publish(self, report, user_id=None):
        self.calls.append(report)
        if self.error is not None:
            raise self.error
        return PublishReceipt(receipt_id="synthetic-1")


class StaticShas(object):
    def __init__(self, source=SRC, target=TGT):
        self.source, self.target = source, target

    def current_shas(self, review):
        return self.source, self.target


def make_engine(client, **kwargs):
    kwargs.setdefault("recovery_sleeper", lambda delay: None)
    return ReviewEngine(client, **kwargs)


class RecoveryConfigTests(unittest.TestCase):
    def _config(self, review):
        return parse_config(
            {
                "version": 1,
                "review": review,
                "models": {"qwen": {}},
            },
            source="synthetic",
        )

    def test_default_enabled_one_retry(self):
        config = builtin_config()
        self.assertTrue(config.review.recovery.enabled)
        self.assertEqual(config.review.recovery.max_retries, 1)
        parsed = self._config({})
        self.assertTrue(parsed.review.recovery.enabled)
        self.assertEqual(parsed.review.recovery.max_retries, 1)
        self.assertEqual(
            parsed.redacted_summary()["review"]["recovery"],
            {"enabled": True, "max_retries": 1},
        )

    def test_explicit_disabled_and_zero(self):
        parsed = self._config(
            {"recovery": {"enabled": False, "max_retries": 2}}
        )
        self.assertFalse(parsed.review.recovery.enabled)
        self.assertEqual(parsed.review.recovery.allowance, 0)
        parsed = self._config({"recovery": {"max_retries": 0}})
        self.assertEqual(parsed.review.recovery.allowance, 0)

    def test_hard_bound_and_invalid_config_rejected(self):
        for review in (
            {"recovery": {"max_retries": MAX_RECOVERY_RETRIES + 1}},
            {"recovery": {"max_retries": -1}},
            {"recovery": {"max_retries": True}},
            {"recovery": {"max_retries": 1.5}},
            {"recovery": {"enabled": "yes"}},
            {"recovery": {"unknown": 1}},
            {"recovery": []},
        ):
            with self.assertRaises(ConfigError):
                self._config(review)
        with self.assertRaises(ConfigError):
            RecoveryConfig(max_retries=MAX_RECOVERY_RETRIES + 1)
        with self.assertRaises(ValueError):
            ReviewEngine(
                ScriptedClient([]),
                recovery=type(
                    "R", (), {"enabled": True, "max_retries": 99}
                )(),
            )

    def test_sample_config_documents_recovery(self):
        raw = json.loads(
            (REPO_ROOT / "config.example.json").read_text(encoding="utf-8")
        )
        parsed = parse_config(raw, source="config.example.json")
        self.assertTrue(parsed.review.recovery.enabled)
        self.assertEqual(parsed.review.recovery.max_retries, 1)


class FenceUnwrapTests(unittest.TestCase):
    def test_unambiguous_single_json_fence(self):
        inner = result_json()
        self.assertEqual(
            unwrap_single_json_fence("```json\n" + inner + "\n```"), inner
        )
        self.assertEqual(
            unwrap_single_json_fence("  ```\n" + inner + "\n```  "), inner
        )

    def test_ambiguous_fences_not_unwrapped(self):
        inner = result_json()
        for content in (
            "Here is the result:\n```json\n" + inner + "\n```",
            "```json\n" + inner + "\n```\nDone.",
            "```json\n" + inner + "\n```\n```json\n" + inner + "\n```",
            "```python\n" + inner + "\n```",
            "```json\n[1, 2]\n```",
            "```json\nnot json\n```",
            inner,
            "",
        ):
            self.assertIsNone(unwrap_single_json_fence(content), content)

    def test_fenced_result_completes_without_retry(self):
        client = ScriptedClient(["```json\n" + result_json() + "\n```"])
        report = make_engine(client).run(make_input(), model="qwen")
        self.assertIs(report.status, ExecutionStatus.COMPLETED)
        self.assertEqual(len(client.requests), 1)
        self.assertEqual(report.recovery_retries, 0)

    def test_strict_schema_still_applies_inside_fence(self):
        bad = dict(FINDING, severity="bogus")
        client = ScriptedClient(
            ["```json\n" + result_json([bad]) + "\n```", result_json()]
        )
        report = make_engine(client).run(make_input(), model="qwen")
        self.assertIs(report.status, ExecutionStatus.FAILED)
        self.assertEqual(len(client.requests), 1)  # schema: permanent


class RecoveryEngineTests(unittest.TestCase):
    def test_disabled_preserves_single_attempt_behaviour(self):
        for recovery in (
            RecoveryConfig(enabled=False),
            RecoveryConfig(max_retries=0),
        ):
            client = ScriptedClient(["not json", result_json()])
            report = make_engine(client, recovery=recovery).run(
                make_input(), model="qwen"
            )
            self.assertIs(report.status, ExecutionStatus.FAILED)
            self.assertEqual(len(client.requests), 1)
            self.assertEqual(report.recovery_attempts, 1)
        # Fenced JSON is not unwrapped when recovery is disabled.
        client = ScriptedClient(["```json\n" + result_json() + "\n```"])
        report = make_engine(
            client, recovery=RecoveryConfig(enabled=False)
        ).run(make_input(), model="qwen")
        self.assertIs(report.status, ExecutionStatus.FAILED)
        self.assertEqual(len(client.requests), 1)
        # Enabled with max_retries=0 still unwraps (no extra call),
        # but never retries.
        client = ScriptedClient(["```json\n" + result_json() + "\n```"])
        report = make_engine(
            client, recovery=RecoveryConfig(max_retries=0)
        ).run(make_input(), model="qwen")
        self.assertIs(report.status, ExecutionStatus.COMPLETED)
        self.assertEqual(len(client.requests), 1)

    def test_malformed_then_success_same_immutable_prompt(self):
        client = ScriptedClient(["not json {", result_json([FINDING])])
        report = make_engine(client).run(make_input(), model="qwen")
        self.assertIs(report.status, ExecutionStatus.COMPLETED)
        self.assertEqual(len(client.requests), 2)
        self.assertEqual(report.recovery_attempts, 2)
        self.assertEqual(report.recovery_retries, 1)
        first, second = client.requests
        self.assertEqual(first.model, second.model)
        self.assertEqual(
            [(m.role, m.content) for m in first.messages],
            [(m.role, m.content) for m in second.messages],
        )
        # Cumulative reported usage across attempts.
        self.assertEqual(report.usage.prompt_tokens, 20)
        self.assertEqual(report.usage.total_tokens, 30)
        attempts = report.telemetry.recovery_attempts
        self.assertEqual([a["reason"] for a in attempts],
                         ["malformed_json", ""])
        self.assertEqual([a["will_retry"] for a in attempts], [True, False])
        # #79 shape/length only, never raw content.
        self.assertEqual(attempts[0]["response_shape"], "text")
        self.assertEqual(attempts[0]["response_length"], len("not json {"))
        self.assertEqual(attempts[1]["response_shape"], "json_object")
        self.assertGreater(attempts[1]["response_length"], 0)
        self.assertEqual(report.telemetry.recovery_retries, 1)
        self.assertEqual(
            [c["attempt"] for c in report.telemetry.calls], [1, 2]
        )

    def test_empty_then_success(self):
        client = ScriptedClient(
            [("", "stop", Usage(10, 0, 10)), result_json()]
        )
        report = make_engine(client).run(make_input(), model="qwen")
        self.assertIs(report.status, ExecutionStatus.COMPLETED)
        self.assertEqual(len(client.requests), 2)
        self.assertEqual(
            report.telemetry.recovery_attempts[0]["reason"],
            "empty_response",
        )

    def test_incomplete_coverage_then_success(self):
        publisher = RecordingPublisher()
        client = ScriptedClient([incomplete_json(), result_json()])
        report = make_engine(
            client, publisher=publisher, sha_provider=StaticShas()
        ).run(make_input(), model="qwen", publish=True)
        self.assertIs(report.status, ExecutionStatus.COMPLETED)
        self.assertTrue(report.published)
        self.assertEqual(len(publisher.calls), 1)
        self.assertEqual(
            report.telemetry.recovery_attempts[0]["reason"],
            "incomplete_coverage",
        )

    def test_repeated_incomplete_stays_incomplete_unpublished(self):
        publisher = RecordingPublisher()
        client = ScriptedClient([incomplete_json(), incomplete_json()])
        report = make_engine(
            client, publisher=publisher, sha_provider=StaticShas()
        ).run(make_input(), model="qwen", publish=True)
        self.assertIs(report.status, ExecutionStatus.INCOMPLETE)
        self.assertEqual(report.coverage, "incomplete")
        self.assertFalse(report.published)
        self.assertEqual(publisher.calls, [])
        self.assertEqual(len(client.requests), 2)

    def test_repeated_malformed_exhausts_shared_allowance(self):
        client = ScriptedClient(["bad", "still bad", result_json()])
        report = make_engine(client).run(make_input(), model="qwen")
        self.assertIs(report.status, ExecutionStatus.FAILED)
        self.assertEqual(len(client.requests), 2)  # default: one retry

    def test_shared_allowance_across_transport_and_validation(self):
        # 429 consumes the single allowance; the malformed second
        # attempt must not earn a fresh validation allowance.
        client = ScriptedClient(
            [
                LLMHttpError("x", http_status=429, model="qwen"),
                "not json",
                result_json(),
            ]
        )
        report = make_engine(client).run(make_input(), model="qwen")
        self.assertIs(report.status, ExecutionStatus.FAILED)
        self.assertEqual(len(client.requests), 2)
        # And the reverse order.
        client = ScriptedClient(
            [
                "not json",
                LLMHttpError("x", http_status=503, model="qwen"),
                result_json(),
            ]
        )
        report = make_engine(client).run(make_input(), model="qwen")
        self.assertIs(report.status, ExecutionStatus.FAILED)
        self.assertEqual(len(client.requests), 2)

    def test_transient_http_bounded_backoff(self):
        sleeps = []
        client = ScriptedClient(
            [
                LLMHttpError("x", http_status=429, model="qwen"),
                LLMHttpError("x", http_status=503, model="qwen"),
                LLMHttpError("x", http_status=500, model="qwen"),
                result_json(),
            ]
        )
        engine = ReviewEngine(
            client,
            recovery=RecoveryConfig(max_retries=3),
            recovery_sleeper=sleeps.append,
        )
        report = engine.run(make_input(), model="qwen")
        self.assertIs(report.status, ExecutionStatus.COMPLETED)
        self.assertEqual(sleeps, [0.5, 1.0, 2.0])
        self.assertEqual(
            [a["backoff_ms"] for a in report.telemetry.recovery_attempts],
            [500, 1000, 2000, 0],
        )
        # Unknown usage on failed calls: cumulative reported stays
        # unknown, never fabricated.
        self.assertIsNone(report.usage.total_tokens)
        self.assertEqual(report.telemetry.unknown_usage_calls, 3)

    def test_output_length_then_success_if_budget_permits(self):
        client = ScriptedClient(
            [
                ("partial", "length", Usage(10, 100, 110)),
                result_json(),
            ]
        )
        report = make_engine(client, max_output_tokens=100).run(
            make_input(), model="qwen"
        )
        self.assertIs(report.status, ExecutionStatus.COMPLETED)
        self.assertEqual(len(client.requests), 2)
        self.assertEqual(
            report.telemetry.recovery_attempts[0]["reason"],
            "output_length",
        )

    def test_output_length_no_retry_when_budget_exhausted(self):
        # Reported completion already exceeds the sent cap, so a
        # second full output reserve does not fit the cumulative cap.
        client = ScriptedClient(
            [
                ("partial", "length", Usage(10, 150, 160)),
                result_json(),
            ]
        )
        report = make_engine(client, max_output_tokens=100).run(
            make_input(), model="qwen"
        )
        self.assertIs(report.status, ExecutionStatus.INCOMPLETE)
        self.assertEqual(len(client.requests), 1)
        self.assertEqual(report.recovery_retries, 0)

    def test_exhausted_budget_no_retry(self):
        client = ScriptedClient(
            [
                ("not json", "stop", Usage(10 ** 9, 5, 10 ** 9)),
                result_json(),
            ]
        )
        report = make_engine(client).run(make_input(), model="qwen")
        self.assertIs(report.status, ExecutionStatus.FAILED)
        self.assertEqual(len(client.requests), 1)

    def test_unknown_usage_accounted_conservatively(self):
        client = ScriptedClient(
            [
                ("not json", "stop", Usage()),
                (result_json(), "stop", Usage()),
            ]
        )
        report = make_engine(client, max_output_tokens=100).run(
            make_input(), model="qwen"
        )
        self.assertIs(report.status, ExecutionStatus.COMPLETED)
        # Each unknown-output call accounts the full sent cap.
        self.assertEqual(report.telemetry.accounted_output_tokens, 200)
        self.assertIsNone(report.usage.total_tokens)

    def test_no_retry_permanent_failures(self):
        cases = [
            # Auth / other 4xx.
            [LLMHttpError("x", http_status=401, model="qwen")],
            [LLMHttpError("x", http_status=403, model="qwen")],
            [LLMHttpError("x", http_status=400, model="qwen")],
            # Gateway envelope malformation is not model JSON.
            [MalformedResponseError("gateway usage metadata invalid")],
            # Timeout is not in the eligible set.
            [LLMTimeoutError("x", model="qwen", timeout_seconds=60.0)],
            # Schema / finding-evidence violations.
            [result_json([dict(FINDING, severity="bogus")])],
            [result_json([dict(FINDING, path="other.py")])],
            [result_json(version=2)],
        ]
        for items in cases:
            client = ScriptedClient(items + [result_json()])
            report = make_engine(client).run(make_input(), model="qwen")
            self.assertIsNot(report.status, ExecutionStatus.COMPLETED)
            self.assertEqual(len(client.requests), 1, items)

    def test_no_retry_missing_or_truncated_input(self):
        for overrides in (
            {"diff_complete": False},
            {"diff_truncated": True, "diff_complete": False},
            {"changed_paths": ()},
        ):
            client = ScriptedClient([result_json()])
            report = make_engine(client).run(
                make_input(**overrides), model="qwen"
            )
            self.assertIs(report.status, ExecutionStatus.INCOMPLETE)
            self.assertEqual(client.requests, [])

    def test_no_duplicate_publication_and_dry_run_zero_writes(self):
        publisher = RecordingPublisher()
        client = ScriptedClient(["not json", result_json()])
        report = make_engine(
            client, publisher=publisher, sha_provider=StaticShas()
        ).run(make_input(), model="qwen")  # dry-run default
        self.assertIs(report.status, ExecutionStatus.COMPLETED)
        self.assertFalse(report.published)
        self.assertEqual(publisher.calls, [])

        publisher = RecordingPublisher()
        client = ScriptedClient(["not json", result_json()])
        report = make_engine(
            client, publisher=publisher, sha_provider=StaticShas()
        ).run(make_input(), model="qwen", publish=True)
        self.assertTrue(report.published)
        self.assertEqual(len(publisher.calls), 1)
        self.assertEqual(len(client.requests), 2)

    def test_publication_failure_never_retried(self):
        publisher = RecordingPublisher(error=RuntimeError("synthetic"))
        client = ScriptedClient(["not json", result_json(), result_json()])
        report = make_engine(
            client, publisher=publisher, sha_provider=StaticShas()
        ).run(make_input(), model="qwen", publish=True)
        self.assertIs(report.status, ExecutionStatus.FAILED)
        self.assertEqual(len(publisher.calls), 1)
        self.assertEqual(len(client.requests), 2)

    def test_stale_after_recovery_publishes_nothing(self):
        publisher = RecordingPublisher()
        client = ScriptedClient(["not json", result_json()])
        report = make_engine(
            client,
            publisher=publisher,
            sha_provider=StaticShas(source="d" * 40),
        ).run(make_input(), model="qwen", publish=True)
        self.assertIs(report.status, ExecutionStatus.STALE)
        self.assertFalse(report.published)
        self.assertEqual(publisher.calls, [])
        self.assertEqual(report.recovery_retries, 1)

    def test_telemetry_sanitized_per_attempt(self):
        secretish = "not json SYNTHETIC-SECRET-BODY"
        client = ScriptedClient([secretish, result_json()])
        report = make_engine(client).run(make_input(), model="qwen")
        blob = json.dumps(report.telemetry.public_dict())
        self.assertNotIn("SYNTHETIC-SECRET-BODY", blob)
        self.assertNotIn("SYNTHETIC-SECRET-BODY", report.render())
        for attempt in report.telemetry.recovery_attempts:
            self.assertEqual(
                set(attempt),
                {
                    "attempt",
                    "outcome",
                    "reason",
                    "will_retry",
                    "http_status",
                    "finish_reason",
                    "validation_rule",
                    "response_shape",
                    "response_length",
                    "backoff_ms",
                    "llm_calls",
                    "accounted_input_tokens",
                    "accounted_output_tokens",
                    "elapsed_ms",
                },
            )


def write_optional_skill(root):
    skill = Path(root) / "notes"
    skill.mkdir(parents=True)
    (skill / "SKILL.md").write_text("# optional notes\n", encoding="utf-8")
    (skill / "skill.json").write_text(
        json.dumps(
            {
                "id": "notes",
                "description": "optional notes",
                "references": [],
                "rule_ids": ["syn-notes"],
            }
        ),
        encoding="utf-8",
    )


def tool_request():
    return json.dumps(
        {"name": "get_skill", "arguments": {"skill_id": "notes"}}
    )


class RecoveryStateResetTests(unittest.TestCase):
    def _engine(self, tmp, client):
        provider = SkillKnowledgeProvider(
            SkillSpec(roots=(tmp,), match_optional=False)
        )
        engine = make_engine(
            client,
            knowledge=provider,
            tool_protocol=PROTOCOL_JSON,
            max_output_tokens=16000,
        )
        return engine, provider

    def test_citations_from_failed_attempt_do_not_leak(self):
        # Attempt 1 retrieves the skill (rule becomes citable), then
        # returns malformed JSON. Attempt 2 cites the rule without
        # retrieving it: the citation must be rejected because
        # attempt-local supplies were rolled back.
        with tempfile.TemporaryDirectory() as tmp:
            write_optional_skill(tmp)
            citing = result_json(
                [dict(FINDING, rule_ids=["syn-notes"])]
            )
            client = ScriptedClient(
                [tool_request(), "not json", citing]
            )
            engine, provider = self._engine(tmp, client)
            report = engine.run(make_input(), model="qwen")
            self.assertIs(report.status, ExecutionStatus.FAILED)
            self.assertEqual(len(client.requests), 3)
            self.assertNotIn("syn-notes", report.supplied_rule_ids)
            self.assertNotIn(
                "skill/notes/SKILL.md", report.knowledge_names
            )
            selected = [
                item.path for item in provider.last_manifest.selected
            ]
            self.assertNotIn("skill/notes/SKILL.md", selected)

    def test_restarted_attempt_can_retrieve_again(self):
        with tempfile.TemporaryDirectory() as tmp:
            write_optional_skill(tmp)
            citing = result_json(
                [dict(FINDING, rule_ids=["syn-notes"])]
            )
            client = ScriptedClient(
                [tool_request(), "not json", tool_request(), citing]
            )
            engine, provider = self._engine(tmp, client)
            report = engine.run(make_input(), model="qwen")
            self.assertIs(report.status, ExecutionStatus.COMPLETED)
            self.assertEqual(len(client.requests), 4)
            self.assertIn("syn-notes", report.supplied_rule_ids)
            # Cumulative accounting preserved across attempts.
            self.assertEqual(report.telemetry.llm_calls, 4)
            self.assertEqual(report.telemetry.tool_calls, 2)
            self.assertEqual(
                [c["attempt"] for c in report.telemetry.calls],
                [1, 1, 2, 2],
            )


def write_named_skill(root, name):
    skill = Path(root) / name
    skill.mkdir(parents=True)
    (skill / "SKILL.md").write_text(
        "# optional {0}\n".format(name), encoding="utf-8"
    )
    (skill / "skill.json").write_text(
        json.dumps(
            {
                "id": name,
                "description": "optional {0}".format(name),
                "references": [],
                "rule_ids": ["syn-{0}".format(name)],
            }
        ),
        encoding="utf-8",
    )


def named_tool_request(name):
    return json.dumps(
        {"name": "get_skill", "arguments": {"skill_id": name}}
    )


class RecoveryRoundBudgetTests(unittest.TestCase):
    def test_remaining_rounds_use_actual_rounds_not_tool_calls(self):
        budget = _RecoveryBudget(
            protocol=PROTOCOL_JSON,
            allowance=1,
            output_fallback_tokens=100,
            started=time.monotonic(),
        )
        # One native round carrying several calls spends one round.
        budget.rounds = 1
        budget.tool_calls = 3
        self.assertEqual(budget.remaining_tool_limits(32768).max_rounds, 2)
        # Exhausted rounds never refresh, even with calls/tools left.
        budget.rounds = 3
        budget.tool_calls = 1
        limits = budget.remaining_tool_limits(32768)
        self.assertIsNotNone(limits)
        self.assertEqual(limits.max_rounds, 0)
        self.assertTrue(budget.permits_next_attempt(10, 100))

    def _run_exhausted(self, second_attempt_items):
        # Widen call/tool caps so rounds are the binding budget:
        # attempt 1 spends all 3 rounds, then returns malformed
        # JSON (eligible). Attempt 2 must not execute another
        # tool round; a final no-tool response may still succeed.
        real_limits = tools_module.ToolLimits

        def factory(**kwargs):
            values = dict(max_llm_calls=8, max_tool_calls=8, max_rounds=3)
            values.update(kwargs)
            return real_limits(**values)

        with tempfile.TemporaryDirectory() as tmp:
            for name in ("notes1", "notes2", "notes3", "notes4"):
                write_named_skill(tmp, name)
            provider = SkillKnowledgeProvider(
                SkillSpec(roots=(tmp,), match_optional=False)
            )
            client = ScriptedClient(
                [
                    named_tool_request("notes1"),
                    named_tool_request("notes2"),
                    named_tool_request("notes3"),
                    "not json",
                ]
                + second_attempt_items
            )
            engine = make_engine(
                client,
                knowledge=provider,
                tool_protocol=PROTOCOL_JSON,
                max_output_tokens=16000,
            )
            with mock.patch.object(tools_module, "ToolLimits", factory):
                report = engine.run(make_input(), model="qwen")
            return report, client

    def test_exhausted_rounds_attempt2_cannot_execute_tool(self):
        report, client = self._run_exhausted(
            [named_tool_request("notes4"), result_json()]
        )
        self.assertIsNot(report.status, ExecutionStatus.COMPLETED)
        # 3 tool turns + malformed final + attempt-2 tool turn
        # (rejected before execution); no further call.
        self.assertEqual(len(client.requests), 5)
        self.assertEqual(report.telemetry.tool_calls, 3)
        attempts = report.telemetry.recovery_attempts
        self.assertEqual(attempts[0]["reason"], "malformed_json")
        self.assertTrue(attempts[0]["will_retry"])
        self.assertEqual(attempts[0]["response_shape"], "text")

    def test_exhausted_rounds_attempt2_final_no_tool_succeeds(self):
        report, client = self._run_exhausted([result_json()])
        self.assertIs(report.status, ExecutionStatus.COMPLETED)
        self.assertEqual(len(client.requests), 5)
        self.assertEqual(report.telemetry.tool_calls, 3)
        self.assertEqual(report.recovery_attempts, 2)


if __name__ == "__main__":
    unittest.main()
