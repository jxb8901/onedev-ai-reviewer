"""Synthetic tests for immutable source context (#86).

Offline only: local temporary repositories with synthetic content.
Fixtures are created with trusted ``git`` argv calls from the test
process; reviewed content is never executed.  These fixtures are the
shared starting point for #87/#88 source-tool tests.
"""

import hashlib
import os
import shutil
import subprocess
import tempfile
import time
import unittest
from pathlib import Path

from oar import source_context as source_module
from oar.clients import git as git_module
from oar.clients.git import (
    CommitIdentity,
    GitError,
    GitRepoConfig,
    GitRepository,
)
from oar.source_context import (
    ImmutableSourceContext,
    SourceContextError,
    SourceLimits,
    validate_source_path,
)


def _have_git():
    return shutil.which("git") is not None


@unittest.skipUnless(_have_git(), "git executable required")
class SourceContextFixture(unittest.TestCase):
    """Divergent target/source over a common merge-base commit."""

    def setUp(self):
        self._tmpdir = tempfile.TemporaryDirectory(prefix="oar-source-")
        self.root = Path(self._tmpdir.name)
        self.repo_path = self.root / "repo"
        self.repo_path.mkdir(parents=True)
        self.git("init")
        self.git("config", "user.name", "OAR Fixture")
        self.git("config", "user.email", "oar-fixture@example.invalid")
        self.git("checkout", "-B", "main")

        self.write("src/app.py", "one\ntwo\nthree\nfour\n")
        self.write("src/nested/deep.txt", "deep\n")
        self.write("README.md", "readme old\n")
        self.write("deleted.txt", "gone soon\n")
        self.write("old_name.txt", "renamed content\n")
        self.write("empty.txt", "")
        self.write("no_newline.txt", "last line")
        self.write("crlf.txt", "a\r\nb\r\n")
        self.write("binary.bin", b"\x00\x01\x02binary")
        self.write("latin.txt", b"caf\xe9\n")
        self.write("utf16.txt", b"\xff\xfeh\x00i\x00\n\x00")
        self.write("big.txt", "x" * 5000 + "\n")
        self.write("exec.sh", "#!/bin/sh\necho synthetic\n")
        os.chmod(str(self.repo_path / "exec.sh"), 0o755)
        self.write("a[1].txt", "glob literal\n")
        self.write("-dash.txt", "option-like\n")
        os.symlink("src/app.py", str(self.repo_path / "link.py"))
        os.symlink("src", str(self.repo_path / "dirlink"))
        self.git("add", "-A")
        self.git("add", "--", "-dash.txt")
        self.base_sha = self.commit("base")
        # Gitlink entry pointing at the base commit (no submodule read).
        self.git(
            "update-index", "--add",
            "--cacheinfo", "160000,{0},sub".format(self.base_sha),
        )
        self.git("commit", "-m", "add gitlink")
        self.base_sha = self.git("rev-parse", "HEAD").stdout.strip()

        # Target diverges from the merge base.
        self.git("checkout", "-B", "target")
        self.write("src/app.py", "target one\ntarget two\n")
        self.write("target_only.txt", "target\n")
        self.git("add", "-A")
        self.target_sha = self.commit("target")

        # Source diverges from the same merge base.
        self.git("checkout", "-B", "source", self.base_sha)
        self.write("src/app.py", "one\nTWO changed\nthree\nfour\nfive\n")
        self.write("added.txt", "added in source\n")
        os.remove(str(self.repo_path / "deleted.txt"))
        os.rename(
            str(self.repo_path / "old_name.txt"),
            str(self.repo_path / "new_name.txt"),
        )
        self.git("add", "-A")
        self.source_sha = self.commit("source")

        self.repository = GitRepository(GitRepoConfig(path=self.repo_path))
        self.identity = self.repository.resolve_identity(
            source_sha=self.source_sha, target_sha=self.target_sha
        )
        self.assertEqual(self.identity.merge_base_sha, self.base_sha)
        self.context = ImmutableSourceContext(self.repository, self.identity)

    def tearDown(self):
        self._tmpdir.cleanup()

    def git(self, *args, **kwargs):
        repo = kwargs.get("repo", self.repo_path)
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
            cwd=str(repo), env=env,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            universal_newlines=True, timeout=30, check=False,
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
        data = content.encode("utf-8") if isinstance(content, str) else content
        path.write_bytes(data)

    def commit(self, message):
        self.git("commit", "-m", message)
        return self.git("rev-parse", "HEAD").stdout.strip()


class OldNewReadTest(SourceContextFixture):
    def test_old_is_merge_base_and_new_is_source(self):
        old = self.context.read("old", "src/app.py")
        new = self.context.read("new", "src/app.py")
        self.assertEqual(old.status, "complete")
        self.assertEqual(old.text, "one\ntwo\nthree\nfour\n")
        self.assertEqual(old.commit_sha, self.base_sha)
        self.assertNotEqual(old.commit_sha, self.target_sha)
        self.assertEqual(new.status, "complete")
        self.assertEqual(new.text, "one\nTWO changed\nthree\nfour\nfive\n")
        self.assertEqual(new.commit_sha, self.source_sha)
        self.assertEqual(self.context.old_sha, self.base_sha)
        self.assertEqual(self.context.new_sha, self.source_sha)

    def test_evidence_identity_and_digest(self):
        result = self.context.read("new", "src/app.py", 2, 3)
        self.assertEqual(result.status, "complete")
        self.assertEqual(result.text, "TWO changed\nthree\n")
        identity = result.identity
        self.assertEqual(identity.side, "new")
        self.assertEqual(identity.commit_sha, self.source_sha)
        self.assertEqual(identity.path, "src/app.py")
        self.assertEqual((identity.start_line, identity.end_line), (2, 3))
        expected = "sha256:" + hashlib.sha256(
            b"TWO changed\nthree\n"
        ).hexdigest()
        self.assertEqual(identity.content_digest, expected)
        self.assertEqual(result.total_lines, 5)
        self.assertTrue(result.file_digest.startswith("sha256:"))
        self.assertEqual(identity.to_dict()["content_digest"], expected)

    def test_line_range_variants_and_clamping(self):
        self.assertEqual(
            self.context.read("old", "src/app.py", 3).text, "three\nfour\n"
        )
        self.assertEqual(
            self.context.read("old", "src/app.py", None, 2).text, "one\ntwo\n"
        )
        clamped = self.context.read("old", "src/app.py", 3, 999)
        self.assertEqual(clamped.status, "complete")
        self.assertEqual(clamped.identity.end_line, 4)

    def test_deleted_renamed_added_absent_per_side(self):
        self.assertEqual(
            self.context.read("old", "deleted.txt").status, "complete"
        )
        deleted = self.context.read("new", "deleted.txt")
        self.assertEqual(
            (deleted.status, deleted.reason_code), ("absent", "path_absent")
        )
        self.assertIsNone(deleted.text)
        self.assertEqual(
            self.context.read("new", "old_name.txt").status, "absent"
        )
        self.assertEqual(
            self.context.read("new", "new_name.txt").text, "renamed content\n"
        )
        self.assertEqual(
            self.context.read("old", "added.txt").status, "absent"
        )
        self.assertEqual(
            self.context.read("old", "target_only.txt").status, "absent"
        )
        self.assertEqual(
            self.context.read("new", "no/such/file.py").status, "absent"
        )

    def test_empty_no_newline_crlf_executable_and_glob_path(self):
        empty = self.context.read("old", "empty.txt")
        self.assertEqual((empty.status, empty.text, empty.total_lines),
                         ("complete", "", 0))
        self.assertIsNone(empty.identity.start_line)
        self.assertEqual(
            empty.identity.content_digest,
            "sha256:" + hashlib.sha256(b"").hexdigest(),
        )
        self.assertEqual(
            self.context.read("old", "empty.txt", 2).status, "absent"
        )
        no_nl = self.context.read("old", "no_newline.txt")
        self.assertEqual((no_nl.text, no_nl.total_lines), ("last line", 1))
        crlf = self.context.read("old", "crlf.txt", 2, 2)
        self.assertEqual(crlf.text, "b\r\n")
        self.assertEqual(
            self.context.read("old", "exec.sh").status, "complete"
        )
        self.assertEqual(
            self.context.read("old", "a[1].txt").text, "glob literal\n"
        )
        self.assertEqual(
            self.context.read("old", "src/nested/deep.txt").text, "deep\n"
        )

    def test_line_range_beyond_eof_is_absent(self):
        result = self.context.read("old", "src/app.py", 99, 100)
        self.assertEqual(
            (result.status, result.reason_code),
            ("absent", "line_range_absent"),
        )
        self.assertEqual(result.total_lines, 4)

    def test_working_tree_and_head_are_ignored(self):
        self.git("checkout", "target")
        self.write("src/app.py", "dirty working tree\n")
        os.remove(str(self.repo_path / "README.md"))
        self.write("staged.txt", "staged only\n")
        self.git("add", "staged.txt")
        self.assertEqual(
            self.context.read("new", "src/app.py").text,
            "one\nTWO changed\nthree\nfour\nfive\n",
        )
        self.assertEqual(
            self.context.read("old", "README.md").text, "readme old\n"
        )
        self.assertEqual(
            self.context.read("new", "staged.txt").status, "absent"
        )

    def test_reads_do_not_mutate_repository(self):
        self.write("src/app.py", "dirty\n")
        before_status = self.git("status", "--porcelain").stdout
        before_head = self.git("rev-parse", "HEAD").stdout
        before_index = (self.repo_path / ".git" / "index").read_bytes()
        for side, path in (
            ("old", "src/app.py"), ("new", "src/app.py"),
            ("new", "deleted.txt"), ("old", "link.py"),
            ("old", "../escape"), ("new", "binary.bin"),
        ):
            self.context.read(side, path)
        self.assertEqual(
            (self.repo_path / ".git" / "index").read_bytes(), before_index
        )
        self.assertEqual(self.git("status", "--porcelain").stdout, before_status)
        self.assertEqual(self.git("rev-parse", "HEAD").stdout, before_head)
        self.assertEqual(
            (self.repo_path / "src" / "app.py").read_text(), "dirty\n"
        )


class DenialTest(SourceContextFixture):
    def test_invalid_sides_are_denied_without_echo(self):
        for side in ("HEAD", "main", self.source_sha, "OLD", "", None, 1,
                     ["old"]):
            result = self.context.read(side, "src/app.py")
            self.assertEqual(
                (result.status, result.reason_code),
                ("denied", "invalid_side"), repr(side),
            )
            self.assertIsNone(result.side)
            self.assertIsNone(result.commit_sha)
            self.assertIsNone(result.text)

    def test_invalid_paths_are_denied_without_echo(self):
        bad_paths = [
            "../secret", "src/../../secret", "/etc/passwd", "~/secret",
            "C:/secret", "src//app.py", "src/./app.py", "./src/app.py",
            "src/app.py/", "", ".", "..", "-rf", "--upload-pack=touch x",
            "src/-option.py", ":(exclude)src/app.py", "src\\app.py",
            "..\\secret", ".git/config", "src/.git/config",
            "src/app.py\x00", "src/\x01app.py", "x" * 2000, None, 42,
            b"src/app.py",
        ]
        for path in bad_paths:
            result = self.context.read("old", path)
            self.assertEqual(
                (result.status, result.reason_code),
                ("denied", "invalid_path"), repr(path),
            )
            self.assertIsNone(result.path)
        with self.assertRaises(SourceContextError):
            validate_source_path("../secret")

    def test_option_like_committed_file_is_denied(self):
        result = self.context.read("old", "-dash.txt")
        self.assertEqual(
            (result.status, result.reason_code), ("denied", "invalid_path")
        )

    def test_invalid_line_ranges_are_denied(self):
        for start, end in ((0, 1), (-1, 2), (3, 2), (True, 2), (1, "2"),
                           (1.5, 2)):
            result = self.context.read("old", "src/app.py", start, end)
            self.assertEqual(
                (result.status, result.reason_code),
                ("denied", "invalid_line_range"), (start, end),
            )

    def test_symlink_gitlink_and_directory_denied(self):
        cases = [
            ("link.py", "symlink"),
            ("dirlink/app.py", "symlink"),
            ("sub", "gitlink"),
            ("sub/file.py", "gitlink"),
            ("src", "non_regular"),
            ("src/nested", "non_regular"),
        ]
        for path, reason in cases:
            result = self.context.read("old", path)
            self.assertEqual(
                (result.status, result.reason_code), ("denied", reason), path
            )
            self.assertIsNone(result.text)

    def test_binary_and_unsupported_encoding_denied(self):
        binary = self.context.read("old", "binary.bin")
        self.assertEqual(
            (binary.status, binary.reason_code), ("denied", "binary")
        )
        for path in ("latin.txt", "utf16.txt"):
            result = self.context.read("old", path)
            self.assertEqual(
                (result.status, result.reason_code),
                ("denied", "unsupported_encoding"), path,
            )

    def test_oversized_file_denied_with_bounded_metadata(self):
        context = ImmutableSourceContext(
            self.repository, self.identity,
            SourceLimits(max_file_bytes=100),
        )
        result = context.read("old", "big.txt")
        self.assertEqual(
            (result.status, result.reason_code),
            ("denied", "oversized_file"),
        )
        self.assertEqual(result.file_bytes, 5001)
        self.assertIsNone(result.text)
        self.assertNotIn("xxxx", str(result.to_dict()))

    def test_truncation_by_lines_and_bytes(self):
        by_lines = ImmutableSourceContext(
            self.repository, self.identity, SourceLimits(max_lines=2)
        ).read("new", "src/app.py")
        self.assertEqual(by_lines.status, "truncated")
        self.assertTrue(by_lines.truncated)
        self.assertEqual(by_lines.text, "one\nTWO changed\n")
        self.assertEqual(by_lines.identity.end_line, 2)
        self.assertEqual(by_lines.total_lines, 5)

        by_bytes = ImmutableSourceContext(
            self.repository, self.identity,
            SourceLimits(max_result_bytes=9),
        ).read("old", "src/app.py")
        self.assertEqual(by_bytes.status, "truncated")
        self.assertEqual(by_bytes.text, "one\ntwo\n")

    def test_single_line_over_result_cap_truncates_without_fragment(self):
        context = ImmutableSourceContext(
            self.repository, self.identity,
            SourceLimits(max_result_bytes=10),
        )
        result = context.read("old", "big.txt")
        self.assertEqual(
            (result.status, result.reason_code),
            ("truncated", "result_budget"),
        )
        self.assertEqual(result.text, "")
        self.assertIsNone(result.identity)

    def test_result_dict_excludes_text_by_default(self):
        result = self.context.read("old", "src/app.py")
        public = result.to_dict()
        self.assertNotIn("text", public)
        self.assertNotIn("one\ntwo\nthree", str(public))
        self.assertEqual(result.to_dict(include_text=True)["text"], result.text)
        self.assertNotIn(str(self.repo_path), str(public))


class IdentityAndFailureTest(SourceContextFixture):
    def test_uppercase_full_shas_are_normalized(self):
        identity = CommitIdentity(
            source_sha=self.source_sha.upper(),
            target_sha=self.target_sha.upper(),
            merge_base_sha=self.base_sha.upper(),
        )
        context = ImmutableSourceContext(self.repository, identity)
        self.assertEqual(context.new_sha, self.source_sha)

    def test_short_ref_and_wrong_merge_base_identities_rejected(self):
        bad_identities = [
            CommitIdentity(self.source_sha[:12], self.target_sha, self.base_sha),
            CommitIdentity("source", self.target_sha, self.base_sha),
            CommitIdentity(self.source_sha, self.target_sha, self.target_sha),
            CommitIdentity(self.source_sha, self.target_sha, "0" * 40),
            CommitIdentity(self.source_sha, self.target_sha, self.base_sha[:39]),
        ]
        for identity in bad_identities:
            with self.assertRaises(SourceContextError):
                ImmutableSourceContext(self.repository, identity)

    def test_repository_scoping(self):
        other = self.root / "other"
        other.mkdir()
        self.git("init", repo=other)
        self.git("config", "user.name", "OAR Fixture", repo=other)
        self.git(
            "config", "user.email", "oar-fixture@example.invalid", repo=other
        )
        self.git("checkout", "-B", "main", repo=other)
        (other / "src").mkdir()
        (other / "src" / "app.py").write_text("other repo\n")
        self.git("add", "-A", repo=other)
        self.git("commit", "-m", "other", repo=other)
        # This context can only ever read its own verified repository.
        self.assertEqual(
            self.context.read("old", "src/app.py").text,
            "one\ntwo\nthree\nfour\n",
        )
        # Identity commits from the first repo do not verify in the other.
        other_repo = GitRepository(GitRepoConfig(path=other))
        with self.assertRaises(SourceContextError):
            ImmutableSourceContext(other_repo, self.identity)

    def test_invalid_limits_rejected(self):
        for kwargs in (
            {"max_file_bytes": 0}, {"max_result_bytes": -1},
            {"max_lines": True}, {"max_path_chars": 10 ** 9},
            {"deadline_s": 0}, {"deadline_s": float("inf")},
        ):
            with self.assertRaises(SourceContextError):
                SourceLimits(**kwargs)

    def test_malformed_tree_metadata_denied(self):
        original = self.repository.tree_entry_at
        malformed = [
            ("blob", "100644", "not-a-sha"),
            ("blob", "999999", self.base_sha),
            ("weird", "100644", self.base_sha),
            ("blob", "100644"),
            "garbage",
        ]
        try:
            for entry in malformed:
                self.repository.tree_entry_at = (
                    lambda commit, path, timeout_s=None, entry=entry: entry
                )
                result = self.context.read("old", "README.md")
                self.assertEqual(
                    (result.status, result.reason_code),
                    ("denied", "malformed_object"), repr(entry),
                )
        finally:
            self.repository.tree_entry_at = original

    def test_malformed_blob_header_and_size_mismatch_denied(self):
        original_header = self.repository.blob_header
        original_read = self.repository.read_blob_id
        try:
            self.repository.blob_header = (
                lambda sha, timeout_s=None: ("tree", None)
            )
            result = self.context.read("old", "README.md")
            self.assertEqual(result.reason_code, "malformed_object")

            self.repository.blob_header = original_header
            self.repository.read_blob_id = (
                lambda sha, max_bytes, timeout_s=None: b"short"
            )
            result = self.context.read("old", "README.md")
            self.assertEqual(
                (result.status, result.reason_code),
                ("denied", "malformed_object"),
            )
        finally:
            self.repository.blob_header = original_header
            self.repository.read_blob_id = original_read

    def test_timeout_and_git_failure_are_sanitized(self):
        original = self.repository.tree_entry_at
        try:
            def timeout(commit, path, timeout_s=None):
                raise GitError(
                    "secret-token at /internal/repo/path",
                    stage="ls_tree", classification="timeout",
                    stderr=b"secret-token /internal/repo/path",
                )

            self.repository.tree_entry_at = timeout
            result = self.context.read("old", "README.md")
            self.assertEqual(
                (result.status, result.reason_code), ("denied", "timeout")
            )
            self.assertNotIn("secret", str(result.to_dict()))
            self.assertNotIn("/internal", str(result.to_dict()))

            def failure(commit, path, timeout_s=None):
                raise GitError(
                    "secret-token", stage="ls_tree",
                    stderr=b"secret-token",
                )

            self.repository.tree_entry_at = failure
            result = self.context.read("old", "README.md")
            self.assertEqual(
                (result.status, result.reason_code),
                ("denied", "git_failure"),
            )
            self.assertNotIn("secret", str(result.to_dict()))
        finally:
            self.repository.tree_entry_at = original

    def test_deadline_exceeded_during_read_is_timeout(self):
        original = self.repository.tree_entry_at

        def slow(commit, path, timeout_s=None):
            time.sleep(0.05)
            return ("tree", "040000", self.base_sha)

        try:
            self.repository.tree_entry_at = slow
            self.context._limits = SourceLimits(deadline_s=0.01)
            result = self.context.read("old", "src/app.py")
            self.assertEqual(
                (result.status, result.reason_code), ("denied", "timeout")
            )
        finally:
            self.repository.tree_entry_at = original

    def test_blob_header_timeouts_do_not_accumulate(self):
        # Controllable clock + slow fake subprocesses: with a 1s
        # overall budget and the type call consuming 0.8s, the size
        # call must receive only the remaining ~0.2s, not a fresh 1s.
        clock = [1000.0]
        calls = []

        class _Result(object):
            def __init__(self, stdout):
                self.stdout = stdout

        def fake_run(args, stage=None, max_stdout_bytes=None,
                     timeout_s=None):
            calls.append((list(args), timeout_s))
            if args[1] == "-t":
                clock[0] += 0.8
                return _Result("blob\n")
            clock[0] += 0.1
            return _Result("42\n")

        class _Clock(object):
            @staticmethod
            def monotonic():
                return clock[0]

        original_run = self.repository._run
        original_time = git_module.time
        try:
            self.repository._run = fake_run
            git_module.time = _Clock
            header = self.repository.blob_header(
                self.base_sha, timeout_s=1.0
            )
        finally:
            self.repository._run = original_run
            git_module.time = original_time
        self.assertEqual(header, ("blob", 42))
        self.assertEqual(len(calls), 2)
        self.assertAlmostEqual(calls[0][1], 1.0, places=6)
        self.assertAlmostEqual(calls[1][1], 0.2, places=6)

    def test_blob_header_first_call_past_deadline_skips_second(self):
        clock = [1000.0]
        calls = []

        class _Result(object):
            stdout = "blob\n"

        def fake_run(args, stage=None, max_stdout_bytes=None,
                     timeout_s=None):
            calls.append(list(args))
            clock[0] += 1.5  # first call overruns the 1s budget
            return _Result()

        class _Clock(object):
            @staticmethod
            def monotonic():
                return clock[0]

        original_run = self.repository._run
        original_time = git_module.time
        try:
            self.repository._run = fake_run
            git_module.time = _Clock
            with self.assertRaises(GitError) as caught:
                self.repository.blob_header(self.base_sha, timeout_s=1.0)
        finally:
            self.repository._run = original_run
            git_module.time = original_time
        self.assertEqual(caught.exception.classification, "timeout")
        self.assertEqual(len(calls), 1)

    def test_decode_past_deadline_is_timeout_not_late_success(self):
        # Freeze the adapter clock during the Git reads, then let
        # decode advance it past the deadline: post-processing is
        # inside the overall deadline.
        clock = [1000.0]

        class _Clock(object):
            @staticmethod
            def monotonic():
                return clock[0]

        original_decode = self.context._decode
        original_time = source_module.time

        def slow_decode(data, size):
            text = original_decode(data, size)
            clock[0] += 60.0
            return text

        try:
            self.context._decode = slow_decode
            source_module.time = _Clock
            result = self.context.read("old", "README.md")
        finally:
            self.context._decode = original_decode
            source_module.time = original_time
        self.assertEqual(
            (result.status, result.reason_code), ("denied", "timeout")
        )

    def test_slice_past_deadline_is_timeout(self):
        with self.assertRaises(SourceContextError) as caught:
            self.context._slice(
                "old", self.base_sha, "README.md", "readme old\n",
                b"readme old\n", None, None,
                deadline=time.monotonic() - 1.0,
            )
        self.assertEqual(caught.exception.reason_code, "timeout")


if __name__ == "__main__":
    unittest.main()
