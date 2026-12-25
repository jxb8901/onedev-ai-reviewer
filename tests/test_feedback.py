"""#80 stable finding identity and human feedback protocol tests.

Synthetic data only. Identity derivation, parsing and state
derivation are pure: no LLM call, no knowledge access, no I/O.
"""

import hashlib
import json
import unittest

from oar.diagnostics import ExecutionStatus
from oar.feedback import (
    FeedbackError,
    FeedbackEvent,
    FeedbackLedger,
    RunRecord,
    canonical_finding,
    identity_for_report,
    normalize_server_id,
    parse_feedback,
    public_finding_ids,
)
from oar.llm import MockLLMClient, Usage
from oar.publisher import PublishRefusedError, render_markdown
from oar.reviewer import (
    Finding,
    KnowledgeItem,
    ReviewEngine,
    ReviewInput,
    ReviewReport,
    Verdict,
)

SRC = "a" * 40
TGT = "b" * 40
BASE = "c" * 40
FINDING = Finding(
    severity="major",
    path="app.py",
    line=1,
    message="問題：synthetic defect。\n\n建議：fix it。",
    evidence="print('synthetic')",
    rule_ids=("GEN-001",),
    id="F1",
)
FINDING2 = Finding(
    severity="minor",
    path="util.py",
    line=9,
    message="問題：second defect。",
    evidence="return None",
    id="F2",
)


def make_report(**overrides):
    values = dict(
        run_id="internal-nonce-1",
        status=ExecutionStatus.COMPLETED,
        verdict=Verdict.CHANGES_REQUIRED,
        project="group/name",
        pr_number=7,
        source_sha=SRC,
        target_sha=TGT,
        merge_base_sha=BASE,
        requested_model="qwen",
        actual_model="mock:qwen-actual",
        mode="live",
        request_id="req-1",
        finish_reason="stop",
        usage=Usage(prompt_tokens=10, completion_tokens=5, total_tokens=15),
        summary="合成摘要。",
        findings=(FINDING, FINDING2),
        coverage="complete",
        knowledge_names=("synthetic-rules",),
        knowledge_digest="d" * 64,
        knowledge_digests=(("synthetic-rules", "e" * 64),),
        server_id="https://onedev.example.invalid",
        profile_id="java-service",
        diff="diff --git a/app.py b/app.py\n+print('synthetic')\n",
    )
    values.update(overrides)
    return ReviewReport(**values)


def event(text, author="11", comment="c1", source="onedev"):
    return FeedbackEvent(
        parsed=parse_feedback(text),
        author_id=author,
        comment_id=comment,
        source=source,
    )


class IdentityTests(unittest.TestCase):
    def test_stable_rerender_and_raw_nonce_not_published(self):
        report = make_report()
        first = identity_for_report(report)
        second = identity_for_report(report)
        self.assertEqual(first.run_id, second.run_id)
        self.assertEqual(first.finding_ids, second.finding_ids)
        text = render_markdown(report)
        self.assertIn(first.run_id, text)
        for finding_id in first.finding_ids:
            self.assertIn(finding_id, text)
        self.assertNotIn("internal-nonce-1", text)
        self.assertIn("評審執行識別碼", text)
        self.assertIn("/oar-feedback " + first.run_id, text)

    def test_repeat_runs_and_models_never_collide(self):
        base = identity_for_report(make_report())
        variants = [
            make_report(run_id="internal-nonce-2"),  # repeat review
            make_report(requested_model="deepseek", actual_model="mock:deepseek"),
            make_report(actual_model="mock:qwen-other"),
            make_report(profile_id="other-profile"),
            make_report(profile_id=""),
            make_report(server_id="https://other.example.invalid"),
            make_report(server_id=""),
            make_report(project="group/other"),
            make_report(pr_number=8),
            make_report(source_sha="1" * 40),
            make_report(target_sha="2" * 40),
            make_report(merge_base_sha="3" * 40),
            make_report(knowledge_revision="rev-2"),
            make_report(knowledge_digests=(("synthetic-rules", "f" * 64),)),
            make_report(knowledge_digest="9" * 64),
            make_report(instructions_digest="8" * 64),
            make_report(mode="mock"),
        ]
        run_ids = [identity_for_report(v).run_id for v in variants]
        self.assertNotIn(base.run_id, run_ids)
        self.assertEqual(len(set(run_ids)), len(run_ids))
        # Same canonical finding keeps its finding ID across runs/models;
        # the (run, finding) pair is the unique feedback address.
        for variant in variants:
            self.assertEqual(
                identity_for_report(variant).finding_ids, base.finding_ids
            )

    def test_finding_identity_canonical_and_duplicates(self):
        # Internal id and legacy/canonical severity spelling do not
        # change the canonical finding.
        renamed = Finding(
            severity="warning",
            path="app.py",
            line=1,
            message=FINDING.message,
            evidence=FINDING.evidence,
            rule_ids=("GEN-001",),
            id="something-else",
        )
        self.assertEqual(
            public_finding_ids((FINDING,)), public_finding_ids((renamed,))
        )
        changed = Finding(
            severity="major",
            path="app.py",
            line=2,
            message=FINDING.message,
            evidence=FINDING.evidence,
            rule_ids=("GEN-001",),
        )
        self.assertNotEqual(
            public_finding_ids((FINDING,)), public_finding_ids((changed,))
        )
        duplicates = public_finding_ids((FINDING, FINDING, FINDING))
        self.assertTrue(duplicates[1].endswith("-2"))
        self.assertTrue(duplicates[2].endswith("-3"))
        self.assertEqual(len(set(duplicates)), 3)
        self.assertNotIn("id", canonical_finding(FINDING))

    def test_server_normalization_fails_closed_on_credentials(self):
        self.assertEqual(
            normalize_server_id("HTTPS://OneDev.Example.Invalid:443/onedev/"),
            "https://onedev.example.invalid/onedev",
        )
        self.assertEqual(normalize_server_id(""), "")
        for bad in (
            "https://user:secret@onedev.example.invalid",
            "https://onedev.example.invalid/?token=x",
            "ftp://onedev.example.invalid",
            "onedev.example.invalid",
        ):
            with self.assertRaises(FeedbackError):
                normalize_server_id(bad)
        with self.assertRaises(PublishRefusedError):
            render_markdown(
                make_report(server_id="https://u:p@onedev.example.invalid")
            )

    def test_custom_template_cannot_omit_identity(self):
        report = make_report()
        identity = identity_for_report(report)
        # Template with no identity/findings placeholders at all.
        text = render_markdown(
            report, summary_template="# 自訂摘要\n\n{summary}\n"
        )
        self.assertIn(identity.run_id, text)
        for finding_id in identity.finding_ids:
            self.assertIn(finding_id, text)
        self.assertIn("oar-review:v1", text)
        # Template using the identity placeholder.
        text = render_markdown(
            report,
            summary_template="{heading}\n\n{identity}\n\n{findings}\n\n{marker}\n",
        )
        self.assertIn(identity.run_id, text)
        self.assertIn(identity.finding_ids[0], text)
        # Unknown placeholders / format specs fail closed.
        for bad in ("{unknown}\n", "{summary!r}\n", "{summary:>10}\n", "{summary\n"):
            with self.assertRaises(PublishRefusedError):
                render_markdown(report, summary_template=bad)

    def test_custom_template_cannot_omit_advisory_or_noncurrent(self):
        report = make_report()
        # Minimal template: advisory chrome is restored, not omitted.
        text = render_markdown(report, summary_template="{summary}\n")
        self.assertTrue(text.startswith("僅供參考"))
        self.assertEqual(text.count("僅供參考：本評論不是正式核准"), 1)
        # A visible {advisory} placeholder is not duplicated.
        text = render_markdown(
            report, summary_template="{advisory}\n\n{summary}\n"
        )
        self.assertEqual(text.count("僅供參考：本評論不是正式核准"), 1)
        # Advisory/identity/marker hidden in an HTML comment do not
        # count as present; visible chrome is restored.
        text = render_markdown(
            report,
            summary_template="<!-- {advisory} {identity} {marker} -->\n{summary}\n",
        )
        self.assertTrue(text.startswith("僅供參考"))
        self.assertIn("評審執行識別碼", text)
        self.assertIn("冪等標記", text)
        # A visible {marker} footer is not duplicated.
        text = render_markdown(
            report, summary_template="{summary}\n\n{marker}\n"
        )
        self.assertEqual(text.count("冪等標記："), 1)
        # Non-current preview: banner + advisory survive a minimal
        # template.
        stale = make_report(
            status=ExecutionStatus.STALE, verdict=Verdict.UNDETERMINED
        )
        text = render_markdown(
            stale, allow_noncurrent=True, summary_template="{summary}\n"
        )
        self.assertTrue(text.startswith("## AI 諮詢評審（非目前結果）"))
        self.assertIn("此結果不是目前結果", text)
        self.assertIn("僅供參考", text)

    def test_engine_binds_profile_server_and_knowledge_digests(self):
        content = json.dumps(
            {
                "version": 1,
                "summary": "合成摘要。",
                "coverage": "complete",
                "findings": [
                    {
                        "severity": "major",
                        "path": "app.py",
                        "line": 1,
                        "message": "問題：synthetic defect。",
                        "evidence": "print('synthetic')",
                    }
                ],
            }
        )
        llm = MockLLMClient(content=content)

        class Provider(object):
            def load(self, review):
                return (KnowledgeItem("rules", "rule body", mandatory=True),)

        engine = ReviewEngine(
            llm,
            knowledge=Provider(),
            server_id="https://onedev.example.invalid",
            profile_id="java-service",
            extra_system="trusted instructions",
        )
        review = ReviewInput(
            project="group/name",
            pr_number=7,
            title="t",
            description="d",
            source_sha=SRC,
            target_sha=TGT,
            merge_base_sha=BASE,
            diff="diff --git a/app.py b/app.py\n+print('synthetic')\n",
            diff_byte_length=len(
                "diff --git a/app.py b/app.py\n+print('synthetic')\n".encode()
            ),
            changed_paths=("app.py",),
            diff_complete=True,
            diff_evidence_source="synthetic",
        )
        report = engine.run(review, model="qwen", run_id="nonce-a")
        self.assertEqual(len(llm.requests), 1)  # no extra LLM call
        self.assertEqual(report.server_id, "https://onedev.example.invalid")
        self.assertEqual(report.profile_id, "java-service")
        self.assertEqual(
            report.knowledge_digests,
            (("rules", hashlib.sha256(b"rule body").hexdigest()),),
        )
        self.assertTrue(report.instructions_digest)
        identity = identity_for_report(report)
        # Identity derivation / parsing add no LLM calls either.
        parse_feedback(
            "/oar-feedback {0} {1} confirmed".format(
                identity.run_id, identity.finding_ids[0]
            )
        )
        self.assertEqual(len(llm.requests), 1)
        self.assertIn(identity.run_id, report.render_result())


class ParserTests(unittest.TestCase):
    def setUp(self):
        self.identity = identity_for_report(make_report())
        self.run = self.identity.run_id
        self.fid = self.identity.finding_ids[0]

    def test_all_kinds(self):
        parsed = parse_feedback(
            "/oar-feedback {0} {1} confirmed".format(self.run, self.fid)
        )
        self.assertEqual(parsed.kind, "confirmed")
        for kind in ("false-positive", "partial", "accepted-risk", "revoked"):
            parsed = parse_feedback(
                "/oar-feedback {0} {1} {2}\nReason: 理由說明。".format(
                    self.run, self.fid, kind
                )
            )
            self.assertEqual(parsed.kind, kind)
            self.assertEqual(parsed.reason, "理由說明。")
        parsed = parse_feedback(
            "/oar-feedback {0} {1} severity P2\nReason: monitoring only.".format(
                self.run, self.fid
            )
        )
        self.assertEqual((parsed.kind, parsed.severity), ("severity", "P2"))
        parsed = parse_feedback(
            "/oar-feedback {0} missed\n"
            "Path: src/Example.java:156\n"
            "Evidence: map.put(id, ctx);\n"
            "Reason: correlation map is not cleaned on timeout.".format(self.run)
        )
        self.assertEqual(parsed.kind, "missed")
        self.assertEqual(parsed.path, "src/Example.java")
        self.assertEqual(parsed.line, 156)
        self.assertIn("map.put", parsed.evidence)

    def test_reason_required(self):
        for kind in ("false-positive", "partial", "accepted-risk", "revoked"):
            with self.assertRaises(FeedbackError) as ctx:
                parse_feedback(
                    "/oar-feedback {0} {1} {2}".format(self.run, self.fid, kind)
                )
            self.assertEqual(ctx.exception.code, "reason_required")
        with self.assertRaises(FeedbackError):
            parse_feedback(
                "/oar-feedback {0} {1} severity P1".format(self.run, self.fid)
            )
        with self.assertRaises(FeedbackError):
            parse_feedback(
                "/oar-feedback {0} missed\nPath: a.py:1\nEvidence: x".format(
                    self.run
                )
            )

    def test_missed_requires_path_and_evidence(self):
        for body in (
            "Evidence: x\nReason: y",
            "Path: a.py:1\nReason: y",
            "Path: ../secret.py:1\nEvidence: x\nReason: y",
            "Path: /etc/passwd\nEvidence: x\nReason: y",
            "Path: a.py:0\nEvidence: x\nReason: y",
        ):
            with self.assertRaises(FeedbackError):
                parse_feedback(
                    "/oar-feedback {0} missed\n{1}".format(self.run, body)
                )

    def test_strict_bounded_and_malicious_text_is_inert(self):
        bad = [
            "please /oar-feedback {0} {1} confirmed".format(self.run, self.fid),
            "```\n/oar-feedback {0} {1} confirmed\n```".format(self.run, self.fid),
            "/oar-feedback {0} {1} confirmed extra".format(self.run, self.fid),
            "/oar-feedback {0} {1} approve".format(self.run, self.fid),
            "/oar-feedback {0} {1} severity P9\nReason: x".format(
                self.run, self.fid
            ),
            "/oar-feedback R123 {0} confirmed".format(self.fid),
            "/oar-feedback {0} F1 confirmed".format(self.run),
            "/oar-feedback {0} {1} confirmed\nRun: rm -rf /".format(
                self.run, self.fid
            ),
            "/oar-feedback {0} {1} confirmed\n"
            "/oar-feedback {0} {1} false-positive\nReason: x".format(
                self.run, self.fid
            ),
            "/oar-feedback {0} {1} confirmed\nReason: a\nReason: b".format(
                self.run, self.fid
            ),
            "/oar-feedback {0} {1} false-positive\nReason: ".format(
                self.run, self.fid
            )
            + "x" * 2000,
            "/oar-feedback {0} {1} confirmed\x00".format(self.run, self.fid),
            "",
            "not feedback at all",
        ]
        for text in bad:
            with self.assertRaises(FeedbackError, msg=text[:60]):
                parse_feedback(text)
        # Shell/HTML payloads in a reason are stored verbatim as data;
        # the parser has no execution path for them.
        payload = "$(rm -rf /); `id`; <script>alert(1)</script>"
        parsed = parse_feedback(
            "/oar-feedback {0} {1} false-positive\nReason: {2}".format(
                self.run, self.fid, payload
            )
        )
        self.assertEqual(parsed.reason, payload)


class LedgerTests(unittest.TestCase):
    def setUp(self):
        self.report = make_report()
        self.identity = identity_for_report(self.report)
        self.run = self.identity.run_id
        self.fid = self.identity.finding_ids[0]
        self.ledger = FeedbackLedger()
        self.record = RunRecord.from_identity(
            self.identity,
            publication_outcome="summary_only",
            publication_marker="oar-review:v1 synthetic",
            publish_receipt_id="42",
        )
        self.assertTrue(self.ledger.register_run(self.record))

    def test_unreviewed_unknown_and_stale(self):
        self.assertEqual(
            self.ledger.state_for(self.run, self.fid).status, "unreviewed"
        )
        unknown_run = "R" + "0" * 24
        with self.assertRaises(FeedbackError) as ctx:
            self.ledger.append(
                event(
                    "/oar-feedback {0} {1} confirmed".format(
                        unknown_run, self.fid
                    )
                )
            )
        self.assertEqual(ctx.exception.code, "unknown_run")
        with self.assertRaises(FeedbackError) as ctx:
            self.ledger.append(
                event(
                    "/oar-feedback {0} {1} confirmed".format(
                        self.run, "F" + "0" * 16
                    )
                )
            )
        self.assertEqual(ctx.exception.code, "unknown_finding")
        with self.assertRaises(FeedbackError) as ctx:
            self.ledger.append(
                event(
                    "/oar-feedback {0} {1} confirmed".format(self.run, self.fid)
                ),
                expected_project="group/other",
            )
        self.assertEqual(ctx.exception.code, "stale_run")
        with self.assertRaises(FeedbackError) as ctx:
            self.ledger.append(
                event(
                    "/oar-feedback {0} {1} confirmed".format(self.run, self.fid),
                    comment="c2",
                ),
                expected_server="https://other.example.invalid",
                expected_pr_number=7,
            )
        self.assertEqual(ctx.exception.code, "stale_run")

    def test_append_only_corrections_conflicts_and_revoked(self):
        original = self.record.findings[0]
        self.ledger.append(
            event("/oar-feedback {0} {1} confirmed".format(self.run, self.fid))
        )
        self.assertEqual(
            self.ledger.state_for(self.run, self.fid).status, "confirmed"
        )
        # Same author corrects: history grows, stance changes, the
        # original finding is untouched.
        self.ledger.append(
            event(
                "/oar-feedback {0} {1} false-positive\nReason: upstream.".format(
                    self.run, self.fid
                ),
                comment="c2",
            )
        )
        state = self.ledger.state_for(self.run, self.fid)
        self.assertEqual(state.status, "false-positive")
        self.assertEqual(state.event_count, 2)
        self.assertEqual(self.record.findings[0], original)
        # Another author disagrees: conflicting, never last-writer-wins.
        self.ledger.append(
            event(
                "/oar-feedback {0} {1} confirmed".format(self.run, self.fid),
                author="22",
                comment="c3",
            )
        )
        state = self.ledger.state_for(self.run, self.fid)
        self.assertEqual(state.status, "conflicting")
        self.assertEqual(
            set(state.dispositions), {"confirmed", "false-positive"}
        )
        # Both revoke: revoked is distinct from unreviewed.
        self.ledger.append(
            event(
                "/oar-feedback {0} {1} revoked\nReason: withdrawn.".format(
                    self.run, self.fid
                ),
                comment="c4",
            )
        )
        self.ledger.append(
            event(
                "/oar-feedback {0} {1} revoked\nReason: withdrawn.".format(
                    self.run, self.fid
                ),
                author="22",
                comment="c5",
            )
        )
        self.assertEqual(
            self.ledger.state_for(self.run, self.fid).status, "revoked"
        )
        self.assertEqual(len(self.ledger.events), 5)

    def test_accepted_risk_is_not_false_positive_and_severity_dimension(self):
        self.ledger.append(
            event(
                "/oar-feedback {0} {1} accepted-risk\nReason: approved.".format(
                    self.run, self.fid
                )
            )
        )
        state = self.ledger.state_for(self.run, self.fid)
        self.assertEqual(state.status, "accepted-risk")
        self.assertNotEqual(state.disposition, "false-positive")
        # A severity stance from another author is orthogonal.
        self.ledger.append(
            event(
                "/oar-feedback {0} {1} severity P3\nReason: monitoring.".format(
                    self.run, self.fid
                ),
                author="22",
                comment="c2",
            )
        )
        state = self.ledger.state_for(self.run, self.fid)
        self.assertEqual(state.status, "accepted-risk")
        self.assertEqual(state.severity, "P3")
        # Disagreeing severities conflict.
        self.ledger.append(
            event(
                "/oar-feedback {0} {1} severity P0\nReason: severe.".format(
                    self.run, self.fid
                ),
                author="33",
                comment="c3",
            )
        )
        self.assertEqual(
            self.ledger.state_for(self.run, self.fid).status, "conflicting"
        )

    def test_same_author_severity_and_disposition_are_orthogonal(self):
        def append(text, author="11", comment="c1"):
            self.ledger.append(
                event(
                    "/oar-feedback {0} {1} {2}".format(self.run, self.fid, text),
                    author=author,
                    comment=comment,
                )
            )
            return self.ledger.state_for(self.run, self.fid)

        state = append("confirmed")
        self.assertEqual((state.status, state.severity), ("confirmed", ""))
        # Severity correction keeps the disposition.
        state = append("severity P1\nReason: worse.", comment="c2")
        self.assertEqual(state.status, "confirmed")
        self.assertEqual(state.disposition, "confirmed")
        self.assertEqual(state.severity, "P1")
        # A further severity correction replaces only severity.
        state = append("severity P2\nReason: regraded.", comment="c3")
        self.assertEqual((state.disposition, state.severity), ("confirmed", "P2"))
        # Disposition correction keeps the severity.
        state = append("false-positive\nReason: upstream.", comment="c4")
        self.assertEqual(state.status, "false-positive")
        self.assertEqual(state.severity, "P2")
        # Revoked withdraws both dimensions for that author.
        state = append("revoked\nReason: withdrawn.", comment="c5")
        self.assertEqual(state.status, "revoked")
        self.assertEqual((state.disposition, state.severity), ("", ""))
        self.assertEqual(state.authors, ("11",))
        # Re-confirming after revoke restores only disposition.
        state = append("confirmed", comment="c6")
        self.assertEqual((state.status, state.severity), ("confirmed", ""))
        # Cross-author: disposition conflict keeps the unambiguous
        # severity readable.
        append("severity P0\nReason: severe.", author="22", comment="c7")
        state = append(
            "false-positive\nReason: no.", author="33", comment="c8"
        )
        self.assertEqual(state.status, "conflicting")
        self.assertEqual(
            set(state.dispositions), {"confirmed", "false-positive"}
        )
        self.assertEqual(state.disposition, "")
        self.assertEqual(state.severity, "P0")
        # Severity conflict on the other finding keeps its
        # unambiguous disposition readable.
        fid2 = self.identity.finding_ids[1]
        for text, author, comment in (
            ("confirmed", "11", "d1"),
            ("severity P1\nReason: a.", "22", "d2"),
            ("severity P3\nReason: b.", "33", "d3"),
        ):
            self.ledger.append(
                event(
                    "/oar-feedback {0} {1} {2}".format(self.run, fid2, text),
                    author=author,
                    comment=comment,
                )
            )
        state = self.ledger.state_for(self.run, fid2)
        self.assertEqual(state.status, "conflicting")
        self.assertEqual(state.disposition, "confirmed")
        self.assertEqual(state.severity, "")
        self.assertEqual(set(state.severities), {"P1", "P3"})

    def test_duplicate_delivery_and_edited_comment(self):
        evt = event(
            "/oar-feedback {0} {1} confirmed".format(self.run, self.fid)
        )
        self.assertTrue(self.ledger.append(evt))
        self.assertFalse(self.ledger.append(evt))  # exact redelivery
        edited = event(
            "/oar-feedback {0} {1} false-positive\nReason: edited.".format(
                self.run, self.fid
            )
        )
        with self.assertRaises(FeedbackError) as ctx:
            self.ledger.append(edited)
        self.assertEqual(ctx.exception.code, "duplicate_event")
        # Re-registering the identical run is idempotent; a different
        # record under the same run ID is rejected.
        self.assertFalse(self.ledger.register_run(self.record))
        other = RunRecord.from_identity(
            self.identity, publication_outcome="different"
        )
        with self.assertRaises(FeedbackError):
            self.ledger.register_run(other)

    def test_missed_events_deduplicated(self):
        text = (
            "/oar-feedback {0} missed\nPath: a.py:3\n"
            "Evidence: x = 1\nReason: not cleaned.".format(self.run)
        )
        self.ledger.append(event(text))
        self.ledger.append(event(text, comment="c2"))
        self.assertEqual(len(self.ledger.missed_for(self.run)), 1)
        self.ledger.append(event(text, author="22", comment="c3"))
        self.assertEqual(len(self.ledger.missed_for(self.run)), 2)


if __name__ == "__main__":
    unittest.main()
