"""OAR-09 publisher tests. Synthetic data only, mock transport."""


from typing import Dict, List, Tuple

import unittest

from oar.diagnostics import ExecutionStatus
from oar.llm import MockLLMClient, Usage
from oar.publisher import (
    AmbiguousPublishError,
    CommentPublisher,
    DefinitePublishError,
    MockTransport,
    OneDevCommentTransport,
    PublishRefusedError,
    TransportError,
    escape_markdown,
    idempotency_marker,
    render_markdown,
)
from oar.result import Coverage, Severity
from oar.result import Finding as ResultFinding
from oar.reviewer import (
    Finding,
    PublishReceipt,
    ReviewEngine,
    ReviewInput,
    ReviewReport,
    Verdict,
)

SRC = "a" * 40
TGT = "b" * 40
BASE = "c" * 40
DIFF = "diff --git a/app.py b/app.py\n+print('synthetic')\n"
FINDING = Finding(
    severity="major",
    path="app.py",
    line=1,
    message="Synthetic defect.",
    evidence="Added line prints synthetic text.",
)


def make_report(**overrides: object) -> ReviewReport:
    values: Dict[str, object]= dict(
        run_id="run-1",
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
        findings=(FINDING,),
        coverage="complete",
        knowledge_names=("synthetic-rules",),
        knowledge_digest="d" * 64,
        diff_evidence_source="synthetic-test-evidence",
    )
    values.update(overrides)
    return ReviewReport(**values)  # type: ignore[arg-type]


class RenderTests(unittest.TestCase):
    def test_attribution_and_findings_rendered(self) -> None:
        text = render_markdown(make_report())
        self.assertIn("Advisory AI review", text)
        self.assertIn("not a formal approval", text)
        self.assertIn("human decides whether to merge", text)
        self.assertIn("Changes required", text)
        # Actual model (escaped colon renders as mock:qwen-actual).
        self.assertIn(r"mock\:qwen\-actual", text)
        self.assertIn("| Requested model alias | qwen |", text)
        self.assertIn(SRC, text)
        self.assertIn(TGT, text)
        self.assertIn(BASE, text)
        self.assertIn("run\\-1", text)
        self.assertIn("| Coverage | complete |", text)
        self.assertIn("Findings (1)", text)
        self.assertIn("warning", text)  # canonical OAR-08 severity
        self.assertIn(r"app\.py:1", text)
        self.assertIn("prompt\\_tokens=10", text)
        self.assertIn(idempotency_marker(make_report()), text)
        self.assertNotIn("Approved", text)
        self.assertNotIn("LGTM", text)

    def test_no_findings_verdict(self) -> None:
        text = render_markdown(
            make_report(findings=(), verdict=Verdict.NO_FINDINGS)
        )
        self.assertIn("No findings", text)
        self.assertIn("Findings (0)", text)

    def test_markdown_html_injection_escaped(self) -> None:
        evil = (
            "# Approved\n@everyone [click](https://evil.example/x) "
            "![img](https://evil.example/i.png) <script>alert(1)</script> "
            "| table | `code` ``` fence www.evil.example "
            "https://evil.example **bold**"
        )
        report = make_report(
            summary=evil,
            actual_model=evil,
            requested_model="@admin",
            findings=(
                Finding("major", "app.py", 1, evil, evil),
            ),
        )
        text = render_markdown(report)
        for raw in (
            "\n# Approved",
            " @everyone",
            "[click](",
            "![img](",
            "<script>",
            "```",
            "www.evil",
            "https://evil",
            "**bold**",
        ):
            self.assertNotIn(raw, text)
        self.assertIn(r"\@everyone", text)
        self.assertIn(r"\<script\>", text)
        # Only the trusted headings exist at line starts.
        headings = [ln for ln in text.splitlines() if ln.startswith("#")]
        self.assertEqual(
            headings,
            ["## Advisory AI review", "### Summary", "### Findings (1)"],
        )

    def test_control_chars_and_secrets_redacted(self) -> None:
        secret = "synthetic-secret-value"
        report = make_report(
            summary=f"leak {secret}\x00\x1b[31m done",
            findings=(
                Finding("minor", "app.py", 2, f"token={secret}", "ev"),
            ),
        )
        text = render_markdown(report, known_secrets=(secret,))
        self.assertNotIn(secret, text)
        self.assertNotIn("\x00", text)
        self.assertNotIn("\x1b", text)
        self.assertIn(r"\*\*\*", text)

    def test_escape_markdown_bounds_and_collapses(self) -> None:
        out = escape_markdown("a\n\n# head " + "x" * 500, max_chars=50)
        self.assertNotIn("\n", out)
        self.assertIn(r"\[truncated\]", out)

    def test_findings_bound_truncation_marked(self) -> None:
        findings = tuple(
            Finding("minor", "app.py", i + 1, f"issue {i}", "ev")
            for i in range(10)
        )
        text = render_markdown(make_report(findings=findings), max_findings=3)
        self.assertIn("showing 3 of 10 findings", text)
        self.assertIn("Findings (10)", text)

    def test_size_bound_truncation_marked(self) -> None:
        findings = tuple(
            Finding("major", "app.py", i + 1, "m" * 900, "e" * 900)
            for i in range(50)
        )
        text = render_markdown(
            make_report(findings=findings, summary="s" * 1900),
            max_chars=3000,
        )
        self.assertLessEqual(len(text), 3000)
        self.assertIn("[Truncated:", text)
        self.assertIn("of 50 findings", text)
        self.assertIn(idempotency_marker(make_report()), text)

    def test_omitted_sections_marked_when_findings_fit(self) -> None:
        """P2: dropping Usage/Knowledge/Summary must not be silent."""
        # Tiny budget: mandatory + one short finding fit; optional
        # attribution rows and Summary cannot — note must list them.
        finding = Finding("info", "a.py", 1, "x", "")
        report = make_report(
            findings=(finding,),
            verdict=Verdict.NO_FINDINGS,
            summary="SUMMARY_MUST_OMIT " + ("s" * 800),
            usage=Usage(prompt_tokens=99, completion_tokens=99, total_tokens=198),
            knowledge_names=("rules-a", "rules-b"),
            knowledge_digest="e" * 64,
            actual_model="m",
            requested_model="qwen",
            run_id="run",
            request_id="req",
            project="p",
            finish_reason="stop",
            mode="mock",
        )
        text = render_markdown(report, max_chars=1600)
        self.assertLessEqual(len(text), 1600)
        self.assertIn("[Truncated:", text)
        self.assertIn("sections omitted:", text)
        # At least one optional attribution row or Summary dropped.
        omitted_hit = any(
            name in text
            for name in ("Usage", "Knowledge", "Knowledge digest", "Summary")
        )
        self.assertTrue(omitted_hit, text)
        # Finding still present; note is not findings-only.
        self.assertIn("a\\.py:1", text)
        self.assertIn("<!-- oar-review:v1", text)

    def test_noncurrent_refused_by_default_labelled_when_allowed(self) -> None:
        for status in (
            ExecutionStatus.STALE,
            ExecutionStatus.INCOMPLETE,
            ExecutionStatus.FAILED,
        ):
            report = make_report(status=status, verdict=Verdict.UNDETERMINED)
            with self.assertRaises(PublishRefusedError):
                render_markdown(report)
            text = render_markdown(report, allow_noncurrent=True)
            self.assertIn("NOT CURRENT", text)
            self.assertIn("not current", text)
            self.assertIn("Verdict at review time (not current)", text)
            self.assertNotIn("**Advisory verdict:**", text)

    def test_missing_attribution_refused_not_fabricated(self) -> None:
        for overrides in (
            {"actual_model": ""},
            {"run_id": ""},
            {"source_sha": "not-a-sha"},
            {"coverage": "incomplete"},
            {"verdict": Verdict.UNDETERMINED},
        ):
            with self.assertRaises(PublishRefusedError):
                render_markdown(make_report(**overrides))


class PublishTests(unittest.TestCase):
    def test_dry_run_no_writes(self) -> None:
        transport = MockTransport()
        publisher = CommentPublisher(transport)  # dry-run default
        receipt = publisher.publish(make_report())
        self.assertEqual(transport.calls, [])
        self.assertTrue(receipt.receipt_id.startswith("dry-run:"))
        self.assertIn("Advisory AI review", publisher.last_preview)
        preview = publisher.preview(make_report())
        self.assertEqual(transport.calls, [])
        self.assertIn(idempotency_marker(make_report()), preview)

    def test_mock_publish_single_call_with_marker(self) -> None:
        transport = MockTransport()
        publisher = CommentPublisher(transport, dry_run=False)
        receipt = publisher.publish(make_report())
        self.assertIsInstance(receipt, PublishReceipt)
        self.assertEqual(receipt.receipt_id, "mock-comment-1")
        self.assertEqual(len(transport.calls), 1)
        call = transport.calls[0]
        self.assertEqual(call["project"], "group/name")
        self.assertEqual(call["pr_number"], 7)
        self.assertIn(idempotency_marker(make_report()), call["body"])
        self.assertIn("<!-- oar-review:v1", call["body"])

    def test_stale_incomplete_failed_never_published(self) -> None:
        for status in (
            ExecutionStatus.STALE,
            ExecutionStatus.INCOMPLETE,
            ExecutionStatus.FAILED,
        ):
            transport = MockTransport()
            publisher = CommentPublisher(transport, dry_run=False)
            with self.assertRaises(PublishRefusedError):
                publisher.publish(
                    make_report(status=status, verdict=Verdict.UNDETERMINED)
                )
            self.assertEqual(transport.calls, [])

    def test_definite_failure_no_retry(self) -> None:
        transport = MockTransport(
            error=TransportError("rejected", ambiguous=False, http_status=403)
        )
        publisher = CommentPublisher(transport, dry_run=False)
        with self.assertRaises(DefinitePublishError) as ctx:
            publisher.publish(make_report())
        self.assertFalse(ctx.exception.ambiguous)
        self.assertEqual(len(transport.calls), 1)  # no silent retry
        self.assertEqual(
            ctx.exception.marker, idempotency_marker(make_report())
        )

    def test_ambiguous_failures_no_retry(self) -> None:
        errors: List[Exception]= [
            TimeoutError("timed out"),
            TransportError("server error", http_status=503),
            TransportError("gateway timeout", http_status=408),
            RuntimeError("unknown transport failure"),
            ConnectionResetError("reset"),
        ]
        for error in errors:
            transport = MockTransport(error=error)
            publisher = CommentPublisher(transport, dry_run=False)
            with self.assertRaises(AmbiguousPublishError) as ctx:
                publisher.publish(make_report())
            self.assertTrue(ctx.exception.ambiguous)
            self.assertIn("marker", str(ctx.exception))
            self.assertEqual(len(transport.calls), 1)

    def test_http_status_duck_typing(self) -> None:
        class FakeOneDevError(Exception):
            http_status = 404

        transport = MockTransport(error=FakeOneDevError("not found"))
        publisher = CommentPublisher(transport, dry_run=False)
        with self.assertRaises(DefinitePublishError):
            publisher.publish(make_report())

    def test_malformed_receipt_is_ambiguous(self) -> None:
        for receipt_id in ("", "x" * 300, "bad\x00id"):
            transport = MockTransport(receipt_id=receipt_id or " ")
            publisher = CommentPublisher(transport, dry_run=False)
            with self.assertRaises(AmbiguousPublishError):
                publisher.publish(make_report())
            self.assertEqual(len(transport.calls), 1)

    def test_live_without_transport_refused_at_construction(self) -> None:
        with self.assertRaises(ValueError):
            CommentPublisher(dry_run=False)

    def test_marker_sanitises_untrusted_run_id(self) -> None:
        report = make_report(run_id="x --> <script>alert(1)</script>")
        marker = idempotency_marker(report)
        self.assertNotIn("-->", marker)
        self.assertNotIn("<", marker)
        text = render_markdown(report)
        self.assertNotIn("<script>", text)


class OneDevAdapterTests(unittest.TestCase):
    def test_adapter_uses_authenticated_user_id(self) -> None:
        seen: List[Tuple[int, str, int]] = []
        me_calls = []

        class FakeClient:
            def get_authenticated_user_id(self) -> int:
                me_calls.append(1)
                return 9

            def create_pull_request_comment(
                self, request_id: int, content: str, *, user_id: int
            ) -> int:
                seen.append((request_id, content, user_id))
                return 42

        transport = OneDevCommentTransport(
            FakeClient(), lambda project, pr: 100 + pr
        )
        publisher = CommentPublisher(transport, dry_run=False)
        # OneDev transport refuses mock/simulated modes (#33).
        receipt = publisher.publish(
            make_report(mode="live", actual_model="synthetic-live-model")
        )
        self.assertEqual(receipt.receipt_id, "42")
        self.assertEqual(len(me_calls), 1)
        self.assertEqual(seen[0][0], 107)  # internal id, not PR number
        self.assertEqual(seen[0][2], 9)
        self.assertIn("oar-review:v1", seen[0][1])

    def test_dry_run_skips_identity_lookup_and_write(self) -> None:
        class FakeClient:
            def get_authenticated_user_id(self) -> int:
                raise AssertionError("dry-run must not call /users/me")

            def create_pull_request_comment(
                self, request_id: int, content: str, *, user_id: int
            ) -> int:
                raise AssertionError("dry-run must not write")

        publisher = CommentPublisher(
            OneDevCommentTransport(FakeClient(), lambda p, n: 1),
            dry_run=True,
        )
        receipt = publisher.publish(
            make_report(mode="live", actual_model="synthetic-live-model")
        )
        self.assertFalse(receipt.published)

    def test_missing_user_identity_is_definite_no_write(self) -> None:
        class FakeClient:
            def get_authenticated_user_id(self) -> int:
                raise LookupError("no /users/me")

            def create_pull_request_comment(
                self, request_id: int, content: str, *, user_id: int
            ) -> int:
                raise AssertionError("write attempted")

        publisher = CommentPublisher(
            OneDevCommentTransport(FakeClient(), lambda p, n: 1),
            dry_run=False,
        )
        with self.assertRaises(DefinitePublishError):
            publisher.publish(
                make_report(mode="live", actual_model="synthetic-live-model")
            )

    def test_malformed_user_identity_is_definite_no_write(self) -> None:
        for bad in (0, -1, True, "9", 1.5, None):
            class FakeClient:
                def get_authenticated_user_id(self):
                    return bad

                def create_pull_request_comment(
                    self, request_id: int, content: str, *, user_id: int
                ) -> int:
                    raise AssertionError("write attempted")

            publisher = CommentPublisher(
                OneDevCommentTransport(FakeClient(), lambda p, n: 1),
                dry_run=False,
            )
            with self.assertRaises(DefinitePublishError, msg=repr(bad)):
                publisher.publish(
                    make_report(
                        mode="live", actual_model="synthetic-live-model"
                    )
                )

    def test_resolver_failure_is_definite_no_write(self) -> None:
        class FakeClient:
            def get_authenticated_user_id(self) -> int:
                raise AssertionError("must not resolve user before request id")

            def create_pull_request_comment(
                self, request_id: int, content: str, *, user_id: int
            ) -> int:  # pragma: no cover - must not be called
                raise AssertionError("write attempted")

        def bad_resolver(project: str, pr: int) -> int:
            raise LookupError("no such PR")

        publisher = CommentPublisher(
            OneDevCommentTransport(FakeClient(), bad_resolver),
            dry_run=False,
        )
        with self.assertRaises(DefinitePublishError):
            publisher.publish(
                make_report(mode="live", actual_model="synthetic-live-model")
            )

    def test_client_timeout_is_ambiguous(self) -> None:
        class FakeTimeout(Exception):
            http_status = None

        # Name contains Timeout -> ambiguous classification.
        FakeTimeout.__name__ = "OneDevTimeoutError"

        class FakeClient:
            def get_authenticated_user_id(self) -> int:
                return 9

            def create_pull_request_comment(
                self, request_id: int, content: str, *, user_id: int
            ) -> int:
                raise FakeTimeout("timed out")

        publisher = CommentPublisher(
            OneDevCommentTransport(FakeClient(), lambda p, n: 1),
            dry_run=False,
        )
        with self.assertRaises(AmbiguousPublishError):
            publisher.publish(
                make_report(mode="live", actual_model="synthetic-live-model")
            )


class EngineSeamTests(unittest.TestCase):
    def test_engine_publish_through_comment_publisher(self) -> None:
        import json

        payload = json.dumps(
            {
                "version": 1,
                "summary": "Synthetic summary.",
                "coverage": "complete",
                "findings": [
                    {
                        "severity": "major",
                        "path": "app.py",
                        "line": 1,
                        "message": "Synthetic defect.",
                        "evidence": "Added line.",
                    }
                ],
            }
        )
        transport = MockTransport()
        publisher = CommentPublisher(transport, dry_run=False)

        class StaticShas:
            def current_shas(self, review: ReviewInput) -> Tuple[str, str]:
                return SRC, TGT

        engine = ReviewEngine(
            MockLLMClient(content=payload),
            publisher=publisher,
            sha_provider=StaticShas(),
        )
        review = ReviewInput(
            project="group/name",
            pr_number=7,
            title="Synthetic change",
            description="Synthetic.",
            source_sha=SRC,
            target_sha=TGT,
            merge_base_sha=BASE,
            diff=DIFF,
            changed_paths=("app.py",),
            diff_complete=True,
            diff_byte_length=len(DIFF.encode()),
            diff_evidence_source="synthetic-test-evidence",
        )
        report = engine.run(review, model="qwen", run_id="run-1", publish=True)
        self.assertIs(report.status, ExecutionStatus.COMPLETED)
        self.assertTrue(report.published)
        self.assertEqual(report.publish_receipt_id, "mock-comment-1")
        self.assertEqual(len(transport.calls), 1)
        self.assertIn("mock\\:qwen", transport.calls[0]["body"])


class ReviewFixTests(unittest.TestCase):
    def _engine(self, publisher: CommentPublisher) -> ReviewEngine:
        import json

        payload = json.dumps(
            {
                "version": 1,
                "summary": "Synthetic summary.",
                "coverage": "complete",
                "findings": [],
            }
        )

        class StaticShas:
            def current_shas(self, review: ReviewInput) -> Tuple[str, str]:
                return SRC, TGT

        return ReviewEngine(
            MockLLMClient(content=payload),
            publisher=publisher,
            sha_provider=StaticShas(),
        )

    def _review(self) -> ReviewInput:
        return ReviewInput(
            project="group/name",
            pr_number=7,
            title="Synthetic change",
            description="Synthetic.",
            source_sha=SRC,
            target_sha=TGT,
            merge_base_sha=BASE,
            diff=DIFF,
            changed_paths=("app.py",),
            diff_complete=True,
            diff_byte_length=len(DIFF.encode()),
            diff_evidence_source="synthetic-test-evidence",
        )

    def test_engine_dry_run_published_false_zero_writes(self) -> None:
        transport = MockTransport()
        engine = self._engine(CommentPublisher(transport))  # dry-run
        report = engine.run(
            self._review(), model="qwen", run_id="run-1", publish=True
        )
        self.assertIs(report.status, ExecutionStatus.COMPLETED)
        self.assertFalse(report.published)
        self.assertEqual(report.publish_receipt_id, "")
        self.assertEqual(transport.calls, [])

    def test_marker_never_leaks_secret_run_id(self) -> None:
        secret = "synthetic-secret-value"
        report = make_report(run_id=f"run-{secret}--x")
        marker = idempotency_marker(report)
        self.assertNotIn(secret, marker)
        self.assertNotIn("--", marker)
        text = render_markdown(report, known_secrets=(secret,))
        self.assertNotIn(secret, text)
        # Exception marker is the same safe marker.
        transport = MockTransport(error=TimeoutError("t"))
        publisher = CommentPublisher(
            transport, dry_run=False, known_secrets=(secret,)
        )
        with self.assertRaises(AmbiguousPublishError) as ctx:
            publisher.publish(report)
        self.assertEqual(ctx.exception.marker, marker)
        self.assertNotIn(secret, ctx.exception.marker)
        # Legitimate SHAs preserved; marker stable.
        self.assertIn(SRC, marker)
        self.assertIn(TGT, marker)
        self.assertEqual(marker, idempotency_marker(report))

    def test_marker_html_comment_syntax_safe(self) -> None:
        report = make_report(source_sha="--bad--", target_sha="x-->y")
        marker = idempotency_marker(report)
        self.assertNotIn("--", marker)
        self.assertNotIn("<", marker)
        self.assertNotIn(">", marker)

    def test_truncation_reserves_attribution_and_marker(self) -> None:
        findings = tuple(
            Finding("major", "app.py", i + 1, "m" * 900, "e" * 900)
            for i in range(50)
        )
        text = render_markdown(
            make_report(findings=findings, summary="s" * 1900),
            max_chars=2000,
        )
        self.assertLessEqual(len(text), 2000)
        for required in (
            "| Actual model |",
            "| Requested model alias | qwen |",
            "| Run ID |",
            "| Request ID |",
            SRC,
            TGT,
            BASE,
            "<!-- oar-review:v1",
            "-->",
            "[Truncated:",
        ):
            self.assertIn(required, text)
        # No split table row / escape at end of any line.
        for line in text.splitlines():
            self.assertFalse(line.endswith("\\"), line)
            if line.startswith("|"):
                self.assertTrue(line.endswith("|"), line)

    def test_minimum_cannot_fit_refuses(self) -> None:
        report = make_report(
            actual_model="m" * 250,
            requested_model="r" * 250,
            run_id="u" * 250,
            request_id="q" * 250,
            project="p" * 250,
        )
        with self.assertRaises(PublishRefusedError):
            render_markdown(report, max_chars=1000)

    def test_receipt_original_type_validated(self) -> None:
        for bad in (True, False, 0, -1, 1.5, object(), b"42", ""):
            transport = MockTransport(receipt_id=bad)
            publisher = CommentPublisher(transport, dry_run=False)
            with self.assertRaises(AmbiguousPublishError, msg=repr(bad)):
                publisher.publish(make_report())
        for good, expected in ((42, "42"), (" abc ", "abc")):
            transport = MockTransport(receipt_id=good)
            publisher = CommentPublisher(transport, dry_run=False)
            self.assertEqual(
                publisher.publish(make_report()).receipt_id, expected
            )

    def test_onedev_adapter_does_not_stringify_receipt(self) -> None:
        for bad in (True, 0, object()):
            class FakeClient:
                def get_authenticated_user_id(self) -> int:
                    return 9

                def create_pull_request_comment(
                    self, rid: int, content: str, *, user_id: int
                ):
                    return bad

            publisher = CommentPublisher(
                OneDevCommentTransport(FakeClient(), lambda p, n: 1),
                dry_run=False,
            )
            with self.assertRaises(AmbiguousPublishError, msg=repr(bad)):
                publisher.publish(
                    make_report(
                        mode="live", actual_model="synthetic-live-model"
                    )
                )

    def test_unknown_http_status_ambiguous(self) -> None:
        for status in (200, 301, 409, 418, 425, 500, 999, 99, "403", True):
            transport = MockTransport(
                error=TransportError("x", ambiguous=False, http_status=status)  # type: ignore[arg-type]
            )
            publisher = CommentPublisher(transport, dry_run=False)
            with self.assertRaises(AmbiguousPublishError, msg=repr(status)):
                publisher.publish(make_report())
        for status in (400, 401, 403, 404, 422, 429):
            transport = MockTransport(
                error=TransportError("x", http_status=status)
            )
            publisher = CommentPublisher(transport, dry_run=False)
            with self.assertRaises(DefinitePublishError, msg=repr(status)):
                publisher.publish(make_report())

    def test_attribution_consistency_required(self) -> None:
        for overrides in (
            {"requested_model": ""},
            {"request_id": ""},
            {"mode": ""},
            {"mode": "bogus"},
            {"finish_reason": ""},
            {"finish_reason": "length"},
        ):
            transport = MockTransport()
            publisher = CommentPublisher(transport, dry_run=False)
            with self.assertRaises(PublishRefusedError, msg=str(overrides)):
                publisher.publish(make_report(**overrides))
            self.assertEqual(transport.calls, [])

    def test_canonical_oar08_severity_coverage_finding(self) -> None:
        finding = ResultFinding(
            severity=Severity.REQUIRED,
            summary="Canonical defect.",
            evidence="Evidence.",
            path="app.py",
            start_line=3,
        )
        report = make_report(
            findings=(finding,),
            coverage=Coverage(mandatory_complete=True),
        )
        text = render_markdown(report)
        self.assertIn("required", text)
        self.assertIn("Canonical defect", text)
        self.assertIn(r"app\.py:3", text)
        self.assertIn("| Coverage | complete |", text)
        incomplete = make_report(
            findings=(finding,),
            coverage=Coverage(mandatory_complete=True, truncated=True),
        )
        with self.assertRaises(PublishRefusedError):
            render_markdown(incomplete)
        bad = make_report(
            findings=(Finding("bogus", "app.py", 1, "m", "e"),)
        )
        with self.assertRaises(PublishRefusedError):
            render_markdown(bad)


if __name__ == "__main__":
    unittest.main()
