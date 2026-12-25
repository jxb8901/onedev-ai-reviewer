"""Issue #77: uppercase Rule IDs, exact case-sensitive identity.

Synthetic fixtures only, plus extraction of the starter knowledge
guide's eight skills / 92 rules through the actual loader.
"""

import json
import re
import tempfile
import unittest
from pathlib import Path

from oar.result import ValidationError, parse_review_result
from oar.reviewer import BasicStructuralValidator, ReviewError
from oar.skills import (
    SkillError,
    SkillKnowledgeProvider,
    SkillSpec,
    build_skill_catalog,
    collect_supplied_rules,
    validate_rule_id,
    validate_skill_id,
)
from oar.suggestions import SuggestionError, parse_knowledge_suggestions
from oar.reviewer import ReviewInput

REPO_ROOT = Path(__file__).resolve().parents[1]
GUIDE = (
    REPO_ROOT
    / "docs"
    / "acceptance"
    / "OAR_RC1_Knowledge_Acceptance_Guide.md"
)


def write_skill(root, skill_id, rule_ids):
    directory = root / skill_id
    directory.mkdir(parents=True)
    (directory / "skill.json").write_text(
        json.dumps({"id": skill_id, "rule_ids": rule_ids}),
        encoding="utf-8",
    )
    (directory / "SKILL.md").write_text(
        "# {0}\n".format(skill_id), encoding="utf-8"
    )


def canonical(rule_ids):
    return {
        "schema_id": "oar.review_result.v1",
        "schema_version": 1,
        "execution_status": "COMPLETED",
        "verdict": "CHANGES_SUGGESTED",
        "summary": "Synthetic.",
        "coverage": {
            "mandatory_complete": True,
            "truncated": False,
            "omitted": [],
        },
        "findings": [
            {
                "id": "F1",
                "severity": "suggestion",
                "summary": "Synthetic finding.",
                "evidence": "print(1)",
                "path": "app.py",
                "start_line": 1,
                "end_line": 1,
                "rule_ids": rule_ids,
            }
        ],
    }


def transitional(rule_ids):
    return json.dumps(
        {
            "version": 1,
            "summary": "Synthetic.",
            "coverage": "complete",
            "findings": [
                {
                    "severity": "major",
                    "path": "app.py",
                    "line": 1,
                    "message": "Synthetic finding.",
                    "evidence": "print(1)",
                    "rule_ids": rule_ids,
                }
            ],
        }
    )


def make_review():
    return ReviewInput(
        project="group/name", pr_number=1, title="Synthetic",
        description="", source_sha="a" * 40, target_sha="b" * 40,
        merge_base_sha="c" * 40,
        diff="diff --git a/app.py b/app.py\n+print(1)\n",
        changed_paths=("app.py",), diff_complete=True,
        diff_byte_length=38,
    )


class UppercaseRuleIdTests(unittest.TestCase):
    def test_validate_rule_id_cases(self):
        for value in ("SQL-001", "JAVA-001", "sql-001", "Sql_Mixed-1", "A"):
            self.assertEqual(validate_rule_id(value), value)
        for value in ("1SQL", "-SQL", "_SQL", "SQL 001", "SQL.001", "", "A" * 65):
            with self.assertRaises(SkillError):
                validate_rule_id(value)

    def test_skill_and_reference_ids_stay_lowercase(self):
        with self.assertRaises(SkillError):
            validate_skill_id("SQL-DB2")
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            write_skill(root, "sql-db2", ["SQL-001"])
            catalog = build_skill_catalog((str(root),))
            self.assertEqual(catalog.entries[0].rule_ids, ("SQL-001",))

    def test_invalid_declaration_names_skill_and_id(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            write_skill(root, "sql-db2", ["1SQL"])
            with self.assertRaises(SkillError) as ctx:
                build_skill_catalog((str(root),))
            self.assertIn("sql-db2", str(ctx.exception))
            self.assertIn("1SQL", str(ctx.exception))

    def test_case_only_collision_within_and_across_skills(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            write_skill(root, "one", ["SQL-001", "sql-001"])
            with self.assertRaises(SkillError) as ctx:
                build_skill_catalog((str(root),))
            self.assertIn("collide", str(ctx.exception))
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            write_skill(root, "one", ["SQL-001"])
            write_skill(root, "two", ["sql-001"])
            with self.assertRaises(SkillError) as ctx:
                build_skill_catalog((str(root),))
            message = str(ctx.exception)
            self.assertIn("SQL-001", message)
            self.assertIn("sql-001", message)
            self.assertIn("one", message)
            self.assertIn("two", message)

    def test_exact_duplicate_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            write_skill(root, "one", ["SQL-001"])
            write_skill(root, "two", ["SQL-001"])
            with self.assertRaises(SkillError) as ctx:
                build_skill_catalog((str(root),))
            self.assertIn("duplicate rule id", str(ctx.exception))

    def test_citations_preserve_case_and_reject_case_duplicates(self):
        parsed = parse_review_result(canonical(["SQL-001", "java-002"]))
        self.assertEqual(parsed.findings[0].rule_ids, ("SQL-001", "java-002"))
        with self.assertRaises(ValidationError):
            parse_review_result(canonical(["SQL-001", "sql-001"]))
        result = BasicStructuralValidator().validate(
            transitional(["JAVA-001"]), make_review()
        )
        self.assertEqual(result.findings[0].rule_ids, ("JAVA-001",))
        with self.assertRaises(ReviewError):
            BasicStructuralValidator().validate(
                transitional(["JAVA-001", "java-001"]), make_review()
            )

    def test_suggestion_rule_ids_uppercase_target_stays_lowercase(self):
        raw = [
            {
                "id": "KS1",
                "action": "update",
                "target": "sql-db2",
                "related_findings": ["F1"],
                "title": "Synthetic",
                "proposed_content": "Synthetic content.",
                "rationale": "Synthetic rationale.",
                "rule_ids": ["SQL-001"],
            }
        ]
        parsed = parse_knowledge_suggestions(raw)
        self.assertEqual(parsed[0].rule_ids, ("SQL-001",))
        bad = [dict(raw[0], target="SQL-DB2")]
        with self.assertRaises(SuggestionError):
            parse_knowledge_suggestions(bad)
        dup = [dict(raw[0], rule_ids=["SQL-001", "sql-001"])]
        with self.assertRaises(SuggestionError):
            parse_knowledge_suggestions(dup)

    def test_supplied_uppercase_rule_is_citable_exactly(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            write_skill(root, "sql-db2", ["SQL-001"])
            provider = SkillKnowledgeProvider(
                SkillSpec(roots=(str(root),), mandatory=("sql-db2",))
            )
            review = make_review()
            items, manifest = provider.load_with_manifest(review)
            _records, citable, _digest = collect_supplied_rules(
                items, manifest
            )
            self.assertIn("SQL-001", citable)
            self.assertNotIn("sql-001", citable)

    def test_starter_guide_eight_skills_ninety_two_rules_load(self):
        text = GUIDE.read_text(encoding="utf-8")
        blocks = re.findall(
            r"`skills/([^`]+)`\s*\n\n```(?:json|markdown)?\n(.*?)```",
            text,
            re.S,
        )
        self.assertEqual(len(blocks), 18)  # 8x2 + 2 references
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for relative, body in blocks:
                path = root / relative
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(body.rstrip() + "\n", encoding="utf-8")
            catalog = build_skill_catalog((str(root),))
            self.assertEqual(len(catalog.entries), 8)
            all_rules = [
                rule
                for entry in catalog.entries
                for rule in entry.rule_ids
            ]
            self.assertEqual(len(all_rules), 92)
            self.assertEqual(len(set(all_rules)), 92)
            self.assertEqual(
                len(set(rule.lower() for rule in all_rules)), 92
            )
            for expected in (
                "GEN-001",
                "SEC-001",
                "OPS-001",
                "JAVA-001",
                "CON-001",
                "MQ-001",
                "SQL-001",
                "SH-001",
            ):
                self.assertIn(expected, all_rules)
            provider = SkillKnowledgeProvider(
                SkillSpec(
                    roots=(str(root),),
                    mandatory=tuple(
                        entry.id for entry in catalog.entries
                    ),
                )
            )
            review = make_review()
            items, manifest = provider.load_with_manifest(review)
            _records, citable, _digest = collect_supplied_rules(
                items, manifest
            )
            self.assertEqual(len(citable), 92)


if __name__ == "__main__":
    unittest.main()
