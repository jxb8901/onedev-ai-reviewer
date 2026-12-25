"""#43 Phase B native inline publication. Synthetic fixtures only.

No live OneDev host is contacted. The 16.8.0 REST shape comes from
tagged public source; the live contract stays unverified.
"""

from __future__ import print_function

import json
import unittest

from http_fakes import Router, http_error, json_response, text_response
from oar.clients.onedev import (
    OneDevClient,
    OneDevClientConfig,
    OneDevCredentials,
)
from oar.config import VerifiedInlineContract
from oar.publisher import PublishRefusedError
from oar.diagnostics import ExecutionStatus
from oar.inline_comments import (
    API_SUPPORTED,
    API_UNSUPPORTED,
    API_UNVERIFIED,
    assess_inline_api,
    build_inline_plan,
    render_inline_comment,
)
from oar.llm import Usage
from oar.publisher import (
    CommentPublisher,
    MockTransport,
    PartialPublishError,
)
from oar.reviewer import Finding, ReviewReport, Verdict
from oar.suggestions import KnowledgeSuggestion


SRC = "a" * 40
TGT = "b" * 40
BASE = "c" * 40
DIFF = (
    "diff --git a/app.py b/app.py\n"
    "--- a/app.py\n"
    "+++ b/app.py\n"
    "@@ -1,2 +1,2 @@\n"
    " keep\n"
    "-old\n"
    "+new\n"
)
SERVER = "https://onedev.example.invalid"
CONTRACT = VerifiedInlineContract(server=SERVER, version="16.8.0")
FINDING = Finding(
    severity="major",
    path="app.py",
    line=2,
    message="問題：合成缺陷。\n\n建議：修正。",
    evidence="new",
    id="F1",
)
UNANCHORED = Finding(
    severity="minor",
    path="missing.py",
    line=9,
    message="問題：無法錨定。",
    evidence="n/a",
)


def make_report(**overrides):
    values = dict(
        run_id="run-inline-1",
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
        findings=(FINDING, UNANCHORED),
        coverage="complete",
        diff=DIFF,
        diff_evidence_source="synthetic-test-evidence",
    )
    values.update(overrides)
    return ReviewReport(**values)


class FakeInlineClient(object):
    def __init__(
        self,
        *,
        version="16.8.0",
        comments=None,
        create_error=None,
        list_error=None,
        version_error=None,
    ):
        self.version = version
        self.comments = [] if comments is None else comments
        self.create_error = create_error
        self.list_error = list_error
        self.version_error = version_error
        self.creates = []
        self.list_calls = 0
        self.next_id = 501

    def read_server_version(self):
        if self.version_error is not None:
            raise self.version_error
        return self.version

    def get_pull_request_code_comments(self, request_id):
        self.list_calls += 1
        if self.list_error is not None:
            raise self.list_error
        return list(self.comments)

    def create_code_comment(self, **kwargs):
        if self.create_error is not None:
            error = self.create_error
            self.create_error = None
            raise error
        self.creates.append(kwargs)
        receipt = self.next_id
        self.next_id += 1
        return receipt


class PlanTests(unittest.TestCase):
    def test_verified_anchor_maps_to_zero_based_range(self):
        plan = build_inline_plan(make_report(), max_comments=20)
        self.assertEqual(len(plan.items), 1)
        item = plan.items[0]
        self.assertEqual(item.path, "app.py")
        self.assertEqual(item.commit_hash, SRC)
        self.assertEqual(item.from_row, 1)
        self.assertEqual(item.to_row, 1)
        self.assertEqual(plan.skipped[0][0], 2)

    def test_empty_supplied_evidence_skipped_inline(self):
        # #76: empty/whitespace/None production evidence is invalid
        # supplied evidence, not legacy line-only absence.
        for evidence in ("", "   ", None):
            finding = Finding(
                severity="major",
                path="app.py",
                line=2,
                message="問題：合成缺陷。",
                evidence=evidence,
            )
            plan = build_inline_plan(
                make_report(findings=(finding,)), max_comments=20
            )
            self.assertEqual(plan.items, (), repr(evidence))
            self.assertEqual(
                plan.skipped, ((1, "evidence_missing"),), repr(evidence)
            )

    def test_cap_leaves_extra_findings_out_of_inline_plan(self):
        extra = Finding(
            severity="info",
            path="app.py",
            line=1,
            message="問題：另一處。",
            evidence="keep",
        )
        report = make_report(findings=(FINDING, extra))
        plan = build_inline_plan(report, max_comments=1)
        self.assertEqual(len(plan.items), 1)
        self.assertEqual(plan.capped, (2,))

    def test_inline_body_is_chinese_and_escaped(self):
        secret = "synth-secret-token"
        finding = Finding(
            severity="major",
            path="app.py",
            line=2,
            message="問題：<script>alert(1)</script> 與 {0}".format(secret),
            evidence="new",
        )
        text = render_inline_comment(
            finding,
            make_report(findings=(finding,)),
            finding_index=1,
            known_secrets=(secret,),
        )
        self.assertIn("嚴重程度", text)
        self.assertIn("不是正式核准", text)
        self.assertNotIn("<script>", text)
        self.assertNotIn(secret, text)
        # #80: public feedback finding ID, not the internal id.
        self.assertRegex(text, r"finding=F[0-9a-f]{16}")

    def test_inline_body_keeps_marker_when_truncated(self):
        finding = Finding(
            severity="major",
            path="app.py",
            line=2,
            message="問題：" + ("長" * 5000),
            evidence="new",
            id="F9",
        )
        text = render_inline_comment(
            finding, make_report(findings=(finding,)), finding_index=1
        )
        self.assertLessEqual(len(text), 4000)
        self.assertRegex(text, r"finding=F[0-9a-f]{16}$")


class AssessmentTests(unittest.TestCase):
    def test_enabled_without_contract_is_unverified(self):
        client = FakeInlineClient(version="16.8.0")
        assessment = assess_inline_api(client, 77, actual_server=SERVER)
        self.assertEqual(assessment.status, API_UNVERIFIED)
        self.assertIn("operator-verified", assessment.reason)
        self.assertEqual(client.list_calls, 0)

    def test_16_5_version_is_unsupported(self):
        client = FakeInlineClient(version="16.5.8")
        assessment = assess_inline_api(
            client,
            77,
            verified_contract=CONTRACT,
            actual_server=SERVER,
        )
        self.assertEqual(assessment.status, API_UNSUPPORTED)
        self.assertEqual(client.list_calls, 0)

    def test_later_version_is_not_assumed_supported(self):
        client = FakeInlineClient(version="16.9.0")
        assessment = assess_inline_api(
            client,
            77,
            verified_contract=CONTRACT,
            actual_server=SERVER,
        )
        self.assertEqual(assessment.status, API_UNVERIFIED)
        self.assertEqual(client.list_calls, 0)

    def test_unreadable_version_is_unverified(self):
        client = FakeInlineClient(version_error=RuntimeError("no version"))
        assessment = assess_inline_api(
            client,
            77,
            verified_contract=CONTRACT,
            actual_server=SERVER,
        )
        self.assertEqual(assessment.status, API_UNVERIFIED)

    def test_suffix_or_fourth_component_does_not_match(self):
        for live in ("16.8.0-rc1", "16.8.0.1"):
            client = FakeInlineClient(version=live)
            assessment = assess_inline_api(
                client,
                77,
                verified_contract=CONTRACT,
                actual_server=SERVER,
            )
            self.assertEqual(assessment.status, API_UNVERIFIED, live)
            self.assertEqual(client.list_calls, 0, live)

    def test_matching_16_5_is_unsupported_without_list(self):
        client = FakeInlineClient(version="16.5.8")
        assessment = assess_inline_api(
            client,
            77,
            verified_contract=VerifiedInlineContract(
                server=SERVER, version="16.5.8"
            ),
            actual_server=SERVER,
        )
        self.assertEqual(assessment.status, API_UNSUPPORTED)
        self.assertEqual(client.list_calls, 0)

    def test_matching_contract_and_list_allows_supported(self):
        client = FakeInlineClient(version="16.8.0")
        assessment = assess_inline_api(
            client,
            77,
            verified_contract=CONTRACT,
            actual_server=SERVER,
        )
        self.assertEqual(assessment.status, API_SUPPORTED)
        self.assertIn("operator-verified", assessment.reason)
        self.assertEqual(client.list_calls, 1)
        self.assertEqual(client.creates, [])


def _inline_publisher(transport, client, **kwargs):
    values = dict(
        dry_run=False,
        inline_enabled=True,
        onedev_client=client,
        request_id=77,
        project_id=42,
        freshness_check=lambda report: None,
        identity_check=lambda: 9,
        verified_contract=CONTRACT,
        inline_server=SERVER,
    )
    values.update(kwargs)
    return CommentPublisher(transport, **values)


class PublisherInlineTests(unittest.TestCase):
    def test_disabled_keeps_summary_only(self):
        transport = MockTransport()
        client = FakeInlineClient()
        publisher = CommentPublisher(
            transport,
            dry_run=False,
            inline_enabled=False,
            onedev_client=client,
            request_id=77,
            project_id=42,
        )
        receipt = publisher.publish(make_report(), user_id=9)
        self.assertTrue(receipt.published)
        self.assertEqual(len(transport.calls), 1)
        self.assertEqual(client.creates, [])
        self.assertEqual(client.list_calls, 0)

    def test_dry_run_enabled_writes_nothing(self):
        transport = MockTransport()
        client = FakeInlineClient()
        publisher = CommentPublisher(
            transport,
            dry_run=True,
            inline_enabled=True,
            onedev_client=client,
            request_id=77,
            project_id=42,
        )
        receipt = publisher.publish(make_report(), user_id=9)
        self.assertFalse(receipt.published)
        self.assertEqual(transport.calls, [])
        self.assertEqual(client.creates, [])
        self.assertEqual(client.list_calls, 0)

    def test_enabled_unsupported_api_stays_summary_only(self):
        transport = MockTransport()
        client = FakeInlineClient(version="16.5.8")
        publisher = _inline_publisher(transport, client)
        receipt = publisher.publish(make_report(), user_id=9)
        self.assertTrue(receipt.published)
        self.assertEqual(receipt.publication_outcome, "summary_only")
        self.assertIn("unsupported", receipt.publication_detail)
        self.assertEqual(len(transport.calls), 1)
        self.assertEqual(client.creates, [])
        self.assertIn("合成摘要", transport.calls[0]["body"])
        self.assertIn("missing", transport.calls[0]["body"])

    def test_enabled_supported_api_posts_eligible_inline_comments(self):
        transport = MockTransport()
        client = FakeInlineClient(version="16.8.0")
        freshness = []

        def check(report):
            freshness.append(report.source_sha)

        publisher = _inline_publisher(
            transport,
            client,
            inline_max_comments=20,
            freshness_check=check,
        )
        receipt = publisher.publish(make_report(), user_id=9)
        self.assertEqual(receipt.publication_outcome, "complete")
        self.assertEqual(len(transport.calls), 1)
        self.assertEqual(len(client.creates), 1)
        self.assertEqual(receipt.inline_planned, 1)
        self.assertEqual(receipt.inline_created, 1)
        self.assertEqual(receipt.inline_skipped, 1)
        self.assertTrue(receipt.publication_marker)
        # #80: receipts carry the public feedback finding ID.
        self.assertRegex(
            receipt.inline_receipts[0].finding_id, r"^F[0-9a-f]{16}$"
        )
        self.assertEqual(receipt.inline_receipts[0].outcome, "created")
        created = client.creates[0]
        self.assertEqual(created["project_id"], 42)
        self.assertEqual(created["path"], "app.py")
        self.assertEqual(created["commit_hash"], SRC)
        self.assertEqual(created["from_row"], 1)
        self.assertEqual(created["old_commit_hash"], BASE)
        self.assertEqual(created["new_commit_hash"], SRC)
        self.assertEqual(created["pull_request_id"], 77)
        self.assertIn("嚴重程度", created["content"])
        self.assertEqual(freshness, [SRC, SRC])
        summary = transport.calls[0]["body"]
        self.assertIn("missing", summary)
        self.assertIn("合成摘要", summary)

    def test_inline_publish_keeps_knowledge_suggestions_in_summary(self):
        suggestion = KnowledgeSuggestion(
            id="KS1",
            action="update",
            target="always-on",
            related_findings=("F1",),
            title="補充合成邊界說明",
            proposed_content="在必要技能中補充合成邊界範例。",
            rationale="對應發現項 F1。",
        )
        transport = MockTransport()
        client = FakeInlineClient(version="16.8.0")
        publisher = _inline_publisher(transport, client)
        receipt = publisher.publish(
            make_report(knowledge_suggestions=(suggestion,)), user_id=9
        )
        self.assertEqual(receipt.publication_outcome, "complete")
        self.assertEqual(len(client.creates), 1)
        summary = transport.calls[0]["body"]
        self.assertIn("知識建議", summary)
        self.assertIn("不會寫入技能或知識", summary)
        self.assertIn("補充合成邊界說明", summary)
        self.assertIn("合成摘要", summary)
        self.assertNotIn("不會寫入技能或知識", client.creates[0]["content"])

    def test_partial_failure_stops_without_retry_or_delete(self):
        transport = MockTransport()
        extra = Finding(
            severity="info",
            path="app.py",
            line=1,
            message="問題：第二處。",
            evidence="keep",
        )
        client = FakeInlineClient(
            version="16.8.0",
            create_error=TimeoutError("synthetic timeout"),
        )
        publisher = _inline_publisher(transport, client)
        with self.assertRaises(PartialPublishError) as raised:
            publisher.publish(
                make_report(findings=(FINDING, extra)), user_id=9
            )
        err = raised.exception
        self.assertTrue(err.summary_receipt_id)
        self.assertEqual(len(transport.calls), 1)
        self.assertEqual(client.creates, [])
        outcomes = [item.outcome for item in err.inline_receipts]
        self.assertEqual(outcomes[0], "unknown")
        self.assertIn("not_attempted", outcomes)
        self.assertTrue(err.ambiguous)
        self.assertEqual(err.inline_counts.unknown, 1)
        self.assertEqual(err.inline_counts.not_attempted, 1)

    def test_malformed_receipt_includes_remaining_items(self):
        transport = MockTransport()
        extra = Finding(
            severity="info",
            path="app.py",
            line=1,
            message="問題：第二處。",
            evidence="keep",
            id="F2",
        )
        client = FakeInlineClient(version="16.8.0")

        def bad_create(**kwargs):
            client.creates.append(kwargs)
            return 0

        client.create_code_comment = bad_create
        publisher = _inline_publisher(transport, client)
        with self.assertRaises(PartialPublishError) as raised:
            publisher.publish(
                make_report(findings=(FINDING, extra)), user_id=9
            )
        outcomes = [item.outcome for item in raised.exception.inline_receipts]
        self.assertEqual(outcomes, ["unknown", "not_attempted"])

    def test_stale_before_inline_write_stops(self):
        transport = MockTransport()
        client = FakeInlineClient(version="16.8.0")

        calls = []

        def stale(report):
            calls.append(report.source_sha)
            if len(calls) > 1:
                raise RuntimeError("sha moved")

        publisher = _inline_publisher(
            transport, client, freshness_check=stale
        )
        with self.assertRaises(PartialPublishError) as raised:
            publisher.publish(make_report(), user_id=9)
        self.assertTrue(raised.exception.stale)
        self.assertEqual(client.creates, [])
        self.assertEqual(len(transport.calls), 1)
        outcomes = [item.outcome for item in raised.exception.inline_receipts]
        self.assertEqual(outcomes, ["not_attempted"])

    def test_missing_freshness_fails_closed_for_inline(self):
        transport = MockTransport()
        client = FakeInlineClient(version="16.8.0")
        publisher = CommentPublisher(
            transport,
            dry_run=False,
            inline_enabled=True,
            onedev_client=client,
            request_id=77,
            project_id=42,
            identity_check=lambda: 9,
            verified_contract=CONTRACT,
            inline_server=SERVER,
        )
        with self.assertRaises(PublishRefusedError):
            publisher.publish(make_report(), user_id=9)
        self.assertEqual(transport.calls, [])
        self.assertEqual(client.creates, [])

    def test_suffix_or_fourth_component_writes_nothing_inline(self):
        for live in ("16.8.0-rc1", "16.8.0.1"):
            transport = MockTransport()
            client = FakeInlineClient(version=live)
            publisher = _inline_publisher(transport, client)
            receipt = publisher.publish(make_report(), user_id=9)
            self.assertEqual(receipt.publication_outcome, "summary_only", live)
            self.assertEqual(client.creates, [], live)
            self.assertEqual(client.list_calls, 0, live)
            self.assertEqual(len(transport.calls), 1, live)

    def test_matching_16_5_writes_nothing_inline(self):
        transport = MockTransport()
        client = FakeInlineClient(version="16.5.8")
        publisher = _inline_publisher(
            transport,
            client,
            verified_contract=VerifiedInlineContract(
                server=SERVER, version="16.5.8"
            ),
        )
        receipt = publisher.publish(make_report(), user_id=9)
        self.assertEqual(receipt.publication_outcome, "summary_only")
        self.assertIn("unsupported", receipt.publication_detail)
        self.assertEqual(client.creates, [])
        self.assertEqual(client.list_calls, 0)
        self.assertEqual(len(transport.calls), 1)

    def test_enabled_without_contract_stays_summary_only(self):
        transport = MockTransport()
        client = FakeInlineClient(version="16.8.0")
        publisher = _inline_publisher(
            transport, client, verified_contract=None
        )
        receipt = publisher.publish(make_report(), user_id=9)
        self.assertEqual(receipt.publication_outcome, "summary_only")
        self.assertIn("operator-verified", receipt.publication_detail)
        self.assertEqual(client.creates, [])
        self.assertEqual(len(transport.calls), 1)

    def test_permission_denied_on_list_stays_summary_only(self):
        from oar.clients.onedev import OneDevAuthError

        transport = MockTransport()
        client = FakeInlineClient(
            version="16.8.0",
            list_error=OneDevAuthError(
                "denied", stage="onedev_pr_code_comments", http_status=403
            ),
        )
        publisher = _inline_publisher(transport, client)
        receipt = publisher.publish(make_report(), user_id=9)
        self.assertEqual(receipt.publication_outcome, "summary_only")
        self.assertIn("permission", receipt.publication_detail)
        self.assertEqual(client.creates, [])


class ClientContractTests(unittest.TestCase):
    def test_create_code_comment_posts_16_8_payload(self):
        router = Router()
        captured = []

        def handler(request, timeout=None):
            captured.append(json.loads(request.data.decode("utf-8")))
            return json_response(88)(request, timeout)

        router.add("POST", "/code-comments", handler)
        client = OneDevClient(
            OneDevClientConfig(
                base_url="https://onedev.example.test",
                credentials=OneDevCredentials("oar-bot", "synth-token"),
            ),
            opener=router.open,
        )
        receipt = client.create_code_comment(
            project_id=42,
            content="合成內容",
            commit_hash=SRC,
            path="app.py",
            from_row=1,
            to_row=1,
            old_commit_hash=BASE,
            new_commit_hash=SRC,
            pull_request_id=77,
        )
        self.assertEqual(receipt, 88)
        body = captured[0]
        self.assertEqual(body["projectId"], 42)
        self.assertNotIn("userId", body)
        self.assertEqual(body["mark"]["range"]["fromRow"], 1)
        self.assertEqual(body["compareContext"]["pullRequestId"], 77)

    def test_list_code_comments_uses_16_8_path(self):
        router = Router()
        router.add("GET", "/pulls/77/code-comments", json_response([]))
        client = OneDevClient(
            OneDevClientConfig(
                base_url="https://onedev.example.test",
                credentials=OneDevCredentials("oar-bot", "synth-token"),
            ),
            opener=router.open,
        )
        self.assertEqual(client.get_pull_request_code_comments(77), [])

    def test_read_server_version_falls_back_to_17_path(self):
        router = Router()
        router.add("GET", "/version/server", http_error(404))
        router.add("GET", "/server/version", text_response("16.8.0"))
        client = OneDevClient(
            OneDevClientConfig(
                base_url="https://onedev.example.test",
                credentials=OneDevCredentials("oar-bot", "synth-token"),
            ),
            opener=router.open,
        )
        self.assertEqual(client.read_server_version(), "16.8.0")
