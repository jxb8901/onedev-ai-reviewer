"""OAR-09 publisher tests. Synthetic data only, mock transport."""

from __future__ import annotations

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
    values: dict[str, object] = dict(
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
        self.assertIn("major", text)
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
        errors: list[Exception] = [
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
    def test_adapter_uses_provisional_client_shape(self) -> None:
        seen: list[tuple[int, str]] = []

        class FakeClient:
            def create_pull_request_comment(
                self, request_id: int, content: str
            ) -> int:
                seen.append((request_id, content))
                return 42

        transport = OneDevCommentTransport(
            FakeClient(), lambda project, pr: 100 + pr
        )
        publisher = CommentPublisher(transport, dry_run=False)
        receipt = publisher.publish(make_report())
        self.assertEqual(receipt.receipt_id, "42")
        self.assertEqual(seen[0][0], 107)  # internal id, not PR number
        self.assertIn("oar-review:v1", seen[0][1])

    def test_resolver_failure_is_definite_no_write(self) -> None:
        class FakeClient:
            def create_pull_request_comment(
                self, request_id: int, content: str
            ) -> int:  # pragma: no cover - must not be called
                raise AssertionError("write attempted")

        def bad_resolver(project: str, pr: int) -> int:
            raise LookupError("no such PR")

        publisher = CommentPublisher(
            OneDevCommentTransport(FakeClient(), bad_resolver),
            dry_run=False,
        )
        with self.assertRaises(DefinitePublishError):
            publisher.publish(make_report())

    def test_client_timeout_is_ambiguous(self) -> None:
        class FakeTimeout(Exception):
            http_status = None

        # Name contains Timeout -> ambiguous classification.
        FakeTimeout.__name__ = "OneDevTimeoutError"

        class FakeClient:
            def create_pull_request_comment(
                self, request_id: int, content: str
            ) -> int:
                raise FakeTimeout("timed out")

        publisher = CommentPublisher(
            OneDevCommentTransport(FakeClient(), lambda p, n: 1),
            dry_run=False,
        )
        with self.assertRaises(AmbiguousPublishError):
            publisher.publish(make_report())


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
            def current_shas(self, review: ReviewInput) -> tuple[str, str]:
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


if __name__ == "__main__":
    unittest.main()
