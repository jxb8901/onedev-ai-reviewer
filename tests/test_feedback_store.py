"""#81 authorized feedback collection / SQLite store tests.

Synthetic data only; mock OneDev pages, no live server, no LLM.
"""

import hashlib
import json
import os
import sqlite3
import stat
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

from oar.cli import main as cli_main
from oar.config import (
    Config,
    ConfigError,
    FeedbackConfig,
    ModelConfig,
    parse_config,
    resolve_feedback_store_path,
)
from oar.diagnostics import ExecutionStatus
from oar.feedback import RunRecord, identity_for_report
from oar.feedback_store import (
    CommentRecord,
    FeedbackStore,
    FeedbackStoreError,
    collect_onedev_comments,
    import_records,
    parse_import_payload,
    register_report_run,
)
from oar.llm import Usage
from oar.reviewer import Finding, ReviewReport, Verdict

SRC = "a" * 40
TGT = "b" * 40
BASE = "c" * 40
SERVER = "https://onedev.example.invalid"
PROJECT = "group/name"
FINDING = Finding(
    severity="major",
    path="app.py",
    line=1,
    message="synthetic defect",
    evidence="print('synthetic')",
    rule_ids=("GEN-001",),
    id="F1",
)


def make_report(**overrides):
    values = dict(
        run_id="internal-nonce-81",
        status=ExecutionStatus.COMPLETED,
        verdict=Verdict.CHANGES_REQUIRED,
        project=PROJECT,
        pr_number=7,
        source_sha=SRC,
        target_sha=TGT,
        merge_base_sha=BASE,
        requested_model="qwen",
        actual_model="mock:qwen",
        mode="live",
        findings=(FINDING,),
        server_id=SERVER,
        published=True,
        publication_outcome="summary_only",
        publication_marker="marker-1",
        publish_receipt_id="42",
    )
    values.update(overrides)
    return ReviewReport(**values)


def make_record(report=None):
    return RunRecord.from_identity(
        identity_for_report(report or make_report()),
        publication_outcome="summary_only",
        publication_marker="marker-1",
        publish_receipt_id="42",
    )


class StoreTestCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name) / "feedback.sqlite3"
        self.store = FeedbackStore(self.path)
        self.addCleanup(self.store.close)
        self.record = make_record()
        self.run_id = self.record.run_id
        self.finding_id = self.record.findings[0].finding_id
        self.store.register_run(self.record)

    def comment(self, cid, author, kind_text):
        return CommentRecord(
            comment_id=str(cid),
            author_id=str(author),
            content="/oar-feedback {0} {1} {2}".format(
                self.run_id, self.finding_id, kind_text
            ),
            created_at="2026-12-25T00:00:00Z",
        )

    def ingest(self, comments, **kwargs):
        kwargs.setdefault("source", "onedev")
        kwargs.setdefault("server", SERVER)
        kwargs.setdefault("project", PROJECT)
        kwargs.setdefault("pr_number", 7)
        kwargs.setdefault("allowlist", ("11", "12"))
        kwargs.setdefault("complete_listing", True)
        return self.store.ingest_comments(comments, **kwargs)


class RegistrationTests(StoreTestCase):
    def test_register_idempotent_and_conflict_fails_closed(self):
        self.assertFalse(self.store.register_run(self.record))
        other = RunRecord.from_identity(
            identity_for_report(make_report()),
            publication_outcome="ambiguous",
        )
        with self.assertRaises(FeedbackStoreError) as ctx:
            self.store.register_run(other)
        self.assertEqual(ctx.exception.code, "duplicate_run")
        loaded = self.store.get_run(self.run_id)
        self.assertEqual(loaded.binding_json, self.record.binding_json)
        self.assertEqual(loaded.findings, self.record.findings)
        self.assertEqual(loaded.publish_receipt_id, "42")

    def test_owner_only_permissions_and_json_path_rejected(self):
        mode = stat.S_IMODE(os.stat(str(self.path)).st_mode)
        self.assertEqual(mode & 0o077, 0)
        with self.assertRaises(FeedbackStoreError):
            FeedbackStore(Path(self.tmp.name) / "pr-memory.json")

    def test_store_separate_from_skill_root(self):
        root = Path(self.tmp.name) / "skills"
        root.mkdir()
        with self.assertRaises(FeedbackStoreError) as ctx:
            FeedbackStore(root / "feedback.sqlite3", forbidden_roots=[root])
        self.assertEqual(ctx.exception.code, "store_path")

    def test_future_schema_and_corrupt_store_fail_closed(self):
        future = Path(self.tmp.name) / "future.sqlite3"
        conn = sqlite3.connect(str(future))
        conn.execute("PRAGMA user_version=99")
        conn.commit()
        conn.close()
        with self.assertRaises(FeedbackStoreError) as ctx:
            FeedbackStore(future)
        self.assertEqual(ctx.exception.code, "schema_unsupported")
        corrupt = Path(self.tmp.name) / "corrupt.sqlite3"
        corrupt.write_bytes(b"not a database at all" * 100)
        with self.assertRaises(FeedbackStoreError):
            FeedbackStore(corrupt)

    def test_register_report_run_skips_dry_run_and_never_raises(self):
        dry = make_report(published=False, publication_outcome="")
        self.assertEqual(
            register_report_run(self.store, dry), "skipped:not-published"
        )
        self.assertEqual(
            register_report_run(self.store, make_report()), "duplicate"
        )


class IngestTests(StoreTestCase):
    def test_authorized_accepted_unauthorized_and_malformed_audited(self):
        result = self.ingest(
            [
                self.comment(1, 11, "confirmed"),
                self.comment(2, 99, "confirmed"),
                CommentRecord("3", "11", "/oar-feedback bogus"),
                CommentRecord("4", "11", "ordinary discussion"),
            ]
        )
        self.assertEqual(result.accepted, 1)
        self.assertEqual(result.rejected_unauthorized, 1)
        self.assertEqual(result.rejected_malformed, 1)
        self.assertEqual(result.ignored_non_feedback, 1)
        self.assertEqual(
            self.store.state_for(self.run_id, self.finding_id).status,
            "confirmed",
        )
        stats = self.store.stats()
        self.assertEqual(stats["feedback_events"], 1)
        self.assertNotIn("synthetic defect", json.dumps(stats))

    def test_duplicate_redelivery_idempotent_checkpoint_overlap(self):
        first = self.ingest([self.comment(10, 11, "confirmed")])
        self.assertEqual(first.checkpoint_comment_id, "10")
        again = self.ingest([self.comment(10, 11, "confirmed")])
        self.assertEqual(again.duplicates, 1)
        self.assertEqual(again.accepted, 0)
        self.assertEqual(self.store.stats()["feedback_events"], 1)

    def test_conflicting_authors_never_last_writer_wins(self):
        self.ingest(
            [
                self.comment(1, 11, "confirmed"),
                CommentRecord(
                    "2",
                    "12",
                    "/oar-feedback {0} {1} false-positive\n"
                    "Reason: upstream owns it.".format(
                        self.run_id, self.finding_id
                    ),
                ),
            ]
        )
        state = self.store.state_for(self.run_id, self.finding_id)
        self.assertEqual(state.status, "conflicting")
        self.assertEqual(
            set(state.dispositions), {"confirmed", "false-positive"}
        )

    def test_edit_supersedes_append_only_and_delete_tombstones(self):
        self.ingest([self.comment(1, 11, "confirmed")])
        edited = CommentRecord(
            "1",
            "11",
            "/oar-feedback {0} {1} partial\nReason: only one branch.".format(
                self.run_id, self.finding_id
            ),
        )
        result = self.ingest([edited])
        self.assertEqual(result.edited, 1)
        self.assertEqual(
            self.store.state_for(self.run_id, self.finding_id).status,
            "partial",
        )
        self.assertEqual(self.store.stats()["feedback_events"], 2)
        deleted = self.ingest([])
        self.assertEqual(deleted.deleted, 1)
        self.assertEqual(
            self.store.state_for(self.run_id, self.finding_id).status,
            "unreviewed",
        )
        # Reappearance restores append-only.
        self.ingest([edited])
        self.assertEqual(
            self.store.state_for(self.run_id, self.finding_id).status,
            "partial",
        )

    def test_unknown_and_stale_identity_rejected(self):
        unknown = CommentRecord(
            "1",
            "11",
            "/oar-feedback R{0} {1} confirmed".format(
                "0" * 24, self.finding_id
            ),
        )
        result = self.ingest([unknown])
        self.assertEqual(result.rejected_unknown, 1)
        stale = self.ingest(
            [self.comment(2, 11, "confirmed")], pr_number=8
        )
        self.assertEqual(stale.rejected_unknown, 1)
        self.assertEqual(self.store.stats()["feedback_events"], 0)

    def test_missed_finding_persisted_and_deduplicated(self):
        missed = CommentRecord(
            "5",
            "11",
            "/oar-feedback {0} missed\nPath: app.py:9\n"
            "Evidence: map entry created here.\n"
            "Reason: not cleaned on timeout.".format(self.run_id),
        )
        self.ingest([missed])
        self.assertEqual(self.store.stats()["missed_findings"], 1)
        self.assertEqual(
            self.store.stats()["feedback_by_kind"], {"missed": 1}
        )

    def test_batch_rolls_back_on_fatal_error(self):
        bad_run = RunRecord(
            run_id="R" + "f" * 24,
            binding_json="{}",
            findings=(),
        )
        with self.assertRaises(FeedbackStoreError):
            self.ingest(
                [self.comment(1, 11, "confirmed")], run_records=[bad_run]
            )
        self.assertEqual(self.store.stats()["feedback_events"], 0)
        self.assertEqual(
            self.store.checkpoint(SERVER, PROJECT, 7), ""
        )

    def test_retention_prune_explicit(self):
        old = datetime.now(timezone.utc) - timedelta(days=400)
        record2 = make_record(make_report(run_id="old-nonce"))
        self.store.register_run(record2, now=old)
        removed = self.store.prune_expired(365)
        self.assertEqual(removed, 1)
        self.assertIsNone(self.store.get_run(record2.run_id))
        self.assertIsNotNone(self.store.get_run(self.run_id))

    def test_prune_of_latest_cross_run_target_does_not_resurrect(self):
        # Review P1: one comment first points at surviving run A
        # (registered now), then is edited to point at older run B
        # (same server/project/PR, registered 400 days ago). Pruning
        # B must not make A's superseded revision active again, and
        # restart + re-sync of the unchanged comment must not either.
        old = datetime.now(timezone.utc) - timedelta(days=400)
        record_b = make_record(make_report(run_id="old-cross-run-nonce"))
        self.store.register_run(record_b, now=old)
        finding_b = record_b.findings[0].finding_id

        def missed(run_id):
            return (
                "/oar-feedback {0} missed\nPath: app.py:9\n"
                "Evidence: map entry created here.\n"
                "Reason: not cleaned on timeout.".format(run_id)
            )

        self.ingest(
            [
                self.comment(1, 11, "confirmed"),
                CommentRecord("2", "11", missed(self.run_id)),
            ]
        )
        self.assertEqual(
            self.store.state_for(self.run_id, self.finding_id).status,
            "confirmed",
        )
        self.assertEqual(self.store.stats()["missed_findings"], 1)
        edited = [
            CommentRecord(
                "1",
                "11",
                "/oar-feedback {0} {1} confirmed".format(
                    record_b.run_id, finding_b
                ),
            ),
            CommentRecord("2", "11", missed(record_b.run_id)),
        ]
        self.ingest(edited)
        # A is superseded by the edit; only B is active.
        self.assertEqual(
            self.store.state_for(self.run_id, self.finding_id).status,
            "unreviewed",
        )
        self.assertEqual(
            self.store.state_for(record_b.run_id, finding_b).status,
            "confirmed",
        )
        self.assertEqual(self.store.stats()["missed_findings"], 1)
        self.assertEqual(self.store.stats()["active_feedback_events"], 2)

        removed = self.store.prune_expired(365)
        self.assertEqual(removed, 1)
        self.assertIsNone(self.store.get_run(record_b.run_id))
        # No resurrection of A, and the missed projection agrees.
        self.assertEqual(
            self.store.state_for(self.run_id, self.finding_id).status,
            "unreviewed",
        )
        stats = self.store.stats()
        self.assertEqual(stats["active_feedback_events"], 0)
        self.assertEqual(stats["missed_findings"], 0)

        # Restart, then re-sync the unchanged comments: B is now an
        # unknown run, so they are rejected/audited and A stays
        # unreviewed instead of silently becoming active.
        self.store.close()
        self.store = FeedbackStore(self.path)
        self.addCleanup(self.store.close)
        result = self.ingest(edited)
        self.assertEqual(result.rejected_unknown, 2)
        self.assertEqual(result.accepted, 0)
        self.assertEqual(
            self.store.state_for(self.run_id, self.finding_id).status,
            "unreviewed",
        )
        stats = self.store.stats()
        self.assertEqual(stats["active_feedback_events"], 0)
        self.assertEqual(stats["missed_findings"], 0)


class ScopedIdentityAndTransitionTests(StoreTestCase):
    """Review P1 regressions: scoped identity, transitions, overlap."""

    def state(self):
        return self.store.state_for(
            self.run_id, self.finding_id
        ).status

    def test_same_comment_id_on_two_servers_is_independent(self):
        other_server = "https://onedev2.example.invalid"
        other = make_record(
            make_report(run_id="other-server-nonce", server_id=other_server)
        )
        self.store.register_run(other)
        other_finding = other.findings[0].finding_id
        first = self.ingest([self.comment(123, 11, "confirmed")])
        self.assertEqual(first.accepted, 1)
        # Same numeric comment ID and a different author on another
        # server: not an edit, duplicate or author_changed collision.
        second = self.ingest(
            [
                CommentRecord(
                    "123",
                    "12",
                    "/oar-feedback {0} {1} false-positive\n"
                    "Reason: other server.".format(
                        other.run_id, other_finding
                    ),
                )
            ],
            server=other_server,
        )
        self.assertEqual(second.accepted, 1)
        self.assertEqual(second.rejected_malformed, 0)
        self.assertEqual(self.state(), "confirmed")
        self.assertEqual(
            self.store.state_for(other.run_id, other_finding).status,
            "false-positive",
        )
        # Editing the other server's comment leaves this one active.
        self.ingest(
            [
                CommentRecord(
                    "123",
                    "12",
                    "/oar-feedback {0} {1} partial\n"
                    "Reason: narrowed.".format(other.run_id, other_finding),
                )
            ],
            server=other_server,
        )
        self.assertEqual(self.state(), "confirmed")
        self.assertEqual(
            self.store.state_for(other.run_id, other_finding).status,
            "partial",
        )
        self.assertEqual(self.store.stats()["active_feedback_events"], 2)
        # A local import of the same comment ID is its own namespace.
        imported = self.ingest(
            [self.comment(123, 11, "confirmed")],
            source="local-import",
            allowlist=None,
            complete_listing=False,
        )
        self.assertEqual(imported.accepted, 1)
        self.assertEqual(self.state(), "confirmed")

    def test_edit_back_to_earlier_revision_reactivates_it(self):
        confirmed = self.comment(1, 11, "confirmed")
        partial = CommentRecord(
            "1",
            "11",
            "/oar-feedback {0} {1} partial\nReason: one branch.".format(
                self.run_id, self.finding_id
            ),
        )
        self.ingest([confirmed])
        self.ingest([partial])
        self.assertEqual(self.state(), "partial")
        result = self.ingest([confirmed])
        self.assertEqual(result.edited, 1)
        self.assertEqual(self.state(), "confirmed")
        stats = self.store.stats()
        # Two distinct revisions, three append-only transitions.
        self.assertEqual(stats["feedback_events"], 2)
        self.assertEqual(stats["comment_transitions"], 3)
        self.assertEqual(stats["active_feedback_events"], 1)

    def test_edit_away_to_non_feedback_and_invalid_deactivates(self):
        confirmed = self.comment(1, 11, "confirmed")
        self.ingest([confirmed])
        self.assertEqual(self.state(), "confirmed")
        ordinary = CommentRecord("1", "11", "ordinary discussion now")
        result = self.ingest([ordinary])
        self.assertEqual(result.ignored_non_feedback, 1)
        self.assertEqual(result.edited, 1)
        self.assertEqual(self.state(), "unreviewed")
        self.assertEqual(
            self.store.stats()["active_feedback_events"], 0
        )
        self.ingest([confirmed])
        self.assertEqual(self.state(), "confirmed")
        bogus = CommentRecord("1", "11", "/oar-feedback bogus")
        result = self.ingest([bogus])
        self.assertEqual(result.rejected_malformed, 1)
        self.assertEqual(self.state(), "unreviewed")
        # Exact re-observation of the invalid state adds no history.
        before = self.store.stats()
        self.ingest([bogus])
        after = self.store.stats()
        self.assertEqual(
            after["comment_transitions"], before["comment_transitions"]
        )
        self.assertEqual(after["audit_rows"], before["audit_rows"])
        self.ingest([confirmed])
        self.assertEqual(self.state(), "confirmed")
        unknown = CommentRecord(
            "1",
            "11",
            "/oar-feedback R{0} {1} confirmed".format(
                "0" * 24, self.finding_id
            ),
        )
        result = self.ingest([unknown])
        self.assertEqual(result.rejected_unknown, 1)
        self.assertEqual(self.state(), "unreviewed")
        # History is retained throughout, never rewritten.
        self.assertEqual(self.store.stats()["feedback_events"], 1)

    def test_delete_and_restore_after_edit(self):
        confirmed = self.comment(1, 11, "confirmed")
        partial = CommentRecord(
            "1",
            "11",
            "/oar-feedback {0} {1} partial\nReason: one branch.".format(
                self.run_id, self.finding_id
            ),
        )
        self.ingest([confirmed])
        self.ingest([partial])
        deleted = self.ingest([])
        self.assertEqual(deleted.deleted, 1)
        self.assertEqual(self.state(), "unreviewed")
        restored = self.ingest([partial])
        self.assertEqual(restored.duplicates, 1)
        self.assertEqual(self.state(), "partial")
        self.ingest([])
        self.assertEqual(self.state(), "unreviewed")
        self.ingest([confirmed])
        self.assertEqual(self.state(), "confirmed")
        self.assertEqual(self.store.stats()["feedback_events"], 2)

    def test_allowlist_removal_deactivates_until_restored(self):
        confirmed = self.comment(1, 11, "confirmed")
        self.ingest([confirmed])
        result = self.ingest([confirmed], allowlist=("12",))
        self.assertEqual(result.rejected_unauthorized, 1)
        self.assertEqual(self.state(), "unreviewed")
        self.ingest([confirmed])
        self.assertEqual(self.state(), "confirmed")

    def test_missed_finding_edit_away_and_back(self):
        missed = CommentRecord(
            "5",
            "11",
            "/oar-feedback {0} missed\nPath: app.py:9\n"
            "Evidence: map entry created here.\n"
            "Reason: not cleaned on timeout.".format(self.run_id),
        )
        self.ingest([missed])
        self.assertEqual(self.store.stats()["missed_findings"], 1)
        self.ingest([CommentRecord("5", "11", "never mind")])
        self.assertEqual(self.store.stats()["missed_findings"], 0)
        self.ingest([missed])
        self.assertEqual(self.store.stats()["missed_findings"], 1)

    def test_known_comment_beyond_overlap_is_reconciled(self):
        ordinary = [
            CommentRecord(str(cid), "11", "discussion {0}".format(cid))
            for cid in range(2, 21)
        ]
        self.ingest([self.comment(1, 11, "confirmed")] + ordinary)
        self.assertEqual(self.store.checkpoint(SERVER, PROJECT, 7), "20")
        # Partial listing, overlap of 2: the known feedback comment
        # far behind the checkpoint is still reconciled when edited.
        edited = CommentRecord(
            "1",
            "11",
            "/oar-feedback {0} {1} false-positive\n"
            "Reason: upstream owns it.".format(
                self.run_id, self.finding_id
            ),
        )
        result = self.ingest(
            [edited] + ordinary + [CommentRecord("21", "11", "new")],
            complete_listing=False,
            overlap_comments=2,
        )
        self.assertGreater(result.skipped_before_overlap, 0)
        self.assertEqual(self.state(), "false-positive")
        # Removal of that old feedback is likewise observed.
        self.ingest(
            [CommentRecord("1", "11", "withdrawn as ordinary text")]
            + ordinary
            + [CommentRecord("21", "11", "new")],
            complete_listing=False,
            overlap_comments=2,
        )
        self.assertEqual(self.state(), "unreviewed")

    def test_complete_listing_reconciles_old_unknown_comment(self):
        ordinary = [
            CommentRecord(str(cid), "11", "discussion {0}".format(cid))
            for cid in range(1, 21)
        ]
        self.ingest(ordinary)
        self.assertEqual(self.store.checkpoint(SERVER, PROJECT, 7), "20")
        # The oldest ordinary comment is edited into feedback; a
        # complete listing (live sync) observes it regardless of
        # the overlap window.
        listing = [self.comment(1, 11, "confirmed")] + ordinary[1:]
        result = self.ingest(listing, overlap_comments=2)
        self.assertEqual(result.skipped_before_overlap, 0)
        self.assertEqual(result.accepted, 1)
        self.assertEqual(self.state(), "confirmed")

    def test_schema_v1_store_migrates_to_scoped_transitions(self):
        path = Path(self.tmp.name) / "v1.sqlite3"
        content = "/oar-feedback {0} {1} confirmed".format(
            self.run_id, self.finding_id
        )
        revision = hashlib.sha256(content.encode("utf-8")).hexdigest()
        conn = sqlite3.connect(str(path))
        conn.executescript(
            """
            CREATE TABLE review_runs (
                run_id TEXT PRIMARY KEY, server TEXT NOT NULL,
                project TEXT NOT NULL, pr_number INTEGER NOT NULL,
                binding_json TEXT NOT NULL, binding_digest TEXT NOT NULL,
                publication_outcome TEXT NOT NULL DEFAULT '',
                publication_marker TEXT NOT NULL DEFAULT '',
                publish_receipt_id TEXT NOT NULL DEFAULT '',
                registered_at TEXT NOT NULL,
                registration_source TEXT NOT NULL);
            CREATE TABLE findings (
                run_id TEXT NOT NULL, finding_id TEXT NOT NULL,
                canonical_json TEXT NOT NULL, digest TEXT NOT NULL,
                PRIMARY KEY (run_id, finding_id));
            CREATE TABLE feedback_events (
                event_id TEXT PRIMARY KEY, source TEXT NOT NULL,
                comment_id TEXT NOT NULL, revision_digest TEXT NOT NULL,
                run_id TEXT NOT NULL, finding_id TEXT NOT NULL DEFAULT '',
                kind TEXT NOT NULL, severity TEXT NOT NULL DEFAULT '',
                reason TEXT NOT NULL DEFAULT '',
                path TEXT NOT NULL DEFAULT '', line INTEGER,
                evidence TEXT NOT NULL DEFAULT '',
                author_id TEXT NOT NULL,
                created_at TEXT NOT NULL DEFAULT '',
                collected_at TEXT NOT NULL,
                content_digest TEXT NOT NULL,
                canonical_json TEXT NOT NULL,
                UNIQUE (source, comment_id, revision_digest));
            CREATE TABLE missed_findings (
                event_id TEXT PRIMARY KEY, run_id TEXT NOT NULL,
                author_id TEXT NOT NULL, path TEXT NOT NULL,
                line INTEGER, evidence TEXT NOT NULL,
                reason TEXT NOT NULL, content_digest TEXT NOT NULL,
                UNIQUE (run_id, author_id, content_digest));
            CREATE TABLE source_references (
                event_id TEXT PRIMARY KEY, server TEXT NOT NULL,
                project TEXT NOT NULL, pr_number INTEGER NOT NULL,
                internal_request_id TEXT NOT NULL DEFAULT '',
                comment_id TEXT NOT NULL);
            CREATE TABLE event_supersessions (
                old_event_id TEXT NOT NULL,
                new_event_id TEXT NOT NULL DEFAULT '',
                reason TEXT NOT NULL, observed_at TEXT NOT NULL,
                PRIMARY KEY (old_event_id, reason));
            PRAGMA user_version=1;
            """
        )
        conn.execute(
            "INSERT INTO review_runs VALUES(?,?,?,?,?,?,?,?,?,?,?)",
            (
                self.run_id, SERVER, PROJECT, 7,
                self.record.binding_json, "d" * 64, "summary_only",
                "marker-1", "42", "2026-12-25T00:00:00Z", "live-review",
            ),
        )
        original = self.record.findings[0]
        conn.execute(
            "INSERT INTO findings VALUES(?,?,?,?)",
            (self.run_id, original.finding_id,
             original.canonical_json, original.digest),
        )
        conn.execute(
            "INSERT INTO feedback_events VALUES"
            "(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                "onedev:1@" + revision[:16], "onedev", "1", revision,
                self.run_id, self.finding_id, "confirmed", "", "", "",
                None, "", "11", "", "2026-12-25T00:00:00Z", "e" * 64,
                "{}",
            ),
        )
        conn.execute(
            "INSERT INTO source_references VALUES(?,?,?,?,?,?)",
            ("onedev:1@" + revision[:16], SERVER, PROJECT, 7, "70", "1"),
        )
        conn.execute(
            "INSERT INTO event_supersessions VALUES(?,?,?,?)",
            ("onedev:1@" + revision[:16], "", "deleted",
             "2026-12-25T01:00:00Z"),
        )
        conn.commit()
        conn.close()
        with FeedbackStore(path) as migrated:
            stats = migrated.stats()
            self.assertEqual(stats["schema_version"], 2)
            self.assertEqual(stats["comment_transitions"], 2)
            self.assertEqual(stats["active_feedback_events"], 0)
            self.assertEqual(
                migrated.state_for(self.run_id, self.finding_id).status,
                "unreviewed",
            )
            # Reappearance restores the migrated revision in scope.
            result = migrated.ingest_comments(
                [self.comment(1, 11, "confirmed")],
                source="onedev", server=SERVER, project=PROJECT,
                pr_number=7, allowlist=("11", "12"),
                complete_listing=True,
            )
            self.assertEqual(result.duplicates, 1)
            self.assertEqual(
                migrated.state_for(self.run_id, self.finding_id).status,
                "confirmed",
            )
            self.assertEqual(migrated.stats()["feedback_events"], 1)


class FakeClient(object):
    def __init__(self, pages):
        self.pages = pages
        self.calls = []

    def get_pull_request_comments_page(self, request_id, offset=0, count=100):
        self.calls.append((request_id, offset, count))
        return self.pages.get(offset, [])


def row(cid, author=11, content="hello", **extra):
    value = {
        "id": cid,
        "userId": author,
        "requestId": 70,
        "content": content,
        "date": "2026-12-25T00:00:00Z",
        "userName": "Display Name Must Be Ignored",
    }
    value.update(extra)
    return value


class CollectorTests(unittest.TestCase):
    def test_pagination_and_author_id_from_api_not_display_name(self):
        page1 = [row(i) for i in range(1, 101)]
        client = FakeClient({0: page1, 100: [row(101, author=12)]})
        records = collect_onedev_comments(client, request_id=70)
        self.assertEqual(len(records), 101)
        self.assertEqual(records[-1].author_id, "12")
        self.assertEqual(client.calls, [(70, 0, 100), (70, 100, 100)])

    def test_non_advancing_page_and_bad_author_fail_closed(self):
        page = [row(i) for i in range(1, 101)]
        with self.assertRaises(FeedbackStoreError) as ctx:
            collect_onedev_comments(
                FakeClient({0: page, 100: page}), request_id=70
            )
        self.assertEqual(ctx.exception.code, "incomplete_pagination")
        with self.assertRaises(FeedbackStoreError) as ctx:
            collect_onedev_comments(
                FakeClient({0: [row(1, author="11")]}), request_id=70
            )
        self.assertEqual(ctx.exception.code, "malformed_comment")

    def test_bound_exceeded_never_truncates(self):
        with self.assertRaises(FeedbackStoreError) as ctx:
            collect_onedev_comments(
                FakeClient({0: [row(1), row(2)]}),
                request_id=70,
                max_comments=1,
            )
        self.assertEqual(ctx.exception.code, "too_large")


class ImportTests(StoreTestCase):
    def payload(self):
        identity = identity_for_report(make_report(run_id="import-nonce"))
        return {
            "schema": "oar.feedback_import.v1",
            "records": [
                {
                    "type": "run",
                    "identity": identity.to_dict(),
                    "publication_outcome": "summary_only",
                    "publication_marker": "m",
                    "publish_receipt_id": "9",
                },
                {
                    "type": "feedback",
                    "server": SERVER,
                    "project": PROJECT,
                    "pr_number": 7,
                    "author_id": 11,
                    "comment_id": 500,
                    "content": "/oar-feedback {0} {1} confirmed".format(
                        identity.run_id, identity.finding_ids[0]
                    ),
                },
            ],
        }

    def test_attested_import_with_provenance_and_allowlist(self):
        raw = json.dumps(self.payload()).encode("utf-8")
        runs, entries = parse_import_payload(raw)
        results = import_records(
            self.store,
            runs,
            entries,
            attested_by="operator-a",
            file_digest=hashlib.sha256(raw).hexdigest(),
            allowlists={PROJECT: ("11",)},
        )
        self.assertEqual(results[0].accepted, 1)
        self.assertEqual(results[0].registered_runs, 1)
        # Unauthorized author under a configured allowlist is rejected
        # even in an attested import.
        payload = self.payload()
        payload["records"][1]["author_id"] = 99
        payload["records"][1]["comment_id"] = 501
        raw2 = json.dumps(payload).encode("utf-8")
        runs2, entries2 = parse_import_payload(raw2)
        results2 = import_records(
            self.store,
            runs2,
            entries2,
            attested_by="operator-a",
            file_digest=hashlib.sha256(raw2).hexdigest(),
            allowlists={PROJECT: ("11",)},
        )
        self.assertEqual(results2[0].rejected_unauthorized, 1)

    def test_malformed_import_rejected(self):
        with self.assertRaises(FeedbackStoreError):
            parse_import_payload(b'{"schema":"other","records":[]}')
        with self.assertRaises(FeedbackStoreError):
            parse_import_payload(b"not json")


def base_config(**feedback):
    raw = {
        "version": 1,
        "models": {"qwen": {"enabled": True}},
    }
    if feedback:
        raw["feedback"] = feedback
    return raw


class ConfigAndCliTests(unittest.TestCase):
    def test_feedback_config_defaults_enabled(self):
        config = parse_config(base_config(), source="/data/oar/config.json")
        self.assertTrue(config.feedback.enabled)
        self.assertEqual(
            config.feedback.store_path, "/data/oar/feedback.sqlite3"
        )
        self.assertIsNone(config.feedback.allowlist_for(PROJECT))
        disabled = parse_config(
            base_config(enabled=False), source="/data/oar/config.json"
        )
        self.assertFalse(disabled.feedback.enabled)
        self.assertIsNone(disabled.feedback.store_path)

    def test_feedback_store_path_normalized_absolute_beside_config(self):
        # Regression: a relative --config conf/config.json used to
        # double-join the default to conf/conf/feedback.sqlite3, and
        # a cwd --config config.json defaulted to the home data dir
        # instead of beside the config.  Every form must normalize
        # to one absolute path beside the config file, and the
        # resolver must be idempotent on the parsed value.
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            old_cwd = os.getcwd()
            os.chdir(str(root))
            try:
                cases = (
                    # (source, feedback kwargs, expected store path)
                    (
                        "conf/config.json",
                        {},
                        root / "conf" / "feedback.sqlite3",
                    ),
                    (
                        str(root / "conf" / "config.json"),
                        {},
                        root / "conf" / "feedback.sqlite3",
                    ),
                    ("config.json", {}, root / "feedback.sqlite3"),
                    (
                        "conf/config.json",
                        {"store_path": "data/store.sqlite3"},
                        root / "conf" / "data" / "store.sqlite3",
                    ),
                    (
                        str(root / "conf" / "config.json"),
                        {"store_path": "data/store.sqlite3"},
                        root / "conf" / "data" / "store.sqlite3",
                    ),
                    (
                        "config.json",
                        {"store_path": "data/store.sqlite3"},
                        root / "data" / "store.sqlite3",
                    ),
                    (
                        "conf/config.json",
                        {"store_path": str(root / "elsewhere.sqlite3")},
                        root / "elsewhere.sqlite3",
                    ),
                    (
                        "config.json",
                        {"store_path": str(root / "elsewhere.sqlite3")},
                        root / "elsewhere.sqlite3",
                    ),
                )
                for source, feedback, expected in cases:
                    with self.subTest(source=source, feedback=feedback):
                        config = parse_config(
                            base_config(**feedback), source=source
                        )
                        self.assertTrue(config.feedback.enabled)
                        self.assertEqual(
                            config.feedback.store_path, str(expected)
                        )
                        self.assertTrue(
                            Path(config.feedback.store_path).is_absolute()
                        )
                        # Resolver (review + feedback CLI) agrees and
                        # never joins the config directory twice.
                        self.assertEqual(
                            resolve_feedback_store_path(config),
                            str(expected),
                        )
                        self.assertNotIn(
                            "conf/conf",
                            resolve_feedback_store_path(config).replace(
                                os.sep, "/"
                            ),
                        )
                # Programmatically built configs (no parse-time
                # normalization) resolve through the same resolver.
                for feedback, source, expected in (
                    (
                        FeedbackConfig(),
                        "conf/config.json",
                        root / "conf" / "feedback.sqlite3",
                    ),
                    (
                        FeedbackConfig(),
                        "config.json",
                        root / "feedback.sqlite3",
                    ),
                    (
                        FeedbackConfig(store_path="rel.sqlite3"),
                        "config.json",
                        root / "rel.sqlite3",
                    ),
                    (
                        FeedbackConfig(store_path="rel.sqlite3"),
                        "conf/config.json",
                        root / "conf" / "rel.sqlite3",
                    ),
                ):
                    config = Config(
                        models={"qwen": ModelConfig(alias="qwen")},
                        feedback=feedback,
                        source=source,
                    )
                    self.assertEqual(
                        resolve_feedback_store_path(config), str(expected)
                    )
            finally:
                os.chdir(old_cwd)

    def test_feedback_cli_cwd_config_store_beside_config(self):
        # The feedback CLI with a bare cwd config must open the
        # store beside that config, not under the home data dir.
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "config.json").write_text(
                json.dumps(base_config()), encoding="utf-8"
            )
            old_cwd = os.getcwd()
            os.chdir(str(root))
            try:
                self.assertEqual(
                    cli_main(["feedback", "stats", "--config", "config.json"]),
                    0,
                )
            finally:
                os.chdir(old_cwd)
            self.assertTrue((root / "feedback.sqlite3").is_file())

    def test_feedback_config_validation(self):
        config = parse_config(
            base_config(
                enabled=True,
                store_path="/data/oar/feedback.sqlite3",
                allowlist={PROJECT: [11, 12, 11]},
                verified_contract={
                    "server": SERVER,
                    "version": "16.5.8",
                },
            ),
            source="test",
        )
        self.assertEqual(config.feedback.allowlist_for(PROJECT), ("11", "12"))
        summary = json.dumps(config.redacted_summary())
        self.assertIn('"allowlist_users": 2', summary)
        for bad in (
            {"enabled": True, "store_path": "/x/pr.json"},
            {
                "enabled": True,
                "store_path": "/x/f.sqlite3",
                "allowlist": {PROJECT: ["display-name"]},
            },
            {
                "enabled": False,
                "store_path": "/x/f.sqlite3",
                "verified_contract": {"server": SERVER, "version": "16.5.8"},
            },
            {
                "enabled": True,
                "store_path": "/x/f.sqlite3",
                "max_comments_per_sync": 10001,
            },
        ):
            with self.assertRaises(ConfigError):
                parse_config(base_config(**bad), source="test")

    def test_cli_import_stats_and_sync_gate(self):
        with tempfile.TemporaryDirectory() as tmp:
            store_path = str(Path(tmp) / "feedback.sqlite3")
            config_path = Path(tmp) / "config.json"
            config_path.write_text(
                json.dumps(
                    base_config(
                        enabled=True,
                        store_path=store_path,
                        allowlist={PROJECT: [11]},
                    )
                ),
                encoding="utf-8",
            )
            identity = identity_for_report(make_report())
            import_path = Path(tmp) / "import.json"
            import_path.write_text(
                json.dumps(
                    {
                        "schema": "oar.feedback_import.v1",
                        "records": [
                            {
                                "type": "run",
                                "identity": identity.to_dict(),
                                "publication_outcome": "summary_only",
                            },
                            {
                                "type": "feedback",
                                "server": SERVER,
                                "project": PROJECT,
                                "pr_number": 7,
                                "author_id": 11,
                                "comment_id": 1,
                                "content": (
                                    "/oar-feedback {0} {1} confirmed".format(
                                        identity.run_id,
                                        identity.finding_ids[0],
                                    )
                                ),
                            },
                        ],
                    }
                ),
                encoding="utf-8",
            )
            self.assertEqual(
                cli_main(
                    [
                        "feedback",
                        "import",
                        "--config",
                        str(config_path),
                        "--input",
                        str(import_path),
                        "--attested-by",
                        "operator-a",
                    ]
                ),
                0,
            )
            self.assertEqual(
                cli_main(
                    ["feedback", "stats", "--config", str(config_path)]
                ),
                0,
            )
            # No verified contract recorded: sync fails closed (exit 2)
            # before any network access.
            self.assertEqual(
                cli_main(
                    [
                        "feedback",
                        "sync",
                        "--config",
                        str(config_path),
                        "--project",
                        PROJECT,
                        "--pr-number",
                        "7",
                    ]
                ),
                2,
            )


if __name__ == "__main__":
    unittest.main()
