"""Issue #48 skill registry, catalog and manifest — synthetic fixtures only."""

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
    FileKnowledgeProvider,
    KnowledgeSpec,
)
from oar.llm import MockLLMClient
from oar.reviewer import ReviewEngine, ReviewInput, measure_prompt_bytes
from oar.skills import (
    CATALOG_ITEM_NAME,
    CombinedKnowledgeProvider,
    SkillError,
    SkillKnowledgeProvider,
    SkillSpec,
    build_skill_catalog,
    skill_matches_review,
)

SRC = "a" * 40
TGT = "b" * 40
BASE = "c" * 40
DIFF = "diff --git a/app.py b/app.py\n+import subprocess\n+print(1)\n"
REPO_ROOT = Path(__file__).resolve().parents[1]
SAMPLE_ROOT = REPO_ROOT / "samples" / "skills"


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


def write_skill(
    root: Path,
    skill_id: str,
    *,
    body: str = "# skill\n",
    meta: Optional[Dict] = None,
    references: Optional[Dict[str, str]] = None,
) -> Path:
    skill_dir = root / skill_id
    skill_dir.mkdir(parents=True)
    (skill_dir / "SKILL.md").write_text(body, encoding="utf-8")
    payload = {"id": skill_id, "description": skill_id, "tags": ["syn"]}
    if meta:
        payload.update(meta)
    (skill_dir / "skill.json").write_text(
        json.dumps(payload), encoding="utf-8"
    )
    if references:
        ref_dir = skill_dir / "references"
        ref_dir.mkdir()
        declared = []
        for ref_id, text in references.items():
            (ref_dir / (ref_id + ".md")).write_text(text, encoding="utf-8")
            declared.append(
                {
                    "id": ref_id,
                    "path": "references/" + ref_id + ".md",
                    "required": True,
                }
            )
        payload["references"] = declared
        (skill_dir / "skill.json").write_text(
            json.dumps(payload), encoding="utf-8"
        )
    return skill_dir


class CatalogTests(unittest.TestCase):
    def test_sample_catalog_lists_stable_ids(self) -> None:
        catalog = build_skill_catalog((str(SAMPLE_ROOT),))
        ids = [entry.id for entry in catalog.entries]
        self.assertEqual(ids, ["always-on", "python-style"])
        style = catalog.by_id()["python-style"]
        self.assertEqual(style.path_patterns, ("*.py",))
        self.assertTrue(style.references[0].required)
        public = json.dumps(catalog.to_public_dict())
        self.assertNotIn("Prefer clear names", public)
        self.assertNotIn("Always prefer explicit bounds", public)

    def test_duplicate_ids_across_roots_fail(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root_a = Path(tmp) / "a"
            root_b = Path(tmp) / "b"
            root_a.mkdir()
            root_b.mkdir()
            write_skill(root_a, "dup")
            write_skill(root_b, "dup")
            with self.assertRaises(SkillError) as ctx:
                build_skill_catalog((str(root_a), str(root_b)))
            self.assertIn("duplicate skill id", str(ctx.exception))

    def test_script_and_symlink_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "skills"
            root.mkdir()
            skill = write_skill(root, "safe")
            (skill / "run.sh").write_text("echo hi\n", encoding="utf-8")
            with self.assertRaises(SkillError) as ctx:
                build_skill_catalog((str(root),))
            self.assertIn("unapproved", str(ctx.exception))

        with tempfile.TemporaryDirectory() as tmp:
            real = Path(tmp) / "real"
            real.mkdir()
            write_skill(real, "safe")
            link = Path(tmp) / "link"
            link.symlink_to(real)
            with self.assertRaises(SkillError):
                build_skill_catalog((str(link),))

    def test_invalid_and_duplicate_rule_ids_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            write_skill(root, "one", meta={"rule_ids": ["1Bad"]})  # #77: uppercase alone is valid
            with self.assertRaises(SkillError):
                build_skill_catalog((str(root),))
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            write_skill(root, "one", meta={"rule_ids": ["same"]})
            write_skill(root, "two", meta={"rule_ids": ["same"]})
            with self.assertRaises(SkillError) as ctx:
                build_skill_catalog((str(root),))
            self.assertIn("duplicate rule id", str(ctx.exception))


class SelectionTests(unittest.TestCase):
    def test_mandatory_and_required_reference_loaded(self) -> None:
        provider = SkillKnowledgeProvider(
            SkillSpec(
                roots=(str(SAMPLE_ROOT),),
                mandatory=("always-on", "python-style"),
            )
        )
        items, manifest = provider.load_with_manifest(make_input())
        names = [item.name for item in items]
        self.assertIn(CATALOG_ITEM_NAME, names)
        self.assertIn("skill/always-on/SKILL.md", names)
        self.assertIn("skill/python-style/SKILL.md", names)
        self.assertIn("skill/python-style/references/naming.md", names)
        self.assertTrue(items[0].mandatory)
        self.assertTrue(
            all(
                item.mandatory
                for item in items
                if item.name.startswith("skill/")
            )
        )
        selected_paths = [sel.path for sel in manifest.selected]
        self.assertIn("skill/python-style/references/naming.md", selected_paths)
        self.assertTrue(manifest.content_digest)
        self.assertGreater(manifest.estimated_tokens, 0)

    def test_path_match_selects_optional_python_skill(self) -> None:
        provider = SkillKnowledgeProvider(
            SkillSpec(
                roots=(str(SAMPLE_ROOT),),
                mandatory=("always-on",),
                optional=("python-style",),
            )
        )
        items, manifest = provider.load_with_manifest(make_input())
        names = [item.name for item in items]
        self.assertIn("skill/python-style/SKILL.md", names)
        reasons = {sel.path: sel.reason for sel in manifest.selected}
        self.assertEqual(reasons["skill/python-style/SKILL.md"], "path_or_import_match")

        missed = SkillKnowledgeProvider(
            SkillSpec(
                roots=(str(SAMPLE_ROOT),),
                mandatory=("always-on",),
                optional=("python-style",),
            )
        )
        items, manifest = missed.load_with_manifest(
            make_input(changed_paths=("README.md",), diff="diff --git a/README.md b/README.md\n+hi\n")
        )
        names = [item.name for item in items]
        self.assertNotIn("skill/python-style/SKILL.md", names)
        self.assertTrue(
            any(skip.reason == "no_match" for skip in manifest.skipped)
        )

    def test_import_match(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            write_skill(
                root,
                "imports",
                meta={"match": {"paths": [], "imports": ["subprocess"]}},
            )
            catalog = build_skill_catalog((str(root),))
            self.assertTrue(skill_matches_review(catalog.entries[0], make_input()))
            self.assertFalse(
                skill_matches_review(
                    catalog.entries[0],
                    make_input(diff="diff --git a/app.py b/app.py\n+print(1)\n"),
                )
            )

    def test_mandatory_wins_over_optional_and_precedence_is_stable(self) -> None:
        with self.assertRaises(SkillError):
            SkillSpec(
                roots=(str(SAMPLE_ROOT),),
                mandatory=("always-on",),
                optional=("always-on",),
            )
        provider = SkillKnowledgeProvider(
            SkillSpec(
                roots=(str(SAMPLE_ROOT),),
                mandatory=("always-on",),
                optional=("python-style",),
            )
        )
        first = provider.load_with_manifest(make_input())[1].content_digest
        second = provider.load_with_manifest(make_input())[1].content_digest
        self.assertEqual(first, second)

    def test_missing_mandatory_is_incomplete(self) -> None:
        provider = SkillKnowledgeProvider(
            SkillSpec(roots=(str(SAMPLE_ROOT),), mandatory=("missing-skill",))
        )
        with self.assertRaises(SkillError) as ctx:
            provider.load_with_manifest(make_input())
        self.assertTrue(ctx.exception.incomplete)

    def test_optional_budget_omission_and_mandatory_overflow(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            write_skill(root, "need", body="M" * 200)
            write_skill(root, "maybe", body="O" * 200)
            tight = SkillKnowledgeProvider(
                SkillSpec(
                    roots=(str(root),),
                    mandatory=("need",),
                    optional=("maybe",),
                    max_file_bytes=550,
                    max_total_bytes=550,
                ),
                budget=ContextBudget(already_used_bytes=0),
            )
            items, manifest = tight.load_with_manifest()
            names = [item.name for item in items]
            self.assertIn("skill/need/SKILL.md", names)
            self.assertTrue(any(skip.reason == "budget" for skip in manifest.skipped))

            overflow = SkillKnowledgeProvider(
                SkillSpec(
                    roots=(str(root),),
                    mandatory=("need",),
                    max_file_bytes=40,
                    max_total_bytes=50,
                )
            )
            with self.assertRaises(SkillError) as ctx:
                overflow.load_with_manifest()
            self.assertTrue(ctx.exception.incomplete)
            self.assertIn("not truncated", str(ctx.exception))

    def test_optional_reference_deferred_for_later_retrieval(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            skill = write_skill(root, "docs", body="# docs\n")
            ref_dir = skill / "references"
            ref_dir.mkdir()
            (ref_dir / "extra.md").write_text("optional body\n", encoding="utf-8")
            (skill / "skill.json").write_text(
                json.dumps(
                    {
                        "id": "docs",
                        "references": [
                            {
                                "id": "extra",
                                "path": "references/extra.md",
                                "required": False,
                            }
                        ],
                    }
                ),
                encoding="utf-8",
            )
            provider = SkillKnowledgeProvider(
                SkillSpec(roots=(str(root),), mandatory=("docs",))
            )
            items, manifest = provider.load_with_manifest()
            names = [item.name for item in items]
            self.assertNotIn("skill/docs/references/extra.md", names)
            self.assertTrue(
                any(skip.reason == "deferred_retrieval" for skip in manifest.skipped)
            )
            provider.record_supplied(
                skill_id="docs",
                reference_id="extra",
                content="optional body\n",
            )
            self.assertTrue(
                any(
                    sel.reason == "dynamic_retrieval"
                    for sel in provider.last_manifest.selected
                )
            )

    def test_manifest_redacts_bodies(self) -> None:
        provider = SkillKnowledgeProvider(
            SkillSpec(roots=(str(SAMPLE_ROOT),), mandatory=("always-on",))
        )
        _items, manifest = provider.load_with_manifest()
        public = json.dumps(manifest.to_public_dict())
        self.assertNotIn("Always prefer explicit bounds", public)
        self.assertIn("sha256", public)


class ConfigAndCliTests(unittest.TestCase):
    def test_skills_section_parsed(self) -> None:
        cfg = parse_config(
            {
                "version": 1,
                "models": {"qwen": {}},
                "skills": {
                    "roots": ["/data/oar/skills"],
                    "mandatory": ["always-on"],
                    "optional": ["python-style"],
                    "match_optional": True,
                },
            },
            source="test",
        )
        self.assertEqual(cfg.skills.roots, ("/data/oar/skills",))
        self.assertEqual(cfg.skills.mandatory, ("always-on",))

    def test_skill_ids_without_roots_rejected(self) -> None:
        with self.assertRaises(ConfigError):
            parse_config(
                {
                    "version": 1,
                    "models": {"qwen": {}},
                    "skills": {"mandatory": ["always-on"]},
                },
                source="test",
            )

    def test_unknown_skills_key_rejected(self) -> None:
        with self.assertRaises(ConfigError):
            parse_config(
                {
                    "version": 1,
                    "models": {"qwen": {}},
                    "skills": {"roots": ["/x"], "ai_select": True},
                },
                source="test",
            )

    def test_cli_catalog_and_load_sample(self) -> None:
        stdout = io.StringIO()
        stderr = io.StringIO()
        with redirect_stdout(stdout), redirect_stderr(stderr):
            code = main(["skill-catalog", "--root", str(SAMPLE_ROOT)])
        self.assertEqual(code, 0)
        self.assertIn("always-on", stdout.getvalue())
        self.assertNotIn("Always prefer explicit bounds", stdout.getvalue())

        stdout = io.StringIO()
        with redirect_stdout(stdout), redirect_stderr(io.StringIO()):
            code = main(
                [
                    "skill-load",
                    "--root",
                    str(SAMPLE_ROOT),
                    "--mandatory",
                    "always-on",
                    "--optional",
                    "python-style",
                    "--changed-path",
                    "app.py",
                ]
            )
        self.assertEqual(code, 0)
        out = stdout.getvalue()
        self.assertIn("skill/always-on/SKILL.md", out)
        self.assertIn("content_digest=", out)
        self.assertNotIn("Always prefer explicit bounds", out)


class EngineIntegrationTests(unittest.TestCase):
    def test_provider_feeds_review_and_incomplete_on_missing(self) -> None:
        provider = SkillKnowledgeProvider(
            SkillSpec(roots=(str(SAMPLE_ROOT),), mandatory=("always-on",))
        )
        engine = ReviewEngine(MockLLMClient(content=result_json()), knowledge=provider)
        report = engine.run(make_input(), model="mock")
        self.assertEqual(report.status.value, "COMPLETED")
        self.assertIn("skill/always-on/SKILL.md", report.knowledge_names)

        missing = SkillKnowledgeProvider(
            SkillSpec(roots=(str(SAMPLE_ROOT),), mandatory=("nope",))
        )
        engine = ReviewEngine(MockLLMClient(content=result_json()), knowledge=missing)
        report = engine.run(make_input(), model="mock")
        self.assertEqual(report.status.value, "INCOMPLETE")

    def test_legacy_knowledge_still_loads(self) -> None:
        stdout = io.StringIO()
        with redirect_stdout(stdout), redirect_stderr(io.StringIO()):
            code = main(
                [
                    "knowledge-load",
                    "--root",
                    str(REPO_ROOT / "samples" / "knowledge"),
                    "--mandatory",
                    "always.md",
                ]
            )
        self.assertEqual(code, 0)
        self.assertIn("always.md", stdout.getvalue())

    def test_mock_review_supplies_mandatory_body_and_required_reference(self) -> None:
        provider = SkillKnowledgeProvider(
            SkillSpec(
                roots=(str(SAMPLE_ROOT),),
                mandatory=("always-on",),
                optional=("python-style",),
            )
        )
        client = MockLLMClient(content=result_json())
        engine = ReviewEngine(client, knowledge=provider)
        report = engine.run(make_input(), model="mock")
        self.assertEqual(report.status.value, "COMPLETED")
        self.assertIn("skill/always-on/SKILL.md", report.knowledge_names)
        self.assertIn("skill/python-style/SKILL.md", report.knowledge_names)
        self.assertIn(
            "skill/python-style/references/naming.md", report.knowledge_names
        )
        prompt = "\n".join(msg.content for msg in client.requests[0].messages)
        self.assertIn("Always prefer explicit bounds", prompt)
        self.assertIn("Use descriptive function names", prompt)
        self.assertNotIn(str(SAMPLE_ROOT.resolve()), prompt)
        catalog_item = None
        for name in report.knowledge_names:
            if name == CATALOG_ITEM_NAME:
                catalog_item = name
        self.assertEqual(catalog_item, CATALOG_ITEM_NAME)
        self.assertNotIn("skill_md_sha256", prompt)
        self.assertNotIn('"roots"', prompt)

    def test_legacy_optional_cannot_starve_mandatory_skill(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            kroot = Path(tmp) / "knowledge"
            sroot = Path(tmp) / "skills"
            kroot.mkdir()
            sroot.mkdir()
            (kroot / "always.md").write_text("legacy mandatory\n", encoding="utf-8")
            (kroot / "bulk.md").write_text("L" * 4000, encoding="utf-8")
            write_skill(sroot, "need", body="# mandatory skill body\n")
            review = make_input()
            mandatory_only = CombinedKnowledgeProvider(
                knowledge=FileKnowledgeProvider(
                    KnowledgeSpec(
                        root=kroot,
                        mandatory=("always.md",),
                        optional=(),
                    )
                ),
                skills=SkillKnowledgeProvider(
                    SkillSpec(roots=(str(sroot),), mandatory=("need",))
                ),
            )
            mandatory_items = mandatory_only.load(review)
            mandatory_bytes = measure_prompt_bytes(review, mandatory_items)
            budget = ContextBudget(
                context_limit_tokens=mandatory_bytes + 200,
                output_reserve_tokens=0,
                safety_margin_tokens=0,
            )
            knowledge = FileKnowledgeProvider(
                KnowledgeSpec(
                    root=kroot,
                    mandatory=("always.md",),
                    optional=("bulk.md",),
                ),
                budget=budget,
            )
            skills = SkillKnowledgeProvider(
                SkillSpec(roots=(str(sroot),), mandatory=("need",)),
                budget=budget,
            )
            combined = CombinedKnowledgeProvider(knowledge=knowledge, skills=skills)
            items = combined.load(review)
            names = [item.name for item in items]
            self.assertIn("always.md", names)
            self.assertIn("skill/need/SKILL.md", names)
            self.assertNotIn("bulk.md", names)
            self.assertTrue(
                any(
                    skip.path == "bulk.md" and skip.reason == "budget"
                    for skip in combined.last_manifest.skipped
                )
            )

    def _skill_bytes(self, items):
        return sum(
            len(item.content.encode("utf-8"))
            for item in items
            if item.name == CATALOG_ITEM_NAME or item.name.startswith("skill/")
        )

    def test_mixed_provider_skill_estimate_matches_supplied_bytes(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            kroot = Path(tmp) / "knowledge"
            kroot.mkdir()
            (kroot / "always.md").write_text("legacy mandatory\n", encoding="utf-8")
            review = make_input()

            without_optional = CombinedKnowledgeProvider(
                knowledge=FileKnowledgeProvider(
                    KnowledgeSpec(root=kroot, mandatory=("always.md",))
                ),
                skills=SkillKnowledgeProvider(
                    SkillSpec(
                        roots=(str(SAMPLE_ROOT),),
                        mandatory=("always-on",),
                        match_optional=False,
                    )
                ),
            )
            items, manifest = without_optional.load_with_manifest(review)
            self.assertEqual(
                manifest.skills.estimated_tokens, self._skill_bytes(items)
            )
            self.assertNotIn("skill/python-style/SKILL.md", [i.name for i in items])

            with_optional = CombinedKnowledgeProvider(
                knowledge=FileKnowledgeProvider(
                    KnowledgeSpec(root=kroot, mandatory=("always.md",))
                ),
                skills=SkillKnowledgeProvider(
                    SkillSpec(
                        roots=(str(SAMPLE_ROOT),),
                        mandatory=("always-on",),
                        optional=("python-style",),
                    )
                ),
            )
            items, manifest = with_optional.load_with_manifest(review)
            names = [item.name for item in items]
            self.assertIn("skill/python-style/SKILL.md", names)
            self.assertEqual(
                manifest.skills.estimated_tokens, self._skill_bytes(items)
            )

    def test_optional_skill_required_reference_is_atomic(self) -> None:
        review = make_input()
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            skill = write_skill(root, "opt", body="# optional skill\n")
            (skill / "skill.json").write_text(
                json.dumps(
                    {
                        "id": "opt",
                        "references": [
                            {
                                "id": "needref",
                                "path": "references/needref.md",
                                "required": True,
                            }
                        ],
                    }
                ),
                encoding="utf-8",
            )
            provider = SkillKnowledgeProvider(
                SkillSpec(roots=(str(root),), optional=("opt",), match_optional=False)
            )
            items, manifest = provider.load_with_manifest(review)
            names = [item.name for item in items]
            self.assertNotIn("skill/opt/SKILL.md", names)
            self.assertTrue(
                any(
                    skip.reason == "required_reference_missing"
                    for skip in manifest.skipped
                )
            )

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            skill = write_skill(root, "opt", body="# optional skill\n")
            ref_dir = skill / "references"
            ref_dir.mkdir()
            (ref_dir / "needref.md").write_text("R" * 80, encoding="utf-8")
            (skill / "skill.json").write_text(
                json.dumps(
                    {
                        "id": "opt",
                        "references": [
                            {
                                "id": "needref",
                                "path": "references/needref.md",
                                "required": True,
                            }
                        ],
                    }
                ),
                encoding="utf-8",
            )
            provider = SkillKnowledgeProvider(
                SkillSpec(
                    roots=(str(root),),
                    optional=("opt",),
                    match_optional=False,
                    max_file_bytes=40,
                    max_total_bytes=4096,
                )
            )
            items, manifest = provider.load_with_manifest(review)
            names = [item.name for item in items]
            self.assertNotIn("skill/opt/SKILL.md", names)
            self.assertTrue(
                any(
                    skip.reason == "required_reference_oversized_file"
                    for skip in manifest.skipped
                )
            )

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            skill = write_skill(root, "opt", body="# optional skill body\n")
            ref_dir = skill / "references"
            ref_dir.mkdir()
            (ref_dir / "needref.md").write_text("required-ref-body\n", encoding="utf-8")
            (skill / "skill.json").write_text(
                json.dumps(
                    {
                        "id": "opt",
                        "references": [
                            {
                                "id": "needref",
                                "path": "references/needref.md",
                                "required": True,
                            }
                        ],
                    }
                ),
                encoding="utf-8",
            )
            catalog = build_skill_catalog((str(root),))
            catalog_bytes = len(
                json.dumps(
                    catalog.to_prompt_dict(), ensure_ascii=False, sort_keys=True
                ).encode("utf-8")
            )
            provider = SkillKnowledgeProvider(
                SkillSpec(
                    roots=(str(root),),
                    optional=("opt",),
                    match_optional=False,
                    max_file_bytes=min(1024, catalog_bytes + 30),
                    max_total_bytes=catalog_bytes + 30,
                )
            )
            items, manifest = provider.load_with_manifest(review)
            names = [item.name for item in items]
            self.assertIn(CATALOG_ITEM_NAME, names)
            self.assertNotIn("skill/opt/SKILL.md", names)
            self.assertNotIn("skill/opt/references/needref.md", names)
            self.assertTrue(
                any(
                    skip.reason in ("budget", "required_reference_budget")
                    for skip in manifest.skipped
                )
            )
