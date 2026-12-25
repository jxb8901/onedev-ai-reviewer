"""#42 Phase A: verified diff anchors and navigation URLs.

Synthetic fixtures only. No live OneDev host is contacted. URL shape
comes from upstream v16.5.8 source; the live link contract stays
unverified.
"""

from __future__ import print_function

import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

from oar.anchors import (
    REASON_BINARY,
    REASON_OUT_OF_RANGE,
    REASON_PATH_NOT_IN_DIFF,
    REASON_UNTRUSTED_URL,
    SIDE_NEW,
    SIDE_OLD,
    build_blob_url,
    locate_finding,
    parse_unified_diff,
)
from oar.clients.git import GitRepoConfig, GitRepository
from oar.diagnostics import ExecutionStatus
from oar.llm import Usage
from oar.publisher import (
    CommentPublisher,
    MockTransport,
    render_markdown,
)
from oar.reviewer import (
    Finding,
    ReviewReport,
    Verdict,
    _SYSTEM_PROMPT,
    _system_prompt_for_review,
)
from oar.result import Finding as ResultFinding, Severity


SRC = "a" * 40
TGT = "b" * 40
BASE = "c" * 40
BASE_URL = "https://onedev.example.invalid"


def _have_git():
    return shutil.which("git") is not None


class DiffParseAndAnchorTests(unittest.TestCase):
    def test_modified_line_maps_to_new_side_source_commit(self):
        diff = (
            "diff --git a/app.py b/app.py\n"
            "--- a/app.py\n"
            "+++ b/app.py\n"
            "@@ -1,2 +1,2 @@\n"
            " keep\n"
            "-old\n"
            "+new\n"
        )
        files = parse_unified_diff(diff)
        self.assertEqual(len(files), 1)
        anchor = locate_finding(
            path="app.py",
            line=2,
            diff_files=files,
            source_sha=SRC,
            merge_base_sha=BASE,
        )
        self.assertTrue(anchor.anchored)
        self.assertEqual(anchor.side, SIDE_NEW)
        self.assertEqual(anchor.commit_sha, SRC)
        self.assertEqual(anchor.start_line, 2)
        url, reason = build_blob_url(
            base_url=BASE_URL,
            project="group/name",
            anchor=anchor,
            diff_files=files,
        )
        self.assertEqual(reason, "")
        self.assertTrue(
            url.startswith(
                "https://onedev.example.invalid/group/name/~files/" + SRC + "/app.py"
            )
        )
        self.assertIn("position=source-2.1-2.", url)
        self.assertNotIn("evil", url)

    def test_modified_file_deleted_line_is_ambiguous_without_side(self):
        diff = (
            "diff --git a/app.py b/app.py\n"
            "--- a/app.py\n"
            "+++ b/app.py\n"
            "@@ -1,2 +1,1 @@\n"
            " keep\n"
            "-gone\n"
        )
        anchor = locate_finding(
            path="app.py",
            line=2,
            diff_text=diff,
            source_sha=SRC,
            merge_base_sha=BASE,
        )
        # #76: verified file-only fallback; unverified line suppressed.
        self.assertTrue(anchor.anchored)
        self.assertIsNone(anchor.start_line)
        self.assertEqual(anchor.provenance, "file_only")
        self.assertEqual(anchor.reason, "ambiguous_anchor")
        self.assertEqual(anchor.plain_location(), "app.py")

    def test_deleted_file_maps_to_old_side_merge_base(self):
        diff = (
            "diff --git a/gone.py b/gone.py\n"
            "deleted file mode 100644\n"
            "--- a/gone.py\n"
            "+++ /dev/null\n"
            "@@ -1 +0,0 @@\n"
            "-gone\n"
        )
        anchor = locate_finding(
            path="gone.py",
            line=1,
            diff_text=diff,
            source_sha=SRC,
            merge_base_sha=BASE,
        )
        self.assertTrue(anchor.anchored)
        self.assertEqual(anchor.side, SIDE_OLD)
        self.assertEqual(anchor.commit_sha, BASE)

    def test_hunk_body_keeps_source_lines_starting_with_minus_or_plus(self):
        diff = (
            "diff --git a/query.sql b/query.sql\n"
            "--- a/query.sql\n"
            "+++ b/query.sql\n"
            "@@ -1,2 +1,2 @@\n"
            "--- old comment\n"
            "+++ new comment\n"
            " SELECT 1;\n"
        )
        files = parse_unified_diff(diff)
        self.assertEqual(len(files), 1)
        self.assertEqual(files[0].new_path, "query.sql")
        self.assertFalse(files[0].malformed)
        self.assertEqual(dict(files[0].old_line_text).get(1), "-- old comment")
        self.assertEqual(dict(files[0].new_line_text).get(1), "++ new comment")
        anchor = locate_finding(
            path="query.sql",
            line=1,
            diff_files=files,
            source_sha=SRC,
            merge_base_sha=BASE,
        )
        self.assertTrue(anchor.anchored)
        self.assertEqual(anchor.side, SIDE_NEW)

    def test_truncated_hunk_is_rejected(self):
        diff = (
            "diff --git a/app.py b/app.py\n"
            "--- a/app.py\n"
            "+++ b/app.py\n"
            "@@ -1,2 +1,2 @@\n"
            " keep\n"
        )
        files = parse_unified_diff(diff)
        self.assertTrue(files[0].malformed)
        anchor = locate_finding(
            path="app.py",
            line=1,
            diff_files=files,
            source_sha=SRC,
            merge_base_sha=BASE,
        )
        self.assertFalse(anchor.anchored)
        self.assertEqual(anchor.reason, "malformed_diff_hunk")

    def test_out_of_range_and_wrong_path_keep_plain_reason(self):
        diff = (
            "diff --git a/app.py b/app.py\n"
            "--- a/app.py\n"
            "+++ b/app.py\n"
            "@@ -1 +1,2 @@\n"
            " print('hello')\n"
            "+print('extra')\n"
        )
        missing = locate_finding(
            path="app.py",
            line=99,
            diff_text=diff,
            source_sha=SRC,
            merge_base_sha=BASE,
        )
        # #76: verified file-only fallback; unverified line suppressed.
        self.assertTrue(missing.anchored)
        self.assertIsNone(missing.start_line)
        self.assertEqual(missing.reason, REASON_OUT_OF_RANGE)
        self.assertEqual(missing.plain_location(), "app.py")
        wrong = locate_finding(
            path="other.py",
            line=1,
            diff_text=diff,
            source_sha=SRC,
            merge_base_sha=BASE,
        )
        self.assertFalse(wrong.anchored)
        self.assertEqual(wrong.reason, REASON_PATH_NOT_IN_DIFF)

    def test_canonical_range_and_missing_line(self):
        diff = (
            "diff --git a/app.py b/app.py\n"
            "--- a/app.py\n"
            "+++ b/app.py\n"
            "@@ -1,3 +1,3 @@\n"
            " a\n"
            "-b\n"
            "+c\n"
            " d\n"
        )
        ranged = locate_finding(
            path="app.py",
            start_line=1,
            end_line=3,
            diff_text=diff,
            source_sha=SRC,
            merge_base_sha=BASE,
        )
        self.assertTrue(ranged.anchored)
        self.assertEqual(ranged.plain_location(), "app.py:1-3")
        file_level = locate_finding(
            path="app.py",
            diff_text=diff,
            source_sha=SRC,
            merge_base_sha=BASE,
        )
        self.assertTrue(file_level.anchored)
        self.assertEqual(file_level.start_line, None)

    def test_binary_file_is_unanchorable(self):
        diff = (
            "diff --git a/img.bin b/img.bin\n"
            "index 1111111..2222222 100644\n"
            "Binary files a/img.bin and b/img.bin differ\n"
        )
        anchor = locate_finding(
            path="img.bin",
            line=1,
            diff_text=diff,
            source_sha=SRC,
            merge_base_sha=BASE,
        )
        self.assertFalse(anchor.anchored)
        self.assertEqual(anchor.reason, REASON_BINARY)

    def test_model_url_and_credentials_are_not_used(self):
        diff = (
            "diff --git a/app.py b/app.py\n"
            "--- a/app.py\n"
            "+++ b/app.py\n"
            "@@ -1 +1 @@\n"
            "-a\n"
            "+b\n"
        )
        sneaky = locate_finding(
            path="https://evil.example/x",
            line=1,
            diff_text=diff,
            source_sha=SRC,
            merge_base_sha=BASE,
        )
        self.assertFalse(sneaky.anchored)
        good = locate_finding(
            path="app.py",
            line=1,
            diff_text=diff,
            source_sha=SRC,
            merge_base_sha=BASE,
        )
        url, reason = build_blob_url(
            base_url="https://user:secret@onedev.example.invalid",
            project="group/name",
            anchor=good,
        )
        self.assertEqual(url, "")
        self.assertEqual(reason, REASON_UNTRUSTED_URL)
        url, reason = build_blob_url(
            base_url="javascript:alert(1)",
            project="group/name",
            anchor=good,
        )
        self.assertEqual(url, "")

    def test_special_character_path_is_encoded(self):
        path = "dir/foo bar#x.py"
        diff = (
            "diff --git a/{0} b/{0}\n"
            "--- a/{0}\n"
            "+++ b/{0}\n"
            "@@ -1 +1 @@\n"
            "-old\n"
            "+new\n"
        ).format(path)
        files = parse_unified_diff(diff)
        self.assertEqual(files[0].new_path, path)
        anchor = locate_finding(
            path=path,
            line=1,
            diff_files=files,
            source_sha=SRC,
            merge_base_sha=BASE,
        )
        self.assertTrue(anchor.anchored)
        url, reason = build_blob_url(
            base_url=BASE_URL,
            project="group/name",
            anchor=anchor,
            diff_files=files,
        )
        self.assertEqual(reason, "")
        self.assertIn("foo%20bar%23x.py", url)
        self.assertNotIn("foo bar#x.py", url)
        self.assertNotIn("#", url.split("?", 1)[0])


@unittest.skipUnless(_have_git(), "git executable required")
class GitRenameDeleteBinaryTests(unittest.TestCase):
    def setUp(self):
        self._tmpdir = tempfile.TemporaryDirectory(prefix="oar-anchor-")
        self.repo = Path(self._tmpdir.name) / "repo"
        self.repo.mkdir()
        self.git("init")
        self.git("config", "user.name", "OAR Fixture")
        self.git("config", "user.email", "oar-fixture@example.invalid")
        self.git("checkout", "-B", "main")

    def tearDown(self):
        self._tmpdir.cleanup()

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
            cwd=str(self.repo),
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            universal_newlines=True,
            timeout=30,
            check=False,
        )
        if result.returncode != 0:
            raise AssertionError(result.stderr)
        return result.stdout.strip()

    def _commit(self, message):
        self.git("add", "-A")
        self.git("commit", "-m", message)
        return self.git("rev-parse", "HEAD")

    def test_rename_addition_deletion_and_binary_from_real_diff(self):
        (self.repo / "keep.py").write_text("one\ntwo\n", encoding="utf-8")
        (self.repo / "old name.py").write_text("rename-me\n", encoding="utf-8")
        (self.repo / "gone.py").write_text("delete-me\n", encoding="utf-8")
        (self.repo / "blob.bin").write_bytes(b"\x00\x01\x02")
        base = self._commit("base")
        self.git("mv", "old name.py", "new name.py")
        (self.repo / "new name.py").write_text(
            "rename-me\nchanged\n", encoding="utf-8"
        )
        (self.repo / "keep.py").write_text("one\nTWO\n", encoding="utf-8")
        (self.repo / "added.py").write_text("added\n", encoding="utf-8")
        (self.repo / "gone.py").unlink()
        (self.repo / "blob.bin").write_bytes(b"\x00\x01\x03")
        source = self._commit("change")
        repo = GitRepository(GitRepoConfig(path=self.repo))
        diff = repo.diff_merge_base_to_source(source_sha=source, target_sha=base)
        files = parse_unified_diff(diff.unified_diff)
        paths = set()
        for item in files:
            paths.add(item.new_path)
            paths.add(item.old_path)
        self.assertIn("new name.py", paths)
        renamed = locate_finding(
            path="new name.py",
            line=2,
            diff_text=diff.unified_diff,
            source_sha=diff.identity.source_sha,
            merge_base_sha=diff.identity.merge_base_sha,
        )
        self.assertTrue(renamed.anchored)
        self.assertEqual(renamed.path, "new name.py")
        added = locate_finding(
            path="added.py",
            line=1,
            diff_text=diff.unified_diff,
            source_sha=diff.identity.source_sha,
            merge_base_sha=diff.identity.merge_base_sha,
        )
        self.assertTrue(added.anchored)
        self.assertEqual(added.side, SIDE_NEW)
        deleted = locate_finding(
            path="gone.py",
            line=1,
            diff_text=diff.unified_diff,
            source_sha=diff.identity.source_sha,
            merge_base_sha=diff.identity.merge_base_sha,
        )
        self.assertTrue(deleted.anchored)
        self.assertEqual(deleted.side, SIDE_OLD)
        self.assertEqual(deleted.commit_sha, diff.identity.merge_base_sha)
        binary = locate_finding(
            path="blob.bin",
            line=1,
            diff_text=diff.unified_diff,
            source_sha=diff.identity.source_sha,
            merge_base_sha=diff.identity.merge_base_sha,
        )
        self.assertFalse(binary.anchored)
        self.assertEqual(binary.reason, REASON_BINARY)
        url, reason = build_blob_url(
            base_url=BASE_URL,
            project="group/name",
            anchor=renamed,
            diff_files=files,
        )
        self.assertEqual(reason, "")
        self.assertIn("new%20name.py", url)
        self.assertIn(diff.identity.source_sha, url)


def _report(**overrides):
    values = dict(
        run_id="run-anchor-1",
        status=ExecutionStatus.COMPLETED,
        verdict=Verdict.CHANGES_REQUIRED,
        project="group/name",
        pr_number=7,
        source_sha=SRC,
        target_sha=TGT,
        merge_base_sha=BASE,
        requested_model="qwen",
        actual_model="mock:qwen-actual",
        mode="mock",
        request_id="req-1",
        finish_reason="stop",
        usage=Usage(prompt_tokens=10, completion_tokens=5, total_tokens=15),
        summary="Synthetic summary.",
        findings=(
            Finding(
                severity="major",
                path="app.py",
                line=1,
                message="Synthetic defect.",
                evidence="print(1)",
            ),
        ),
        coverage="complete",
        diff_evidence_source="synthetic-test-evidence",
        diff=(
            "diff --git a/app.py b/app.py\n"
            "--- a/app.py\n"
            "+++ b/app.py\n"
            "@@ -1 +1 @@\n"
            "-print(0)\n"
            "+print(1)\n"
        ),
    )
    values.update(overrides)
    return ReviewReport(**values)


class SummaryNavigationTests(unittest.TestCase):
    def test_clickable_location_when_anchor_and_trusted_url_exist(self):
        text = render_markdown(
            _report(),
            navigation_base_url=BASE_URL,
        )
        self.assertIn("**位置：**", text)
        self.assertIn(
            "](https://onedev.example.invalid/group/name/~files/" + SRC + "/app.py",
            text,
        )
        self.assertIn("需要修改", text)
        self.assertIn("來源推導連結，尚未實機驗證", text)
        self.assertNotIn("javascript:", text)

    def test_fallback_keeps_finding_and_plain_location_with_reason(self):
        text = render_markdown(_report())
        self.assertIn(r"app\.py:1", text)
        self.assertIn("無法建立已驗證連結", text)
        self.assertIn("未設定受信任的 OneDev 位址", text)
        self.assertNotIn("](https://", text)

    def test_out_of_range_finding_is_not_dropped(self):
        finding = Finding(
            severity="major",
            path="app.py",
            line=99,
            message="Synthetic defect.",
            evidence="print(1)",
        )
        text = render_markdown(
            _report(findings=(finding,)),
            navigation_base_url=BASE_URL,
        )
        # #76: line 99 is unverified, but evidence "print(1)" matches
        # exactly one verified line, so the anchor resolves to it.
        self.assertNotIn(r"app\.py:99", text)
        self.assertIn(r"app\.py:1", text)
        self.assertIn("/~files/", text)
        self.assertIn("position=source-1.", text)
        self.assertIn(r"Synthetic defect\.", text)

    def test_injection_in_path_and_model_url_cannot_create_link(self):
        finding = Finding(
            severity="major",
            path="app.py",
            line=1,
            message="See https://evil.example/x [click](https://evil.example/y)",
            evidence="print(1)",
        )
        text = render_markdown(
            _report(findings=(finding,)),
            navigation_base_url=BASE_URL,
        )
        self.assertNotIn("](https://evil.example", text)
        self.assertIn("onedev.example.invalid", text)

    def test_canonical_finding_fields_render_range(self):
        finding = ResultFinding(
            severity=Severity.WARNING,
            summary="Canonical range.",
            evidence="lines",
            path="app.py",
            start_line=1,
            end_line=1,
        )
        text = render_markdown(
            _report(findings=(finding,)),
            navigation_base_url=BASE_URL,
        )
        self.assertIn("/~files/" + SRC + "/app.py", text)

    def test_empty_supplied_evidence_publishes_file_only(self):
        # #76: production evidence ""/whitespace/None is invalid
        # supplied evidence, not legacy absence -- the valid model
        # line must not be published as a verified line anchor.
        for evidence in ("", "   ", None):
            finding = Finding(
                severity="major",
                path="app.py",
                line=1,
                message="Synthetic defect.",
                evidence=evidence,
            )
            text = render_markdown(
                _report(findings=(finding,)),
                navigation_base_url=BASE_URL,
            )
            self.assertNotIn(r"app\.py:1", text, repr(evidence))
            self.assertIn(r"[app\.py](", text, repr(evidence))
            self.assertIn("/~files/" + SRC + "/app.py", text)
            self.assertNotIn("position=source-", text)
            self.assertIn("未提供可驗證證據", text)

    def test_dry_run_zero_writes_with_navigation(self):
        transport = MockTransport()
        publisher = CommentPublisher(
            transport,
            dry_run=True,
            navigation_base_url=BASE_URL,
        )
        receipt = publisher.publish(_report())
        self.assertFalse(receipt.published)
        self.assertEqual(transport.calls, [])
        self.assertIn("/~files/", publisher.last_preview)

    def test_verdict_unchanged_when_anchor_fails(self):
        finding = Finding(
            severity="major",
            path="app.py",
            line=99,
            message="Synthetic defect.",
            evidence="print(1)",
        )
        report = _report(findings=(finding,))
        text = render_markdown(report, navigation_base_url=BASE_URL)
        self.assertEqual(report.verdict, Verdict.CHANGES_REQUIRED)
        self.assertIn("需要修改", text)
        self.assertEqual(len(report.findings), 1)


class WireAndCanonicalSchemaTests(unittest.TestCase):
    def test_canonical_schema_still_rejects_url_keys(self):
        from oar.result import ValidationError, parse_review_result

        payload = {
            "schema_id": "oar.review_result.v1",
            "schema_version": 1,
            "execution_status": "COMPLETED",
            "verdict": "CHANGES_REQUIRED",
            "summary": "Synthetic.",
            "coverage": {
                "mandatory_complete": True,
                "truncated": False,
                "omitted": [],
            },
            "findings": [
                {
                    "severity": "required",
                    "summary": "Bad.",
                    "evidence": "x",
                    "path": "app.py",
                    "start_line": 1,
                    "url": "https://evil.example/x",
                }
            ],
        }
        with self.assertRaises(ValidationError):
            parse_review_result(payload)


class SourceLinePromptTests(unittest.TestCase):
    CONTRACT = (
        "Report each finding path and line on the source commit. "
        "Use a merge-base path and line only for a whole-file deletion. "
        "If there is no reliable source line, set line to null. "
        "Do not invent a line or report a URL."
    )

    def test_default_prompt_includes_source_line_contract(self):
        self.assertIn(self.CONTRACT, _SYSTEM_PROMPT)
        prompt = _system_prompt_for_review()
        self.assertIn(self.CONTRACT, prompt)
        self.assertIn("You have no tools", prompt)

    def test_sample_prompt_includes_source_line_contract(self):
        sample = (
            Path(__file__).resolve().parents[1]
            / "samples"
            / "prompts"
            / "system_review.v1.txt"
        )
        text = sample.read_text(encoding="utf-8")
        self.assertIn(self.CONTRACT, text)

    def test_tool_mode_prompts_keep_source_line_contract(self):
        for protocol in ("json", "native"):
            prompt = _system_prompt_for_review(tool_protocol=protocol)
            self.assertIn(self.CONTRACT, prompt)
            self.assertNotIn("You have no tools", prompt)
