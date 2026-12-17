"""Mock tests for the OneDev probe runner and CLI wiring (OAR-02)."""

from __future__ import annotations

import io
import json
import os
import unittest
from contextlib import redirect_stdout

from http_fakes import FakeResponse, Router, http_error, json_response
from oar.cli import main
from oar.clients.onedev import (
    OneDevClient,
    OneDevClientConfig,
    OneDevCredentials,
)
from oar.clients.onedev_probe import ProbeTargets, run_probe


def _empty_ok(request: object, timeout: float | None = None) -> FakeResponse:
    return FakeResponse(b"", status=200)


def _install_success_routes(router: Router) -> None:
    router.add("GET", "/version/server", json_response("16.5.8"))
    router.add("GET", "/server/version", http_error(404, "nope"))
    router.add("GET", "/projects/ids/acme/demo", json_response(42))
    router.add(
        "GET",
        "/projects/42",
        json_response({"id": 42, "path": "acme/demo", "name": "demo"}),
    )
    router.add(
        "GET",
        "/pulls",
        json_response(
            [
                {
                    "id": 7,
                    "number": 3,
                    "targetProjectId": 42,
                    "baseCommitHash": "a" * 40,
                    "title": "ENTERPRISE TITLE MUST NOT APPEAR",
                }
            ]
        ),
    )
    router.add(
        "GET",
        "/pulls/7",
        json_response(
            {
                "id": 7,
                "number": 3,
                "baseCommitHash": "a" * 40,
                "targetProjectId": 42,
                "sourceProjectId": 42,
                "description": "ENTERPRISE DESCRIPTION",
            }
        ),
    )
    router.add(
        "GET",
        "/pulls/7/updates",
        json_response(
            [
                {
                    "id": 1,
                    "requestId": 7,
                    "headCommitHash": "b" * 40,
                    "targetHeadCommitHash": "c" * 40,
                }
            ]
        ),
    )
    router.add(
        "GET",
        "/pulls/7/merge-preview",
        json_response(
            {
                "headCommitHash": "b" * 40,
                "targetHeadCommitHash": "c" * 40,
                "mergeStrategy": "CREATE_MERGE_COMMIT",
                "mergeCommitHash": "d" * 40,
            }
        ),
    )
    router.add(
        "GET",
        "/pulls/7/comments",
        json_response(
            [
                {
                    "id": 9,
                    "requestId": 7,
                    "userId": 1,
                    "content": "ENTERPRISE COMMENT BODY",
                }
            ]
        ),
    )
    router.add("GET", "/pulls/7/fixed-issue-ids", json_response([100]))
    router.add(
        "GET",
        "/issues/100",
        json_response({"id": 100, "number": 1, "title": "ENTERPRISE ISSUE"}),
    )
    router.add("GET", "/issues/100/links", json_response([]))
    router.add("GET", "/issues/100/pulls", json_response([{"id": 7}]))
    router.add("POST", "/pull-request-comments", json_response(55))
    router.add("POST", "/pull-request-comments/55", _empty_ok)
    router.add(
        "GET",
        "/pull-request-comments/55",
        json_response(
            {
                "id": 55,
                "requestId": 7,
                "userId": 1,
                "content": "OAR probe (synthetic) [updated]",
            }
        ),
    )


class ProbeRunnerTest(unittest.TestCase):
    def test_completed_sanitized_report(self) -> None:
        router = Router()
        _install_success_routes(router)
        client = OneDevClient(
            OneDevClientConfig(
                base_url="https://onedev.example.test",
                credentials=OneDevCredentials("bot", "tok"),
            ),
            opener=router.open,
        )
        report = run_probe(
            ProbeTargets(
                base_url="https://onedev.example.test",
                project_path="acme/demo",
                pr_number=3,
                write_comment=True,
            ),
            OneDevCredentials("bot", "tok"),
            client=client,
        )
        self.assertEqual(report["status"], "COMPLETED")
        blob = json.dumps(report)
        self.assertNotIn("ENTERPRISE", blob)
        self.assertNotIn("onedev.example.test", blob)
        self.assertNotIn("a" * 40, blob)
        # Goal version string may appear; live version value must not.
        self.assertNotIn('"value": "16.5.8"', blob)
        self.assertNotIn('"server_version":', blob)
        self.assertTrue(report["server_version_obtained"])
        self.assertEqual(report["linked_issue_coverage"], "full")
        self.assertIn("commit_identity_present", report)
        self.assertNotIn("commit_identity", report)
        self.assertNotIn("host", report)

    def test_version_both_fail_marks_failed(self) -> None:
        router = Router()
        router.add("GET", "/version/server", http_error(404, "nope"))
        router.add("GET", "/server/version", http_error(404, "nope"))
        client = OneDevClient(
            OneDevClientConfig(
                base_url="https://onedev.example.test",
                credentials=OneDevCredentials("bot", "tok"),
            ),
            opener=router.open,
        )
        report = run_probe(
            ProbeTargets(
                base_url="https://onedev.example.test",
                project_path="acme/demo",
                pr_number=3,
            ),
            OneDevCredentials("bot", "tok"),
            client=client,
        )
        self.assertEqual(report["status"], "FAILED")
        self.assertFalse(
            next(s for s in report["steps"] if s["step"] == "version_endpoints")[
                "ok"
            ]
        )

    def test_missing_sha_marks_failed(self) -> None:
        router = Router()
        _install_success_routes(router)
        router.add(
            "GET",
            "/pulls/7/updates",
            json_response(
                [
                    {
                        "id": 1,
                        "requestId": 7,
                        "headCommitHash": "not-a-sha",
                        "targetHeadCommitHash": "c" * 40,
                    }
                ]
            ),
        )
        client = OneDevClient(
            OneDevClientConfig(
                base_url="https://onedev.example.test",
                credentials=OneDevCredentials("bot", "tok"),
            ),
            opener=router.open,
        )
        report = run_probe(
            ProbeTargets(
                base_url="https://onedev.example.test",
                project_path="acme/demo",
                pr_number=3,
            ),
            OneDevCredentials("bot", "tok"),
            client=client,
        )
        self.assertEqual(report["status"], "FAILED")

    def test_comment_mismatch_marks_failed(self) -> None:
        router = Router()
        _install_success_routes(router)
        router.add(
            "GET",
            "/pull-request-comments/55",
            json_response(
                {
                    "id": 55,
                    "requestId": 7,
                    "userId": 1,
                    "content": "WRONG",
                }
            ),
        )
        client = OneDevClient(
            OneDevClientConfig(
                base_url="https://onedev.example.test",
                credentials=OneDevCredentials("bot", "tok"),
            ),
            opener=router.open,
        )
        report = run_probe(
            ProbeTargets(
                base_url="https://onedev.example.test",
                project_path="acme/demo",
                pr_number=3,
                write_comment=True,
            ),
            OneDevCredentials("bot", "tok"),
            client=client,
        )
        self.assertEqual(report["status"], "FAILED")

    def test_auth_failure_marks_failed(self) -> None:
        router = Router()
        router.add("GET", "/version/server", http_error(401, "nope"))
        router.add("GET", "/server/version", http_error(401, "nope"))
        client = OneDevClient(
            OneDevClientConfig(
                base_url="https://onedev.example.test",
                credentials=OneDevCredentials("bot", "bad"),
            ),
            opener=router.open,
        )
        report = run_probe(
            ProbeTargets(
                base_url="https://onedev.example.test",
                project_path="acme/demo",
                pr_number=3,
            ),
            OneDevCredentials("bot", "bad"),
            client=client,
        )
        self.assertEqual(report["status"], "FAILED")

    def test_linked_issue_partial_status(self) -> None:
        router = Router()
        _install_success_routes(router)
        router.add("GET", "/issues/100", http_error(403, "nope"))
        client = OneDevClient(
            OneDevClientConfig(
                base_url="https://onedev.example.test",
                credentials=OneDevCredentials("bot", "tok"),
            ),
            opener=router.open,
        )
        report = run_probe(
            ProbeTargets(
                base_url="https://onedev.example.test",
                project_path="acme/demo",
                pr_number=3,
            ),
            OneDevCredentials("bot", "tok"),
            client=client,
        )
        self.assertEqual(report["status"], "PARTIAL")
        self.assertEqual(report["linked_issue_coverage"], "partial")


class ProbeCliTest(unittest.TestCase):
    def test_help_lists_onedev_probe(self) -> None:
        stdout = io.StringIO()
        with redirect_stdout(stdout), self.assertRaises(SystemExit) as ctx:
            main(["onedev-probe", "--help"])
        self.assertEqual(ctx.exception.code, 0)
        out = stdout.getvalue()
        self.assertIn("--project-path", out)
        self.assertIn("--allow-http", out)

    def test_missing_env_exits(self) -> None:
        saved = {
            k: os.environ.pop(k)
            for k in ("OAR_ONEDEV_URL", "OAR_ONEDEV_USER", "OAR_ONEDEV_TOKEN")
            if k in os.environ
        }
        try:
            with self.assertRaises(SystemExit) as ctx:
                main(
                    [
                        "onedev-probe",
                        "--project-path",
                        "acme/demo",
                        "--pr-number",
                        "3",
                    ]
                )
            self.assertNotEqual(ctx.exception.code, 0)
        finally:
            os.environ.update(saved)


if __name__ == "__main__":
    unittest.main()
