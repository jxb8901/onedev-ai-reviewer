"""Issue #76: deterministic exact evidence anchor resolution."""

import unittest

from oar.anchors import build_blob_url, locate_finding

SRC = "a" * 40
BASE = "c" * 40
DIFF = (
    "diff --git a/app.py b/app.py\n"
    "--- a/app.py\n"
    "+++ b/app.py\n"
    "@@ -1,3 +1,3 @@\n"
    " keep()\n"
    "-old_call()\n"
    "+new_call()\n"
    " tail()\n"
    "@@ -10,1 +10,2 @@\n"
    " dup()\n"
    "+dup()\n"
)


def locate(**kwargs):
    kwargs.setdefault("path", "app.py")
    kwargs.setdefault("diff_text", DIFF)
    kwargs.setdefault("source_sha", SRC)
    kwargs.setdefault("merge_base_sha", BASE)
    return locate_finding(**kwargs)


class EvidenceAnchorTests(unittest.TestCase):
    def test_missing_line_unique_evidence_resolves(self):
        anchor = locate(line=None, evidence="new_call()")
        self.assertTrue(anchor.anchored)
        self.assertEqual(anchor.start_line, 2)
        self.assertEqual(anchor.provenance, "evidence_unique")
        url, reason = build_blob_url(
            base_url="https://onedev.example.invalid",
            project="group/name",
            anchor=anchor,
        )
        self.assertEqual(reason, "")
        self.assertIn("position=source-2.", url)

    def test_invalid_line_unique_evidence_resolves(self):
        anchor = locate(line=99, evidence="new_call()")
        self.assertEqual(anchor.start_line, 2)
        self.assertEqual(anchor.provenance, "evidence_unique")

    def test_valid_line_exact_evidence_anchors(self):
        anchor = locate(line=2, evidence="new_call()")
        self.assertEqual(anchor.start_line, 2)
        self.assertEqual(anchor.provenance, "model_line_evidence")

    def test_valid_line_paraphrase_demotes_to_file_only(self):
        anchor = locate(line=2, evidence="the new call is wrong")
        self.assertTrue(anchor.anchored)
        self.assertIsNone(anchor.start_line)
        self.assertEqual(anchor.reason, "evidence_not_exact")
        self.assertEqual(anchor.plain_location(), "app.py")

    def test_valid_line_evidence_elsewhere_conflicts(self):
        anchor = locate(line=1, evidence="new_call()")
        self.assertIsNone(anchor.start_line)
        self.assertEqual(anchor.reason, "evidence_conflict")

    def test_ambiguous_evidence_file_only(self):
        anchor = locate(line=None, evidence="dup()")
        self.assertIsNone(anchor.start_line)
        self.assertEqual(anchor.reason, "evidence_ambiguous")

    def test_wrong_side_evidence_file_only(self):
        anchor = locate(line=None, evidence="old_call()")
        self.assertIsNone(anchor.start_line)
        self.assertEqual(anchor.reason, "evidence_wrong_side")

    def test_truncated_evidence_file_only(self):
        anchor = locate(line=None, evidence="new_call()...")
        self.assertEqual(anchor.reason, "evidence_truncated")
        anchor = locate(line=None, evidence="x" * 8001)
        self.assertEqual(anchor.reason, "evidence_truncated")

    def test_multiline_contiguous_evidence(self):
        anchor = locate(line=None, evidence="keep()\nnew_call()")
        self.assertEqual((anchor.start_line, anchor.end_line), (1, 2))
        # Non-contiguous across hunks never matches.
        anchor = locate(line=None, evidence="tail()\ndup()")
        self.assertIsNone(anchor.start_line)

    def test_substring_is_not_exact(self):
        anchor = locate(line=None, evidence="new_call")
        self.assertIsNone(anchor.start_line)
        self.assertEqual(anchor.reason, "evidence_not_exact")

    def test_deleted_file_old_side_evidence(self):
        diff = (
            "diff --git a/gone.py b/gone.py\n"
            "deleted file mode 100644\n"
            "--- a/gone.py\n"
            "+++ /dev/null\n"
            "@@ -1 +0,0 @@\n"
            "-gone()\n"
        )
        anchor = locate_finding(
            path="gone.py",
            line=None,
            evidence="gone()",
            diff_text=diff,
            source_sha=SRC,
            merge_base_sha=BASE,
        )
        self.assertEqual(anchor.start_line, 1)
        self.assertEqual(anchor.side, "old")
        self.assertEqual(anchor.commit_sha, BASE)

    def test_legacy_no_evidence_line_still_anchors(self):
        # Only evidence=None (omitted) is legacy internal absence.
        anchor = locate(line=2)
        self.assertEqual(anchor.start_line, 2)
        self.assertEqual(anchor.provenance, "model_line")
        anchor = locate(line=2, evidence=None)
        self.assertEqual(anchor.start_line, 2)
        self.assertEqual(anchor.provenance, "model_line")

    def test_supplied_empty_evidence_demotes_to_file_only(self):
        # Production-supplied empty/whitespace/non-string evidence is
        # invalid, never legacy absence: a valid model line alone
        # must not anchor.
        for evidence in ("", "   ", "\n \t\n", 123, ["new_call()"]):
            anchor = locate(line=2, evidence=evidence)
            self.assertTrue(anchor.anchored, repr(evidence))
            self.assertIsNone(anchor.start_line, repr(evidence))
            self.assertEqual(anchor.reason, "evidence_missing")
            self.assertEqual(anchor.provenance, "file_only")
            self.assertEqual(anchor.plain_location(), "app.py")

    def test_supplied_empty_evidence_without_valid_line_file_only(self):
        for line in (None, 99):
            anchor = locate(line=line, evidence="")
            self.assertTrue(anchor.anchored)
            self.assertIsNone(anchor.start_line)
            self.assertEqual(anchor.reason, "evidence_missing")

    def test_range_invalid_file_only(self):
        anchor = locate(start_line=3, end_line=1)
        self.assertIsNone(anchor.start_line)
        self.assertEqual(anchor.reason, "range_invalid")


if __name__ == "__main__":
    unittest.main()
