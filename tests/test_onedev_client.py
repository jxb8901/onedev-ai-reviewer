"""Mock HTTP tests for the OneDev client (OAR-02).

Offline and synthetic only: no real OneDev network calls. Covers success,
auth failure, 404, and timeout paths required by issue #3.
"""

from __future__ import annotations

import json
import unittest

from http_fakes import FakeResponse, Router, http_error, json_response, timeout_error
from oar.clients.onedev import (
    OneDevAuthError,
    OneDevClient,
    OneDevClientConfig,
    OneDevCredentials,
    OneDevError,
    OneDevNotFoundError,
    OneDevTimeoutError,
    extract_commit_identity,
    redact_secrets,
    sanitize_keys_only,
)


def _creds() -> OneDevCredentials:
    return OneDevCredentials(username="oar-bot", token="synth-token-not-real")


def _config() -> OneDevClientConfig:
    return OneDevClientConfig(
        base_url="https://onedev.example.test",
        credentials=_creds(),
        timeout_s=5.0,
    )


class RedactionTest(unittest.TestCase):
    def test_redact_secrets(self) -> None:
        text = "token=synth-token-not-real user=oar-bot"
        out = redact_secrets(text, ["synth-token-not-real", "oar-bot"])
        self.assertNotIn("synth-token-not-real", out)
        self.assertNotIn("oar-bot", out)
        self.assertIn("***", out)


class ExtractCommitIdentityTest(unittest.TestCase):
    def test_maps_16_5_fields(self) -> None:
        pr = {"baseCommitHash": "a" * 40}
        updates = [
            {
                "headCommitHash": "b" * 40,
                "targetHeadCommitHash": "c" * 40,
            }
        ]
        identity = extract_commit_identity(pr, updates)
        self.assertEqual(identity["merge_base_sha"], "a" * 40)
        self.assertEqual(identity["source_sha"], "b" * 40)
        self.assertEqual(identity["target_sha"], "c" * 40)

    def test_sanitize_keys_only_strips_values(self) -> None:
        shape = sanitize_keys_only(
            {"title": "SECRET ENTERPRISE TITLE", "id": 1, "nested": {"x": "y"}}
        )
        self.assertEqual(shape["title"], "str")
        self.assertEqual(shape["id"], "int")
        dumped = json.dumps(shape)
        self.assertNotIn("SECRET", dumped)


class OneDevClientSuccessTest(unittest.TestCase):
    def setUp(self) -> None:
        self.router = Router()
        self.client = OneDevClient(_config(), opener=self.router.open)

    def test_get_server_version_16_5_path(self) -> None:
        self.router.add("GET", "/version/server", json_response("16.5.8"))
        self.assertEqual(self.client.get_server_version(), "16.5.8")
        header_blob = str(self.router.calls[0].header_items())
        self.assertIn("Basic", header_blob)
        self.assertNotIn("synth-token-not-real", header_blob)

    def test_project_and_pr_flow(self) -> None:
        self.router.add("GET", "/projects/ids/acme/demo", json_response(42))
        self.router.add(
            "GET",
            "/projects/42",
            json_response({"id": 42, "path": "acme/demo", "name": "demo"}),
        )
        self.router.add(
            "GET",
            "/pulls",
            json_response(
                [
                    {
                        "id": 7,
                        "number": 3,
                        "baseCommitHash": "a" * 40,
                        "title": "should not leak via sanitize",
                    }
                ]
            ),
        )
        self.router.add(
            "GET",
            "/pulls/7",
            json_response(
                {
                    "id": 7,
                    "number": 3,
                    "baseCommitHash": "a" * 40,
                    "targetProjectId": 42,
                    "sourceProjectId": 42,
                }
            ),
        )
        self.router.add(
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
        self.router.add(
            "GET",
            "/pulls/7/comments",
            json_response(
                [{"id": 9, "requestId": 7, "userId": 1, "content": "secret"}]
            ),
        )
        self.router.add(
            "GET",
            "/pulls/7/fixed-issue-ids",
            json_response([100]),
        )
        self.router.add(
            "POST",
            "/pull-request-comments",
            json_response(55),
        )
        self.router.add(
            "POST",
            "/pull-request-comments/55",
            lambda request, timeout=None: FakeResponse(b"", status=200),
        )

        self.assertEqual(self.client.get_project_id("acme/demo"), 42)
        project = self.client.get_project(42)
        self.assertEqual(project["id"], 42)
        pr = self.client.find_pull_request_by_number("acme/demo", 3)
        self.assertEqual(pr["id"], 7)
        full = self.client.get_pull_request(7)
        updates = self.client.get_pull_request_updates(7)
        identity = extract_commit_identity(full, updates)
        self.assertEqual(identity["source_sha"], "b" * 40)
        comments = self.client.get_pull_request_comments(7)
        self.assertEqual(len(comments), 1)
        self.assertEqual(self.client.get_fixed_issue_ids(7), [100])
        comment_id = self.client.create_pull_request_comment(7, "OAR probe")
        self.assertEqual(comment_id, 55)
        self.client.update_pull_request_comment(55, "OAR probe [updated]")

        pull_calls = [
            c for c in self.router.calls if "/~api/pulls?" in c.full_url
        ]
        self.assertTrue(pull_calls)
        self.assertIn("Number", pull_calls[0].full_url)


class OneDevClientErrorTest(unittest.TestCase):
    def setUp(self) -> None:
        self.router = Router()
        self.client = OneDevClient(_config(), opener=self.router.open)

    def test_auth_error_401(self) -> None:
        self.router.add(
            "GET",
            "/version/server",
            http_error(401, "Unauthorized synth-token-not-real"),
        )
        with self.assertRaises(OneDevAuthError) as ctx:
            self.client.get_server_version()
        err = ctx.exception
        self.assertEqual(err.http_status, 401)
        self.assertEqual(err.stage, "onedev_server_version")
        self.assertNotIn("synth-token-not-real", str(err))
        public = err.public_dict()
        self.assertEqual(public["http_status"], 401)
        self.assertNotIn("synth-token-not-real", json.dumps(public))

    def test_auth_error_403(self) -> None:
        self.router.add("GET", "/projects/1", http_error(403, "Forbidden"))
        with self.assertRaises(OneDevAuthError) as ctx:
            self.client.get_project(1)
        self.assertEqual(ctx.exception.http_status, 403)

    def test_not_found_404(self) -> None:
        self.router.add(
            "GET",
            "/projects/ids/missing",
            http_error(404, "not found"),
        )
        with self.assertRaises(OneDevNotFoundError) as ctx:
            self.client.get_project_id("missing")
        self.assertEqual(ctx.exception.http_status, 404)
        self.assertEqual(ctx.exception.stage, "onedev_project_id")

    def test_timeout(self) -> None:
        self.router.add("GET", "/pulls/1", timeout_error())
        with self.assertRaises(OneDevTimeoutError) as ctx:
            self.client.get_pull_request(1)
        self.assertEqual(ctx.exception.stage, "onedev_pr_get")
        self.assertIsNone(ctx.exception.http_status)

    def test_generic_http_error(self) -> None:
        self.router.add("GET", "/pulls/1", http_error(500, "boom"))
        with self.assertRaises(OneDevError) as ctx:
            self.client.get_pull_request(1)
        self.assertEqual(ctx.exception.http_status, 500)
        self.assertNotIsInstance(ctx.exception, OneDevAuthError)
        self.assertNotIsInstance(ctx.exception, OneDevNotFoundError)


class ProbeVersionEndpointsTest(unittest.TestCase):
    def test_records_both_version_paths(self) -> None:
        router = Router()
        router.add("GET", "/version/server", json_response("16.5.8"))
        router.add("GET", "/server/version", http_error(404, "missing"))
        client = OneDevClient(_config(), opener=router.open)
        results = client.probe_version_endpoints()
        self.assertTrue(results["16.5.x"]["ok"])
        self.assertEqual(results["16.5.x"]["value"], "16.5.8")
        self.assertFalse(results["17.x"]["ok"])
        self.assertEqual(results["17.x"]["http_status"], 404)


if __name__ == "__main__":
    unittest.main()
