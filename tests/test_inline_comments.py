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
    version_has_code_comment_crud_source,
)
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
FINDING = Finding(
    severity="major",
    path="app.py",
    line=2,
    message="問題：合成缺陷。\n\n建議：修正。",
    evidence="new",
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
        self.assertIn("finding=1", text)


class AssessmentTests(unittest.TestCase):
    def test_16_5_version_is_unsupported(self):
        client = FakeInlineClient(version="16.5.8")
        assessment = assess_inline_api(client, 77)
        self.assertEqual(assessment.status, API_UNSUPPORTED)
        self.assertEqual(client.list_calls, 0)
        self.assertFalse(version_has_code_comment_crud_source("16.5.8"))

    def test_unreadable_version_is_unverified(self):
        client = FakeInlineClient(version_error=RuntimeError("no version"))
        assessment = assess_inline_api(client, 77)
        self.assertEqual(assessment.status, API_UNVERIFIED)

    def test_16_8_list_success_is_present_not_verified_contract(self):
        client = FakeInlineClient(version="16.8.0")
        assessment = assess_inline_api(client, 77)
        self.assertEqual(assessment.status, API_SUPPORTED)
        self.assertIn("unverified", assessment.reason)
        self.assertEqual(client.list_calls, 1)
        self.assertEqual(client.creates, [])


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
        publisher = CommentPublisher(
            transport,
            dry_run=False,
            inline_enabled=True,
            onedev_client=client,
            request_id=77,
            project_id=42,
        )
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

        publisher = CommentPublisher(
            transport,
            dry_run=False,
            inline_enabled=True,
            inline_max_comments=20,
            onedev_client=client,
            request_id=77,
            project_id=42,
            freshness_check=check,
        )
        receipt = publisher.publish(make_report(), user_id=9)
        self.assertEqual(receipt.publication_outcome, "complete")
        self.assertEqual(len(transport.calls), 1)
        self.assertEqual(len(client.creates), 1)
        created = client.creates[0]
        self.assertEqual(created["project_id"], 42)
        self.assertEqual(created["path"], "app.py")
        self.assertEqual(created["commit_hash"], SRC)
        self.assertEqual(created["from_row"], 1)
        self.assertEqual(created["old_commit_hash"], BASE)
        self.assertEqual(created["new_commit_hash"], SRC)
        self.assertEqual(created["pull_request_id"], 77)
        self.assertIn("嚴重程度", created["content"])
        self.assertEqual(freshness, [SRC])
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
        publisher = CommentPublisher(
            transport,
            dry_run=False,
            inline_enabled=True,
            onedev_client=client,
            request_id=77,
            project_id=42,
        )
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
        publisher = CommentPublisher(
            transport,
            dry_run=False,
            inline_enabled=True,
            onedev_client=client,
            request_id=77,
            project_id=42,
        )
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

    def test_stale_before_inline_write_stops(self):
        transport = MockTransport()
        client = FakeInlineClient(version="16.8.0")

        def stale(report):
            raise RuntimeError("sha moved")

        publisher = CommentPublisher(
            transport,
            dry_run=False,
            inline_enabled=True,
            onedev_client=client,
            request_id=77,
            project_id=42,
            freshness_check=stale,
        )
        with self.assertRaises(PartialPublishError) as raised:
            publisher.publish(make_report(), user_id=9)
        self.assertTrue(raised.exception.stale)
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
        publisher = CommentPublisher(
            transport,
            dry_run=False,
            inline_enabled=True,
            onedev_client=client,
            request_id=77,
            project_id=42,
        )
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
