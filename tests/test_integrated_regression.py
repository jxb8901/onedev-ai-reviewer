"""Issue #50 integrated V0.2.0 regression and delivery identity.

Synthetic only. One live-CLI scenario combines the merged V0.2.0 pieces:
trusted profile/instructions, skill selection/manifest, explicit JSON tool
retrieval with configured capability evidence, rule-ID validation,
knowledge suggestions, Traditional Chinese presentation, debug telemetry
on stderr, dry-run zero writes, and summary-only inline fallback on
publish. Delivery identity checks keep VERSION, runtime, README,
changelog, acceptance index and the versioned guide in agreement.
"""

from __future__ import print_function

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


FINDING = {
    "id": "F1",
    "severity": "minor",
    "path": "app.py",
    "line": 1,
    "message": "問題：合成風格\n\n建議：對齊技能",
    "evidence": "print('feature')",
    "rule_ids": ["syn-bounds"],
}
SUGGESTION = {
    "id": "KS1",
    "action": "update",
    "target": "always-on",
    "related_findings": ["F1"],
    "title": "補充合成邊界說明",
    "proposed_content": "在必要技能中補充合成邊界範例。",
    "rationale": "對應發現項 F1 與規則 syn-bounds。",
    "rule_ids": ["syn-bounds"],
}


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
        self._add_profile_and_evidence()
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

    def _add_profile_and_evidence(self):
        root = Path(self._tmpdir.name)
        profiles = root / "profiles"
        profiles.mkdir()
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
                    "tool_protocol": "json",
                    "skills": {
                        "roots": [str(REPO_ROOT / "samples" / "skills")],
                        "mandatory": ["always-on"],
                        "optional": ["python-style"],
                        "match_optional": True,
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
        for alias in ("qwen", "deepseek"):
            evidence = root / (alias + "-capability.json")
            evidence.write_text(
                json.dumps(
                    {
                        "kind": "capability_probe",
                        "alias": alias,
                        "selected_protocol": "json_fallback",
                        "matrix": {
                            "short_completion": "verified_supported",
                            "native_tools": "unknown",
                            "json_fallback": "verified_supported",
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

    def _run(self, alias, publish=False):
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
            if len(llm_calls) == 1:
                # Mandatory skill + profile instruction are supplied
                # deterministically before any tool retrieval.
                body = request.data.decode("utf-8")
                self.assertIn("explicit bounds", body)
                self.assertIn("syn-bounds", body)
                return _llm_payload(
                    json.dumps(
                        {
                            "name": "get_skill",
                            "arguments": {"skill_id": "python-style"},
                        }
                    )
                )
            return _llm_payload(
                _review_json(
                    findings=[FINDING],
                    knowledge_suggestions=[SUGGESTION],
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
        return code, out.getvalue(), err.getvalue(), {
            "llm_calls": llm_calls,
            "comments": comment_bodies,
            "code_posts": code_posts,
        }

    def test_both_aliases_integrated_dry_run_zero_writes(self):
        for alias in ("qwen", "deepseek"):
            with self.subTest(alias=alias):
                code, out, err, calls = self._run(alias)
                self.assertEqual(code, 0, err)
                self.assertIn("status: COMPLETED", out)
                self.assertIn("published: false", out)
                self.assertIn("knowledge_suggestions: 1", out)
                self.assertIn("syn-bounds", out)
                # Profile, protocol, capability and telemetry are
                # stderr diagnostics; stdout stays the report.
                self.assertIn("review_profile: integrated", err)
                self.assertIn("protocol=json", err)
                self.assertIn("alias={0}".format(alias), err)
                self.assertIn("dry_run: true", err)
                self.assertNotIn("review_profile:", out)
                self.assertNotIn("qwen-synthetic-secret", out + err)
                self.assertNotIn("deepseek-synthetic-secret", out + err)
                # One tool retrieval + one final completion; no writes.
                self.assertEqual(len(calls["llm_calls"]), 2)
                self.assertEqual(calls["comments"], [])
                self.assertEqual(calls["code_posts"], [])

    def test_publish_inline_unverified_falls_back_to_one_summary(self):
        code, out, err, calls = self._run("qwen", publish=True)
        self.assertEqual(code, 0, err)
        self.assertIn("published: true", out)
        self.assertIn("publication_outcome: summary_only", out)
        self.assertEqual(len(calls["comments"]), 1)
        self.assertEqual(calls["code_posts"], [])
        content = calls["comments"][0]["content"]
        self.assertIn("AI 諮詢評審", content)
        self.assertIn("不是正式核准", content)
        self.assertIn(self.fixture.source, content)


if __name__ == "__main__":
    unittest.main()
