"""Issue #89 V0.3.0 integrated regression (0.3.0-rc1).

Synthetic only. Combines the merged dev1-dev5 pieces end to end:
delivery identity with historical guides preserved, CLI source+skill
retrieval with delivered-evidence citation, dry-run zero writes,
single authorized publication with feedback registration, repeated
run / multi-model identity, feedback import authorization and sync
fail-closed, default-on feedback store beside the config across
relative/cwd/absolute config-path expressions, default-on dry-run
creating/migrating no DB, stale and partial/invalid zero writes,
cumulative
recovery/tool budgets, offline install/upgrade/downgrade/uninstall
lifecycle, and SQLite migration/backup/restore/rollback. No live
OneDev, API or gateway behaviour is claimed.
"""

from __future__ import print_function

import hashlib
import io
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import tarfile
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path

import oar
import oar.cli as cli_mod
from http_fakes import FakeResponse
from oar.cli import main
from oar.diagnostics import ExecutionStatus
from oar.feedback_store import SCHEMA_VERSION, FeedbackStore, FeedbackStoreError
from oar.live_review import LiveReviewAdapters
from test_feedback_store import make_record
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
from test_source_review import (
    RecordingPublisher,
    ScriptedClient,
    SourceReviewFixture,
    StaticShas,
    _json_tool,
    _response,
    _result,
)

SKILL_ROOT = REPO_ROOT / "samples" / "skills"
SUMMARY = "合成摘要：整合回歸已完成審查。"


def _sha256(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


class DeliveryIdentityTests(unittest.TestCase):
    def test_rc1_identity_and_historical_guides_preserved(self):
        version = (REPO_ROOT / "VERSION").read_text(encoding="utf-8").strip()
        self.assertEqual(version, "0.3.0-rc1")
        self.assertEqual(version, oar.__version__)
        readme = (REPO_ROOT / "README.md").read_text(encoding="utf-8")
        self.assertIn("`0.3.0-rc1`", readme)
        self.assertIn("#90 human acceptance pending", readme)
        changelog = (REPO_ROOT / "CHANGELOG.md").read_text(encoding="utf-8")
        for prior in (
            "0.3.0.dev1", "0.3.0.dev2", "0.3.0.dev3",
            "0.3.0.dev4", "0.3.0.dev5", "0.3.0.dev6", "0.3.0-rc1",
            "0.2.0-rc1", "0.2.0-rc2",
        ):
            self.assertIn("## [{0}]".format(prior), changelog)
        guide_path = REPO_ROOT / "docs" / "acceptance" / "0.3.0-rc1.md"
        guide = guide_path.read_text(encoding="utf-8")
        # Exact fields the strict --acceptance builder requires.
        self.assertTrue(
            guide.startswith("# OAR 0.3.0-rc1 Manual Acceptance\n")
        )
        self.assertIn("Version: 0.3.0-rc1", guide)
        self.assertIn("## Acceptance checklist", guide)
        self.assertIn("## Sign-off", guide)
        self.assertIn("| ID |", guide)
        self.assertIn("| PENDING |", guide)
        self.assertNotIn("| PASS |", guide)
        # Cumulative matrix dev1-dev6; RC1 does not authorize GA.
        for delta in ("dev1", "dev2", "dev3", "dev4", "dev5", "dev6"):
            self.assertIn("0.3.0." + delta, guide)
        self.assertIn("cumulative", guide.lower())
        self.assertIn("not formal 0.3.0", guide)
        # Reconciled onto final dev5: default-on wording, with the
        # degrade-vs-explicit-fail-closed distinction, and no stale
        # opt-in/default-off description of source tools/feedback.
        self.assertIn("enabled by default", guide)
        self.assertIn("degrade to", guide)
        self.assertIn("fail closed", guide)
        self.assertIn("conf/config.json", guide)
        self.assertNotIn("disabled by default", guide)
        self.assertNotIn("trusted opt-in", guide)
        self.assertIn("#90", guide)
        self.assertIn("does not authorize GA", guide)
        # Historical guides remain present and unreset.
        for prior in (
            "0.3.0.dev1", "0.3.0.dev2", "0.3.0.dev3",
            "0.3.0.dev4", "0.3.0.dev5", "0.3.0.dev6",
            "0.2.0.dev12", "0.2.0-rc1", "0.2.0-rc2",
        ):
            path = REPO_ROOT / "docs" / "acceptance" / (prior + ".md")
            self.assertTrue(path.is_file(), str(path))
            self.assertIn(
                "Version: {0}".format(prior),
                path.read_text(encoding="utf-8"),
            )
        index = (REPO_ROOT / "docs" / "acceptance.md").read_text(
            encoding="utf-8"
        )
        self.assertIn("acceptance/0.3.0-rc1.md", index)
        self.assertIn("acceptance/0.3.0.dev6.md", index)
        self.assertIn("acceptance/0.3.0.dev5.md", index)


@unittest.skipUnless(_have_git(), "git executable required")
class IntegratedCliTests(unittest.TestCase):
    """One synthetic PR through review, publication and feedback."""

    def setUp(self):
        self.fixture = _GitFixture()
        self._tmpdir = tempfile.TemporaryDirectory(prefix="oar-v030-")
        self.addCleanup(self._tmpdir.cleanup)
        self.addCleanup(self.fixture.cleanup)
        root = Path(self._tmpdir.name)
        self.config_path = root / "config.json"
        _write_config(self.config_path)
        self.store_path = root / "data" / "feedback.sqlite3"
        self._configure(root)
        self.comments = []
        self._old_env = dict(os.environ)
        self.addCleanup(self._restore_env)
        os.environ["OAR_ONEDEV_URL"] = "https://onedev.example.invalid"
        os.environ["OAR_ONEDEV_USER"] = "oar-bot"
        os.environ["OAR_ONEDEV_TOKEN"] = "onedev-synthetic-token"
        os.environ["OAR_QWEN_API_KEY"] = "qwen-synthetic-secret"
        os.environ["OAR_DEEPSEEK_API_KEY"] = "deepseek-synthetic-secret"
        cli_mod._LIVE_ADAPTERS_FOR_TESTS = None
        self.addCleanup(setattr, cli_mod, "_LIVE_ADAPTERS_FOR_TESTS", None)

    def _restore_env(self):
        os.environ.clear()
        os.environ.update(self._old_env)

    def _configure(self, root):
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
                    "tool_protocol": "json",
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
        raw["review"] = {
            "recovery": {"enabled": True, "max_retries": 1},
            "source_tools": {"enabled": True},
        }
        raw["feedback"] = {
            "enabled": True,
            "store_path": str(self.store_path),
            "allowlist": {"group/name": [11]},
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

    def _identity_from_body(self, body):
        for message in body.get("messages") or []:
            content = message.get("content")
            if not isinstance(content, str):
                continue
            prefix = "Tool result for get_file_content: "
            if content.startswith(prefix):
                payload = json.loads(content[len(prefix):])
                identity = payload["identity"]
                return {
                    "side": identity["side"],
                    "commit_sha": identity["commit_sha"],
                    "path": identity["path"],
                    "start_line": identity["start_line"],
                    "end_line": identity["end_line"],
                    "content_digest": identity["content_digest"],
                }
        self.fail("delivered source identity not in final request")

    def _run_review(self, alias, publish=False, invented=False,
                    advance_during=False, config_arg=None, cwd=None):
        router = _onedev_router(self.fixture)

        def comment_handler(request, timeout=None):
            self.comments.append(
                json.loads(request.data.decode("utf-8"))
            )
            return FakeResponse(
                json.dumps(900 + len(self.comments)).encode("utf-8")
            )

        router.add("POST", "/pull-request-comments", comment_handler)
        calls = []

        def factory(request):
            body = json.loads(request.data.decode("utf-8"))
            if advance_during and len(calls) == 1:
                # Tip moves after identity/diff resolution, before
                # publication: the freshness recheck must refuse.
                self.fixture.advance_upstream_branch(
                    "feature", "moved.py", "print('moved')\n"
                )
            if len(calls) == 1:
                return _llm_payload(
                    json.dumps(
                        {
                            "name": "get_skill",
                            "arguments": {"skill_id": "python-style"},
                        }
                    )
                )
            if len(calls) == 2:
                return _llm_payload(
                    json.dumps(
                        {
                            "name": "get_file_content",
                            "arguments": {
                                "side": "new",
                                "path": "app.py",
                                "start_line": 1,
                                "end_line": 1,
                            },
                        }
                    )
                )
            ref = self._identity_from_body(body)
            if invented:
                ref = dict(ref, content_digest="0" * 64)
            finding = {
                "id": "F1",
                "severity": "minor",
                "path": "app.py",
                "line": 1,
                "message": "問題：合成風格需要對齊。\n\n建議：使用清楚名稱。",
                "evidence": "print('feature')",
                "rule_ids": ["syn-style"],
                "source_refs": [ref],
            }
            return _llm_payload(
                _review_json(summary=SUMMARY, findings=[finding])
            )

        llm_opener, calls = _llm_opener(factory, calls)
        upstream = self.fixture.upstream_url
        cli_mod._LIVE_ADAPTERS_FOR_TESTS = LiveReviewAdapters(
            onedev_opener=router.open,
            llm_opener=llm_opener,
            git_url_for_project=lambda project: upstream,
        )
        args = [
            "review", "--project", "group/name", "--pr-number", "128",
            "--repo", str(self.fixture.repo),
            "--config", config_arg or str(self.config_path),
            "--model", alias,
        ]
        if publish:
            args.append("--publish")
        code, out, err = self._run_cli(args, cwd=cwd)
        return code, out, err, calls

    def _store_rows(self):
        conn = sqlite3.connect(str(self.store_path))
        try:
            runs = conn.execute(
                "SELECT run_id, binding_json FROM review_runs"
            ).fetchall()
            findings = conn.execute(
                "SELECT run_id, finding_id FROM findings"
            ).fetchall()
        finally:
            conn.close()
        by_model = {}
        for run_id, binding_json in runs:
            binding = json.loads(binding_json)
            model = (
                binding.get("requested_model")
                or binding.get("model")
                or binding.get("model_alias")
                or ""
            )
            by_model.setdefault(model, []).append(run_id)
        return runs, findings, by_model

    def _run_cli(self, args, cwd=None):
        out, err = io.StringIO(), io.StringIO()
        old_cwd = os.getcwd()
        if cwd is not None:
            os.chdir(str(cwd))
        try:
            with redirect_stdout(out), redirect_stderr(err):
                code = main(args)
        finally:
            if cwd is not None:
                os.chdir(old_cwd)
        return code, out.getvalue(), err.getvalue()

    def _default_on_raw(self):
        # Final-dev5 defaults: no source_tools/feedback enablement
        # and no store_path at all.  Only the feedback allowlist is
        # configured (authorization is not defaulted).  Capability
        # evidence becomes absolute so the config file itself can
        # live under conf/ while profiles/evidence stay put.
        root = Path(self._tmpdir.name)
        raw = json.loads(self.config_path.read_text(encoding="utf-8"))
        raw["review"] = {"recovery": {"enabled": True, "max_retries": 1}}
        raw["feedback"] = {"allowlist": {"group/name": [11]}}
        for alias in ("qwen", "deepseek"):
            raw["models"][alias]["capability_evidence"] = str(
                root / (alias + "-capability.json")
            )
        return raw

    def test_integrated_cli_publication_feedback_and_failures(self):
        # Dry-run: source+skill retrieval, zero writes, no store.
        code, out, err, calls = self._run_review("qwen")
        self.assertEqual(code, 0, err)
        self.assertEqual(len(calls), 3)
        self.assertIn("status: COMPLETED", out)
        self.assertIn("published: false", out)
        self.assertIn("finding_rules: syn-style", out)
        self.assertIn("source_evidence:", out)
        self.assertIn("finding_source_ref:", out)
        self.assertIn(self.fixture.source, out)
        self.assertEqual(self.comments, [])
        self.assertFalse(self.store_path.exists())

        # Single authorized publication + automatic registration.
        code, out, err, calls = self._run_review("qwen", publish=True)
        self.assertEqual(code, 0, err)
        self.assertIn("published: true", out)
        self.assertEqual(len(self.comments), 1)
        self.assertIn(SUMMARY, self.comments[0]["content"])
        runs, findings, by_model = self._store_rows()
        self.assertEqual(len(runs), 1)
        self.assertEqual(len(findings), 1)
        qwen_run = runs[0][0]
        qwen_finding = findings[0][1]

        # Multi-model: distinct run identity for the second alias.
        code, out, err, calls = self._run_review("deepseek", publish=True)
        self.assertEqual(code, 0, err)
        self.assertEqual(len(self.comments), 2)
        runs, findings, by_model = self._store_rows()
        self.assertEqual(len(runs), 2)
        self.assertEqual(len({row[0] for row in runs}), 2)
        self.assertEqual(len(findings), 2)

        # Repeated same-model run (#80 contract): a fresh run ID
        # (per-run nonce digest; repeat reviews never collide) with
        # the same canonical finding ID, one comment for this run.
        code, out, err, calls = self._run_review("qwen", publish=True)
        self.assertEqual(code, 0, err)
        self.assertEqual(len(self.comments), 3)
        runs, findings, by_model = self._store_rows()
        self.assertEqual(len(runs), 3)
        self.assertEqual(len({row[0] for row in runs}), 3)
        self.assertIn(qwen_run, {row[0] for row in runs})
        self.assertEqual({row[1] for row in findings}, {qwen_finding})

        # Feedback import authorization: allowlisted accepted,
        # non-allowlisted rejected; stats counts-only.
        import_path = Path(self._tmpdir.name) / "import.json"
        records = []
        for author, comment_id in ((11, 1), (99, 2)):
            records.append(
                {
                    "type": "feedback",
                    "server": "https://onedev.example.invalid",
                    "project": "group/name",
                    "pr_number": 128,
                    "author_id": author,
                    "comment_id": comment_id,
                    "content": "/oar-feedback {0} {1} confirmed".format(
                        qwen_run, qwen_finding
                    ),
                }
            )
        import_path.write_text(
            json.dumps(
                {"schema": "oar.feedback_import.v1", "records": records}
            ),
            encoding="utf-8",
        )
        code, out, err = self._run_cli(
            [
                "feedback", "import", "--config", str(self.config_path),
                "--input", str(import_path),
                "--attested-by", "operator-a",
            ]
        )
        self.assertEqual(code, 0, err)
        self.assertIn("accepted=1", out)
        self.assertIn("rejected_unauthorized=1", out)
        code, out, err = self._run_cli(
            ["feedback", "stats", "--config", str(self.config_path)]
        )
        self.assertEqual(code, 0, err)
        stats = json.loads(out)
        self.assertEqual(stats["schema_version"], SCHEMA_VERSION)
        self.assertEqual(stats["review_runs"], 3)
        self.assertNotIn("confirmed", out.replace('"confirmed"', ""))

        # Sync without a verified contract fails closed (exit 2).
        code, out, err = self._run_cli(
            [
                "feedback", "sync", "--config", str(self.config_path),
                "--project", "group/name", "--pr-number", "128",
            ]
        )
        self.assertEqual(code, 2)
        self.assertIn("unverified_contract", err)

        # Partial/invalid result: invented source citation, zero
        # writes and no new registration.
        code, out, err, calls = self._run_review(
            "qwen", publish=True, invented=True
        )
        self.assertNotEqual(code, 0, out + err)
        self.assertIn("published: false", out)
        self.assertEqual(len(self.comments), 3)
        runs, findings, by_model = self._store_rows()
        self.assertEqual(len(runs), 3)

        # Stale PR: upstream moves during the review, after the
        # verified identity was resolved.
        code, out, err, calls = self._run_review(
            "qwen", publish=True, advance_during=True
        )
        self.assertNotEqual(code, 0, out + err)
        self.assertIn("published: false", out)
        self.assertEqual(len(self.comments), 3)
        runs, findings, by_model = self._store_rows()
        self.assertEqual(len(runs), 3)

    def test_default_on_config_path_expressions_share_registration(self):
        # Regression (#102 review): the integrated scenario used an
        # explicit absolute store_path, so it could not catch the
        # default store double-joining for --config conf/config.json
        # or drifting for a bare cwd config.json.  Publish once via
        # the relative expression with source tools and feedback
        # left at their V0.3 defaults (enabled, no store_path), then
        # read the same registration back through every expression.
        root = Path(self._tmpdir.name)
        conf = root / "conf"
        conf.mkdir()
        (conf / "config.json").write_text(
            json.dumps(self._default_on_raw()), encoding="utf-8"
        )
        code, out, err, calls = self._run_review(
            "qwen", publish=True,
            config_arg="conf/config.json", cwd=root,
        )
        self.assertEqual(code, 0, err)
        self.assertIn("published: true", out)
        self.assertIn("feedback_registration: registered", out)
        # Default-on source tools really retrieved evidence.
        self.assertIn("source_evidence:", out)
        self.assertEqual(len(self.comments), 1)
        store = conf / "feedback.sqlite3"
        self.assertTrue(store.is_file())
        self.assertFalse((conf / "conf").exists())
        self.assertFalse((root / "feedback.sqlite3").exists())
        conn = sqlite3.connect(str(store))
        try:
            runs = conn.execute(
                "SELECT run_id FROM review_runs"
            ).fetchall()
            findings = conn.execute(
                "SELECT run_id, finding_id FROM findings"
            ).fetchall()
        finally:
            conn.close()
        self.assertEqual(len(runs), 1)
        self.assertEqual(len(findings), 1)
        self.assertEqual(findings[0][0], runs[0][0])

        expressions = (
            (root, "conf/config.json"),
            (conf, "config.json"),
            (root, str(conf / "config.json")),
        )
        for cwd, config_arg in expressions:
            code, out, err = self._run_cli(
                ["feedback", "stats", "--config", config_arg], cwd=cwd
            )
            self.assertEqual(code, 0, err)
            stats = json.loads(out)
            self.assertEqual(stats["review_runs"], 1, config_arg)
            self.assertEqual(stats["findings"], 1, config_arg)
        # Still exactly one store: no expression created another.
        self.assertFalse((conf / "conf").exists())
        self.assertFalse((root / "feedback.sqlite3").exists())

        # Cross-expression identity: feedback imported through the
        # bare cwd expression attaches to the run registered via
        # the relative expression and is visible via the absolute.
        import_path = root / "import-default-on.json"
        import_path.write_text(
            json.dumps(
                {
                    "schema": "oar.feedback_import.v1",
                    "records": [
                        {
                            "type": "feedback",
                            "server": "https://onedev.example.invalid",
                            "project": "group/name",
                            "pr_number": 128,
                            "author_id": 11,
                            "comment_id": 7,
                            "content": "/oar-feedback {0} {1} confirmed".format(
                                runs[0][0], findings[0][1]
                            ),
                        }
                    ],
                }
            ),
            encoding="utf-8",
        )
        code, out, err = self._run_cli(
            [
                "feedback", "import", "--config", "config.json",
                "--input", str(import_path),
                "--attested-by", "operator-a",
            ],
            cwd=conf,
        )
        self.assertEqual(code, 0, err)
        self.assertIn("accepted=1", out)
        code, out, err = self._run_cli(
            [
                "feedback", "stats",
                "--config", str(conf / "config.json"),
            ],
            cwd=root,
        )
        self.assertEqual(code, 0, err)
        stats = json.loads(out)
        self.assertEqual(stats["review_runs"], 1)
        self.assertEqual(stats["feedback_events"], 1)

    def test_default_on_dry_run_creates_and_migrates_no_db(self):
        # Default-on feedback (no feedback section enablement, no
        # store_path): a dry-run must not open the store beside the
        # config -- neither creating it nor migrating an existing
        # old-schema file.
        root = Path(self._tmpdir.name)
        self.config_path.write_text(
            json.dumps(self._default_on_raw()), encoding="utf-8"
        )
        store = root / "feedback.sqlite3"
        code, out, err, calls = self._run_review("qwen")
        self.assertEqual(code, 0, err)
        self.assertIn("published: false", out)
        self.assertIn(
            "feedback_registration: skipped:not-published", out
        )
        self.assertIn("source_evidence:", out)
        self.assertEqual(self.comments, [])
        self.assertFalse(store.exists())
        self.assertFalse(Path(str(store) + "-wal").exists())
        self.assertFalse(Path(str(store) + "-shm").exists())

        conn = sqlite3.connect(str(store))
        try:
            conn.execute("CREATE TABLE legacy_marker (value TEXT)")
            conn.execute("INSERT INTO legacy_marker VALUES ('v1')")
            conn.execute("PRAGMA user_version=1")
            conn.commit()
        finally:
            conn.close()
        before = store.read_bytes()
        siblings_before = sorted(
            entry.name for entry in root.iterdir()
        )
        code, out, err, calls = self._run_review("qwen")
        self.assertEqual(code, 0, err)
        self.assertIn("published: false", out)
        self.assertIn(
            "feedback_registration: skipped:not-published", out
        )
        self.assertEqual(self.comments, [])
        self.assertEqual(store.read_bytes(), before)
        self.assertEqual(
            sorted(entry.name for entry in root.iterdir()),
            siblings_before,
        )
        conn = sqlite3.connect(str(store))
        try:
            version = conn.execute(
                "PRAGMA user_version"
            ).fetchone()[0]
        finally:
            conn.close()
        self.assertEqual(version, 1)


class CumulativeRecoveryBudgetTests(SourceReviewFixture):
    def test_tool_budget_not_refreshed_by_recovery(self):
        # Three mixed tool calls, eligible incomplete result, then
        # recovery: the 4th cumulative call is allowed, the 5th
        # exceeds the shared cap -> INCOMPLETE, zero writes. A
        # per-attempt budget reset would wrongly allow both.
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
                    {"side": "new", "path": "config/settings.txt"},
                ),
                _json_tool(
                    "list_files", {"side": "new", "prefix": "src"}
                ),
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


class SqliteMigrationBackupTests(unittest.TestCase):
    def setUp(self):
        self._tmpdir = tempfile.TemporaryDirectory(prefix="oar-v030-sql-")
        self.addCleanup(self._tmpdir.cleanup)
        self.root = Path(self._tmpdir.name)

    def _write_v1_store(self, path):
        record = make_record()
        conn = sqlite3.connect(str(path))
        try:
            conn.executescript(
                """
                CREATE TABLE review_runs (
                    run_id TEXT PRIMARY KEY, server TEXT NOT NULL,
                    project TEXT NOT NULL, pr_number INTEGER NOT NULL,
                    binding_json TEXT NOT NULL, binding_digest TEXT NOT NULL,
                    publication_outcome TEXT NOT NULL DEFAULT '',
                    publication_marker TEXT NOT NULL DEFAULT '',
                    publish_receipt_id TEXT NOT NULL DEFAULT '',
                    registered_at TEXT NOT NULL,
                    registration_source TEXT NOT NULL);
                CREATE TABLE findings (
                    run_id TEXT NOT NULL, finding_id TEXT NOT NULL,
                    canonical_json TEXT NOT NULL, digest TEXT NOT NULL,
                    PRIMARY KEY (run_id, finding_id));
                CREATE TABLE feedback_events (
                    event_id TEXT PRIMARY KEY, source TEXT NOT NULL,
                    comment_id TEXT NOT NULL, revision_digest TEXT NOT NULL,
                    run_id TEXT NOT NULL, finding_id TEXT NOT NULL DEFAULT '',
                    kind TEXT NOT NULL, severity TEXT NOT NULL DEFAULT '',
                    reason TEXT NOT NULL DEFAULT '',
                    path TEXT NOT NULL DEFAULT '', line INTEGER,
                    evidence TEXT NOT NULL DEFAULT '',
                    author_id TEXT NOT NULL,
                    created_at TEXT NOT NULL DEFAULT '',
                    collected_at TEXT NOT NULL,
                    content_digest TEXT NOT NULL,
                    canonical_json TEXT NOT NULL,
                    UNIQUE (source, comment_id, revision_digest));
                CREATE TABLE missed_findings (
                    event_id TEXT PRIMARY KEY, run_id TEXT NOT NULL,
                    author_id TEXT NOT NULL, path TEXT NOT NULL,
                    line INTEGER, evidence TEXT NOT NULL,
                    reason TEXT NOT NULL, content_digest TEXT NOT NULL,
                    UNIQUE (run_id, author_id, content_digest));
                CREATE TABLE source_references (
                    event_id TEXT PRIMARY KEY, server TEXT NOT NULL,
                    project TEXT NOT NULL, pr_number INTEGER NOT NULL,
                    internal_request_id TEXT NOT NULL DEFAULT '',
                    comment_id TEXT NOT NULL);
                CREATE TABLE event_supersessions (
                    old_event_id TEXT NOT NULL,
                    new_event_id TEXT NOT NULL DEFAULT '',
                    reason TEXT NOT NULL, observed_at TEXT NOT NULL,
                    PRIMARY KEY (old_event_id, reason));
                PRAGMA user_version=1;
                """
            )
            conn.execute(
                "INSERT INTO review_runs VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                (
                    record.run_id, "https://onedev.example.invalid",
                    "group/name", 7, record.binding_json, "d" * 64,
                    "summary_only", "marker-1", "42",
                    "2026-12-25T00:00:00Z", "live-review",
                ),
            )
            finding = record.findings[0]
            conn.execute(
                "INSERT INTO findings VALUES(?,?,?,?)",
                (
                    record.run_id, finding.finding_id,
                    finding.canonical_json, finding.digest,
                ),
            )
            conn.commit()
        finally:
            conn.close()
        return record

    def _user_version(self, path):
        conn = sqlite3.connect(str(path))
        try:
            return int(conn.execute("PRAGMA user_version").fetchone()[0])
        finally:
            conn.close()

    def test_v1_backup_migrate_restore_remigrate(self):
        path = self.root / "feedback.sqlite3"
        record = self._write_v1_store(path)
        backup = self.root / "feedback.sqlite3.bak"
        shutil.copy2(str(path), str(backup))
        with FeedbackStore(path) as store:
            stats = store.stats()
            self.assertEqual(stats["schema_version"], SCHEMA_VERSION)
            self.assertEqual(stats["review_runs"], 1)
            self.assertIsNotNone(store.get_run(record.run_id))
        self.assertEqual(self._user_version(path), SCHEMA_VERSION)
        # Rollback = restore retained pre-migration backup.
        for sidecar in ("-wal", "-shm"):
            candidate = Path(str(path) + sidecar)
            if candidate.exists():
                candidate.unlink()
        shutil.copy2(str(backup), str(path))
        self.assertEqual(self._user_version(path), 1)
        with FeedbackStore(path) as store:
            self.assertEqual(store.stats()["review_runs"], 1)
            self.assertEqual(store.stats()["schema_version"], SCHEMA_VERSION)

    def test_v2_backup_restore_and_future_schema_refusal(self):
        path = self.root / "feedback.sqlite3"
        record = make_record()
        with FeedbackStore(path) as store:
            self.assertTrue(store.register_run(record))
            before = store.stats()
        backup = self.root / "feedback.sqlite3.bak"
        shutil.copy2(str(path), str(backup))
        # Mutate, then restore: counts return to the backup state.
        other = make_record()
        with FeedbackStore(path) as store:
            self.assertFalse(store.register_run(other))
        path.unlink()
        for sidecar in ("-wal", "-shm"):
            candidate = Path(str(path) + sidecar)
            if candidate.exists():
                candidate.unlink()
        shutil.copy2(str(backup), str(path))
        with FeedbackStore(path) as store:
            after = store.stats()
            self.assertEqual(after["review_runs"], before["review_runs"])
            self.assertEqual(after["findings"], before["findings"])
        # Newer-than-supported schema: refused, file byte-identical.
        future = self.root / "future.sqlite3"
        shutil.copy2(str(backup), str(future))
        conn = sqlite3.connect(str(future))
        conn.execute(
            "PRAGMA user_version={0}".format(SCHEMA_VERSION + 1)
        )
        conn.commit()
        conn.close()
        digest_before = _sha256(future)
        with self.assertRaises(FeedbackStoreError) as ctx:
            FeedbackStore(future)
        self.assertEqual(ctx.exception.code, "schema_unsupported")
        self.assertEqual(_sha256(future), digest_before)


@unittest.skipUnless(
    _have_git() and (REPO_ROOT / ".git").exists(),
    "git checkout required for package builder",
)
class OfflineLifecycleTests(unittest.TestCase):
    def _build(self, root, token):
        dist = root / ("dist-" + token)
        env = dict(os.environ)
        env.pop("SOURCE_COMMIT", None)
        env.pop("OAR_PACKAGE_ALLOW_DIRTY", None)
        completed = subprocess.run(
            [
                sys.executable,
                str(REPO_ROOT / "packaging" / "build_offline_tarball.py"),
                "--version", token, "--dist-dir", str(dist),
            ],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            universal_newlines=True, cwd=str(REPO_ROOT), env=env,
            timeout=120, check=False,
        )
        self.assertEqual(
            completed.returncode, 0, completed.stdout + completed.stderr
        )
        archive = dist / "oar-{0}-linux.tar.gz".format(token)
        checksum = Path(str(archive) + ".sha256").read_text(
            encoding="utf-8"
        ).split()[0]
        self.assertEqual(checksum, _sha256(archive))
        extracted = root / ("extracted-" + token)
        extracted.mkdir()
        with tarfile.open(str(archive), "r:gz") as tar:
            tar.extractall(str(extracted))
        stage = extracted / "oar-{0}-linux".format(token)
        meta = (stage / "PACKAGE_META.txt").read_text(encoding="utf-8")
        self.assertIn("package_version={0}".format(token), meta)
        self.assertIn("runtime_version={0}".format(oar.__version__), meta)
        self.assertEqual(
            (stage / "VERSION").read_text(encoding="utf-8").strip(), token
        )
        self.assertTrue(
            (stage / "docs" / "acceptance" / "0.3.0.dev6.md").is_file()
        )
        return stage

    def _run(self, argv):
        completed = subprocess.run(
            argv, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            universal_newlines=True, timeout=120, check=False,
        )
        self.assertEqual(
            completed.returncode, 0, completed.stdout + completed.stderr
        )
        return completed

    def test_install_upgrade_downgrade_uninstall_preserves_user_data(self):
        with tempfile.TemporaryDirectory(prefix="oar-v030-life-") as tmp:
            root = Path(tmp)
            old_stage = self._build(root, "0.3.0.dev6-test-old")
            new_stage = self._build(root, "0.3.0.dev6-test-new")
            prefix = root / "opt-oar"
            config_dir = root / "etc-oar"
            data_dir = root / "data-oar"
            log_dir = root / "log-oar"
            bin_dir = root / "bin"
            dirs = [
                "--prefix", str(prefix),
                "--config-dir", str(config_dir),
                "--data-dir", str(data_dir),
                "--log-dir", str(log_dir),
                "--bin-dir", str(bin_dir),
            ]

            def install(stage):
                self._run(["bash", str(stage / "install.sh")] + dirs)
                version = self._run([str(bin_dir / "oar"), "--version"])
                self.assertEqual(
                    version.stdout.strip(), "oar " + oar.__version__
                )

            install(old_stage)
            # Operator-owned state planted after first install.
            user_files = {}
            config = config_dir / "config.json"
            config.write_text(
                '{"version":1,"models":{"qwen":{}}}\n', encoding="utf-8"
            )
            knowledge = data_dir / "knowledge" / "keep-me.md"
            knowledge.parent.mkdir(parents=True, exist_ok=True)
            knowledge.write_text("operator knowledge\n", encoding="utf-8")
            profile = data_dir / "profiles" / "keep.json"
            profile.parent.mkdir(parents=True, exist_ok=True)
            profile.write_text('{"id":"keep"}\n', encoding="utf-8")
            log = log_dir / "oar.log"
            log.write_text("operator log\n", encoding="utf-8")
            store_path = data_dir / "feedback.sqlite3"
            with FeedbackStore(store_path) as store:
                self.assertTrue(store.register_run(make_record()))
            for path in (config, knowledge, profile, log, store_path):
                user_files[path] = _sha256(path)

            def assert_preserved():
                for path, digest in user_files.items():
                    self.assertTrue(path.is_file(), str(path))
                    self.assertEqual(_sha256(path), digest, str(path))
                with FeedbackStore(store_path) as store:
                    self.assertEqual(store.stats()["review_runs"], 1)

            # Upgrade, then downgrade: user data byte-identical.
            install(new_stage)
            self.assertEqual(
                (prefix / "VERSION").read_text(encoding="utf-8").strip(),
                "0.3.0.dev6-test-new",
            )
            assert_preserved()
            install(old_stage)
            self.assertEqual(
                (prefix / "VERSION").read_text(encoding="utf-8").strip(),
                "0.3.0.dev6-test-old",
            )
            assert_preserved()

            # Uninstall preserves external trees; reinstall works.
            self._run(["bash", str(old_stage / "uninstall.sh")] + dirs)
            self.assertFalse(prefix.exists())
            self.assertFalse((bin_dir / "oar").exists())
            assert_preserved()
            install(new_stage)
            assert_preserved()


if __name__ == "__main__":
    unittest.main()
