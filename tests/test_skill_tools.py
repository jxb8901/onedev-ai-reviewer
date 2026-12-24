"""Issue #55 get_skill / get_reference retrieval. Synthetic fixtures only."""

from __future__ import print_function

import json
import os
import tempfile
import unittest
from pathlib import Path

from oar.diagnostics import ExecutionStatus
from oar.llm import ChatResponse, LLMTimeoutError, Message, ToolCall, Usage
from oar.reviewer import ReviewEngine, ReviewInput
from oar.skills import (
    SkillKnowledgeProvider,
    SkillSpec,
    build_skill_tool_registry,
    finalize_skill_supplies,
)
from oar.tools import (
    PROTOCOL_JSON,
    PROTOCOL_NATIVE,
    PROTOCOL_NONE,
    ToolController,
    ToolControllerError,
    ToolLimits,
)

SRC = "a" * 40
TGT = "b" * 40
BASE = "c" * 40
DIFF = "diff --git a/app.py b/app.py\n+print('synthetic')\n"
REPO_ROOT = Path(__file__).resolve().parents[1]
SAMPLE_ROOT = REPO_ROOT / "samples" / "skills"


def make_input(**overrides):
    base = dict(
        project="group/name",
        pr_number=7,
        title="Synthetic change",
        description="desc",
        source_sha=SRC,
        target_sha=TGT,
        merge_base_sha=BASE,
        diff=DIFF,
        changed_paths=("app.py",),
        diff_complete=True,
        diff_truncated=False,
        diff_byte_length=len(DIFF.encode("utf-8")),
        diff_evidence_source="synthetic-test-evidence",
    )
    base.update(overrides)
    return ReviewInput(**base)


def review_json():
    return json.dumps(
        {
            "version": 1,
            "summary": "Synthetic summary.",
            "coverage": "complete",
            "findings": [],
        }
    )


def _response(
    content,
    *,
    model="qwen",
    finish_reason="stop",
    tool_calls=(),
):
    return ChatResponse(
        content=content,
        requested_model=model,
        actual_model="mock:" + model,
        finish_reason=finish_reason,
        usage=Usage(8, 4, 12),
        request_id="req-1",
        latency_ms=1,
        mode="mock",
        tool_calls=tool_calls,
    )


class ScriptedClient(object):
    mode = "mock"

    def __init__(self, responses, max_output_tokens=16000):
        self._responses = list(responses)
        self.requests = []
        self._config = type("Cfg", (), {"max_output_tokens": max_output_tokens})()

    def complete(self, request):
        self.requests.append(request)
        if not self._responses:
            raise AssertionError("unexpected extra LLM call")
        item = self._responses.pop(0)
        if isinstance(item, Exception):
            raise item
        return item


def write_optional_skill(root, skill_id="notes", body="# optional notes\n"):
    skill = Path(root) / skill_id
    skill.mkdir(parents=True)
    (skill / "SKILL.md").write_text(body, encoding="utf-8")
    ref_dir = skill / "references"
    ref_dir.mkdir()
    (ref_dir / "extra.md").write_text("optional extra body\n", encoding="utf-8")
    (skill / "skill.json").write_text(
        json.dumps(
            {
                "id": skill_id,
                "description": "optional notes",
                "references": [
                    {
                        "id": "extra",
                        "path": "references/extra.md",
                        "required": False,
                    }
                ],
                "rule_ids": ["syn-notes"],
            }
        ),
        encoding="utf-8",
    )
    return skill


class SkillRetrievalUnitTests(unittest.TestCase):
    def test_get_skill_and_reference_by_catalog_id(self):
        with tempfile.TemporaryDirectory() as tmp:
            write_optional_skill(tmp)
            provider = SkillKnowledgeProvider(SkillSpec(roots=(tmp,)))
            provider.load_with_manifest(make_input())
            skill_payload = json.loads(provider.retrieve_skill("notes"))
            self.assertTrue(skill_payload["ok"])
            self.assertIn("optional notes", skill_payload["content"])
            self.assertFalse(skill_payload["understood"])
            self.assertEqual(skill_payload["rule_ids"], ["syn-notes"])
            ref_payload = json.loads(
                provider.retrieve_reference("notes", "extra")
            )
            self.assertTrue(ref_payload["ok"])
            self.assertIn("optional extra body", ref_payload["content"])
            selected = [item.path for item in provider.last_manifest.selected]
            self.assertNotIn("skill/notes/SKILL.md", selected)
            self.assertTrue(
                any(item.status == "retrieved" for item in provider.last_manifest.tool_results)
            )
            provider.commit_pending_supplies()
            selected = [item.path for item in provider.last_manifest.selected]
            self.assertIn("skill/notes/SKILL.md", selected)
            self.assertIn("skill/notes/references/extra.md", selected)
            reasons = [item.reason for item in provider.last_manifest.selected]
            self.assertIn("dynamic_retrieval", reasons)
            self.assertTrue(provider.last_manifest.tool_results)
            public = json.dumps(provider.last_manifest.to_public_dict())
            self.assertNotIn("optional extra body", public)

    def test_path_argument_is_rejected(self):
        provider = SkillKnowledgeProvider(
            SkillSpec(roots=(str(SAMPLE_ROOT),), mandatory=("always-on",))
        )
        provider.load_with_manifest(make_input())
        registry = build_skill_tool_registry(provider)
        with self.assertRaises(ToolControllerError) as ctx:
            registry.execute(
                "get_skill",
                {"skill_id": "always-on", "path": "../etc/passwd"},
                4096,
            )
        self.assertEqual(ctx.exception.reason, "malformed_tool_arguments")

    def test_missing_and_invalid_ids_fail_closed(self):
        provider = SkillKnowledgeProvider(
            SkillSpec(roots=(str(SAMPLE_ROOT),), mandatory=("always-on",))
        )
        provider.load_with_manifest(make_input())
        registry = build_skill_tool_registry(provider)
        with self.assertRaises(ToolControllerError):
            registry.execute("get_skill", {"skill_id": "missing"}, 4096)
        with self.assertRaises(ToolControllerError):
            registry.execute("get_skill", {"skill_id": "../etc"}, 4096)
        with self.assertRaises(ToolControllerError):
            registry.execute(
                "get_reference",
                {"skill_id": "python-style", "reference_id": "nope"},
                8192,
            )

    def test_changed_content_is_incomplete(self):
        with tempfile.TemporaryDirectory() as tmp:
            skill = write_optional_skill(tmp)
            provider = SkillKnowledgeProvider(SkillSpec(roots=(tmp,)))
            provider.load_with_manifest(make_input())
            (skill / "SKILL.md").write_text("# mutated\n", encoding="utf-8")
            registry = build_skill_tool_registry(provider)
            with self.assertRaises(ToolControllerError) as ctx:
                registry.execute("get_skill", {"skill_id": "notes"}, 4096)
            self.assertEqual(ctx.exception.status, ExecutionStatus.INCOMPLETE)

    def test_optional_budget_denial_does_not_truncate(self):
        with tempfile.TemporaryDirectory() as tmp:
            write_optional_skill(tmp, body="# " + ("n" * 200) + "\n")
            provider = SkillKnowledgeProvider(
                SkillSpec(roots=(tmp,), max_file_bytes=400, max_total_bytes=400)
            )
            provider.load_with_manifest(make_input())
            payload = json.loads(provider.retrieve_skill("notes"))
            self.assertTrue(payload["denied"])
            self.assertEqual(payload["reason"], "budget")
            names = [item.path for item in provider.last_manifest.selected]
            self.assertNotIn("skill/notes/SKILL.md", names)
            self.assertTrue(
                any(
                    item.status == "denied" and item.reason == "budget"
                    for item in provider.last_manifest.tool_results
                )
            )


class SkillToolProtocolTests(unittest.TestCase):
    def _optional_provider(self, tmp):
        write_optional_skill(tmp)
        provider = SkillKnowledgeProvider(SkillSpec(roots=(tmp,)))
        provider.load_with_manifest(make_input())
        return provider

    def test_json_and_native_round_trip_both_aliases(self):
        for alias in ("qwen", "deepseek"):
            for protocol in (PROTOCOL_JSON, PROTOCOL_NATIVE):
                with self.subTest(alias=alias, protocol=protocol):
                    with tempfile.TemporaryDirectory() as tmp:
                        provider = self._optional_provider(tmp)
                        registry = build_skill_tool_registry(provider)
                        if protocol == PROTOCOL_JSON:
                            first = _response(
                                json.dumps(
                                    {
                                        "name": "get_skill",
                                        "arguments": {"skill_id": "notes"},
                                    }
                                ),
                                model=alias,
                            )
                        else:
                            first = _response(
                                "",
                                model=alias,
                                finish_reason="tool_calls",
                                tool_calls=(
                                    ToolCall(
                                        id="call_1",
                                        name="get_skill",
                                        arguments=json.dumps(
                                            {"skill_id": "notes"}
                                        ),
                                    ),
                                ),
                            )
                        client = ScriptedClient(
                            [first, _response(review_json(), model=alias)]
                        )
                        result = ToolController(
                            client, protocol=protocol, registry=registry
                        ).run(alias, (Message("user", "review"),))
                        finalize_skill_supplies(provider, True)
                        self.assertEqual(result.llm_calls, 2)
                        self.assertEqual(result.tool_calls, 1)
                        self.assertEqual(result.tool_names, ("get_skill",))
                        self.assertIn(
                            "skill/notes/SKILL.md",
                            [item.path for item in provider.last_manifest.selected],
                        )

    def test_duplicate_get_skill_fails_closed(self):
        with tempfile.TemporaryDirectory() as tmp:
            provider = self._optional_provider(tmp)
            registry = build_skill_tool_registry(provider)
            client = ScriptedClient(
                [
                    _response(
                        json.dumps(
                            {
                                "name": "get_skill",
                                "arguments": {"skill_id": "notes"},
                            }
                        )
                    ),
                    _response(
                        json.dumps(
                            {
                                "name": "get_skill",
                                "arguments": {"skill_id": "notes"},
                            }
                        )
                    ),
                ]
            )
            with self.assertRaises(ToolControllerError) as ctx:
                ToolController(
                    client, protocol=PROTOCOL_JSON, registry=registry
                ).run("qwen", (Message("user", "review"),))
            self.assertEqual(ctx.exception.reason, "repeated_tool_call")

    def test_review_engine_retrieves_optional_skill_when_json_selected(self):
        with tempfile.TemporaryDirectory() as tmp:
            write_optional_skill(tmp)
            provider = SkillKnowledgeProvider(SkillSpec(roots=(tmp,)))
            client = ScriptedClient(
                [
                    _response(
                        json.dumps(
                            {
                                "name": "get_reference",
                                "arguments": {
                                    "skill_id": "notes",
                                    "reference_id": "extra",
                                },
                            }
                        )
                    ),
                    _response(review_json()),
                ]
            )
            engine = ReviewEngine(
                client,
                knowledge=provider,
                tool_protocol=PROTOCOL_JSON,
                max_output_tokens=16000,
            )
            report = engine.run(make_input(), model="qwen")
            self.assertEqual(report.status.value, "COMPLETED")
            self.assertEqual(len(client.requests), 2)
            self.assertIn(
                "skill/notes/references/extra.md", report.knowledge_names
            )
            self.assertNotIn("optional extra body", report.render())

    def test_default_review_stays_single_shot_without_tools(self):
        provider = SkillKnowledgeProvider(
            SkillSpec(
                roots=(str(SAMPLE_ROOT),),
                mandatory=("always-on",),
            )
        )
        client = ScriptedClient([_response(review_json(), model="deepseek")])
        engine = ReviewEngine(client, knowledge=provider)
        report = engine.run(make_input(), model="deepseek")
        self.assertEqual(report.status.value, "COMPLETED")
        self.assertEqual(len(client.requests), 1)
        self.assertEqual(client.requests[0].tools, ())
        self.assertFalse(client.requests[0].accept_tool_calls)
        self.assertEqual(engine._tool_protocol, PROTOCOL_NONE)
        prompt = "\n".join(msg.content for msg in client.requests[0].messages)
        self.assertIn("You have no tools", prompt)
        self.assertNotIn("get_skill", prompt)

    def test_explicit_native_review_can_finish_without_a_tool(self):
        with tempfile.TemporaryDirectory() as tmp:
            write_optional_skill(tmp)
            provider = SkillKnowledgeProvider(SkillSpec(roots=(tmp,)))
            client = ScriptedClient([_response(review_json())])
            engine = ReviewEngine(
                client,
                knowledge=provider,
                tool_protocol=PROTOCOL_NATIVE,
                max_output_tokens=16000,
            )
            report = engine.run(make_input(), model="qwen")
            self.assertEqual(report.status.value, "COMPLETED")
            self.assertEqual(len(client.requests), 1)
            self.assertTrue(client.requests[0].tools)
            names = [item["function"]["name"] for item in client.requests[0].tools]
            self.assertEqual(sorted(names), ["get_reference", "get_skill"])
            prompt = "\n".join(msg.content for msg in client.requests[0].messages)
            self.assertIn("get_skill", prompt)
            self.assertNotIn("You have no tools", prompt)
            self.assertNotIn(os.path.abspath(tmp), prompt)


def _tight_limit(review, items, extra_bytes):
    from oar.reviewer import measure_prompt_bytes

    mandatory = tuple(item for item in items if item.mandatory)
    base = measure_prompt_bytes(review, mandatory)
    return base + extra_bytes


class SkillSupplyDeliveryTests(unittest.TestCase):
    def test_pruned_optional_is_not_reported_supplied(self):
        with tempfile.TemporaryDirectory() as tmp:
            write_optional_skill(tmp, body="# " + ("p" * 800) + "\n")
            provider = SkillKnowledgeProvider(
                SkillSpec(roots=(tmp,), optional=("notes",), match_optional=False)
            )
            review = make_input()
            items, manifest = provider.load_with_manifest(review)
            self.assertIn("skill/notes/SKILL.md", [item.name for item in items])
            from oar.reviewer import measure_prompt_bytes
            from oar.skills import supplied_rules_item

            mandatory = tuple(item for item in items if item.mandatory)
            rules = supplied_rules_item(mandatory, manifest)
            kept = mandatory + ((rules,) if rules is not None else ())
            # Fit mandatory catalog plus the supplied-rule manifest; the
            # optional notes body still does not fit.
            limit = measure_prompt_bytes(review, kept) + 16 + 64
            client = ScriptedClient([_response(review_json())])
            engine = ReviewEngine(
                client,
                knowledge=provider,
                context_limit_tokens=limit,
                output_reserve_tokens=16,
                safety_margin_tokens=0,
            )
            report = engine.run(review, model="qwen")
            self.assertEqual(report.status.value, "COMPLETED")
            self.assertNotIn("skill/notes/SKILL.md", report.knowledge_names)
            self.assertNotIn(
                "skill/notes/SKILL.md",
                [item.path for item in provider.last_manifest.selected],
            )

    def test_pruned_optional_can_be_retrieved_later(self):
        with tempfile.TemporaryDirectory() as tmp:
            write_optional_skill(tmp, body="# " + ("p" * 800) + "\n")
            provider = SkillKnowledgeProvider(
                SkillSpec(roots=(tmp,), optional=("notes",), match_optional=False)
            )
            review = make_input()
            items = provider.load(review)
            fitted = tuple(
                item.name for item in items if item.name != "skill/notes/SKILL.md"
            )
            provider.reconcile_fitted_items(fitted)
            self.assertNotIn(
                "skill/notes/SKILL.md",
                [item.path for item in provider.last_manifest.selected],
            )
            payload = json.loads(provider.retrieve_skill("notes"))
            self.assertTrue(payload["ok"])
            self.assertNotIn(
                "skill/notes/SKILL.md",
                [item.path for item in provider.last_manifest.selected],
            )
            provider.commit_pending_supplies()
            self.assertIn(
                "skill/notes/SKILL.md",
                [item.path for item in provider.last_manifest.selected],
            )

    def test_oversized_escaped_json_is_not_supplied(self):
        with tempfile.TemporaryDirectory() as tmp:
            write_optional_skill(tmp, body='"' * 120 + "\n")
            provider = SkillKnowledgeProvider(SkillSpec(roots=(tmp,)))
            provider.load_with_manifest(make_input())
            registry = build_skill_tool_registry(provider, max_result_bytes=180)
            payload = json.loads(
                registry.execute("get_skill", {"skill_id": "notes"}, 180)
            )
            self.assertTrue(payload.get("denied"))
            self.assertEqual(payload.get("reason"), "result_overflow")
            finalize_skill_supplies(provider, False)
            self.assertNotIn(
                "skill/notes/SKILL.md",
                [item.path for item in provider.last_manifest.selected],
            )

    def test_multi_reference_aggregate_overflow_is_not_supplied(self):
        with tempfile.TemporaryDirectory() as tmp:
            skill = Path(tmp) / "bundle"
            skill.mkdir()
            (skill / "SKILL.md").write_text("# bundle\n", encoding="utf-8")
            ref_dir = skill / "references"
            ref_dir.mkdir()
            (ref_dir / "one.md").write_text("one-body\n", encoding="utf-8")
            (ref_dir / "two.md").write_text("two-body\n", encoding="utf-8")
            (skill / "skill.json").write_text(
                json.dumps(
                    {
                        "id": "bundle",
                        "references": [
                            {
                                "id": "one",
                                "path": "references/one.md",
                                "required": True,
                            },
                            {
                                "id": "two",
                                "path": "references/two.md",
                                "required": True,
                            },
                        ],
                    }
                ),
                encoding="utf-8",
            )
            provider = SkillKnowledgeProvider(SkillSpec(roots=(tmp,)))
            provider.load_with_manifest(make_input())
            registry = build_skill_tool_registry(provider, max_result_bytes=120)
            payload = json.loads(registry.execute("get_skill", {"skill_id": "bundle"}, 120))
            self.assertTrue(payload.get("denied"))
            self.assertEqual(payload.get("reason"), "result_overflow")
            finalize_skill_supplies(provider, False)
            selected = [item.path for item in provider.last_manifest.selected]
            self.assertNotIn("skill/bundle/SKILL.md", selected)
            self.assertNotIn("skill/bundle/references/one.md", selected)

    def test_budget_failure_after_retrieval_does_not_supply(self):
        with tempfile.TemporaryDirectory() as tmp:
            write_optional_skill(tmp)
            provider = SkillKnowledgeProvider(SkillSpec(roots=(tmp,)))
            provider.load_with_manifest(make_input())
            registry = build_skill_tool_registry(provider)
            client = ScriptedClient(
                [
                    _response(
                        json.dumps(
                            {
                                "name": "get_skill",
                                "arguments": {"skill_id": "notes"},
                            }
                        )
                    ),
                    _response(review_json()),
                ]
            )
            with self.assertRaises(ToolControllerError) as ctx:
                try:
                    ToolController(
                        client,
                        protocol=PROTOCOL_JSON,
                        registry=registry,
                        limits=ToolLimits(
                            max_cumulative_input_tokens=40,
                            max_llm_calls=4,
                        ),
                    ).run("qwen", (Message("user", "review"),))
                finally:
                    finalize_skill_supplies(provider, False)
            self.assertIn(
                ctx.exception.reason,
                ("input_token_budget", "mandatory_overflow", "response_budget_overflow"),
            )
            self.assertNotIn(
                "skill/notes/SKILL.md",
                [item.path for item in provider.last_manifest.selected],
            )

    def test_cancel_after_retrieval_does_not_supply(self):
        with tempfile.TemporaryDirectory() as tmp:
            write_optional_skill(tmp)
            provider = SkillKnowledgeProvider(SkillSpec(roots=(tmp,)))
            provider.load_with_manifest(make_input())
            registry = build_skill_tool_registry(provider)
            client = ScriptedClient(
                [
                    _response(
                        json.dumps(
                            {
                                "name": "get_skill",
                                "arguments": {"skill_id": "notes"},
                            }
                        )
                    )
                ]
            )
            state = {"calls": 0}

            def cancel_check():
                state["calls"] += 1
                return state["calls"] > 3

            with self.assertRaises(ToolControllerError) as ctx:
                try:
                    ToolController(
                        client,
                        protocol=PROTOCOL_JSON,
                        registry=registry,
                        cancel_check=cancel_check,
                    ).run("qwen", (Message("user", "review"),))
                finally:
                    finalize_skill_supplies(provider, False)
            self.assertEqual(ctx.exception.reason, "cancelled")
            self.assertNotIn(
                "skill/notes/SKILL.md",
                [item.path for item in provider.last_manifest.selected],
            )

    def test_later_turn_failure_keeps_earlier_delivered_skill(self):
        with tempfile.TemporaryDirectory() as tmp:
            for skill_id, rule_id in (("alpha", "syn-alpha"), ("beta", "syn-beta")):
                skill = Path(tmp) / skill_id
                skill.mkdir()
                (skill / "SKILL.md").write_text(
                    "# {0} skill\n".format(skill_id), encoding="utf-8"
                )
                (skill / "skill.json").write_text(
                    json.dumps({"id": skill_id, "rule_ids": [rule_id]}),
                    encoding="utf-8",
                )
            provider = SkillKnowledgeProvider(SkillSpec(roots=(tmp,)))
            client = ScriptedClient(
                [
                    _response(
                        json.dumps(
                            {
                                "name": "get_skill",
                                "arguments": {"skill_id": "alpha"},
                            }
                        )
                    ),
                    _response(
                        json.dumps(
                            {
                                "name": "get_skill",
                                "arguments": {"skill_id": "beta"},
                            }
                        )
                    ),
                    LLMTimeoutError("synthetic timeout"),
                ]
            )
            engine = ReviewEngine(
                client,
                knowledge=provider,
                tool_protocol=PROTOCOL_JSON,
                max_output_tokens=16000,
            )
            report = engine.run(make_input(), model="qwen")
            self.assertNotEqual(report.status.value, "COMPLETED")
            selected = [item.path for item in provider.last_manifest.selected]
            self.assertIn("skill/alpha/SKILL.md", selected)
            self.assertNotIn("skill/beta/SKILL.md", selected)
            statuses = {
                (item.skill_id, item.status)
                for item in provider.last_manifest.tool_results
                if item.name == "get_skill" and not item.reference_id
            }
            self.assertIn(("alpha", "supplied"), statuses)
            self.assertIn(("beta", "undelivered"), statuses)

    def test_adapter_output_cap_is_used_without_engine_override(self):
        with tempfile.TemporaryDirectory() as tmp:
            write_optional_skill(tmp)
            provider = SkillKnowledgeProvider(SkillSpec(roots=(tmp,)))
            client = ScriptedClient(
                [_response(review_json())], max_output_tokens=4096
            )
            engine = ReviewEngine(
                client,
                knowledge=provider,
                tool_protocol=PROTOCOL_JSON,
            )
            report = engine.run(make_input(), model="qwen")
            self.assertEqual(report.status.value, "COMPLETED")
            self.assertEqual(client.requests[0].max_tokens, 4096)

    def test_missing_optional_required_reference_is_denied(self):
        with tempfile.TemporaryDirectory() as tmp:
            skill = Path(tmp) / "notes"
            skill.mkdir()
            (skill / "SKILL.md").write_text("# notes\n", encoding="utf-8")
            ref_dir = skill / "references"
            ref_dir.mkdir()
            (ref_dir / "need.md").write_text("required body\n", encoding="utf-8")
            (skill / "skill.json").write_text(
                json.dumps(
                    {
                        "id": "notes",
                        "references": [
                            {
                                "id": "need",
                                "path": "references/need.md",
                                "required": True,
                            }
                        ],
                    }
                ),
                encoding="utf-8",
            )
            provider = SkillKnowledgeProvider(SkillSpec(roots=(tmp,)))
            provider.load_with_manifest(make_input())
            (ref_dir / "need.md").unlink()
            payload = json.loads(provider.retrieve_reference("notes", "need"))
            self.assertTrue(payload["denied"])
            self.assertIn(payload["reason"], ("missing", "unreadable"))
            self.assertNotIn(
                "skill/notes/references/need.md",
                [item.path for item in provider.last_manifest.selected],
            )

    def test_budget_limited_optional_reference_is_denied(self):
        with tempfile.TemporaryDirectory() as tmp:
            write_optional_skill(tmp, body="# notes\n")
            provider = SkillKnowledgeProvider(
                SkillSpec(roots=(tmp,), max_file_bytes=240, max_total_bytes=240)
            )
            provider.load_with_manifest(make_input())
            payload = json.loads(provider.retrieve_reference("notes", "extra"))
            self.assertTrue(payload["denied"])
            self.assertEqual(payload["reason"], "budget")
            self.assertNotIn(
                "skill/notes/references/extra.md",
                [item.path for item in provider.last_manifest.selected],
            )
