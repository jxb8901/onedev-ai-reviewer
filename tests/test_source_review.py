"""Issue #88 source-aware review integration. Synthetic fixtures only."""

from __future__ import print_function

import hashlib
import json
import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

from oar.clients.git import GitRepoConfig, GitRepository
from oar.config import ConfigError, SourceToolsConfig, parse_config
from oar.diagnostics import ExecutionStatus
from oar.feedback import canonical_finding, public_finding_ids
from oar.llm import ChatResponse, LLMTimeoutError, ToolCall, Usage
from oar.profiles import (
    ProfileError,
    default_tool_protocol,
    resolve_review_settings,
    resolve_tool_protocol,
)
from oar.publisher import render_markdown
from oar.reviewer import Finding, PublishReceipt, ReviewEngine, ReviewInput, SourceRef
from oar.skills import SkillKnowledgeProvider, SkillSpec
from oar.source_context import ImmutableSourceContext
from oar.tools import PROTOCOL_JSON, PROTOCOL_NATIVE, PROTOCOL_NONE

DIFF = (
    "diff --git a/src/app.py b/src/app.py\n"
    "--- a/src/app.py\n"
    "+++ b/src/app.py\n"
    "@@ -1,4 +1,4 @@\n"
    " from helper import helper\n"
    " \n"
    " def run():\n"
    "-    return helper(1)\n"
    "+    return helper(2)\n"
)


def _have_git():
    return shutil.which("git") is not None


def _response(content, tool_calls=(), finish_reason="stop"):
    return ChatResponse(
        content=content,
        requested_model="qwen",
        actual_model="mock:qwen",
        finish_reason=finish_reason,
        usage=Usage(10, 5, 15),
        request_id="req-source",
        latency_ms=1,
        mode="mock",
        tool_calls=tool_calls,
    )


class ScriptedClient(object):
    mode = "mock"

    def __init__(self, items):
        self._items = list(items)
        self.requests = []
        self._config = type("Cfg", (), {"max_output_tokens": 16000})()

    def complete(self, request):
        self.requests.append(request)
        if not self._items:
            raise AssertionError("unexpected extra LLM call")
        item = self._items.pop(0)
        if isinstance(item, Exception):
            raise item
        if callable(item):
            return item(request)
        return item


class RecordingPublisher(object):
    def __init__(self):
        self.calls = []

    def publish(self, report, user_id=None):
        self.calls.append(report)
        return PublishReceipt(receipt_id="synthetic-source-1")


class StaticShas(object):
    def __init__(self, source, target):
        self.source = source
        self.target = target

    def current_shas(self, review):
        return self.source, self.target


def _tool_payloads(request):
    payloads = []
    for message in request.messages:
        content = message.content or ""
        candidates = [content]
        marker = ": {"
        if marker in content:
            candidates.append(content[content.index(marker) + 2 :])
        for candidate in candidates:
            try:
                payload = json.loads(candidate)
            except Exception:
                continue
            if isinstance(payload, dict) and "tool" in payload:
                payloads.append(payload)
    return payloads


def _identity_from(request, path="src/helper.py"):
    for payload in reversed(_tool_payloads(request)):
        identity = payload.get("identity")
        if isinstance(identity, dict) and identity.get("path") == path:
            return {
                "side": identity["side"],
                "commit_sha": identity["commit_sha"],
                "path": identity["path"],
                "start_line": identity["start_line"],
                "end_line": identity["end_line"],
                "content_digest": identity["content_digest"],
            }
        for match in payload.get("matches") or ():
            identity = match.get("identity") if isinstance(match, dict) else None
            if isinstance(identity, dict) and identity.get("path") == path:
                return {
                    "side": identity["side"],
                    "commit_sha": identity["commit_sha"],
                    "path": identity["path"],
                    "start_line": identity["start_line"],
                    "end_line": identity["end_line"],
                    "content_digest": identity["content_digest"],
                }
    raise AssertionError("delivered source identity not found in request")


def _finding(ref=None, rule_ids=()):
    finding = {
        "severity": "major",
        "path": "src/app.py",
        "line": 4,
        "message": "合成發現：呼叫參數與相關來源不一致。",
        "evidence": "return helper(2)",
    }
    if rule_ids:
        finding["rule_ids"] = list(rule_ids)
    if ref is not None:
        finding["source_refs"] = [ref]
    return finding


def _result(findings=None, **overrides):
    payload = {
        "version": 1,
        "summary": "合成摘要。",
        "coverage": "complete",
        "findings": findings or [],
    }
    payload.update(overrides)
    return json.dumps(payload, ensure_ascii=False)


def _json_tool(name, arguments):
    return _response(json.dumps({"name": name, "arguments": arguments}))


def _native_tool(name, arguments, call_id="call_1"):
    return _response(
        "",
        finish_reason="tool_calls",
        tool_calls=(
            ToolCall(id=call_id, name=name, arguments=json.dumps(arguments)),
        ),
    )


@unittest.skipUnless(_have_git(), "git executable required")
class SourceReviewFixture(unittest.TestCase):
    def setUp(self):
        self._tmpdir = tempfile.TemporaryDirectory(prefix="oar-source-review-")
        self.addCleanup(self._tmpdir.cleanup)
        self.root = Path(self._tmpdir.name)
        self.repo_path = self.root / "repo"
        self.repo_path.mkdir()
        self.git("init")
        self.git("config", "user.name", "OAR Fixture")
        self.git("config", "user.email", "oar-fixture@example.invalid")
        self.git("checkout", "-B", "main")
        self.write("README.md", "base\n")
        self.write(
            "src/app.py",
            "from helper import helper\n\ndef run():\n    return helper(1)\n",
        )
        self.write(
            "src/helper.py",
            "def helper(value):\n    return value + 1  # RAW_HELPER_MARKER\n",
        )
        self.write("tests/test_app.py", "def test_run():\n    assert True\n")
        self.write("config/settings.txt", "mode=synthetic\n")
        self.write("binary.bin", b"\x00binary\x01")
        self.write(
            "long.txt",
            "".join(
                "long line {0} {1}\n".format(i, "x" * 80)
                for i in range(1, 101)
            ),
        )
        self.git("add", "-A")
        self.base_sha = self.commit("base")
        self.git("checkout", "-B", "target")
        self.write("README.md", "target\n")
        self.git("add", "-A")
        self.target_sha = self.commit("target")
        self.git("checkout", "-B", "source", self.base_sha)
        self.write(
            "src/app.py",
            "from helper import helper\n\ndef run():\n    return helper(2)\n",
        )
        self.git("add", "-A")
        self.source_sha = self.commit("source")
        self.repository = GitRepository(GitRepoConfig(path=self.repo_path))
        self.identity = self.repository.resolve_identity(
            source_sha=self.source_sha, target_sha=self.target_sha
        )
        self.assertEqual(self.identity.merge_base_sha, self.base_sha)
        self.context = ImmutableSourceContext(self.repository, self.identity)
        self.skill_root = self.root / "skills"
        self.write_skill()

    def write_skill(self):
        skill = self.skill_root / "notes"
        skill.mkdir(parents=True)
        (skill / "SKILL.md").write_text(
            "# notes\nRule syn-notes: check related source.\n",
            encoding="utf-8",
        )
        (skill / "skill.json").write_text(
            json.dumps({"id": "notes", "rule_ids": ["syn-notes"]}),
            encoding="utf-8",
        )

    def git(self, *args):
        env = {
            "PATH": os.environ.get("PATH", ""),
            "GIT_PAGER": "cat",
            "GIT_TERMINAL_PROMPT": "0",
            "GIT_AUTHOR_NAME": "OAR Fixture",
            "GIT_AUTHOR_EMAIL": "oar-fixture@example.invalid",
            "GIT_COMMITTER_NAME": "OAR Fixture",
            "GIT_COMMITTER_EMAIL": "oar-fixture@example.invalid",
            "GIT_CONFIG_GLOBAL": "/dev/null",
            "GIT_CONFIG_SYSTEM": "/dev/null",
        }
        result = subprocess.run(
            ["git", "-c", "core.hooksPath=/dev/null"] + list(args),
            cwd=str(self.repo_path),
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            universal_newlines=True,
            timeout=30,
            check=False,
        )
        if result.returncode != 0:
            raise AssertionError(
                "fixture git failed: {0}\n{1}\n{2}".format(
                    args, result.stdout, result.stderr
                )
            )
        return result

    def write(self, rel, content):
        path = self.repo_path / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(
            content.encode("utf-8") if isinstance(content, str) else content
        )

    def commit(self, message):
        self.git("commit", "-m", message)
        return self.git("rev-parse", "HEAD").stdout.strip()

    def review_input(self, **overrides):
        values = dict(
            project="group/name",
            pr_number=88,
            title="Synthetic source-aware change",
            description="desc",
            source_sha=self.source_sha,
            target_sha=self.target_sha,
            merge_base_sha=self.base_sha,
            diff=DIFF,
            changed_paths=("src/app.py",),
            diff_complete=True,
            diff_truncated=False,
            diff_byte_length=len(DIFF.encode("utf-8")),
            diff_evidence_source="synthetic-test-evidence",
        )
        values.update(overrides)
        return ReviewInput(**values)

    def provider(self):
        return SkillKnowledgeProvider(SkillSpec(roots=(str(self.skill_root),)))

    def engine(self, client, **kwargs):
        kwargs.setdefault("tool_protocol", PROTOCOL_JSON)
        kwargs.setdefault("max_output_tokens", 16000)
        kwargs.setdefault("source_tools", SourceToolsConfig(enabled=True))
        kwargs.setdefault("source_context", self.context)
        kwargs.setdefault("recovery_sleeper", lambda delay: None)
        return ReviewEngine(client, **kwargs)

    def final_with_ref(self, rule_ids=()):
        def final(request):
            return _response(
                _result(
                    [_finding(_identity_from(request), rule_ids=rule_ids)]
                )
            )

        return final


class MixedRoundTripTests(SourceReviewFixture):
    def test_json_mixed_skill_source_cross_module(self):
        client = ScriptedClient(
            [
                _json_tool("get_skill", {"skill_id": "notes"}),
                _json_tool(
                    "search_code",
                    {"side": "new", "query": "def helper", "prefix": "src"},
                ),
                _json_tool(
                    "get_file_content",
                    {
                        "side": "new",
                        "path": "src/helper.py",
                        "start_line": 1,
                        "end_line": 2,
                    },
                ),
                self.final_with_ref(rule_ids=("syn-notes",)),
            ]
        )
        report = self.engine(client, knowledge=self.provider()).run(
            self.review_input(), model="qwen"
        )
        self.assertEqual(report.status, ExecutionStatus.COMPLETED)
        self.assertEqual(len(client.requests), 4)
        self.assertTrue(report.source_tools_enabled)
        self.assertEqual(report.findings[0].path, "src/app.py")
        self.assertEqual(report.findings[0].source_refs[0].path, "src/helper.py")
        self.assertEqual(
            report.findings[0].source_refs[0].commit_sha, self.source_sha
        )
        tools = [entry.tool for entry in report.source_manifest]
        self.assertIn("search_code", tools)
        self.assertIn("get_file_content", tools)
        rendered = report.render()
        self.assertIn("source_evidence:", rendered)
        self.assertIn("finding_source_ref:", rendered)
        self.assertNotIn("RAW_HELPER_MARKER", rendered)
        prompt = "\n".join(
            message.content for message in client.requests[0].messages
        )
        self.assertIn("get_skill", prompt)
        self.assertIn("get_file_content", prompt)
        self.assertIn("full-repository", prompt)

    def test_native_mixed_skill_source(self):
        client = ScriptedClient(
            [
                _native_tool("get_skill", {"skill_id": "notes"}, "call_skill"),
                _native_tool(
                    "get_file_content",
                    {
                        "side": "old",
                        "path": "src/helper.py",
                        "start_line": 1,
                        "end_line": 2,
                    },
                    "call_source",
                ),
                self.final_with_ref(rule_ids=("syn-notes",)),
            ]
        )
        report = self.engine(
            client,
            knowledge=self.provider(),
            tool_protocol=PROTOCOL_NATIVE,
        ).run(self.review_input(), model="qwen")
        self.assertEqual(report.status, ExecutionStatus.COMPLETED)
        self.assertEqual(len(client.requests), 3)
        names = [
            item["function"]["name"] for item in client.requests[0].tools
        ]
        self.assertEqual(
            sorted(names),
            [
                "get_file_content",
                "get_reference",
                "get_skill",
                "list_files",
                "search_code",
            ],
        )
        self.assertEqual(
            report.findings[0].source_refs[0].commit_sha, self.base_sha
        )

    def test_no_extra_call_when_no_tool_needed(self):
        client = ScriptedClient([_response(_result())])
        report = self.engine(client, knowledge=self.provider()).run(
            self.review_input(), model="qwen"
        )
        self.assertEqual(report.status, ExecutionStatus.COMPLETED)
        self.assertEqual(len(client.requests), 1)
        self.assertEqual(report.source_manifest, ())


class ParityAndFailClosedTests(SourceReviewFixture):
    def test_disabled_none_single_shot_ignores_context(self):
        client = ScriptedClient([_response(_result())])
        engine = ReviewEngine(
            client,
            knowledge=self.provider(),
            tool_protocol=PROTOCOL_NONE,
            source_tools=SourceToolsConfig(enabled=False),
            source_context=self.context,
            max_output_tokens=16000,
        )
        report = engine.run(self.review_input(), model="qwen")
        self.assertEqual(report.status, ExecutionStatus.COMPLETED)
        self.assertEqual(len(client.requests), 1)
        self.assertEqual(client.requests[0].tools, ())
        prompt = "\n".join(m.content for m in client.requests[0].messages)
        self.assertIn("You have no tools", prompt)
        self.assertNotIn("get_file_content", prompt)
        self.assertFalse(report.source_tools_enabled)
        self.assertEqual(report.source_manifest, ())

    def test_disabled_json_offers_skill_tools_only(self):
        client = ScriptedClient([_response(_result())])
        engine = ReviewEngine(
            client,
            knowledge=self.provider(),
            tool_protocol=PROTOCOL_NATIVE,
            source_tools=SourceToolsConfig(enabled=False),
            source_context=self.context,
            max_output_tokens=16000,
        )
        report = engine.run(self.review_input(), model="qwen")
        self.assertEqual(report.status, ExecutionStatus.COMPLETED)
        names = [
            item["function"]["name"] for item in client.requests[0].tools
        ]
        self.assertEqual(sorted(names), ["get_reference", "get_skill"])

    def test_enabled_none_rejected_at_construction(self):
        with self.assertRaises(ValueError):
            ReviewEngine(
                ScriptedClient([]),
                tool_protocol=PROTOCOL_NONE,
                source_tools=SourceToolsConfig(enabled=True),
                source_context=self.context,
            )

    def test_enabled_missing_context_incomplete_zero_calls(self):
        client = ScriptedClient([])
        publisher = RecordingPublisher()
        engine = self.engine(
            client,
            source_context=None,
            publisher=publisher,
            sha_provider=StaticShas(self.source_sha, self.target_sha),
        )
        report = engine.run(self.review_input(), model="qwen", publish=True)
        self.assertEqual(report.status, ExecutionStatus.INCOMPLETE)
        self.assertEqual(report.verdict.value, "UNDETERMINED")
        self.assertEqual(client.requests, [])
        self.assertEqual(publisher.calls, [])

    def test_identity_mismatch_incomplete_zero_calls(self):
        client = ScriptedClient([])
        report = self.engine(client).run(
            self.review_input(source_sha="a" * 40), model="qwen"
        )
        self.assertEqual(report.status, ExecutionStatus.INCOMPLETE)
        self.assertEqual(client.requests, [])


class EvidenceValidationTests(SourceReviewFixture):
    def test_invented_ref_rejected_zero_writes(self):
        ref = {
            "side": "new",
            "commit_sha": self.source_sha,
            "path": "src/helper.py",
            "start_line": 1,
            "end_line": 2,
            "content_digest": "sha256:" + "0" * 64,
        }
        client = ScriptedClient([_response(_result([_finding(ref)]))])
        publisher = RecordingPublisher()
        report = self.engine(
            client,
            publisher=publisher,
            sha_provider=StaticShas(self.source_sha, self.target_sha),
        ).run(self.review_input(), model="qwen", publish=True)
        self.assertNotEqual(report.status, ExecutionStatus.COMPLETED)
        self.assertEqual(publisher.calls, [])
        self.assertEqual(report.source_manifest, ())

    def test_denied_evidence_limitation_and_not_citable(self):
        def final(request):
            payload = _tool_payloads(request)[-1]
            self.assertEqual(payload["status"], "denied")
            return _response(_result())

        client = ScriptedClient(
            [
                _json_tool(
                    "get_file_content",
                    {"side": "new", "path": "binary.bin"},
                ),
                final,
            ]
        )
        report = self.engine(client).run(self.review_input(), model="qwen")
        self.assertEqual(report.status, ExecutionStatus.COMPLETED)
        self.assertEqual(len(report.source_manifest), 1)
        self.assertFalse(report.source_manifest[0].citable)
        self.assertTrue(report.source_limitations)
        self.assertTrue(report.coverage_limitations)
        markdown = render_markdown(report)
        self.assertIn("涵蓋限制", markdown)
        self.assertNotIn(report.source_limitations[0], markdown)

    def test_truncated_delivered_slice_citable_altered_rejected(self):
        policy = SourceToolsConfig(enabled=True, max_output_bytes=1024)

        def final(request):
            payload = _tool_payloads(request)[-1]
            self.assertEqual(payload["status"], "truncated")
            return _response(
                _result([_finding(_identity_from(request, "long.txt"))])
            )

        client = ScriptedClient(
            [
                _json_tool(
                    "get_file_content",
                    {
                        "side": "new",
                        "path": "long.txt",
                        "start_line": 1,
                        "end_line": 20,
                    },
                ),
                final,
            ]
        )
        report = self.engine(client, source_tools=policy).run(
            self.review_input(), model="qwen"
        )
        self.assertEqual(report.status, ExecutionStatus.COMPLETED)
        self.assertTrue(report.source_manifest[0].truncated)
        self.assertTrue(report.source_limitations)

        def altered(request):
            ref = _identity_from(request, "long.txt")
            ref["end_line"] = ref["end_line"] + 1
            return _response(_result([_finding(ref)]))

        client2 = ScriptedClient(
            [
                _json_tool(
                    "get_file_content",
                    {
                        "side": "new",
                        "path": "long.txt",
                        "start_line": 1,
                        "end_line": 20,
                    },
                ),
                altered,
            ]
        )
        report2 = self.engine(client2, source_tools=policy).run(
            self.review_input(), model="qwen"
        )
        self.assertNotEqual(report2.status, ExecutionStatus.COMPLETED)

    def test_undelivered_evidence_not_in_manifest(self):
        client = ScriptedClient(
            [
                _json_tool(
                    "get_file_content",
                    {
                        "side": "new",
                        "path": "src/helper.py",
                        "start_line": 1,
                        "end_line": 2,
                    },
                ),
                LLMTimeoutError("synthetic timeout"),
                LLMTimeoutError("synthetic timeout again"),
            ]
        )
        report = self.engine(client).run(self.review_input(), model="qwen")
        self.assertNotEqual(report.status, ExecutionStatus.COMPLETED)
        self.assertEqual(report.source_manifest, ())

    def test_ambiguous_diff_evidence_stays_file_only(self):
        # Source ref is exact, but the finding evidence itself is not
        # a verbatim added diff line, so no verified inline anchor is
        # derived from the related source citation.
        def final(request):
            finding = _finding(_identity_from(request))
            finding["evidence"] = "helper is called somehow"
            finding["line"] = 999
            return _response(_result([finding]))

        client = ScriptedClient(
            [
                _json_tool(
                    "get_file_content",
                    {
                        "side": "new",
                        "path": "src/helper.py",
                        "start_line": 1,
                        "end_line": 2,
                    },
                ),
                final,
            ]
        )
        report = self.engine(client).run(self.review_input(), model="qwen")
        self.assertEqual(report.status, ExecutionStatus.COMPLETED)
        markdown = render_markdown(report)
        self.assertIn("src/helper.py", markdown.replace("\\.", "."))
        self.assertNotIn("src/helper.py:1", markdown.replace("\\.", ".").split("位置")[1].split("\n")[0])


class RecoveryBudgetPublicationTests(SourceReviewFixture):
    def test_recovery_resets_evidence_and_publishes_once(self):
        publisher = RecordingPublisher()
        client = ScriptedClient(
            [
                _json_tool(
                    "get_file_content",
                    {
                        "side": "new",
                        "path": "src/helper.py",
                        "start_line": 1,
                        "end_line": 1,
                    },
                ),
                _response(
                    _result(
                        coverage="incomplete",
                        coverage_reason=(
                            "model_unable_to_review_all_supplied_diff"
                        ),
                    )
                ),
                _json_tool(
                    "get_file_content",
                    {
                        "side": "new",
                        "path": "src/helper.py",
                        "start_line": 2,
                        "end_line": 2,
                    },
                ),
                self.final_with_ref(),
            ]
        )
        report = self.engine(
            client,
            publisher=publisher,
            sha_provider=StaticShas(self.source_sha, self.target_sha),
        ).run(self.review_input(), model="qwen", publish=True)
        self.assertEqual(report.status, ExecutionStatus.COMPLETED)
        self.assertEqual(len(publisher.calls), 1)
        self.assertEqual(len(report.source_manifest), 1)
        self.assertEqual(report.source_manifest[0].start_line, 2)
        self.assertEqual(report.findings[0].source_refs[0].start_line, 2)

    def test_cumulative_tool_budget_across_mixed_calls(self):
        # Four tool calls are the cumulative cap; the fifth distinct
        # mixed skill/source call must fail incomplete, zero writes,
        # even though recovery is enabled.
        publisher = RecordingPublisher()
        client = ScriptedClient(
            [
                _json_tool("get_skill", {"skill_id": "notes"}),
                _json_tool(
                    "get_file_content",
                    {"side": "new", "path": "src/helper.py"},
                ),
                _json_tool(
                    "get_file_content",
                    {"side": "new", "path": "tests/test_app.py"},
                ),
                _json_tool(
                    "get_file_content",
                    {"side": "new", "path": "config/settings.txt"},
                ),
                _json_tool("list_files", {"side": "new", "prefix": "src"}),
            ]
        )
        report = self.engine(
            client,
            knowledge=self.provider(),
            publisher=publisher,
            sha_provider=StaticShas(self.source_sha, self.target_sha),
        ).run(self.review_input(), model="qwen", publish=True)
        self.assertEqual(report.status, ExecutionStatus.INCOMPLETE)
        self.assertEqual(publisher.calls, [])

    def test_stale_pr_zero_writes(self):
        publisher = RecordingPublisher()
        client = ScriptedClient(
            [
                _json_tool(
                    "get_file_content",
                    {
                        "side": "new",
                        "path": "src/helper.py",
                        "start_line": 1,
                        "end_line": 2,
                    },
                ),
                self.final_with_ref(),
            ]
        )
        report = self.engine(
            client,
            publisher=publisher,
            sha_provider=StaticShas("a" * 40, self.target_sha),
        ).run(self.review_input(), model="qwen", publish=True)
        self.assertNotEqual(report.status, ExecutionStatus.COMPLETED)
        self.assertEqual(publisher.calls, [])


class ConfigProfileTests(unittest.TestCase):
    def _config(self, review=None, profiles=None):
        raw = {"version": 1, "models": {"qwen": {"enabled": True}}}
        if review is not None:
            raw["review"] = review
        if profiles is not None:
            raw["profiles"] = profiles
        return parse_config(raw, source="synthetic")

    def test_defaults_enabled_and_redacted_summary(self):
        config = self._config()
        self.assertTrue(config.review.source_tools.enabled)
        self.assertFalse(config.review.source_tools.enabled_explicit)
        summary = config.redacted_summary()["review"]["source_tools"]
        self.assertTrue(summary["enabled"])
        self.assertEqual(summary["max_output_bytes"], 32768)

    def test_config_parse_and_invalid_values(self):
        config = self._config(
            {"source_tools": {"enabled": True, "max_output_bytes": 4096}}
        )
        self.assertTrue(config.review.source_tools.enabled)
        self.assertEqual(config.review.source_tools.max_output_bytes, 4096)
        for review in (
            {"source_tools": {"enabled": "yes"}},
            {"source_tools": {"unknown": 1}},
            {"source_tools": {"max_output_bytes": 10}},
            {"source_tools": {"default_list_limit": 300, "max_list_limit": 200}},
            {"source_tools": []},
        ):
            with self.assertRaises(ConfigError):
                self._config(review)

    def _profile_config(self, tmp, profile, review=None):
        root = Path(tmp)
        (root / "p.json").write_text(
            json.dumps(profile), encoding="utf-8"
        )
        return self._config(
            review=review,
            profiles={"root": tmp, "default": profile["id"]},
        )

    def test_profile_bool_and_object_override(self):
        with tempfile.TemporaryDirectory() as tmp:
            config = self._profile_config(
                tmp,
                {
                    "version": 1,
                    "id": "p",
                    "tool_protocol": "json",
                    "source_tools": True,
                },
                review={"source_tools": {"max_output_bytes": 4096}},
            )
            settings = resolve_review_settings(
                config, project="group/name", environ={}
            )
            self.assertTrue(settings.source_tools.enabled)
            self.assertEqual(settings.source_tools.max_output_bytes, 4096)
        with tempfile.TemporaryDirectory() as tmp:
            config = self._profile_config(
                tmp,
                {
                    "version": 1,
                    "id": "p",
                    "tool_protocol": "native",
                    "source_tools": {"enabled": False},
                },
                review={"source_tools": {"enabled": True}},
            )
            settings = resolve_review_settings(
                config, project="group/name", environ={}
            )
            self.assertFalse(settings.source_tools.enabled)

    def test_enabled_with_none_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            config = self._profile_config(
                tmp,
                {
                    "version": 1,
                    "id": "p",
                    "tool_protocol": "none",
                    "source_tools": True,
                },
            )
            with self.assertRaises(ProfileError):
                resolve_review_settings(
                    config, project="group/name", environ={}
                )
        config = self._config({"source_tools": {"enabled": True}})
        settings = resolve_review_settings(
            config, project="group/name", environ={}
        )
        self.assertIsNone(settings.tool_protocol)
        with self.assertRaises(ProfileError):
            resolve_tool_protocol(settings, None)

    def test_tool_protocol_defaults_to_capability_evidence(self):
        from oar.telemetry import CapabilityEvidence

        config = self._config()
        settings = resolve_review_settings(
            config, project="group/name", environ={}
        )
        self.assertIsNone(settings.tool_protocol)
        self.assertTrue(settings.source_tools.enabled)
        native = CapabilityEvidence(
            alias="qwen",
            native_tools="verified_supported",
            json_fallback="verified_supported",
            selected_protocol="native_tools",
        )
        self.assertEqual(default_tool_protocol(native), "native")
        self.assertEqual(resolve_tool_protocol(settings, native), "native")
        json_cap = CapabilityEvidence(
            alias="qwen",
            native_tools="verified_unsupported",
            json_fallback="verified_supported",
            selected_protocol="json_fallback",
        )
        self.assertEqual(resolve_tool_protocol(settings, json_cap), "json")
        # Default-on + no capability protocol: single-shot, no error.
        self.assertEqual(resolve_tool_protocol(settings, None), "none")
        inconsistent = CapabilityEvidence(
            alias="qwen",
            native_tools="unknown",
            selected_protocol="native_tools",
        )
        self.assertEqual(default_tool_protocol(inconsistent), "none")


class FeedbackPublisherTests(SourceReviewFixture):
    def test_legacy_id_unchanged_and_source_ref_binds_identity(self):
        base = Finding(
            "major", "src/app.py", 4, "message", "return helper(2)"
        )
        legacy = canonical_finding(base)
        self.assertNotIn("source_refs", legacy)
        digest = "sha256:" + hashlib.sha256(b"synthetic\n").hexdigest()
        ref = SourceRef(
            side="new",
            commit_sha=self.source_sha,
            path="src/helper.py",
            start_line=1,
            end_line=2,
            content_digest=digest,
        )
        with_ref = Finding(
            "major",
            "src/app.py",
            4,
            "message",
            "return helper(2)",
            (),
            "",
            (ref,),
        )
        self.assertIn("source_refs", canonical_finding(with_ref))
        self.assertNotEqual(
            public_finding_ids([base])[0],
            public_finding_ids([with_ref])[0],
        )

    def test_chinese_summary_renders_verified_ref_not_anchor(self):
        client = ScriptedClient(
            [
                _json_tool(
                    "get_file_content",
                    {
                        "side": "new",
                        "path": "src/helper.py",
                        "start_line": 1,
                        "end_line": 2,
                    },
                ),
                self.final_with_ref(),
            ]
        )
        report = self.engine(client).run(self.review_input(), model="qwen")
        markdown = render_markdown(report)
        self.assertIn("相關來源證據（已驗證）", markdown)
        self.assertIn("src/helper.py", markdown.replace("\\.", "."))
        self.assertNotIn("RAW_HELPER_MARKER", markdown)


if __name__ == "__main__":
    unittest.main()
