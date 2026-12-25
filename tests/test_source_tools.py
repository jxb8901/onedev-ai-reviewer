"""Synthetic tests for bounded source tools (#87).

Offline only: local temporary repositories with synthetic content,
exercised through the shared read-only tool registry.  Reviewed
content is never executed; no LLM, network or publication is involved.
"""

import hashlib
import json
import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from oar import source_context as source_module
from oar.clients.git import GitError, GitRepoConfig, GitRepository
from oar.source_context import ImmutableSourceContext, SourceLimits
from oar.source_tools import SourceToolLimits, build_source_tool_registry
from oar.tools import ToolControllerError, ToolRegistry


def _have_git():
    return shutil.which("git") is not None


@unittest.skipUnless(_have_git(), "git executable required")
class SourceToolsFixture(unittest.TestCase):
    def setUp(self):
        self._tmpdir = tempfile.TemporaryDirectory(prefix="oar-tools-")
        self.root = Path(self._tmpdir.name)
        self.repo_path = self.root / "repo"
        self.repo_path.mkdir(parents=True)
        self.git("init")
        self.git("config", "user.name", "OAR Fixture")
        self.git("config", "user.email", "oar-fixture@example.invalid")
        self.git("checkout", "-B", "main")

        self.write("src/app.py", "needle one\nplain\nneedle needle\nlast\n")
        self.write("src/util.py", "a.c literal\nabc regex bait\nneedle util\n")
        self.write("README.md", "readme old needle\n")
        self.write("deleted.txt", "gone needle\n")
        self.write("old_name.txt", "renamed needle\n")
        self.write("empty.txt", "")
        self.write("binary.bin", b"\x00needle\x01binary")
        self.write("latin.txt", b"caf\xe9 needle\n")
        self.write("long.txt", ("x" * 300) + " needle " + ("y" * 300) + "\n")
        self.write("many.txt", "".join(
            "line {0} needle\n".format(i) for i in range(1, 41)
        ))
        for i in range(10):
            self.write("pkg/f{0:02d}.txt".format(i), "file {0}\n".format(i))
        os.symlink("src/app.py", str(self.repo_path / "link.py"))
        self.git("add", "-A")
        self.base_sha = self.commit("base")
        self.git(
            "update-index", "--add",
            "--cacheinfo", "160000,{0},sub".format(self.base_sha),
        )
        self.git("commit", "-m", "add gitlink")
        self.base_sha = self.git("rev-parse", "HEAD").stdout.strip()

        self.git("checkout", "-B", "target")
        self.write("src/app.py", "target needle\n")
        self.git("add", "-A")
        self.target_sha = self.commit("target")

        self.git("checkout", "-B", "source", self.base_sha)
        self.write("src/app.py", "needle one\nplain\nneedle needle\nlast\nnew needle\n")
        self.write("added.txt", "added needle\n")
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
        self.registry = build_source_tool_registry(self.context)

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
            cwd=str(self.repo_path), env=env,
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

    def call(self, name, arguments, registry=None, cap=32 * 1024):
        raw = (registry or self.registry).execute(name, arguments, cap)
        self.assertLessEqual(len(raw.encode("utf-8")), cap)
        return json.loads(raw)


class RegistryContractTest(SourceToolsFixture):
    def test_names_specs_and_shared_registry(self):
        self.assertEqual(
            self.registry.names(),
            ("get_file_content", "list_files", "search_code"),
        )
        spec = self.registry.spec("search_code")
        self.assertEqual(spec.required, ("side", "query"))
        self.assertFalse(spec.parameters["additionalProperties"])
        native = self.registry.native_tools()
        self.assertEqual(len(native), 3)
        # Registering into an existing registry combines allowlists;
        # duplicate registration fails closed.
        combined = ToolRegistry()
        build_source_tool_registry(self.context, registry=combined)
        self.assertEqual(combined.names(), self.registry.names())
        with self.assertRaises(ValueError):
            build_source_tool_registry(self.context, registry=combined)

    def test_unknown_extra_and_wrong_type_fail_closed(self):
        with self.assertRaises(ToolControllerError):
            self.registry.execute("shell", {}, 1024)
        with self.assertRaises(ToolControllerError):
            self.registry.execute(
                "get_file_content",
                {"side": "new", "path": "README.md", "ref": "HEAD"},
                1024,
            )
        with self.assertRaises(ToolControllerError):
            self.registry.execute(
                "list_files", {"side": "new", "limit": "5"}, 1024
            )
        with self.assertRaises(ToolControllerError):
            self.registry.execute(
                "list_files", {"side": "new", "limit": True}, 1024
            )

    def test_invalid_limits_rejected(self):
        with self.assertRaises(ValueError):
            SourceToolLimits(max_output_bytes=10)
        with self.assertRaises(ValueError):
            SourceToolLimits(default_list_limit=300, max_list_limit=200)
        with self.assertRaises(ValueError):
            build_source_tool_registry(self.context, max_result_bytes=100)
        with self.assertRaises(ValueError):
            build_source_tool_registry(object())


class GetFileContentTest(SourceToolsFixture):
    def test_old_new_range_and_identity(self):
        old = self.call("get_file_content", {"side": "old", "path": "src/app.py"})
        self.assertEqual(old["status"], "complete")
        self.assertEqual(old["commit_sha"], self.base_sha)
        self.assertNotIn("new needle", old["text"])
        new = self.call(
            "get_file_content",
            {"side": "new", "path": "src/app.py", "start_line": 3, "end_line": 3},
        )
        self.assertEqual(new["text"], "needle needle\n")
        self.assertEqual(new["identity"]["commit_sha"], self.source_sha)
        self.assertEqual(
            (new["identity"]["start_line"], new["identity"]["end_line"]), (3, 3)
        )
        self.assertEqual(
            new["identity"]["content_digest"],
            "sha256:" + hashlib.sha256(b"needle needle\n").hexdigest(),
        )
        self.assertEqual(new["total_lines"], 5)
        self.assertFalse(new["truncated"])

    def test_absent_renamed_deleted_and_empty(self):
        deleted = self.call(
            "get_file_content", {"side": "new", "path": "deleted.txt"}
        )
        self.assertEqual(deleted["status"], "absent")
        self.assertIsNone(deleted["text"])
        renamed_old = self.call(
            "get_file_content", {"side": "old", "path": "new_name.txt"}
        )
        self.assertEqual(renamed_old["status"], "absent")
        empty = self.call(
            "get_file_content", {"side": "new", "path": "empty.txt"}
        )
        self.assertEqual(empty["status"], "complete")
        self.assertEqual(empty["text"], "")
        self.assertIsNone(empty["identity"]["start_line"])

    def test_denials_are_explicit_and_sanitized(self):
        cases = [
            ({"side": "HEAD", "path": "README.md"}, "invalid_side"),
            ({"side": "new", "path": "../secret"}, "invalid_path"),
            ({"side": "new", "path": "/etc/passwd"}, "invalid_path"),
            ({"side": "new", "path": ":(glob)**"}, "invalid_path"),
            ({"side": "new", "path": "binary.bin"}, "binary"),
            ({"side": "new", "path": "latin.txt"}, "unsupported_encoding"),
            ({"side": "new", "path": "link.py"}, "symlink"),
            ({"side": "new", "path": "sub"}, "gitlink"),
            ({"side": "new", "path": "src"}, "non_regular"),
            (
                {"side": "new", "path": "README.md",
                 "start_line": 5, "end_line": 2},
                "invalid_line_range",
            ),
        ]
        for arguments, reason in cases:
            result = self.call("get_file_content", arguments)
            self.assertEqual(result["status"], "denied", arguments)
            self.assertEqual(result["reason_code"], reason, arguments)
            self.assertIsNone(result["text"])
        traversal = self.call(
            "get_file_content", {"side": "new", "path": "../secret"}
        )
        self.assertIsNone(traversal["path"])

    def test_output_framing_shrinks_by_lines(self):
        registry = build_source_tool_registry(
            self.context, max_result_bytes=768
        )
        # One tool call must read the blob exactly once: shrinking to
        # the output cap works from the first read, never re-reading
        # Git (which would reset the deadline and amplify I/O).
        with mock.patch.object(
            self.repository, "read_blob_id",
            wraps=self.repository.read_blob_id,
        ) as read_blob, mock.patch.object(
            self.context, "read", wraps=self.context.read
        ) as context_read:
            result = self.call(
                "get_file_content",
                {"side": "new", "path": "many.txt"},
                registry=registry, cap=768,
            )
        self.assertEqual(context_read.call_count, 1)
        self.assertEqual(read_blob.call_count, 1)
        # Shrunk slice identity is exact for the returned text.
        self.assertEqual(result["identity"]["start_line"], 1)
        self.assertEqual(
            result["identity"]["end_line"],
            result["text"].count("\n"),
        )
        self.assertEqual(
            result["identity"]["content_digest"],
            "sha256:"
            + hashlib.sha256(result["text"].encode("utf-8")).hexdigest(),
        )
        self.assertTrue(result["text"].endswith("\n"))
        self.assertEqual(result["status"], "truncated")
        self.assertTrue(result["output_truncated"])
        self.assertEqual(result["reason_code"], "output_budget")
        self.assertLess(result["identity"]["end_line"], 40)
        self.assertEqual(result["total_lines"], 40)
        # Continuation by explicit next range works.
        nxt = self.call(
            "get_file_content",
            {
                "side": "new", "path": "many.txt",
                "start_line": result["identity"]["end_line"] + 1,
                "end_line": result["identity"]["end_line"] + 2,
            },
            registry=registry, cap=768,
        )
        self.assertEqual(nxt["status"], "complete")


class ListFilesTest(SourceToolsFixture):
    def test_root_listing_order_and_nonregular(self):
        result = self.call("list_files", {"side": "new", "limit": 100})
        self.assertEqual(result["status"], "complete")
        self.assertTrue(result["enumeration_complete"])
        paths = [entry["path"] for entry in result["entries"]]
        self.assertEqual(result["total_entries"], len(paths))
        self.assertIn("added.txt", paths)
        self.assertNotIn("deleted.txt", paths)
        self.assertIn("new_name.txt", paths)
        by_path = {entry["path"]: entry for entry in result["entries"]}
        self.assertEqual(by_path["link.py"]["kind"], "symlink")
        self.assertFalse(by_path["link.py"]["readable"])
        self.assertEqual(by_path["sub"]["kind"], "gitlink")
        self.assertFalse(by_path["sub"]["readable"])
        self.assertTrue(by_path["src/app.py"]["readable"])
        # Deterministic: a repeat call returns identical ordering.
        again = self.call("list_files", {"side": "new", "limit": 100})
        self.assertEqual(
            [entry["path"] for entry in again["entries"]], paths
        )
        old = self.call("list_files", {"side": "old", "limit": 100})
        old_paths = [entry["path"] for entry in old["entries"]]
        self.assertIn("deleted.txt", old_paths)
        self.assertNotIn("added.txt", old_paths)

    def test_prefix_exact_file_and_absent(self):
        result = self.call(
            "list_files", {"side": "new", "prefix": "src", "limit": 100}
        )
        self.assertEqual(
            [entry["path"] for entry in result["entries"]],
            ["src/app.py", "src/util.py"],
        )
        exact = self.call(
            "list_files", {"side": "new", "prefix": "README.md"}
        )
        self.assertEqual(
            [entry["path"] for entry in exact["entries"]], ["README.md"]
        )
        absent = self.call(
            "list_files", {"side": "new", "prefix": "no/such/dir"}
        )
        self.assertEqual(absent["status"], "absent")
        self.assertEqual(absent["entries"], [])
        denied = self.call(
            "list_files", {"side": "new", "prefix": "../etc"}
        )
        self.assertEqual(denied["status"], "denied")
        self.assertEqual(denied["reason_code"], "invalid_path")
        link = self.call("list_files", {"side": "new", "prefix": "link.py"})
        self.assertEqual(link["status"], "denied")
        self.assertEqual(link["reason_code"], "symlink")

    def test_pagination_is_deterministic(self):
        seen = []
        offset = 0
        for _ in range(10):
            page = self.call(
                "list_files",
                {"side": "new", "prefix": "pkg", "offset": offset, "limit": 3},
            )
            self.assertEqual(page["status"], "complete")
            seen.extend(entry["path"] for entry in page["entries"])
            if not page["has_more"]:
                self.assertIsNone(page["next_offset"])
                self.assertEqual(page["total_entries"], 10)
                break
            offset = page["next_offset"]
        self.assertEqual(
            seen, ["pkg/f{0:02d}.txt".format(i) for i in range(10)]
        )
        beyond = self.call(
            "list_files", {"side": "new", "prefix": "pkg", "offset": 50}
        )
        self.assertEqual(beyond["entries"], [])
        self.assertFalse(beyond["has_more"])

    def test_invalid_pagination_and_output_framing(self):
        for arguments in (
            {"side": "new", "limit": 0},
            {"side": "new", "limit": 201},
            {"side": "new", "offset": -1},
            {"side": "new", "offset": 10001},
        ):
            result = self.call("list_files", arguments)
            self.assertEqual(result["status"], "denied", arguments)
            self.assertEqual(result["reason_code"], "invalid_pagination")
        registry = build_source_tool_registry(
            self.context, max_result_bytes=1024
        )
        page = self.call(
            "list_files", {"side": "new", "limit": 100},
            registry=registry, cap=1024,
        )
        self.assertEqual(page["status"], "truncated")
        self.assertEqual(page["reason_code"], "output_budget")
        self.assertTrue(page["has_more"])
        self.assertEqual(page["next_offset"], page["returned"])


class SearchCodeTest(SourceToolsFixture):
    def test_literal_repeated_and_identity(self):
        result = self.call(
            "search_code",
            {"side": "new", "query": "needle", "prefix": "src/app.py"},
        )
        self.assertEqual(result["status"], "complete")
        self.assertTrue(result["exhaustive"])
        positions = [(m["line"], m["column"]) for m in result["matches"]]
        self.assertEqual(positions, [(1, 1), (3, 1), (3, 8), (5, 5)])
        match = result["matches"][1]
        self.assertEqual(match["identity"]["path"], "src/app.py")
        self.assertEqual(
            match["identity"]["content_digest"],
            "sha256:" + hashlib.sha256(b"needle needle\n").hexdigest(),
        )
        # Literal, not regex: "a.c" must not match "abc".
        literal = self.call(
            "search_code", {"side": "new", "query": "a.c", "prefix": "src"}
        )
        self.assertEqual(
            [(m["path"], m["line"]) for m in literal["matches"]],
            [("src/util.py", 1)],
        )

    def test_old_new_and_scope(self):
        old = self.call(
            "search_code",
            {"side": "old", "query": "needle", "prefix": "deleted.txt"},
        )
        self.assertEqual(len(old["matches"]), 1)
        self.assertEqual(old["commit_sha"], self.base_sha)
        new = self.call(
            "search_code",
            {"side": "new", "query": "needle", "prefix": "deleted.txt"},
        )
        self.assertEqual(new["status"], "absent")
        scoped = self.call(
            "search_code", {"side": "new", "query": "needle", "prefix": "pkg"}
        )
        self.assertEqual(scoped["matches"], [])
        self.assertTrue(scoped["exhaustive"])

    def test_omitted_binary_and_nonregular_explicit(self):
        result = self.call(
            "search_code", {"side": "new", "query": "needle", "limit": 100}
        )
        self.assertFalse(result["exhaustive"])
        self.assertTrue(result["scan_complete"])
        self.assertGreaterEqual(result["files_omitted"], 3)
        self.assertEqual(result["omitted_by_reason"].get("binary"), 1)
        self.assertEqual(
            result["omitted_by_reason"].get("unsupported_encoding"), 1
        )
        self.assertEqual(result["omitted_by_reason"].get("symlink"), 1)
        self.assertEqual(result["omitted_by_reason"].get("gitlink"), 1)
        paths = {m["path"] for m in result["matches"]}
        self.assertNotIn("binary.bin", paths)
        # Attempted = readable scanned + decode-denied (binary/latin);
        # non-regular entries are omitted without a blob read.
        self.assertEqual(
            result["files_attempted"], result["files_scanned"] + 2
        )
        self.assertGreater(result["bytes_scanned"], 0)

    def test_pagination_and_huge_results(self):
        first = self.call(
            "search_code",
            {"side": "new", "query": "needle", "prefix": "many.txt",
             "limit": 10},
        )
        self.assertEqual(first["status"], "truncated")
        self.assertTrue(first["has_more"])
        self.assertEqual(first["next_offset"], 10)
        self.assertFalse(first["exhaustive"])
        second = self.call(
            "search_code",
            {"side": "new", "query": "needle", "prefix": "many.txt",
             "offset": first["next_offset"], "limit": 10},
        )
        self.assertEqual(second["matches"][0]["line"], 11)
        last = self.call(
            "search_code",
            {"side": "new", "query": "needle", "prefix": "many.txt",
             "offset": 35, "limit": 10},
        )
        self.assertEqual(last["status"], "complete")
        self.assertEqual(len(last["matches"]), 5)
        self.assertFalse(last["has_more"])

    def test_scan_budgets_truncate_truthfully(self):
        limits = SourceToolLimits(max_entries_scanned=3)
        registry = build_source_tool_registry(self.context, limits=limits)
        result = self.call(
            "search_code", {"side": "new", "query": "needle"},
            registry=registry,
        )
        self.assertEqual(result["status"], "truncated")
        self.assertEqual(result["reason_code"], "entry_budget")
        self.assertFalse(result["scan_complete"])
        self.assertFalse(result["exhaustive"])
        self.assertIsNone(result["next_offset"])

        limits = SourceToolLimits(max_bytes_scanned=10)
        registry = build_source_tool_registry(self.context, limits=limits)
        result = self.call(
            "search_code",
            {"side": "new", "query": "needle", "prefix": "src"},
            registry=registry,
        )
        self.assertEqual(result["status"], "truncated")
        self.assertEqual(result["reason_code"], "scan_budget")
        self.assertFalse(result["exhaustive"])

    def test_decode_denied_blobs_consume_scan_byte_budget(self):
        # Three individually-allowed 600-byte blobs under a 1300-byte
        # scan cap: the binary and invalid-UTF-8 blobs are actually
        # read before decode denial, so their bytes are reserved and
        # the third blob is never read.  The result is truncated
        # (scan_budget), never complete/exhaustive.
        entries = [
            ("blob", "100644", "a" * 40, 600, "bin/a.bin"),
            ("blob", "100644", "b" * 40, 600, "bin/b.bin"),
            ("blob", "100644", "c" * 40, 600, "bin/c.bin"),
        ]
        blobs = {
            "a" * 40: b"\x00" + b"x" * 599,
            "b" * 40: b"\xff" * 600,
            "c" * 40: b"needle\n" + b"y" * 593,
        }
        limits = SourceToolLimits(max_bytes_scanned=1300)
        registry = build_source_tool_registry(self.context, limits=limits)
        with mock.patch.object(
            self.repository, "tree_entries_at",
            return_value=(entries, False),
        ), mock.patch.object(
            self.repository, "read_blob_id",
            side_effect=lambda object_id, max_bytes, timeout_s=None: (
                blobs[object_id]
            ),
        ) as read_blob:
            result = self.call(
                "search_code", {"side": "new", "query": "needle"},
                registry=registry,
            )
        self.assertEqual(read_blob.call_count, 2)
        self.assertEqual(result["status"], "truncated")
        self.assertEqual(result["reason_code"], "scan_budget")
        self.assertFalse(result["scan_complete"])
        self.assertFalse(result["exhaustive"])
        self.assertEqual(result["files_attempted"], 2)
        self.assertEqual(result["files_scanned"], 0)
        self.assertEqual(result["bytes_scanned"], 1200)
        self.assertEqual(result["omitted_by_reason"].get("binary"), 1)
        self.assertEqual(
            result["omitted_by_reason"].get("unsupported_encoding"), 1
        )
        self.assertEqual(result["matches"], [])

    def _mocked_search(self, data, context=None, **kwargs):
        entries = [("blob", "100644", "d" * 40, len(data), "long.txt")]
        with mock.patch.object(
            self.repository, "tree_entries_at",
            return_value=(entries, False),
        ), mock.patch.object(
            self.repository, "read_blob_id",
            return_value=data,
        ):
            return (context or self.context).search(
                "new", "needle", **kwargs
            )

    def test_long_line_many_matches_digest_computed_once(self):
        # One long line, many matches: the exact-line evidence digest
        # is computed once per line, not re-encoded/hashed per match.
        line = ("needle " * 20000) + "\n"
        digest_calls = []
        original_digest = source_module._digest

        def counting_digest(data):
            digest_calls.append(len(data))
            return original_digest(data)

        try:
            source_module._digest = counting_digest
            result = self._mocked_search(
                line.encode("utf-8"), max_matches=200
            )
        finally:
            source_module._digest = original_digest
        self.assertEqual(result.status, "truncated")
        self.assertEqual(result.reason_code, "result_budget")
        self.assertTrue(result.has_more)
        self.assertEqual(len(result.matches), 200)
        self.assertEqual(digest_calls, [len(line.encode("utf-8"))])
        expected = (
            "sha256:" + hashlib.sha256(line.encode("utf-8")).hexdigest()
        )
        self.assertEqual(
            {m.identity.content_digest for m in result.matches},
            {expected},
        )
        self.assertEqual(result.matches[-1].column, 199 * 7 + 1)
        self.assertEqual(result.matches[0].line_chars, len(line) - 1)
        self.assertLessEqual(len(result.matches[0].excerpt), 200)

    def test_long_line_match_loop_deadline_timeout_partial(self):
        # Mock clock: each returned match advances time past the
        # deadline; the periodic in-loop check must stop the search
        # as truncated/timeout with partial evidence, instead of
        # scanning every match on the line first.
        line = ("needle " * 5000) + "\n"
        clock = [1000.0]

        class _Clock(object):
            @staticmethod
            def monotonic():
                return clock[0]

        original_match = ImmutableSourceContext._match
        returned = [0]

        def advancing_match(*args):
            returned[0] += 1
            clock[0] += 1.0
            return original_match(*args)

        original_time = source_module.time
        try:
            source_module.time = _Clock
            self.context._match = advancing_match
            result = self._mocked_search(
                line.encode("utf-8"), max_matches=500
            )
        finally:
            source_module.time = original_time
            del self.context._match
        self.assertEqual(result.status, "truncated")
        self.assertEqual(result.reason_code, "timeout")
        self.assertFalse(result.exhaustive)
        self.assertFalse(result.scan_complete)
        self.assertFalse(result.has_more)
        self.assertGreater(len(result.matches), 0)
        self.assertLessEqual(len(result.matches), 64)
        self.assertEqual(result.matches_seen, len(result.matches))
        self.assertEqual(returned[0], len(result.matches))

    def test_page_full_past_deadline_is_timeout_not_result_budget(self):
        # The page fills exactly as the deadline passes: reaching the
        # page limit must not mask the timeout as result_budget.
        line = ("needle " * 100) + "\n"
        clock = [1000.0]

        class _Clock(object):
            @staticmethod
            def monotonic():
                return clock[0]

        original_match = ImmutableSourceContext._match
        returned = [0]

        def advancing_match(*args):
            returned[0] += 1
            if returned[0] == 5:
                clock[0] += 60.0
            return original_match(*args)

        original_time = source_module.time
        try:
            source_module.time = _Clock
            self.context._match = advancing_match
            result = self._mocked_search(
                line.encode("utf-8"), max_matches=5
            )
        finally:
            source_module.time = original_time
            del self.context._match
        self.assertEqual(result.status, "truncated")
        self.assertEqual(result.reason_code, "timeout")
        self.assertTrue(result.has_more)
        self.assertEqual(len(result.matches), 5)
        self.assertEqual(result.matches_seen, 6)
        self.assertFalse(result.exhaustive)

    def test_offset_skip_long_line_deadline_timeout(self):
        # Skipping a large offset over one long line returns no
        # matches (and computes no digest), but the periodic deadline
        # check still bounds the loop.
        line = ("needle " * 20000) + "\n"
        clock = [1000.0]

        class _Clock(object):
            @staticmethod
            def monotonic():
                value = clock[0]
                clock[0] += 10.0
                return value

        context = ImmutableSourceContext(
            self.repository, self.identity,
            limits=SourceLimits(deadline_s=100.0),
        )
        original_time = source_module.time
        try:
            source_module.time = _Clock
            result = self._mocked_search(
                line.encode("utf-8"), context=context,
                offset=10000, max_matches=10,
            )
        finally:
            source_module.time = original_time
        self.assertEqual(result.status, "truncated")
        self.assertEqual(result.reason_code, "timeout")
        self.assertEqual(result.matches, ())
        self.assertLess(result.matches_seen, 5000)
        self.assertFalse(result.exhaustive)

    def test_oversized_file_omitted(self):
        context = ImmutableSourceContext(
            self.repository, self.identity,
            limits=SourceLimits(max_file_bytes=64),
        )
        registry = build_source_tool_registry(context)
        result = self.call(
            "search_code",
            {"side": "new", "query": "needle", "prefix": "many.txt"},
            registry=registry,
        )
        self.assertEqual(result["matches"], [])
        self.assertEqual(result["omitted_by_reason"].get("oversized_file"), 1)
        self.assertFalse(result["exhaustive"])

    def test_invalid_query_and_pagination(self):
        for query in ("", "a\nb", "x" * 257):
            result = self.call(
                "search_code", {"side": "new", "query": query}
            )
            self.assertEqual(result["status"], "denied")
            self.assertEqual(result["reason_code"], "invalid_query")
        result = self.call(
            "search_code", {"side": "new", "query": "needle", "limit": 0}
        )
        self.assertEqual(result["reason_code"], "invalid_pagination")
        # Shell/regex metacharacters are inert literal text.
        result = self.call(
            "search_code",
            {"side": "new", "query": "$(rm -rf /); needle|.*", "prefix": "src"},
        )
        self.assertEqual(result["matches"], [])
        self.assertTrue(result["exhaustive"])

    def test_excerpt_and_output_framing_bounds(self):
        result = self.call(
            "search_code",
            {"side": "new", "query": "needle", "prefix": "long.txt"},
        )
        match = result["matches"][0]
        self.assertTrue(match["excerpt_truncated"])
        self.assertLessEqual(len(match["excerpt"]), 200)
        self.assertIn("needle", match["excerpt"])
        self.assertGreater(match["line_chars"], 600)
        registry = build_source_tool_registry(
            self.context, max_result_bytes=1024
        )
        page = self.call(
            "search_code",
            {"side": "new", "query": "needle", "prefix": "many.txt",
             "limit": 50},
            registry=registry, cap=1024,
        )
        self.assertEqual(page["status"], "truncated")
        self.assertLess(page["returned"], 50)
        self.assertTrue(page["has_more"])
        self.assertEqual(page["next_offset"], page["returned"])


class SafetyTest(SourceToolsFixture):
    def test_zero_mutation_and_working_tree_ignored(self):
        before_status = self.git("status", "--porcelain").stdout
        before_head = self.git("rev-parse", "HEAD").stdout
        self.write("src/app.py", "working tree needle changed\n")
        result = self.call(
            "get_file_content", {"side": "new", "path": "src/app.py"}
        )
        self.assertNotIn("working tree", result["text"])
        self.call("list_files", {"side": "new"})
        self.call("search_code", {"side": "new", "query": "needle"})
        self.assertEqual(self.git("rev-parse", "HEAD").stdout, before_head)
        after_status = self.git("status", "--porcelain").stdout
        self.assertNotEqual(after_status, before_status)  # only our edit
        self.assertIn("src/app.py", after_status)

    def test_timeout_and_git_failure_sanitized(self):
        timeout = GitError(
            "git command timed out", stage="ls_tree",
            classification="timeout",
        )
        with mock.patch.object(
            self.repository, "tree_entries_at", side_effect=timeout
        ):
            listed = self.call("list_files", {"side": "new"})
            searched = self.call(
                "search_code", {"side": "new", "query": "needle"}
            )
        self.assertEqual(listed["status"], "denied")
        self.assertEqual(listed["reason_code"], "timeout")
        self.assertEqual(searched["status"], "denied")
        self.assertEqual(searched["reason_code"], "timeout")
        self.assertFalse(searched["exhaustive"])

        failure = GitError(
            "boom /private/path token=secret", stage="ls_tree"
        )
        with mock.patch.object(
            self.repository, "tree_entries_at", side_effect=failure
        ):
            listed = self.call("list_files", {"side": "new"})
        self.assertEqual(listed["reason_code"], "git_failure")
        self.assertNotIn("secret", json.dumps(listed))
        self.assertNotIn("/private/path", json.dumps(listed))

    def test_malformed_tree_entries_denied(self):
        malformed = ([("blob", "100644", "not-a-sha", 3, "x.txt")], False)
        with mock.patch.object(
            self.repository, "tree_entries_at", return_value=malformed
        ):
            listed = self.call("list_files", {"side": "new"})
        self.assertEqual(listed["status"], "denied")
        self.assertEqual(listed["reason_code"], "malformed_object")
        self.assertEqual(listed["entries"], [])


if __name__ == "__main__":
    unittest.main()
