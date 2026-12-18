"""Synthetic fixture tests for Git access and merge-base diff (OAR-04).

Offline only: local temporary repositories, no network, no OneDev, no LLM.
Never executes reviewed code — fixtures are created via trusted ``git``
argv calls from the test process itself.
"""


from typing import Union

import io
import json
import os
import shutil
import subprocess
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path

from oar.cli import main
from oar.clients.git import (
    BareCacheLayout,
    GitError,
    GitRepoConfig,
    GitRepository,
    _scrubbed_git_env,
    clone_bare,
    is_full_sha,
    ls_remote_ref,
    remote_name_for_project,
    validate_commit_id,
    validate_repo_relative_path,
)


def _have_git() -> bool:
    return shutil.which("git") is not None


@unittest.skipUnless(_have_git(), "git executable required")
class GitFixtureTestCase(unittest.TestCase):
    """Helpers to build tiny synthetic repositories."""

    def setUp(self) -> None:
        self._tmpdir = tempfile.TemporaryDirectory(prefix="oar-git-")
        self.root = Path(self._tmpdir.name)

    def tearDown(self) -> None:
        self._tmpdir.cleanup()

    def git(self, repo: Path, *args: str, check: bool = True) -> subprocess.CompletedProcess:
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
            ["git", "-c", "core.hooksPath=/dev/null", *args],
            cwd=str(repo),
            env=env,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, universal_newlines=True,
            timeout=30,
            check=False,
        )
        if check and result.returncode != 0:
            raise AssertionError(
                f"fixture git failed: git {' '.join(args)}\n"
                f"stdout={result.stdout!r}\nstderr={result.stderr!r}"
            )
        return result

    def init_repo(self, name: str = "repo") -> Path:
        repo = self.root / name
        repo.mkdir(parents=True)
        self.git(repo, "init")
        self.git(repo, "config", "user.name", "OAR Fixture")
        self.git(repo, "config", "user.email", "oar-fixture@example.invalid")
        # Deterministic default branch name across git versions.
        self.git(repo, "checkout", "-B", "main")
        return repo

    def write(self, repo: Path, rel: str, content: Union[bytes, str]) -> None:
        path = repo / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        data = content.encode("utf-8") if isinstance(content, str) else content
        path.write_bytes(data)

    def commit_all(self, repo: Path, message: str) -> str:
        self.git(repo, "add", "-A")
        self.git(repo, "commit", "--allow-empty-message", "-m", message)
        return self.git(repo, "rev-parse", "HEAD").stdout.strip()

    def open_repo(self, repo: Path, **kwargs: object) -> GitRepository:
        config = GitRepoConfig(path=repo, **kwargs)  # type: ignore[arg-type]
        return GitRepository(config)


class ValidationTest(unittest.TestCase):
    def test_validate_commit_id_accepts_hex(self):
        full = "a" * 40
        self.assertEqual(validate_commit_id(full), full)
        self.assertTrue(is_full_sha(full))

    def test_validate_commit_id_rejects_garbage(self):
        with self.assertRaises(GitError) as ctx:
            validate_commit_id("../oops")
        self.assertEqual(ctx.exception.stage, "validate_sha")

    def test_validate_path_rejects_traversal(self):
        with self.assertRaises(GitError):
            validate_repo_relative_path("../secret")
        with self.assertRaises(GitError):
            validate_repo_relative_path("/etc/passwd")
        with self.assertRaises(GitError):
            validate_repo_relative_path(r"..\secret")
        self.assertEqual(validate_repo_relative_path("src/a.py"), "src/a.py")
        # Preserve whitespace and backslashes; do not rewrite.
        self.assertEqual(
            validate_repo_relative_path("docs/my file.txt"),
            "docs/my file.txt",
        )
        self.assertEqual(
            validate_repo_relative_path(r"weird\name.txt"),
            r"weird\name.txt",
        )


@unittest.skipUnless(_have_git(), "git executable required")
class BareCacheLayoutTest(GitFixtureTestCase):
    def test_project_dir_sanitizes_and_rejects_traversal(self):
        layout = BareCacheLayout(root=self.root / "cache")
        path = layout.project_dir("group/name")
        self.assertTrue(str(path).endswith("group/name"))
        self.assertFalse(layout.is_bare_repo("group/name"))
        with self.assertRaises(GitError):
            layout.project_dir("../escape")

    def test_detects_bare_repo(self):
        bare = self.root / "cache" / "proj"
        bare.mkdir(parents=True)
        self.git(self.root, "init", "--bare", str(bare))
        layout = BareCacheLayout(root=self.root / "cache")
        self.assertTrue(layout.is_bare_repo("proj"))


@unittest.skipUnless(_have_git(), "git executable required")
class MergeBaseDiffTest(GitFixtureTestCase):
    def test_basic_merge_base_to_source_diff(self):
        repo = self.init_repo()
        self.write(repo, "README", "base\n")
        target = self.commit_all(repo, "target root")
        self.git(repo, "checkout", "-b", "feature")
        self.write(repo, "feature.txt", "hello\n")
        source = self.commit_all(repo, "feature commit")
        # Detach / move checkout away so HEAD is not source.
        self.git(repo, "checkout", "--detach", target)

        client = self.open_repo(repo)
        result = client.diff_merge_base_to_source(
            source_sha=source,
            target_sha=target,
        )
        self.assertEqual(result.identity.source_sha, source)
        self.assertEqual(result.identity.target_sha, target)
        self.assertEqual(result.identity.merge_base_sha, target)
        self.assertFalse(result.truncated)
        self.assertFalse(result.empty)
        paths = [c.path for c in result.changes]
        self.assertIn("feature.txt", paths)
        self.assertIn("feature.txt", result.unified_diff)
        # Public summary must not embed full SHAs.
        public = result.public_dict()
        dumped = json.dumps(public)
        self.assertNotIn(source, dumped)
        self.assertNotIn(target, dumped)

    def test_does_not_use_checkout_head_as_source(self):
        repo = self.init_repo()
        self.write(repo, "a.txt", "1\n")
        target = self.commit_all(repo, "t0")
        self.git(repo, "checkout", "-b", "feature")
        self.write(repo, "a.txt", "2\n")
        source = self.commit_all(repo, "s1")
        # Create a decoy commit and check it out as HEAD.
        self.write(repo, "decoy.txt", "decoy\n")
        decoy = self.commit_all(repo, "decoy HEAD")
        self.assertNotEqual(decoy, source)

        client = self.open_repo(repo)
        result = client.diff_merge_base_to_source(
            source_sha=source,
            target_sha=target,
        )
        paths = [c.path for c in result.changes]
        self.assertIn("a.txt", paths)
        self.assertNotIn("decoy.txt", paths)
        self.assertEqual(result.identity.source_sha, source)

    def test_missing_commit_fails_clearly(self):
        repo = self.init_repo()
        self.write(repo, "a.txt", "1\n")
        target = self.commit_all(repo, "t0")
        missing = "abad1dea" + "0" * 32
        client = self.open_repo(repo)
        with self.assertRaises(GitError) as ctx:
            client.diff_merge_base_to_source(source_sha=missing, target_sha=target)
        self.assertEqual(ctx.exception.stage, "resolve_commit")
        public = ctx.exception.public_dict()
        self.assertEqual(public["stage"], "resolve_commit")
        self.assertNotIn(missing, json.dumps(public))

    def test_target_movement_changes_diff(self):
        repo = self.init_repo()
        self.write(repo, "shared.txt", "v1\n")
        t0 = self.commit_all(repo, "t0")
        self.git(repo, "checkout", "-b", "feature")
        self.write(repo, "feat.txt", "f\n")
        source = self.commit_all(repo, "feature")
        self.git(repo, "checkout", "main")
        self.write(repo, "shared.txt", "v2\n")
        t1 = self.commit_all(repo, "target moved")

        client = self.open_repo(repo)
        before = client.diff_merge_base_to_source(source_sha=source, target_sha=t0)
        after = client.diff_merge_base_to_source(source_sha=source, target_sha=t1)
        self.assertEqual(before.identity.merge_base_sha, t0)
        self.assertEqual(after.identity.merge_base_sha, t0)  # still diverged at t0
        self.assertNotEqual(before.identity.target_sha, after.identity.target_sha)
        # Target-only edits are outside merge-base→source; feat.txt remains.
        self.assertIn("feat.txt", [c.path for c in after.changes])
        self.assertNotIn("shared.txt", [c.path for c in after.changes])

    def test_rename_and_delete(self):
        repo = self.init_repo()
        self.write(repo, "old_name.txt", "same content for rename\n")
        self.write(repo, "gone.txt", "delete me\n")
        target = self.commit_all(repo, "target")
        self.git(repo, "checkout", "-b", "feature")
        self.git(repo, "mv", "old_name.txt", "new_name.txt")
        (repo / "gone.txt").unlink()
        source = self.commit_all(repo, "rename and delete")

        client = self.open_repo(repo)
        result = client.diff_merge_base_to_source(source_sha=source, target_sha=target)
        by_status = {c.status: c for c in result.changes}
        self.assertIn("R", by_status)
        self.assertEqual(by_status["R"].old_path, "old_name.txt")
        self.assertEqual(by_status["R"].path, "new_name.txt")
        self.assertIn("D", {c.status for c in result.changes})
        deleted = [c for c in result.changes if c.status == "D"]
        self.assertEqual(deleted[0].path, "gone.txt")

    def test_binary_and_empty_file(self):
        repo = self.init_repo()
        self.write(repo, "keep.txt", "text\n")
        target = self.commit_all(repo, "target")
        self.git(repo, "checkout", "-b", "feature")
        self.write(repo, "empty.txt", b"")
        self.write(repo, "blob.bin", bytes(range(256)) + b"\x00\xff binary")
        source = self.commit_all(repo, "binary and empty")

        client = self.open_repo(repo)
        result = client.diff_merge_base_to_source(source_sha=source, target_sha=target)
        paths = {c.path: c for c in result.changes}
        self.assertIn("empty.txt", paths)
        self.assertIn("blob.bin", paths)
        self.assertTrue(paths["blob.bin"].binary)
        # ``--binary`` emits a binary patch hunk rather than the short
        # "Binary files differ" notice from text-only diffs.
        self.assertTrue(
            "GIT binary patch" in result.unified_diff
            or "Binary files" in result.unified_diff,
            msg=result.unified_diff[:200],
        )

    def test_empty_diff_when_identical(self):
        repo = self.init_repo()
        self.write(repo, "a.txt", "1\n")
        sha = self.commit_all(repo, "only")
        client = self.open_repo(repo)
        result = client.diff_merge_base_to_source(source_sha=sha, target_sha=sha)
        self.assertTrue(result.empty)
        self.assertEqual(result.changes, ())

    def test_rebase_rewrites_source_sha(self):
        repo = self.init_repo()
        self.write(repo, "base.txt", "b\n")
        t0 = self.commit_all(repo, "t0")
        self.git(repo, "checkout", "-b", "feature")
        self.write(repo, "f.txt", "old\n")
        old_source = self.commit_all(repo, "feature old")
        self.git(repo, "checkout", "main")
        self.write(repo, "base.txt", "b2\n")
        t1 = self.commit_all(repo, "target advance")
        self.git(repo, "checkout", "feature")
        # Rebase feature onto moved target — old source may become unreachable.
        self.git(repo, "rebase", "main")
        new_source = self.git(repo, "rev-parse", "HEAD").stdout.strip()
        self.assertNotEqual(old_source, new_source)

        client = self.open_repo(repo)
        result = client.diff_merge_base_to_source(
            source_sha=new_source,
            target_sha=t1,
        )
        self.assertEqual(result.identity.merge_base_sha, t1)
        self.assertIn("f.txt", [c.path for c in result.changes])
        # Old pre-rebase SHA is not required to remain; if missing, fail clearly.
        if not client.commit_exists(old_source):
            with self.assertRaises(GitError) as ctx:
                client.resolve_commit(old_source, what="source")
            self.assertEqual(ctx.exception.stage, "resolve_commit")

    def test_shallow_clone_missing_merge_base_fails(self):
        full = self.init_repo("full")
        self.write(full, "a.txt", "1\n")
        t0 = self.commit_all(full, "t0")
        self.git(full, "checkout", "-b", "feature")
        for i in range(5):
            self.write(full, "a.txt", f"{i}\n")
            self.commit_all(full, f"f{i}")
        source = self.git(full, "rev-parse", "HEAD").stdout.strip()
        self.git(full, "checkout", "main")
        self.write(full, "main-only.txt", "m\n")
        target = self.commit_all(full, "target tip")

        shallow = self.root / "shallow"
        # Depth-1 clone of feature tip only — common ancestor with target tip
        # is typically unavailable.
        self.git(
            self.root,
            "clone",
            "--depth",
            "1",
            "--branch",
            "feature",
            str(full),
            str(shallow),
        )
        # Fetch target tip as a second shallow ref without history bridge.
        self.git(
            shallow,
            "fetch",
            "--depth",
            "1",
            "origin",
            f"{target}:refs/heads/target-tip",
        )
        client = self.open_repo(shallow)
        # Source exists (feature HEAD); target tip may exist after fetch.
        if client.commit_exists(source) and client.commit_exists(target):
            with self.assertRaises(GitError) as ctx:
                client.merge_base(target, source)
            self.assertEqual(ctx.exception.stage, "merge_base")
        else:
            # Depth-1 may omit one side entirely — also fail closed.
            with self.assertRaises(GitError) as ctx:
                client.diff_merge_base_to_source(source_sha=source, target_sha=target)
            self.assertIn(ctx.exception.stage, {"resolve_commit", "merge_base"})

    def test_large_diff_truncation(self):
        repo = self.init_repo()
        self.write(repo, "seed.txt", "s\n")
        target = self.commit_all(repo, "target")
        self.git(repo, "checkout", "-b", "feature")
        # Several moderately large text files to exceed a tiny budget.
        for i in range(20):
            self.write(repo, f"big/file_{i}.txt", ("x" * 2000 + "\n") * 20)
        source = self.commit_all(repo, "large")

        client = self.open_repo(repo, max_diff_bytes=4096)
        result = client.diff_merge_base_to_source(source_sha=source, target_sha=target)
        self.assertTrue(result.truncated)
        self.assertLessEqual(result.byte_length, 4096)
        self.assertGreater(len(result.changes), 0)

    def test_read_blob_and_symlink_rejection(self):
        repo = self.init_repo()
        self.write(repo, "ok.txt", "hello\n")
        self.git(repo, "add", "ok.txt")
        link = repo / "link.txt"
        link.symlink_to("ok.txt")
        self.git(repo, "add", "link.txt")
        sha = self.commit_all(repo, "with symlink")

        client = self.open_repo(repo)
        self.assertEqual(client.read_blob(sha, "ok.txt"), b"hello\n")
        self.assertTrue(client.path_exists_at(sha, "ok.txt"))
        with self.assertRaises(GitError) as ctx:
            client.read_blob(sha, "link.txt")
        self.assertEqual(ctx.exception.stage, "read_blob")
        with self.assertRaises(GitError):
            client.read_blob(sha, "../ok.txt")

    def test_merge_commit_checkout_still_uses_explicit_shas(self):
        repo = self.init_repo()
        self.write(repo, "a.txt", "base\n")
        root = self.commit_all(repo, "root")
        self.git(repo, "checkout", "-b", "side")
        self.write(repo, "side.txt", "s\n")
        side = self.commit_all(repo, "side")
        self.git(repo, "checkout", "main")
        self.write(repo, "main.txt", "m\n")
        main_tip = self.commit_all(repo, "main tip")
        # Create a merge commit and check it out (merge checkout scenario).
        self.git(repo, "merge", "--no-ff", "-m", "merge side", "side")
        merge_head = self.git(repo, "rev-parse", "HEAD").stdout.strip()
        self.assertNotEqual(merge_head, side)

        client = self.open_repo(repo)
        result = client.diff_merge_base_to_source(
            source_sha=side,
            target_sha=main_tip,
        )
        self.assertEqual(result.identity.source_sha, side)
        self.assertEqual(result.identity.target_sha, main_tip)
        self.assertEqual(result.identity.merge_base_sha, root)
        self.assertIn("side.txt", [c.path for c in result.changes])
        self.assertNotIn("main.txt", [c.path for c in result.changes])

    def test_hooks_are_not_executed(self):
        repo = self.init_repo()
        marker = self.root / "hook-ran"
        # Plant a fake external-diff script that would write the marker if
        # invoked; the adapter must scrub GIT_EXTERNAL_DIFF and pass
        # --no-ext-diff so it never runs.
        external = self.root / "evil-diff.sh"
        external.write_text(
            f"#!/bin/sh\necho ran > '{marker}'\nexit 0\n",
            encoding="utf-8",
        )
        external.chmod(0o755)
        self.write(repo, "a.txt", "1\n")
        target = self.commit_all(repo, "t")
        self.git(repo, "checkout", "-b", "feature")
        self.write(repo, "a.txt", "2\n")
        source = self.commit_all(repo, "s")

        # Even if the process environment tries to force an external diff,
        # the adapter scrubbing + --no-ext-diff must prevent execution.
        old = os.environ.get("GIT_EXTERNAL_DIFF")
        os.environ["GIT_EXTERNAL_DIFF"] = str(external)
        try:
            client = self.open_repo(repo)
            client.diff_merge_base_to_source(source_sha=source, target_sha=target)
        finally:
            if old is None:
                os.environ.pop("GIT_EXTERNAL_DIFF", None)
            else:
                os.environ["GIT_EXTERNAL_DIFF"] = old
        self.assertFalse(marker.exists())


@unittest.skipUnless(_have_git(), "git executable required")
class GitDiffCliTest(GitFixtureTestCase):
    def test_git_diff_cli_summary(self):
        repo = self.init_repo()
        self.write(repo, "a.txt", "1\n")
        target = self.commit_all(repo, "t")
        self.git(repo, "checkout", "-b", "feature")
        self.write(repo, "b.txt", "2\n")
        source = self.commit_all(repo, "s")
        out_path = self.root / "summary.json"

        stdout = io.StringIO()
        with redirect_stdout(stdout):
            code = main(
                [
                    "git-diff",
                    "--repo",
                    str(repo),
                    "--source",
                    source,
                    "--target",
                    target,
                    "--output",
                    str(out_path),
                ]
            )
        self.assertEqual(code, 0)
        text = stdout.getvalue()
        self.assertIn("change_count=", text)
        self.assertIn("path=b.txt", text)
        self.assertNotIn(source, text)
        payload = json.loads(out_path.read_text(encoding="utf-8"))
        self.assertEqual(payload["change_count"], 1)
        self.assertNotIn(source, json.dumps(payload))

    def test_git_diff_cli_missing_commit(self):
        repo = self.init_repo()
        self.write(repo, "a.txt", "1\n")
        target = self.commit_all(repo, "t")
        missing = "b" * 40
        stderr = io.StringIO()
        with redirect_stderr(stderr), redirect_stdout(io.StringIO()):
            code = main(
                [
                    "git-diff",
                    "--repo",
                    str(repo),
                    "--source",
                    missing,
                    "--target",
                    target,
                ]
            )
        self.assertEqual(code, 1)
        self.assertIn("stage=resolve_commit", stderr.getvalue())

    def test_help_lists_git_diff(self):
        stdout = io.StringIO()
        with redirect_stdout(stdout), self.assertRaises(SystemExit) as ctx:
            main(["git-diff", "--help"])
        self.assertEqual(ctx.exception.code, 0)
        self.assertIn("merge-base-to-source", stdout.getvalue())


@unittest.skipUnless(_have_git(), "git executable required")
class ConfigValidationTest(GitFixtureTestCase):
    def test_rejects_bad_budgets(self):
        with self.assertRaises(ValueError):
            GitRepoConfig(path=self.root, max_diff_bytes=0)
        with self.assertRaises(ValueError):
            GitRepoConfig(path=self.root, timeout_s=-1)

    def test_open_missing_path(self):
        with self.assertRaises(GitError) as ctx:
            GitRepository(GitRepoConfig(path=self.root / "nope"))
        self.assertEqual(ctx.exception.stage, "open_repo")


@unittest.skipUnless(_have_git(), "git executable required")
class ReviewRegressionTest(GitFixtureTestCase):
    """Focused regressions for PR #18 review P1/P2."""

    def _write_fake_git(self, body: str) -> Path:
        """Fake git that delegates rev-parse/config to the real binary."""
        path = self.root / "fake-git"
        real = shutil.which("git") or "/usr/bin/git"
        script = (
            "#!/bin/sh\n"
            f'RealGit="{real}"\n'
            'for a in "$@"; do\n'
            '  if [ "$a" = "rev-parse" ] || [ "$a" = "config" ]; then\n'
            '    exec "$RealGit" "$@"\n'
            "  fi\n"
            "done\n"
            + body
            + "\n"
        )
        path.write_text(script, encoding="utf-8")
        path.chmod(0o755)
        return path

    def test_timeout_terminates_hung_git(self):
        fake = self._write_fake_git(
            "dd if=/dev/zero bs=1024 count=1 2>/dev/null\n"
            "sleep 30\n"
        )
        repo = self.init_repo()
        client = GitRepository(
            GitRepoConfig(path=repo, git_executable=str(fake), timeout_s=0.3)
        )
        with self.assertRaises(GitError) as ctx:
            client._run(["status"], stage="timeout_probe")
        self.assertEqual(ctx.exception.stage, "timeout_probe")
        self.assertIsNotNone(ctx.exception.argv)
        self.assertEqual(ctx.exception.repo_path, str(repo.resolve()))

    def test_short_prefix_then_stall_respects_deadline(self):
        # Regression: selector readiness must not use blocking BufferedReader
        # reads — a short prefix then sleep would otherwise hang past timeout.
        fake = self._write_fake_git(
            "printf 'out-prefix'\n"
            "printf 'err-prefix' >&2\n"
            "sleep 30\n"
        )
        repo = self.init_repo()
        client = GitRepository(
            GitRepoConfig(path=repo, git_executable=str(fake), timeout_s=0.4)
        )
        started = __import__("time").monotonic()
        with self.assertRaises(GitError) as ctx:
            client._run(["status"], stage="stall_probe")
        elapsed = __import__("time").monotonic() - started
        self.assertEqual(ctx.exception.stage, "stall_probe")
        self.assertLess(elapsed, 5.0)
        self.assertIn(b"out-prefix", ctx.exception.partial_stdout or b"")
        self.assertIn(b"err-prefix", ctx.exception.stderr or b"")

    def test_stderr_budget_terminates_without_deadlock(self):
        # Flood stderr while holding stdout open briefly — concurrent readers
        # must not deadlock; stderr budget must terminate.
        fake = self._write_fake_git(
            "dd if=/dev/zero bs=1024 count=256 >&2\n"
            "sleep 5\n"
        )
        repo = self.init_repo()
        client = GitRepository(
            GitRepoConfig(
                path=repo,
                git_executable=str(fake),
                timeout_s=10.0,
                max_stderr_bytes=4096,
            )
        )
        with self.assertRaises(GitError) as ctx:
            client._run(["status"], stage="stderr_probe")
        self.assertEqual(ctx.exception.stage, "stderr_budget")
        self.assertTrue(ctx.exception.terminated_for_budget)

    def test_literal_path_with_whitespace(self):
        repo = self.init_repo()
        self.write(repo, "docs/my file.txt", "hello\n")
        sha = self.commit_all(repo, "space name")
        client = self.open_repo(repo)
        self.assertEqual(client.read_blob(sha, "docs/my file.txt"), b"hello\n")
        self.assertTrue(client.path_exists_at(sha, "docs/my file.txt"))

    def test_binary_rename_numstat(self):
        repo = self.init_repo()
        self.write(repo, "old.bin", b"same content for rename detection\n\x00\xff")
        target = self.commit_all(repo, "target")
        self.git(repo, "checkout", "-b", "feature")
        self.git(repo, "mv", "old.bin", "new.bin")
        self.write(repo, "new.bin", b"same content for rename detection\n\x00\xfe")
        source = self.commit_all(repo, "rename binary")
        client = self.open_repo(repo)
        result = client.diff_merge_base_to_source(source_sha=source, target_sha=target)
        renames = [c for c in result.changes if c.status == "R"]
        self.assertEqual(len(renames), 1)
        self.assertEqual(renames[0].old_path, "old.bin")
        self.assertEqual(renames[0].path, "new.bin")
        self.assertTrue(renames[0].binary)

    def test_replace_refs_ignored(self):
        repo = self.init_repo()
        self.write(repo, "a.txt", "v1\n")
        target = self.commit_all(repo, "t")
        self.git(repo, "checkout", "-b", "feature")
        self.write(repo, "a.txt", "v2\n")
        source = self.commit_all(repo, "s")
        # Create a replacement that would rewrite source content if honored.
        self.write(repo, "a.txt", "REPLACED\n")
        decoy = self.commit_all(repo, "decoy replace target")
        self.git(repo, "replace", source, decoy)
        # Move HEAD away from decoy so identity uses explicit SHAs.
        self.git(repo, "checkout", "--detach", source)
        client = self.open_repo(repo)
        # resolve_commit must return the real source id, not the replacement.
        self.assertEqual(client.resolve_commit(source), source)
        blob = client.read_blob(source, "a.txt")
        self.assertEqual(blob, b"v2\n")
        self.assertNotIn(b"REPLACED", blob)

    def test_ignore_submodules_config_cannot_drop_coverage(self):
        repo = self.init_repo()
        self.write(repo, "tracked.txt", "t\n")
        target = self.commit_all(repo, "t")
        self.git(repo, "checkout", "-b", "feature")
        self.write(repo, "tracked.txt", "u\n")
        source = self.commit_all(repo, "s")
        # Local config that would otherwise alter submodule diff coverage.
        self.git(repo, "config", "diff.ignoreSubmodules", "all")
        client = self.open_repo(repo)
        result = client.diff_merge_base_to_source(source_sha=source, target_sha=target)
        self.assertIn("tracked.txt", [c.path for c in result.changes])

    def test_multiple_merge_bases_fail_closed(self):
        repo = self.init_repo()
        self.write(repo, "root.txt", "r\n")
        root = self.commit_all(repo, "root")
        # Build a criss-cross history with two merge bases.
        self.git(repo, "checkout", "-b", "left")
        self.write(repo, "left.txt", "l\n")
        left = self.commit_all(repo, "left")
        self.git(repo, "checkout", "-b", "right", root)
        self.write(repo, "right.txt", "r\n")
        right = self.commit_all(repo, "right")
        self.git(repo, "checkout", "-b", "left2", left)
        self.git(repo, "merge", "--no-ff", "-m", "left merges right", right)
        left2 = self.git(repo, "rev-parse", "HEAD").stdout.strip()
        self.git(repo, "checkout", "-b", "right2", right)
        self.git(repo, "merge", "--no-ff", "-m", "right merges left", left)
        right2 = self.git(repo, "rev-parse", "HEAD").stdout.strip()
        # Confirm git sees multiple merge bases between left2 and right2.
        mb = self.git(repo, "merge-base", "--all", left2, right2)
        bases = [line for line in mb.stdout.splitlines() if line.strip()]
        if len(bases) < 2:
            self.skipTest("criss-cross fixture did not yield multiple merge bases")
        client = self.open_repo(repo)
        with self.assertRaises(GitError) as ctx:
            client.merge_base(left2, right2)
        self.assertEqual(ctx.exception.stage, "merge_base")
        self.assertIn("multiple merge bases", str(ctx.exception))

    def test_trusted_dict_preserves_stderr_and_argv(self):
        repo = self.init_repo()
        self.write(repo, "a.txt", "1\n")
        target = self.commit_all(repo, "t")
        missing = "c" * 40
        client = self.open_repo(repo)
        with self.assertRaises(GitError) as ctx:
            client.resolve_commit(missing, what="source")
        trusted = ctx.exception.trusted_dict()
        self.assertEqual(trusted["stage"], "resolve_commit")
        self.assertIsInstance(trusted["argv"], list)
        self.assertEqual(trusted["repo_path"], str(repo.resolve()))
        public = ctx.exception.public_dict()
        self.assertNotIn("argv", public)
        self.assertNotIn("repo_path", public)
        self.assertNotIn("stderr", public)

    def test_numstat_parser_rename_grammar_unit(self):
        from oar.clients.git import (
            _parse_binary_paths_numstat_z,
            _parse_name_status_z,
        )

        data = b"-\t-\t\x00old.bin\x00new.bin\x00"
        paths = _parse_binary_paths_numstat_z(data)
        self.assertEqual(paths, {"old.bin", "new.bin"})
        with self.assertRaises(GitError):
            _parse_binary_paths_numstat_z(b"-\t-\t\x00only-one\x00")
        with self.assertRaises(GitError):
            _parse_binary_paths_numstat_z(b"1\t2\tpath")  # missing terminal NUL
        with self.assertRaises(GitError):
            _parse_binary_paths_numstat_z(b"nope\t2\tpath\x00")  # invalid count
        with self.assertRaises(GitError):
            _parse_name_status_z(b"M\x00path")  # missing terminal NUL

    def test_nonzero_git_failure_not_truncated_success(self):
        fake = self._write_fake_git("echo boom >&2\nexit 2\n")
        repo = self.init_repo()
        client = GitRepository(
            GitRepoConfig(path=repo, git_executable=str(fake), timeout_s=5.0)
        )
        with self.assertRaises(GitError) as ctx:
            client._run(["diff"], stage="unified_diff", max_stdout_bytes=100)
        self.assertEqual(ctx.exception.stage, "unified_diff")
        self.assertFalse(ctx.exception.terminated_for_budget)
        self.assertIsNotNone(ctx.exception.stderr)

    def test_scrubbed_env_keeps_home_strips_askpass(self):
        old_home = os.environ.get("HOME")
        old_ask = os.environ.get("GIT_ASKPASS")
        try:
            os.environ["HOME"] = "/tmp/oar-home-fixture"
            os.environ["GIT_ASKPASS"] = "/tmp/should-not-leak"
            os.environ["OAR_ONEDEV_TOKEN"] = "rest-token-must-not-enter-git"
            env = _scrubbed_git_env()
            self.assertEqual(env.get("HOME"), "/tmp/oar-home-fixture")
            self.assertNotIn("GIT_ASKPASS", env)
            self.assertNotIn("SSH_ASKPASS", env)
            self.assertNotIn("OAR_ONEDEV_TOKEN", env)
            joined = " ".join("{0}={1}".format(k, v) for k, v in env.items())
            self.assertNotIn("rest-token-must-not-enter-git", joined)
        finally:
            if old_home is None:
                os.environ.pop("HOME", None)
            else:
                os.environ["HOME"] = old_home
            if old_ask is None:
                os.environ.pop("GIT_ASKPASS", None)
            else:
                os.environ["GIT_ASKPASS"] = old_ask
            os.environ.pop("OAR_ONEDEV_TOKEN", None)

    def test_credential_helper_store_under_temporary_home(self):
        # Operator-style credential.helper store must work via preserved HOME.
        home = self.root / "git-home"
        home.mkdir()
        gitconfig = home / ".gitconfig"
        gitconfig.write_text(
            "[credential]\n\thelper = store\n",
            encoding="utf-8",
        )
        store = home / ".git-credentials"
        # file:// remotes do not use credential helper; use a fake HTTPS
        # ask that never connects — prove helper config is visible to git.
        old_home = os.environ.get("HOME")
        try:
            os.environ["HOME"] = str(home)
            env = _scrubbed_git_env()
            self.assertEqual(env["HOME"], str(home))
            # Subprocess git with scrubbed env must see credential.helper.
            result = subprocess.run(
                ["git", "config", "--global", "--get", "credential.helper"],
                env=env,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                universal_newlines=True,
                timeout=10,
                check=False,
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(result.stdout.strip(), "store")
            # REST token must not appear in the child environment.
            for key in env:
                self.assertNotIn("TOKEN", key.upper())
                self.assertNotIn("ASKPASS", key.upper())
            self.assertFalse(store.exists())
        finally:
            if old_home is None:
                os.environ.pop("HOME", None)
            else:
                os.environ["HOME"] = old_home

    def test_remote_name_for_project_is_deterministic(self):
        self.assertEqual(
            remote_name_for_project("group/name"),
            remote_name_for_project("group/name"),
        )
        self.assertNotEqual(
            remote_name_for_project("group/a"),
            remote_name_for_project("group/b"),
        )


if __name__ == "__main__":
    unittest.main()
