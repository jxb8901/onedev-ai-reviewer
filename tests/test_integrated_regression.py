"""Issue #50 integrated V0.2.0 regression and delivery identity.

Synthetic only. Live-CLI scenarios combine the merged V0.2.0 pieces:
trusted profile/instructions, skill catalog/manifest, explicit JSON and
native tool retrieval with configured capability evidence, supplied
rule-ID validation (including catalog-only rejection), knowledge
suggestions, Traditional Chinese presentation, debug telemetry on
stderr, dry-run zero writes, and summary-only inline fallback on
publish. ``python-style`` is catalog-only in the first request, so the
``syn-style`` citation in the final finding is valid only because the
tool result supplied that skill and its required reference. Delivery
identity checks keep VERSION, runtime, README, changelog, acceptance
index and the versioned guide in agreement.
"""

from __future__ import print_function

import hashlib
import io
import json
import os
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path

import oar
import oar.cli as cli_mod
from http_fakes import FakeResponse
from oar.cli import main
from test_live_review_e2e import (
    REPO_ROOT,
    _GitFixture,
    _have_git,
    _llm_opener,
    _llm_payload,
    _onedev_router,
    _review_json,
    _write_config,
)
from oar.live_review import LiveReviewAdapters


SKILL_ROOT = REPO_ROOT / "samples" / "skills"
SUMMARY = "合成摘要：已完成審查並提出一項知識建議。"
FINDING = {
    "id": "F1",
    "severity": "minor",
    "path": "app.py",
    "line": 1,
    "message": "問題：合成 Python 風格需要對齊。\n\n建議：使用清楚的描述性名稱。",
    "evidence": "print('feature')",
    "rule_ids": ["syn-style"],
}
SUGGESTION = {
    "id": "KS1",
    "action": "update",
    "target": "python-style",
    "related_findings": ["F1"],
    "title": "補充合成 Python 風格說明",
    "proposed_content": "在 python-style 技能中補充描述性命名範例。",
    "rationale": "對應發現項 F1 與已提供規則 syn-style。",
    "rule_ids": ["syn-style"],
}
# Protocol ``none`` never retrieves the catalog-only optional skill, so
# its single-shot fixture cites only the mandatory supplied rule.
MANDATORY_FINDING = dict(
    FINDING,
    message="問題：合成邊界需要明確說明。\n\n建議：對齊必要技能的邊界要求。",
    rule_ids=["syn-bounds"],
)
MANDATORY_SUGGESTION = dict(
    SUGGESTION,
    target="always-on",
    title="補充合成邊界說明",
    proposed_content="在必要技能中補充合成邊界範例。",
    rationale="對應發現項 F1 與已提供規則 syn-bounds。",
    rule_ids=["syn-bounds"],
)


def _skill_root_snapshot():
    """Paths, sizes, mtimes and digests for the whole skill root."""
    snapshot = {}
    for path in sorted(SKILL_ROOT.rglob("*"), key=lambda item: item.as_posix()):
        rel = path.relative_to(SKILL_ROOT).as_posix()
        if path.is_dir():
            snapshot[rel] = ("dir",)
        else:
            data = path.read_bytes()
            snapshot[rel] = (
                "file",
                len(data),
                path.stat().st_mtime_ns,
                hashlib.sha256(data).hexdigest(),
            )
    return snapshot


def _native_tool_payload():
    payload = _llm_payload("synthetic native tool turn")
    payload["choices"] = [
        {
            "message": {
                "role": "assistant",
                "content": None,
                "tool_calls": [
                    {
                        "id": "call-integrated-1",
                        "type": "function",
                        "function": {
                            "name": "get_skill",
                            "arguments": json.dumps(
                                {"skill_id": "python-style"}
                            ),
                        },
                    }
                ],
            },
            "finish_reason": "tool_calls",
        }
    ]
    return payload


class DeliveryIdentityTests(unittest.TestCase):
    def test_version_identity_agrees_everywhere(self):
        version = (REPO_ROOT / "VERSION").read_text(
            encoding="utf-8"
        ).strip()
        self.assertEqual(version, oar.__version__)
        readme = (REPO_ROOT / "README.md").read_text(encoding="utf-8")
        self.assertIn("`{0}`".format(version), readme)
        changelog = (REPO_ROOT / "CHANGELOG.md").read_text(
            encoding="utf-8"
        )
        self.assertIn("## [{0}]".format(version), changelog)
        guide_path = (
            REPO_ROOT / "docs" / "acceptance" / (version + ".md")
        )
        self.assertTrue(guide_path.is_file(), str(guide_path))
        guide = guide_path.read_text(encoding="utf-8")
        self.assertIn("Version: {0}".format(version), guide)
        self.assertIn("PENDING", guide)
        index = (REPO_ROOT / "docs" / "acceptance.md").read_text(
            encoding="utf-8"
        )
        self.assertIn("acceptance/{0}.md".format(version), index)
        # Synthetic samples for skills/profiles ship in the archive
        # allowlist (samples/); keep the referenced fixtures present.
        for rel in (
            "samples/skills/always-on/skill.json",
            "samples/skills/python-style/skill.json",
            "samples/profiles/java-service.json",
            "samples/acceptance/synthetic.patch",
        ):
            self.assertTrue((REPO_ROOT / rel).is_file(), rel)


@unittest.skipUnless(_have_git(), "git executable required")
class IntegratedLiveCliTests(unittest.TestCase):
    def setUp(self):
        self.fixture = _GitFixture()
        self._tmpdir = tempfile.TemporaryDirectory(prefix="oar-integrated-")
        self.config_path = Path(self._tmpdir.name) / "config.json"
        _write_config(self.config_path, inline_enabled=True)
        self._skill_root_before = _skill_root_snapshot()
        self._configure_protocol("json")
        self._old_env = dict(os.environ)
        os.environ["OAR_ONEDEV_URL"] = "https://onedev.example.invalid"
        os.environ["OAR_ONEDEV_USER"] = "oar-bot"
        os.environ["OAR_ONEDEV_TOKEN"] = "onedev-synthetic-token"
        os.environ["OAR_QWEN_API_KEY"] = "qwen-synthetic-secret"
        os.environ["OAR_DEEPSEEK_API_KEY"] = "deepseek-synthetic-secret"
        cli_mod._LIVE_ADAPTERS_FOR_TESTS = None

    def tearDown(self):
        cli_mod._LIVE_ADAPTERS_FOR_TESTS = None
        os.environ.clear()
        os.environ.update(self._old_env)
        self.fixture.cleanup()
        self._tmpdir.cleanup()

    def _configure_protocol(self, protocol):
        """Rewrite the profile/evidence fixture for one protocol.

        ``python-style`` is deliberately not an initially selected
        optional skill (``optional=[]``, ``match_optional=False``): it
        is catalog-only until a json/native tool result supplies it,
        and protocol ``none`` can never supply it. Evidence verifies
        only the selected protocol, so success cannot be a silent
        fallback to the other tool protocol; ``none`` has no evidence.
        """
        root = Path(self._tmpdir.name)
        profiles = root / "profiles"
        profiles.mkdir(exist_ok=True)
        (profiles / "integrated-instructions.md").write_text(
            "Integrated synthetic instruction: prefer explicit bounds.\n",
            encoding="utf-8",
        )
        (profiles / "integrated.json").write_text(
            json.dumps(
                {
                    "version": 1,
                    "id": "integrated",
                    "instructions_file": "integrated-instructions.md",
                    "focus": "Check explicit bounds.",
                    "tool_protocol": protocol,
                    # Pre-#88 integrated fixture: opt out of V0.3
                    # default-on source tools.
                    "source_tools": False,
                    "skills": {
                        "roots": [str(SKILL_ROOT)],
                        "mandatory": ["always-on"],
                        "optional": [],
                        "match_optional": False,
                    },
                }
            )
            + "\n",
            encoding="utf-8",
        )
        raw = json.loads(self.config_path.read_text(encoding="utf-8"))
        raw["profiles"] = {
            "root": str(profiles),
            "projects": {"group/name": "integrated"},
        }
        evidence_specs = {
            "json": ("json_fallback", "unknown", "verified_supported"),
            "native": ("native_tools", "verified_supported", "unknown"),
        }
        for alias in ("qwen", "deepseek"):
            if protocol == "none":
                raw["models"][alias].pop("capability_evidence", None)
                continue
            selected, native_tools, json_fallback = evidence_specs[protocol]
            evidence = root / (
                "{0}-{1}-capability.json".format(alias, protocol)
            )
            evidence.write_text(
                json.dumps(
                    {
                        "kind": "capability_probe",
                        "alias": alias,
                        "selected_protocol": selected,
                        "matrix": {
                            "short_completion": "verified_supported",
                            "native_tools": native_tools,
                            "json_fallback": json_fallback,
                            "reasoning_field": "present",
                            "reasoning_continuation": "unknown",
                            "reasoning_continuation_native": "unknown",
                            "reasoning_continuation_json": "unknown",
                            "usage": "verified_supported",
                        },
                    }
                ),
                encoding="utf-8",
            )
            raw["models"][alias]["capability_evidence"] = evidence.name
        self.config_path.write_text(json.dumps(raw), encoding="utf-8")

    def _run(
        self,
        alias,
        protocol="json",
        publish=False,
        retrieve=True,
        finding=None,
        suggestion=SUGGESTION,
    ):
        self._configure_protocol(protocol)
        comment_bodies = []
        code_posts = []

        def comment_handler(request, timeout=None):
            comment_bodies.append(
                json.loads(request.data.decode("utf-8"))
            )
            return FakeResponse(json.dumps(901).encode("utf-8"))

        def code_handler(request, timeout=None):
            code_posts.append(request)
            return FakeResponse(json.dumps(701).encode("utf-8"))

        router = _onedev_router(self.fixture)
        router.add("POST", "/pull-request-comments", comment_handler)
        router.add("POST", "/code-comments", code_handler)
        llm_calls = []

        def payload_factory(request):
            if retrieve and len(llm_calls) == 1:
                if protocol == "native":
                    return _native_tool_payload()
                if protocol == "json":
                    return _llm_payload(
                        json.dumps(
                            {
                                "name": "get_skill",
                                "arguments": {"skill_id": "python-style"},
                            }
                        )
                    )
                raise AssertionError("protocol none must not retrieve")
            return _llm_payload(
                _review_json(
                    summary=SUMMARY,
                    findings=[finding if finding is not None else FINDING],
                    knowledge_suggestions=(
                        [suggestion] if suggestion is not None else []
                    ),
                )
            )

        llm_opener, llm_calls = _llm_opener(payload_factory, llm_calls)
        upstream = self.fixture.upstream_url
        adapters = LiveReviewAdapters(
            onedev_opener=router.open,
            llm_opener=llm_opener,
            git_url_for_project=lambda project: upstream,
        )
        cli_mod._LIVE_ADAPTERS_FOR_TESTS = adapters
        args = [
            "review",
            "--project",
            "group/name",
            "--pr-number",
            "128",
            "--repo",
            str(self.fixture.repo),
            "--config",
            str(self.config_path),
            "--model",
            alias,
            "--debug",
        ]
        if publish:
            args.append("--publish")
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            code = main(args)
        # Suggestions are advisory only: no run (dry-run, publish or
        # rejected) may modify the trusted skill root.
        self.assertEqual(
            _skill_root_snapshot(),
            self._skill_root_before,
            "skill root must be unmodified",
        )
        return code, out.getvalue(), err.getvalue(), {
            "llm_calls": llm_calls,
            "comments": comment_bodies,
            "code_posts": code_posts,
        }

    # -- request / manifest assertion helpers -------------------------

    def _request_bodies(self, calls):
        return [
            json.loads(call.data.decode("utf-8"))
            for call in calls["llm_calls"]
        ]

    def _knowledge_by_name(self, body):
        for message in body.get("messages") or []:
            content = message.get("content")
            if message.get("role") != "user" or not isinstance(content, str):
                continue
            try:
                payload = json.loads(content)
            except ValueError:
                continue
            if isinstance(payload, dict) and "knowledge" in payload:
                return {
                    item["name"]: item["content"]
                    for item in payload["knowledge"]
                }
        self.fail("LLM request carries no knowledge payload")

    def _assert_catalog_only_first_request(self, body):
        """Catalog lists python-style/syn-style; only syn-bounds supplied."""
        serialized = json.dumps(body, ensure_ascii=False)
        self.assertIn("explicit bounds", serialized)
        knowledge = self._knowledge_by_name(body)
        self.assertEqual(
            set(knowledge),
            {
                "skills/catalog.json",
                "skill/always-on/SKILL.md",
                "rules/supplied.json",
            },
        )
        catalog = json.loads(knowledge["skills/catalog.json"])
        entries = {entry["id"]: entry for entry in catalog["skills"]}
        self.assertEqual(entries["python-style"]["rule_ids"], ["syn-style"])
        self.assertEqual(
            [
                (ref["id"], ref["required"])
                for ref in entries["python-style"]["references"]
            ],
            [("naming", True)],
        )
        # Catalog metadata is not supply: no skill/reference bodies.
        self.assertNotIn(
            "Prefer clear names", knowledge["skills/catalog.json"]
        )
        self.assertNotIn(
            "Use descriptive function names",
            knowledge["skills/catalog.json"],
        )
        supplied = json.loads(knowledge["rules/supplied.json"])
        self.assertEqual(supplied["citable_rule_ids"], ["syn-bounds"])
        self.assertEqual(
            [
                (
                    record["rule_id"],
                    record["skill_id"],
                    record["reference_id"],
                    record["path"],
                )
                for record in supplied["supplied"]
            ],
            [
                (
                    "syn-bounds",
                    "always-on",
                    "",
                    "skill/always-on/SKILL.md",
                )
            ],
        )
        always_bytes = (SKILL_ROOT / "always-on" / "SKILL.md").read_bytes()
        self.assertEqual(
            supplied["supplied"][0]["sha256"],
            hashlib.sha256(always_bytes).hexdigest(),
        )
        self.assertRegex(supplied["rule_digest"], r"^[0-9a-f]{64}$")
        return supplied

    def _assert_tool_result_second_request(self, body, protocol):
        """2nd request carries the python-style skill+reference result."""
        messages = body.get("messages") or []
        if protocol == "json":
            self.assertNotIn("tools", body)
            self.assertNotIn("tool_choice", body)
            assistant = [
                message
                for message in messages
                if message.get("role") == "assistant"
            ]
            self.assertEqual(len(assistant), 1)
            self.assertEqual(
                json.loads(assistant[0]["content"]),
                {
                    "name": "get_skill",
                    "arguments": {"skill_id": "python-style"},
                },
            )
            prefix = "Tool result for get_skill: "
            tool_messages = [
                message
                for message in messages
                if message.get("role") == "user"
                and isinstance(message.get("content"), str)
                and message["content"].startswith(prefix)
            ]
            self.assertEqual(len(tool_messages), 1)
            payload = json.loads(tool_messages[0]["content"][len(prefix):])
        else:
            self.assertEqual(protocol, "native")
            tool_names = sorted(
                tool["function"]["name"] for tool in body.get("tools") or []
            )
            self.assertEqual(tool_names, ["get_reference", "get_skill"])
            self.assertEqual(body.get("tool_choice"), "auto")
            assistant = [
                message
                for message in messages
                if message.get("role") == "assistant"
                and message.get("tool_calls")
            ]
            self.assertEqual(len(assistant), 1)
            native_calls = assistant[0]["tool_calls"]
            self.assertEqual(len(native_calls), 1)
            self.assertEqual(native_calls[0]["id"], "call-integrated-1")
            self.assertEqual(
                native_calls[0]["function"]["name"], "get_skill"
            )
            self.assertEqual(
                json.loads(native_calls[0]["function"]["arguments"]),
                {"skill_id": "python-style"},
            )
            tool_messages = [
                message
                for message in messages
                if message.get("role") == "tool"
            ]
            self.assertEqual(len(tool_messages), 1)
            self.assertEqual(
                tool_messages[0].get("tool_call_id"), "call-integrated-1"
            )
            # No silent fallback to the explicit-JSON tool shape.
            self.assertFalse(
                any(
                    isinstance(message.get("content"), str)
                    and message["content"].startswith(
                        "Tool result for get_skill: "
                    )
                    for message in messages
                )
            )
            payload = json.loads(tool_messages[0]["content"])

        skill_bytes = (SKILL_ROOT / "python-style" / "SKILL.md").read_bytes()
        ref_bytes = (
            SKILL_ROOT / "python-style" / "references" / "naming.md"
        ).read_bytes()
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["skill_id"], "python-style")
        self.assertEqual(payload["content"], skill_bytes.decode("utf-8"))
        self.assertIn("Prefer clear names", payload["content"])
        self.assertEqual(payload["bytes"], len(skill_bytes))
        self.assertEqual(
            payload["sha256"], hashlib.sha256(skill_bytes).hexdigest()
        )
        self.assertEqual(payload["rule_ids"], ["syn-style"])
        references = payload["required_references"]
        self.assertEqual(len(references), 1)
        self.assertEqual(references[0]["id"], "naming")
        self.assertEqual(
            references[0]["content"], ref_bytes.decode("utf-8")
        )
        self.assertIn(
            "Use descriptive function names", references[0]["content"]
        )
        self.assertEqual(references[0]["bytes"], len(ref_bytes))
        self.assertEqual(
            references[0]["sha256"],
            hashlib.sha256(ref_bytes).hexdigest(),
        )
        self.assertEqual(references[0]["rule_ids"], ["syn-style"])
        return payload

    def _assert_dry_run_zero_writes(self, out, err, calls):
        self.assertIn("published: false", out)
        self.assertIn("dry_run: true", err)
        self.assertEqual(calls["comments"], [])
        self.assertEqual(calls["code_posts"], [])

    # -- scenarios ----------------------------------------------------

    def test_both_aliases_integrated_dry_run_zero_writes(self):
        for alias in ("qwen", "deepseek"):
            with self.subTest(alias=alias):
                code, out, err, calls = self._run(alias, protocol="json")
                self.assertEqual(code, 0, err)
                bodies = self._request_bodies(calls)
                self.assertEqual(len(bodies), 2)
                self._assert_catalog_only_first_request(bodies[0])
                self.assertNotIn("tools", bodies[0])
                self._assert_tool_result_second_request(bodies[1], "json")
                self.assertIn("status: COMPLETED", out)
                self.assertIn("summary: " + SUMMARY, out)
                self.assertIn("finding_rules: syn-style", out)
                self.assertIn("knowledge_suggestions: 1", out)
                self.assertIn("python-style", out)
                self.assertIn(SUGGESTION["title"], out)
                # Profile, protocol, capability and telemetry are
                # stderr diagnostics; stdout stays the report.
                self.assertIn("review_profile: integrated", err)
                self.assertIn(
                    "review_usage: alias={0} protocol=json "
                    "calls=2 tools=1".format(alias),
                    err,
                )
                self.assertIn("native_tools=unknown", err)
                self.assertIn("json_fallback=verified_supported", err)
                self.assertIn("selected_protocol=json_fallback", err)
                self.assertNotIn("protocol=native", err)
                self.assertNotIn("protocol=none", err)
                self.assertNotIn("review_profile:", out)
                self.assertNotIn("qwen-synthetic-secret", out + err)
                self.assertNotIn("deepseek-synthetic-secret", out + err)
                # Supplied-manifest validation after retrieval: the
                # syn-style finding and suggestion both validate.
                self.assertIn("suggestion_rules: syn-style", out)
                self.assertIn("validation=ok", err)
                self._assert_dry_run_zero_writes(out, err, calls)

    def test_both_aliases_minimal_native_dry_run_zero_writes(self):
        for alias in ("qwen", "deepseek"):
            with self.subTest(alias=alias):
                code, out, err, calls = self._run(alias, protocol="native")
                self.assertEqual(code, 0, err)
                bodies = self._request_bodies(calls)
                self.assertEqual(len(bodies), 2)
                self._assert_catalog_only_first_request(bodies[0])
                self.assertIn("tools", bodies[0])
                self._assert_tool_result_second_request(bodies[1], "native")
                self.assertIn("status: COMPLETED", out)
                self.assertIn("finding_rules: syn-style", out)
                self.assertIn("knowledge_suggestions: 1", out)
                self.assertIn(SUGGESTION["title"], out)
                self.assertIn(
                    "review_usage: alias={0} protocol=native "
                    "calls=2 tools=1".format(alias),
                    err,
                )
                # Synthetic verified native evidence only: JSON fallback
                # is unverified, so this cannot be a silent fallback.
                self.assertIn("native_tools=verified_supported", err)
                self.assertIn("json_fallback=unknown", err)
                self.assertIn("selected_protocol=native_tools", err)
                self.assertNotIn("protocol=json", err)
                self.assertNotIn("protocol=none", err)
                self.assertIn("suggestion_rules: syn-style", out)
                self.assertIn("validation=ok", err)
                self._assert_dry_run_zero_writes(out, err, calls)

    def test_both_aliases_none_single_shot_dry_run_zero_writes(self):
        for alias in ("qwen", "deepseek"):
            with self.subTest(alias=alias):
                code, out, err, calls = self._run(
                    alias,
                    protocol="none",
                    retrieve=False,
                    finding=MANDATORY_FINDING,
                    suggestion=MANDATORY_SUGGESTION,
                )
                self.assertEqual(code, 0, err)
                bodies = self._request_bodies(calls)
                self.assertEqual(len(bodies), 1)
                self._assert_catalog_only_first_request(bodies[0])
                self.assertNotIn("tools", bodies[0])
                self.assertNotIn("tool_choice", bodies[0])
                serialized = json.dumps(bodies[0], ensure_ascii=False)
                self.assertIn("You have no tools", serialized)
                self.assertNotIn("get_skill", serialized)
                self.assertIn("status: COMPLETED", out)
                self.assertIn("finding_rules: syn-bounds", out)
                self.assertNotIn("finding_rules: syn-style", out)
                self.assertIn(
                    "review_usage: alias={0} protocol=none "
                    "calls=1 tools=0".format(alias),
                    err,
                )
                self.assertIn("selected_protocol=none", err)
                self.assertIn("source=absent", err)
                self.assertNotIn("protocol=json", err)
                self.assertNotIn("protocol=native", err)
                # Catalog-only python-style remains skipped/unsupplied.
                self.assertIn(
                    "knowledge_skipped="
                    "skill/python-style/SKILL.md:not_selected",
                    err,
                )
                self.assertIn("suggestion_rules: syn-bounds", out)
                self.assertIn("validation=ok", err)
                self._assert_dry_run_zero_writes(out, err, calls)

    def test_catalog_only_unsupplied_rule_rejected_without_writes(self):
        for alias in ("qwen", "deepseek"):
            with self.subTest(alias=alias):
                # Same syn-style finding as the retrieval scenarios,
                # but the model answers without retrieving python-style:
                # catalog metadata alone must not make syn-style citable.
                code, out, err, calls = self._run(
                    alias,
                    protocol="json",
                    publish=True,
                    retrieve=False,
                    suggestion=None,
                )
                self.assertNotEqual(code, 0, out + err)
                bodies = self._request_bodies(calls)
                self.assertEqual(len(bodies), 1)
                self._assert_catalog_only_first_request(bodies[0])
                self.assertIn("status: FAILED", out)
                self.assertIn("published: false", out)
                self.assertIn("findings: 0", out)
                self.assertIn("stage=validate", err)
                self.assertIn(
                    "review_usage: alias={0} protocol=json "
                    "calls=1 tools=0".format(alias),
                    err,
                )
                self.assertIn("validation=failed", err)
                self.assertIn(
                    "knowledge_skipped="
                    "skill/python-style/SKILL.md:not_selected",
                    err,
                )
                self.assertEqual(calls["comments"], [])
                self.assertEqual(calls["code_posts"], [])

    def test_publish_inline_unverified_falls_back_to_one_summary(self):
        code, out, err, calls = self._run("qwen", publish=True)
        self.assertEqual(code, 0, err)
        bodies = self._request_bodies(calls)
        self.assertEqual(len(bodies), 2)
        self._assert_catalog_only_first_request(bodies[0])
        self._assert_tool_result_second_request(bodies[1], "json")
        self.assertIn("published: true", out)
        self.assertIn("publication_outcome: summary_only", out)
        self.assertIn("finding_rules: syn-style", out)
        self.assertIn("suggestion_rules: syn-style", out)
        self.assertIn("validation=ok", err)
        self.assertEqual(len(calls["comments"]), 1)
        self.assertEqual(calls["code_posts"], [])
        content = calls["comments"][0]["content"]
        self.assertIn("AI 諮詢評審", content)
        self.assertIn("不是正式核准", content)
        self.assertIn(self.fixture.source, content)
        # Traditional Chinese summary, finding and knowledge suggestion
        # all reach the published summary comment.
        self.assertIn(SUMMARY, content)
        self.assertIn("問題：合成 Python 風格需要對齊。", content)
        self.assertIn("建議：使用清楚的描述性名稱。", content)
        # Identifiers are Markdown-escaped in the summary comment.
        unescaped = content.replace("\\-", "-")
        self.assertIn("syn-style", unescaped)
        self.assertIn("python-style", unescaped)
        self.assertIn(SUGGESTION["title"], content)
        self.assertIn(SUGGESTION["proposed_content"], content)
        self.assertIn(SUGGESTION["rationale"], unescaped)


if __name__ == "__main__":
    unittest.main()
