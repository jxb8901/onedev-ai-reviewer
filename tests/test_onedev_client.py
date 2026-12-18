"""Mock HTTP tests for the OneDev client (OAR-02).

Offline and synthetic only: no real OneDev network calls. Covers success,
auth failure, 404, timeout, redirects, sanitization, and identity checks.
"""


from typing import List, Optional, Type

import json
import ssl
import threading
import unittest
import urllib.error
from http.server import BaseHTTPRequestHandler, HTTPServer

from http_fakes import (
    FakeResponse,
    Router,
    http_error,
    json_response,
    text_response,
    timeout_error,
)
from oar.clients.onedev import (
    OneDevAuthError,
    OneDevClient,
    OneDevClientConfig,
    OneDevCredentials,
    OneDevError,
    OneDevNotFoundError,
    OneDevRedirectError,
    OneDevTimeoutError,
    _default_opener,
    extract_commit_identity,
    format_onedev_diagnostic,
    is_target_onedev_version,
    parse_server_version_payload,
    redact_secrets,
    sanitize_keys_only,
    validate_base_url,
)
from urllib.parse import parse_qs, unquote, urlparse


def _creds() -> OneDevCredentials:
    return OneDevCredentials(username="oar-bot", token="synth-token-not-real")


def _config(**kwargs: object) -> OneDevClientConfig:
    values: dict = {
        "base_url": "https://onedev.example.test",
        "credentials": _creds(),
        "timeout_s": 5.0,
    }
    values.update(kwargs)
    return OneDevClientConfig(**values)


class RedactionTest(unittest.TestCase):
    def test_redact_secrets(self) -> None:
        text = "token=synth-token-not-real user=oar-bot"
        out = redact_secrets(text, ["synth-token-not-real", "oar-bot"])
        self.assertNotIn("synth-token-not-real", out)
        self.assertNotIn("oar-bot", out)

    def test_credentials_repr_hides_token(self) -> None:
        self.assertNotIn("synth-token-not-real", repr(_creds()))

    def test_public_dict_omits_message_body(self) -> None:
        err = OneDevAuthError(
            "OneDev HTTP 401 for GET /version/server",
            stage="onedev_server_version",
            http_status=401,
            method="GET",
            path="/version/server",
        )
        public = err.public_dict()
        self.assertNotIn("message", public)
        self.assertEqual(public["http_status"], 401)


class BaseUrlValidationTest(unittest.TestCase):
    def test_https_ok(self) -> None:
        validate_base_url("https://onedev.example.test")

    def test_http_rejected_by_default(self) -> None:
        with self.assertRaises(ValueError):
            validate_base_url("http://onedev.example.test")

    def test_http_allowed_explicitly(self) -> None:
        validate_base_url("http://127.0.0.1:9", allow_http=True)

    def test_embedded_credentials_rejected(self) -> None:
        with self.assertRaises(ValueError):
            validate_base_url("https://user:pass@onedev.example.test")



class ConfigValidationTest(unittest.TestCase):
    def test_timeout_nan_rejected(self) -> None:
        with self.assertRaises(ValueError):
            _config(timeout_s=float("nan"))
        with self.assertRaises(ValueError):
            _config(timeout_s=float("inf"))

    def test_error_diagnostics_preserve_concrete_path(self) -> None:
        # Amended review: keep API/project paths for troubleshooting.
        router = Router()
        router.add(
            "GET",
            "/projects/ids/acme/demo",
            http_error(404, "not found SECRET_BODY"),
        )
        client = OneDevClient(_config(), opener=router.open)
        with self.assertRaises(OneDevNotFoundError) as ctx:
            client.get_project_id("acme/demo")
        public = ctx.exception.public_dict()
        self.assertEqual(public["path"], "/projects/ids/acme/demo")
        self.assertNotIn("SECRET_BODY", str(ctx.exception))
        self.assertNotIn("SECRET_BODY", json.dumps(public))


class ExtractCommitIdentityTest(unittest.TestCase):
    def test_maps_16_5_fields_using_highest_id(self) -> None:
        pr = {"baseCommitHash": "a" * 40}
        updates = [
            {
                "id": 2,
                "requestId": 7,
                "headCommitHash": "b" * 40,
                "targetHeadCommitHash": "c" * 40,
            },
            {
                "id": 1,
                "requestId": 7,
                "headCommitHash": "d" * 40,
                "targetHeadCommitHash": "e" * 40,
            },
        ]
        # List order is reverse of id order; must still pick id=2.
        identity = extract_commit_identity(
            pr, updates, expected_request_id=7
        )
        self.assertEqual(identity["merge_base_candidate"], "a" * 40)
        self.assertEqual(identity["source_tip_candidate"], "b" * 40)
        self.assertEqual(identity["target_tip_at_update_candidate"], "c" * 40)
        self.assertFalse(identity["verified_for_review"])
        self.assertEqual(
            identity["status"], "provisional_historical_candidates"
        )

    def test_reject_duplicate_update_ids(self) -> None:
        pr = {"baseCommitHash": "a" * 40}
        updates = [
            {
                "id": 1,
                "requestId": 7,
                "headCommitHash": "b" * 40,
                "targetHeadCommitHash": "c" * 40,
            },
            {
                "id": 1,
                "requestId": 7,
                "headCommitHash": "d" * 40,
                "targetHeadCommitHash": "e" * 40,
            },
        ]
        with self.assertRaises(OneDevError):
            extract_commit_identity(pr, updates, expected_request_id=7)

    def test_reject_missing_update_id(self) -> None:
        pr = {"baseCommitHash": "a" * 40}
        updates = [
            {
                "requestId": 7,
                "headCommitHash": "b" * 40,
                "targetHeadCommitHash": "c" * 40,
            }
        ]
        with self.assertRaises(OneDevError):
            extract_commit_identity(pr, updates, expected_request_id=7)

    def test_fail_closed_on_missing_sha(self) -> None:
        with self.assertRaises(OneDevError):
            extract_commit_identity({"baseCommitHash": "nope"}, [])

    def test_sanitize_allowlists_keys(self) -> None:
        shape = sanitize_keys_only(
            {
                "title": "SECRET ENTERPRISE TITLE",
                "id": 1,
                "baseCommitHash": "a" * 40,
            }
        )
        self.assertEqual(shape["id"], "int")
        self.assertEqual(shape["baseCommitHash"], "str")
        self.assertIn("<redacted_key>", shape)
        self.assertNotIn("title", shape)
        self.assertNotIn("SECRET", json.dumps(shape))


class OneDevClientSuccessTest(unittest.TestCase):
    def setUp(self) -> None:
        self.router = Router()
        self.client = OneDevClient(_config(), opener=self.router.open)

    def test_get_server_version_16_5_path(self) -> None:
        self.router.add("GET", "/version/server", json_response("16.5.8"))
        self.assertEqual(self.client.get_server_version(), "16.5.8")

    def test_get_server_version_bare_text(self) -> None:
        self.router.add(
            "GET",
            "/version/server",
            text_response("16.5.8", content_type="text/plain"),
        )
        self.assertEqual(self.client.get_server_version(), "16.5.8")

    def test_get_server_version_json_string(self) -> None:
        self.router.add("GET", "/version/server", json_response("16.5.8"))
        self.assertEqual(self.client.get_server_version(), "16.5.8")

    def test_rejects_html_masquerading_as_json(self) -> None:
        self.router.add(
            "GET",
            "/version/server",
            lambda request, timeout=None: FakeResponse(
                b"<html>not json</html>",
                status=200,
                headers={"Content-Type": "text/html"},
            ),
        )
        with self.assertRaises(OneDevError) as ctx:
            self.client.get_server_version()
        self.assertIn("HTML", str(ctx.exception))
        self.assertEqual(ctx.exception.http_status, 200)
        self.assertEqual(ctx.exception.content_type, "text/html")

    def test_rejects_empty_and_invalid_version(self) -> None:
        self.router.add("GET", "/version/server", text_response(""))
        with self.assertRaises(OneDevError) as ctx:
            self.client.get_server_version()
        self.assertIn("Empty", str(ctx.exception))

        self.router.add("GET", "/version/server", text_response("not-a-version"))
        with self.assertRaises(OneDevError):
            self.client.get_server_version()

        self.router.add("GET", "/version/server", json_response({"v": "16.5.8"}))
        with self.assertRaises(OneDevError):
            self.client.get_server_version()

        self.router.add("GET", "/version/server", json_response(16))
        with self.assertRaises(OneDevError):
            self.client.get_server_version()

    def test_non_version_api_still_rejects_bare_text(self) -> None:
        self.router.add(
            "GET",
            "/projects/1",
            text_response("16.5.8", content_type="text/plain"),
        )
        with self.assertRaises(OneDevError) as ctx:
            self.client.get_project(1)
        self.assertIn("not valid JSON", str(ctx.exception))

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
                        "targetProjectId": 42,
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
            "GET",
            "/users/me",
            json_response({"id": 9, "name": "oar-bot"}),
        )
        created_bodies = []

        def create_comment(request, timeout=None):
            raw = request.data
            if isinstance(raw, bytes):
                body = json.loads(raw.decode("utf-8"))
            else:
                body = json.loads(raw)
            created_bodies.append(body)
            return FakeResponse(json.dumps(55).encode("utf-8"))

        self.router.add("POST", "/pull-request-comments", create_comment)
        self.router.add(
            "POST",
            "/pull-request-comments/55",
            lambda request, timeout=None: FakeResponse(b"", status=200),
        )

        self.assertEqual(self.client.get_project_id("acme/demo"), 42)
        project = self.client.get_project(42)
        self.assertEqual(project["id"], 42)
        pr = self.client.find_pull_request_by_number(
            "acme/demo", 3, expected_project_id=42
        )
        self.assertEqual(pr["id"], 7)
        full = self.client.get_pull_request(7)
        updates = self.client.get_pull_request_updates(7)
        identity = extract_commit_identity(
            full, updates, expected_request_id=7
        )
        self.assertEqual(identity["source_tip_candidate"], "b" * 40)
        self.assertFalse(identity["verified_for_review"])
        comments = self.client.get_pull_request_comments(7)
        self.assertEqual(len(comments), 1)
        self.assertEqual(self.client.get_fixed_issue_ids(7), [100])
        user_id = self.client.get_authenticated_user_id()
        self.assertEqual(user_id, 9)
        comment_id = self.client.create_pull_request_comment(
            7, "OAR probe", user_id=user_id
        )
        self.assertEqual(comment_id, 55)
        self.assertEqual(
            created_bodies,
            [{"requestId": 7, "userId": 9, "content": "OAR probe"}],
        )
        self.client.update_pull_request_comment(55, "OAR probe [updated]")

    def test_users_me_requires_positive_id(self) -> None:
        for payload in (
            {"id": 0},
            {"id": -1},
            {"id": True},
            {"name": "bot"},
            "9",
            [],
        ):
            router = Router()
            client = OneDevClient(_config(), opener=router.open)
            router.add("GET", "/users/me", json_response(payload))
            with self.assertRaises(OneDevError):
                client.get_authenticated_user_id()

    def test_create_comment_requires_positive_user_id(self) -> None:
        self.router.add("POST", "/pull-request-comments", json_response(1))
        for bad in (0, -1, True, None):
            with self.assertRaises(OneDevError):
                self.client.create_pull_request_comment(
                    7, "x", user_id=bad  # type: ignore[arg-type]
                )

    def test_resolve_rejects_number_mismatch(self) -> None:
        self.router.add(
            "GET",
            "/pulls",
            json_response(
                [{"id": 7, "number": 99, "targetProjectId": 42}]
            ),
        )
        with self.assertRaises(OneDevError) as ctx:
            self.client.find_pull_request_by_number(
                "acme/demo", 3, expected_project_id=42
            )
        self.assertEqual(ctx.exception.stage, "onedev_pr_resolve")

    def test_resolve_rejects_project_mismatch(self) -> None:
        self.router.add(
            "GET",
            "/pulls",
            json_response(
                [{"id": 7, "number": 3, "targetProjectId": 999}]
            ),
        )
        with self.assertRaises(OneDevError):
            self.client.find_pull_request_by_number(
                "acme/demo", 3, expected_project_id=42
            )

    def test_error_message_omits_http_body(self) -> None:
        self.router.add(
            "GET",
            "/version/server",
            http_error(500, "SECRET_STACK_TRACE synth-token-not-real"),
        )
        with self.assertRaises(OneDevError) as ctx:
            self.client.get_server_version()
        self.assertNotIn("SECRET_STACK_TRACE", str(ctx.exception))
        self.assertNotIn("synth-token-not-real", str(ctx.exception))
        self.assertNotIn("SECRET", json.dumps(ctx.exception.public_dict()))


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
        self.assertEqual(ctx.exception.http_status, 401)
        self.assertNotIn("synth-token-not-real", str(ctx.exception))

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

    def test_timeout(self) -> None:
        self.router.add("GET", "/pulls/1", timeout_error())
        with self.assertRaises(OneDevTimeoutError) as ctx:
            self.client.get_pull_request(1)
        self.assertEqual(ctx.exception.stage, "onedev_pr_get")

    def test_http_exception_normalized(self) -> None:
        import http.client

        def boom(request: object, timeout: Optional[float]= None) -> FakeResponse:
            raise http.client.IncompleteRead(b"partial")

        self.router.add("GET", "/pulls/1", boom)
        with self.assertRaises(OneDevError) as ctx:
            self.client.get_pull_request(1)
        self.assertEqual(ctx.exception.stage, "onedev_pr_get")
        self.assertEqual(ctx.exception.public_dict()["cause_type"], "IncompleteRead")

    def test_generic_http_error(self) -> None:
        self.router.add("GET", "/pulls/1", http_error(500, "boom"))
        with self.assertRaises(OneDevError) as ctx:
            self.client.get_pull_request(1)
        self.assertEqual(ctx.exception.http_status, 500)

    def test_update_rejects_non_empty_body(self) -> None:
        self.router.add(
            "POST",
            "/pull-request-comments/1",
            json_response({"unexpected": True}),
        )
        with self.assertRaises(OneDevError):
            self.client.update_pull_request_comment(1, "x")


class ProbeVersionEndpointsTest(unittest.TestCase):
    def test_records_both_version_paths_without_raw_value(self) -> None:
        router = Router()
        router.add("GET", "/version/server", json_response("16.5.8"))
        router.add("GET", "/server/version", http_error(404, "missing"))
        client = OneDevClient(_config(), opener=router.open)
        results = client.probe_version_endpoints()
        self.assertTrue(results["16.5.x"]["ok"])
        self.assertTrue(results["16.5.x"]["matches_target"])
        self.assertNotIn("value", results["16.5.x"])
        self.assertFalse(results["17.x"]["ok"])
        self.assertFalse(results["17.x"]["matches_target"])

    def test_malformed_version_not_ok(self) -> None:
        router = Router()
        router.add("GET", "/version/server", json_response("<html>nope</html>"))
        router.add("GET", "/server/version", json_response("also-bad"))
        client = OneDevClient(_config(), opener=router.open)
        # HTML rejected at parse; plain "also-bad" fails version shape.
        results = client.probe_version_endpoints()
        self.assertFalse(results["16.5.x"]["ok"])
        self.assertFalse(results["16.5.x"]["matches_target"])
        self.assertFalse(results["17.x"]["ok"])

    def test_legacy_path_returning_17_does_not_match_target(self) -> None:
        # Endpoint path label is not enough: compare the actual version.
        self.assertTrue(is_target_onedev_version("16.5.8"))
        self.assertTrue(is_target_onedev_version("16.5.0"))
        self.assertFalse(is_target_onedev_version("17.0.0"))
        self.assertFalse(is_target_onedev_version("16.6.0"))
        router = Router()
        router.add("GET", "/version/server", json_response("17.1.0"))
        router.add("GET", "/server/version", http_error(404, "missing"))
        client = OneDevClient(_config(), opener=router.open)
        results = client.probe_version_endpoints()
        self.assertTrue(results["16.5.x"]["ok"])
        self.assertFalse(results["16.5.x"]["matches_target"])
        self.assertNotIn("17.1.0", json.dumps(results))


class VersionPayloadParseTest(unittest.TestCase):
    def test_parse_helpers(self) -> None:
        self.assertEqual(parse_server_version_payload("16.5.8"), "16.5.8")
        self.assertEqual(parse_server_version_payload('"16.5.8"'), "16.5.8")
        with self.assertRaises(OneDevError):
            parse_server_version_payload("")
        with self.assertRaises(OneDevError):
            parse_server_version_payload("<html>x</html>")
        with self.assertRaises(OneDevError):
            parse_server_version_payload('{"version":"16.5.8"}')


class PullRequestQuerySyntaxTest(unittest.TestCase):
    def test_direct_pr_reference_query_encoded(self) -> None:
        router = Router()

        def handler(request, timeout=None):
            parsed = urlparse(request.full_url)
            qs = parse_qs(parsed.query)
            self.assertEqual(unquote(qs["query"][0]), "acme/demo#3")
            self.assertNotIn('"Number" is', unquote(qs["query"][0]))
            return FakeResponse(
                json.dumps(
                    [
                        {
                            "id": 7,
                            "number": 3,
                            "targetProjectId": 42,
                        }
                    ]
                ).encode("utf-8")
            )

        router.add("GET", "/pulls", handler)
        client = OneDevClient(_config(), opener=router.open)
        pr = client.find_pull_request_by_number(
            "acme/demo", 3, expected_project_id=42
        )
        self.assertEqual(pr["id"], 7)
        self.assertEqual(pr["number"], 3)
        # Internal id must remain distinct from UI number for /pulls/{id}.
        self.assertNotEqual(pr["id"], pr["number"])

    def test_query_server_error_preserves_diagnostics(self) -> None:
        router = Router()
        router.add(
            "GET",
            "/pulls",
            http_error(503, "unavailable SECRET_TOKEN", content_type="text/plain"),
        )
        client = OneDevClient(_config(), opener=router.open)
        with self.assertRaises(OneDevError) as ctx:
            client.find_pull_request_by_number("acme/demo", 3)
        exc = ctx.exception
        self.assertEqual(exc.http_status, 503)
        self.assertEqual(exc.query, "acme/demo#3")
        self.assertEqual(exc.stage, "onedev_pr_resolve")
        diag = format_onedev_diagnostic(
            exc, secrets_list=["SECRET_TOKEN", "synth-token-not-real"]
        )
        self.assertIn("acme/demo#3", diag)
        self.assertIn("http_status: 503", diag)
        self.assertNotIn("SECRET_TOKEN", diag)
        self.assertNotIn("synth-token-not-real", diag)
        self.assertNotIn("Authorization", diag)

    def test_no_fallback_on_empty_result(self) -> None:
        router = Router()
        calls = {"n": 0}

        def handler(request, timeout=None):
            calls["n"] += 1
            return FakeResponse(b"[]", status=200)

        router.add("GET", "/pulls", handler)
        client = OneDevClient(_config(), opener=router.open)
        with self.assertRaises(OneDevNotFoundError):
            client.find_pull_request_by_number("acme/demo", 3)
        self.assertEqual(calls["n"], 1)


class TrustedOneDevDiagnosticTest(unittest.TestCase):
    def test_tls_failure_redacts_secrets(self) -> None:
        router = Router()

        def boom(request, timeout=None):
            raise urllib.error.URLError(
                ssl.SSLError("certificate verify failed SECRET_CERT synth-token-not-real")
            )

        router.add("GET", "/version/server", boom)
        client = OneDevClient(_config(), opener=router.open)
        with self.assertRaises(OneDevError) as ctx:
            client.get_server_version()
        diag = format_onedev_diagnostic(
            ctx.exception,
            secrets_list=["synth-token-not-real", "SECRET_CERT"],
            debug=True,
        )
        self.assertIn("tls: verify=True", diag)
        self.assertIn("GET", diag)
        self.assertIn("/version/server", diag)
        self.assertNotIn("synth-token-not-real", diag)
        self.assertNotIn("SECRET_CERT", diag)
        self.assertIn("traceback:", diag)


class RedirectRejectionTest(unittest.TestCase):
    def test_default_opener_rejects_redirect_without_following(self) -> None:
        hits = {"n": 0}

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self) -> None:  # noqa: N802
                hits["n"] += 1
                if self.path == "/~api/version/server":
                    self.send_response(302)
                    self.send_header("Location", "/~api/evil")
                    self.end_headers()
                    return
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(b'"should-not-reach"')

            def log_message(self, format: str, *args: object) -> None:
                return

        server = HTTPServer(("127.0.0.1", 0), Handler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            host, port = server.server_address
            client = OneDevClient(
                _config(
                    base_url=f"http://{host}:{port}",
                    allow_http=True,
                    verify_tls=False,
                ),
                opener=_default_opener(verify_tls=False),
            )
            with self.assertRaises(OneDevRedirectError):
                client.get_server_version()
            # Redirect target must not have been fetched.
            self.assertEqual(hits["n"], 1)
        finally:
            server.shutdown()
            server.server_close()


if __name__ == "__main__":
    unittest.main()
