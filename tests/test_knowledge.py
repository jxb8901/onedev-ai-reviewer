"""OAR-10 knowledge loader & context budget — synthetic fixtures only."""


from typing import Dict, Optional

import io
import json
import os
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path

from oar.cli import main
from oar.config import ConfigError, parse_config
from oar.knowledge import (
    ContextBudget,
    DEFAULT_MAX_FILE_BYTES,
    FileKnowledgeProvider,
    KnowledgeError,
    KnowledgeSpec,
    estimate_review_overhead_bytes,
    validate_knowledge_relative_path,
)
from oar.llm import MockLLMClient
from oar.reviewer import (
    CONTEXT_OUTPUT_RESERVE_TOKENS,
    CONTEXT_SAFETY_MARGIN_TOKENS,
    KnowledgeItem,
    ReviewEngine,
    ReviewInput,
    measure_prompt_bytes,
)

SRC = "a" * 40
TGT = "b" * 40
BASE = "c" * 40
DIFF = "diff --git a/app.py b/app.py\n+print(1)\n"


def make_input(**overrides) -> ReviewInput:
    base = dict(
        project="group/name",
        pr_number=7,
        title="t",
        description="d",
        source_sha=SRC,
        target_sha=TGT,
        merge_base_sha=BASE,
        diff=DIFF,
        changed_paths=("app.py",),
        diff_complete=True,
        diff_truncated=False,
        diff_empty=False,
        diff_byte_length=len(DIFF.encode()),
        diff_evidence_source="test",
    )
    base.update(overrides)
    return ReviewInput(**base)


def result_json() -> str:
    return json.dumps(
        {
            "version": 1,
            "summary": "ok",
            "coverage": "complete",
            "findings": [],
        }
    )


class PathValidationTests(unittest.TestCase):
    def test_rejects_traversal_absolute_and_non_md(self) -> None:
        bad = [
            "",
            "/etc/passwd.md",
            "../secret.md",
            "foo/../bar.md",
            "foo/./x.md",
            "foo//x.md",
            "~/.ssh/id.md",
            "C:\\windows\\x.md",
            "a\\b.md",  # backslash rejected (no collision with a/b.md)
            "nope.txt",
            ".md",
            "a" * 300 + ".md",
            "has\x00null.md",
        ]
        for path in bad:
            with self.subTest(path=path):
                with self.assertRaises(KnowledgeError):
                    validate_knowledge_relative_path(path)

    def test_accepts_nested_md(self) -> None:
        self.assertEqual(
            validate_knowledge_relative_path("rules/always.md"),
            "rules/always.md",
        )


class LoaderTests(unittest.TestCase):
    def _root(self, files: Dict[str, str]) -> tempfile.TemporaryDirectory:
        tmp = tempfile.TemporaryDirectory()
        root = Path(tmp.name)
        for rel, body in files.items():
            path = root / rel
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(body, encoding="utf-8")
        return tmp

    def test_loads_mandatory_and_optional(self) -> None:
        with self._root(
            {"always.md": "must", "style.md": "opt"}
        ) as tmp:
            provider = FileKnowledgeProvider(
                KnowledgeSpec(
                    root=Path(tmp),
                    mandatory=("always.md",),
                    optional=("style.md",),
                )
            )
            items, manifest = provider.load_with_manifest()
            self.assertEqual(
                [i.name for i in items], ["always.md", "style.md"]
            )
            self.assertTrue(items[0].mandatory)
            self.assertFalse(items[1].mandatory)
            self.assertEqual(len(manifest.selected), 2)
            self.assertEqual(manifest.skipped, ())
            self.assertTrue(manifest.content_digest)
            self.assertEqual(manifest.estimated_tokens, len(b"must") + len(b"opt"))

    def test_missing_mandatory_is_incomplete(self) -> None:
        with self._root({}) as tmp:
            provider = FileKnowledgeProvider(
                KnowledgeSpec(
                    root=Path(tmp),
                    mandatory=("missing.md",),
                )
            )
            with self.assertRaises(KnowledgeError) as ctx:
                provider.load_with_manifest()
            self.assertTrue(ctx.exception.incomplete)
            self.assertEqual(ctx.exception.path, "missing.md")

    def test_missing_optional_is_skipped(self) -> None:
        with self._root({"always.md": "x"}) as tmp:
            provider = FileKnowledgeProvider(
                KnowledgeSpec(
                    root=Path(tmp),
                    mandatory=("always.md",),
                    optional=("gone.md",),
                )
            )
            items, manifest = provider.load_with_manifest()
            self.assertEqual([i.name for i in items], ["always.md"])
            self.assertEqual(manifest.skipped[0].path, "gone.md")
            self.assertEqual(manifest.skipped[0].reason, "missing")

    def test_duplicate_selection_rejected(self) -> None:
        with self.assertRaises(KnowledgeError) as ctx:
            KnowledgeSpec(
                root=Path("/tmp"),
                mandatory=("a.md",),
                optional=("a.md",),
            )
        self.assertIn("duplicate", str(ctx.exception))

    def test_symlink_leaf_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            target = root / "real.md"
            target.write_text("secret", encoding="utf-8")
            link = root / "link.md"
            link.symlink_to(target)
            provider = FileKnowledgeProvider(
                KnowledgeSpec(root=root, mandatory=("link.md",))
            )
            with self.assertRaises(KnowledgeError) as ctx:
                provider.load_with_manifest()
            self.assertIn("symlink", str(ctx.exception).lower())

    def test_symlink_escape_optional_skipped(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "knowledge"
            root.mkdir()
            outside = Path(tmp) / "outside.md"
            outside.write_text("leak", encoding="utf-8")
            (root / "ok.md").write_text("ok", encoding="utf-8")
            link = root / "escape.md"
            link.symlink_to(outside)
            provider = FileKnowledgeProvider(
                KnowledgeSpec(
                    root=root,
                    mandatory=("ok.md",),
                    optional=("escape.md",),
                )
            )
            items, manifest = provider.load_with_manifest()
            self.assertEqual([i.name for i in items], ["ok.md"])
            self.assertEqual(manifest.skipped[0].reason, "symlink")

    def test_traversal_path_rejected_before_read(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaises(KnowledgeError):
                KnowledgeSpec(
                    root=Path(tmp),
                    mandatory=("../etc/passwd.md",),
                )

    def test_oversized_mandatory_not_truncated(self) -> None:
        with self._root({"big.md": "x" * 100}) as tmp:
            provider = FileKnowledgeProvider(
                KnowledgeSpec(
                    root=Path(tmp),
                    mandatory=("big.md",),
                    max_file_bytes=50,
                    max_total_bytes=200,
                )
            )
            with self.assertRaises(KnowledgeError) as ctx:
                provider.load_with_manifest()
            self.assertTrue(ctx.exception.incomplete)
            self.assertIn("not truncated", str(ctx.exception))

    def test_oversized_optional_skipped(self) -> None:
        with self._root(
            {"always.md": "ok", "big.md": "y" * 100}
        ) as tmp:
            provider = FileKnowledgeProvider(
                KnowledgeSpec(
                    root=Path(tmp),
                    mandatory=("always.md",),
                    optional=("big.md",),
                    max_file_bytes=50,
                    max_total_bytes=200,
                )
            )
            items, manifest = provider.load_with_manifest()
            self.assertEqual([i.name for i in items], ["always.md"])
            self.assertEqual(manifest.skipped[0].reason, "oversized_file")

    def test_optional_omitted_when_diff_consumes_budget(self) -> None:
        # Oversized "diff" via already_used_bytes: mandatory fits,
        # optional does not.
        with self._root(
            {
                "always.md": "A" * 20,
                "style.md": "B" * 40,
            }
        ) as tmp:
            # limit 100, reserve 30, margin 10 → available 60
            # already_used 35 → remaining 25 → mandatory 20 fits,
            # optional 40 omitted.
            provider = FileKnowledgeProvider(
                KnowledgeSpec(
                    root=Path(tmp),
                    mandatory=("always.md",),
                    optional=("style.md",),
                    max_file_bytes=100,
                    max_total_bytes=100,
                ),
                budget=ContextBudget(
                    context_limit_tokens=100,
                    output_reserve_tokens=30,
                    safety_margin_tokens=10,
                    already_used_bytes=35,
                ),
            )
            items, manifest = provider.load_with_manifest()
            self.assertEqual([i.name for i in items], ["always.md"])
            self.assertEqual(len(manifest.skipped), 1)
            self.assertEqual(manifest.skipped[0].reason, "budget")
            self.assertEqual(manifest.skipped[0].estimated_bytes, 40)
            self.assertEqual(manifest.available_bytes, 25)

    def test_mandatory_exceeds_budget_incomplete(self) -> None:
        with self._root({"always.md": "Z" * 50}) as tmp:
            provider = FileKnowledgeProvider(
                KnowledgeSpec(
                    root=Path(tmp),
                    mandatory=("always.md",),
                    max_file_bytes=100,
                    max_total_bytes=100,
                ),
                budget=ContextBudget(
                    context_limit_tokens=80,
                    output_reserve_tokens=20,
                    safety_margin_tokens=10,
                    already_used_bytes=40,  # available = 10
                ),
            )
            with self.assertRaises(KnowledgeError) as ctx:
                provider.load_with_manifest()
            self.assertTrue(ctx.exception.incomplete)
            self.assertIn("not truncated", str(ctx.exception))

    def test_symlink_root_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            real = Path(tmp) / "real"
            real.mkdir()
            (real / "a.md").write_text("x", encoding="utf-8")
            link = Path(tmp) / "link"
            link.symlink_to(real)
            provider = FileKnowledgeProvider(
                KnowledgeSpec(root=link, mandatory=("a.md",))
            )
            with self.assertRaises(KnowledgeError) as ctx:
                provider.load_with_manifest()
            self.assertIn("symbolic link", str(ctx.exception))


class ConfigKnowledgeTests(unittest.TestCase):
    def test_knowledge_section_parsed(self) -> None:
        raw = {
            "version": 1,
            "models": {"qwen": {}},
            "knowledge": {
                "root": "/data/oar/knowledge",
                "mandatory": ["always.md"],
                "optional": ["style.md"],
                "max_file_bytes": 1024,
                "max_total_bytes": 2048,
                "output_reserve_tokens": 100,
                "safety_margin_tokens": 10,
            },
        }
        cfg = parse_config(raw, source="test")
        self.assertEqual(cfg.knowledge.root, "/data/oar/knowledge")
        self.assertEqual(cfg.knowledge.mandatory, ("always.md",))
        self.assertEqual(cfg.knowledge.max_file_bytes, 1024)

    def test_paths_without_root_rejected(self) -> None:
        with self.assertRaises(ConfigError):
            parse_config(
                {
                    "version": 1,
                    "models": {"qwen": {}},
                    "knowledge": {"mandatory": ["a.md"]},
                },
                source="test",
            )

    def test_unknown_knowledge_key_rejected(self) -> None:
        with self.assertRaises(ConfigError):
            parse_config(
                {
                    "version": 1,
                    "models": {"qwen": {}},
                    "knowledge": {"root": "/x", "ai_select": True},
                },
                source="test",
            )


class EngineIntegrationTests(unittest.TestCase):
    def test_provider_feeds_review_and_incomplete_on_missing(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "always.md").write_text("rule", encoding="utf-8")
            provider = FileKnowledgeProvider(
                KnowledgeSpec(root=root, mandatory=("always.md",))
            )
            report = ReviewEngine(
                MockLLMClient(content=result_json()), knowledge=provider
            ).run(make_input(), model="qwen")
            self.assertEqual(report.status.value, "COMPLETED")
            self.assertEqual(report.knowledge_names, ("always.md",))

            missing = FileKnowledgeProvider(
                KnowledgeSpec(root=root, mandatory=("nope.md",))
            )
            report = ReviewEngine(
                MockLLMClient(content=result_json()), knowledge=missing
            ).run(make_input(), model="qwen")
            self.assertEqual(report.status.value, "INCOMPLETE")

    def test_estimate_review_overhead_positive(self) -> None:
        from oar.knowledge import estimate_review_overhead_bytes

        n = estimate_review_overhead_bytes(make_input())
        self.assertEqual(n, measure_prompt_bytes(make_input(), ()))

    def test_serialized_budget_omits_optional_before_reject(self) -> None:
        """Optional that fits raw bytes but not serialized prompt is omitted.

        Regression: loader and engine share measure_prompt_bytes + reserves
        so the review completes instead of failing the whole run.
        """
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "always.md").write_text("MANDATORY", encoding="utf-8")
            # Large optional: raw content alone may look fine against a
            # loose byte cap, but pushes the serialized prompt over.
            optional_body = "O" * 2000
            (root / "style.md").write_text(optional_body, encoding="utf-8")
            review = make_input()
            mand_item = KnowledgeItem("always.md", "MANDATORY", True)
            opt_item = KnowledgeItem("style.md", optional_body, False)
            with_mandatory = measure_prompt_bytes(review, (mand_item,))
            with_both = measure_prompt_bytes(review, (mand_item, opt_item))
            reserves = CONTEXT_OUTPUT_RESERVE_TOKENS + CONTEXT_SAFETY_MARGIN_TOKENS
            # Limit: mandatory fits, optional does not.
            limit = with_mandatory + reserves + 50
            self.assertGreater(with_both + reserves, limit)
            self.assertLessEqual(with_mandatory + reserves, limit)

            provider = FileKnowledgeProvider(
                KnowledgeSpec(
                    root=root,
                    mandatory=("always.md",),
                    optional=("style.md",),
                    max_file_bytes=8000,
                    max_total_bytes=8000,
                ),
                budget=ContextBudget(
                    context_limit_tokens=limit,
                    output_reserve_tokens=CONTEXT_OUTPUT_RESERVE_TOKENS,
                    safety_margin_tokens=CONTEXT_SAFETY_MARGIN_TOKENS,
                ),
            )
            items, manifest = provider.load_with_manifest(review)
            self.assertEqual([i.name for i in items], ["always.md"])
            self.assertEqual(manifest.skipped[0].reason, "budget")

            report = ReviewEngine(
                MockLLMClient(content=result_json()),
                knowledge=provider,
                context_limit_tokens=limit,
                output_reserve_tokens=CONTEXT_OUTPUT_RESERVE_TOKENS,
                safety_margin_tokens=CONTEXT_SAFETY_MARGIN_TOKENS,
            ).run(review, model="qwen")
            self.assertEqual(report.status.value, "COMPLETED")
            self.assertEqual(report.knowledge_names, ("always.md",))
            self.assertTrue(
                any("style.md:budget" in s for s in report.knowledge_skipped)
                or any(s.reason == "budget" for s in (provider.last_manifest.skipped if provider.last_manifest else ()))
            )

    def test_last_manifest_reset_on_reload(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "always.md").write_text("x", encoding="utf-8")
            provider = FileKnowledgeProvider(
                KnowledgeSpec(root=root, mandatory=("always.md",))
            )
            provider.load_with_manifest()
            self.assertIsNotNone(provider.last_manifest)
            # Force failure path resets then raises.
            bad = FileKnowledgeProvider(
                KnowledgeSpec(root=root, mandatory=("missing.md",))
            )
            bad._last_manifest = provider.last_manifest
            with self.assertRaises(KnowledgeError):
                bad.load_with_manifest()
            self.assertIsNone(bad.last_manifest)


class CliKnowledgeTests(unittest.TestCase):
    def test_knowledge_load_success_and_budget_skip(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "always.md").write_text("AAAA", encoding="utf-8")
            (root / "style.md").write_text("BBBBBBBB", encoding="utf-8")
            out = io.StringIO()
            err = io.StringIO()
            with redirect_stdout(out), redirect_stderr(err):
                code = main(
                    [
                        "knowledge-load",
                        "--root",
                        str(root),
                        "--mandatory",
                        "always.md",
                        "--optional",
                        "style.md",
                    ]
                )
            self.assertEqual(code, 0, err.getvalue())
            self.assertIn("selected_count=2", out.getvalue())

            out2 = io.StringIO()
            err2 = io.StringIO()
            with redirect_stdout(out2), redirect_stderr(err2):
                code = main(
                    [
                        "knowledge-load",
                        "--root",
                        str(root),
                        "--mandatory",
                        "always.md",
                        "--optional",
                        "style.md",
                        "--context-limit-tokens",
                        "40",
                        "--output-reserve-tokens",
                        "10",
                        "--safety-margin-tokens",
                        "5",
                        "--already-used-bytes",
                        "20",
                        # available = 40-10-5-20 = 5; mandatory 4 fits;
                        # optional 8 skipped
                    ]
                )
            self.assertEqual(code, 0, err2.getvalue())
            text = out2.getvalue()
            self.assertIn("selected_count=1", text)
            self.assertIn("reason=budget", text)

    def test_knowledge_load_missing_mandatory_exit_1(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            err = io.StringIO()
            out = io.StringIO()
            with redirect_stdout(out), redirect_stderr(err):
                code = main(
                    [
                        "knowledge-load",
                        "--root",
                        tmp,
                        "--mandatory",
                        "missing.md",
                    ]
                )
            self.assertEqual(code, 1)
            self.assertIn("failed", err.getvalue())

    def test_knowledge_load_traversal_exit_2(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            err = io.StringIO()
            out = io.StringIO()
            with redirect_stdout(out), redirect_stderr(err):
                code = main(
                    [
                        "knowledge-load",
                        "--root",
                        tmp,
                        "--mandatory",
                        "../escape.md",
                    ]
                )
            self.assertEqual(code, 2)

    def test_review_with_knowledge_flags(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "always.md").write_text("rule-one", encoding="utf-8")
            diff = root / "diff.patch"
            diff.write_text(DIFF, encoding="utf-8")
            out = io.StringIO()
            err = io.StringIO()
            with redirect_stdout(out), redirect_stderr(err):
                code = main(
                    [
                        "review",
                        "--mode",
                        "mock",
                        "--project",
                        "group/name",
                        "--pr-number",
                        "7",
                        "--source-sha",
                        SRC,
                        "--target-sha",
                        TGT,
                        "--merge-base-sha",
                        BASE,
                        "--diff-file",
                        str(diff),
                        "--changed-path",
                        "app.py",
                        "--diff-complete",
                        "--knowledge-root",
                        str(root),
                        "--knowledge-mandatory",
                        "always.md",
                    ]
                )
            self.assertEqual(code, 0, err.getvalue())
            self.assertIn("knowledge_selected=1", err.getvalue())


class DefaultBoundTests(unittest.TestCase):
    def test_default_max_file_bytes(self) -> None:
        self.assertEqual(DEFAULT_MAX_FILE_BYTES, 64 * 1024)


if __name__ == "__main__":
    unittest.main()
