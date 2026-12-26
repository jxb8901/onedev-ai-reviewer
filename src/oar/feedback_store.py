"""Authorized feedback collection and durable SQLite store (#81).

Builds on the #80 identity/protocol contract in :mod:`oar.feedback`
without changing it: the canonical binding JSON and canonical finding
JSON are persisted unchanged, corrections/revocations/edits/deletions
are append-only events, and disagreement stays ``conflicting`` (never
silent last-writer-wins).

Trust boundaries:

- Only trusted configuration controls the store path, the
  project-scoped reviewer/maintainer allowlist (OneDev numeric user
  IDs), size/retention bounds, and the operator-recorded verified
  OneDev comment contract. Comment text, display names and claims in
  comment bodies never authorize anything; the author ID comes from
  the OneDev API ``userId`` field (sync) or from an explicitly
  attested trusted local import.
- Live sync fails closed unless trusted config records a verified
  contract for the exact server origin and exact server version the
  API reports, mirroring the #43 inline-comment gate. The OneDev
  16.5.8 comment read/pagination/author contract is therefore *not*
  claimed verified by this code; human acceptance must probe it and
  only then record the contract. Until then the trusted local CLI
  import (with provenance) is the collection route.
- Comment identity is scoped by (source, canonical server, project,
  PR number, comment ID): the same numeric comment ID on two OneDev
  servers (or in a local import) can never collide, supersede or
  impersonate another scope's feedback. Distinct content revisions
  are stored once in ``feedback_events``; every observed change of a
  comment's state (valid / invalid / non-feedback / unauthorized /
  deleted / pruned, including editing back to an earlier revision or editing
  feedback away into ordinary or malformed text) is an append-only
  ``comment_transitions`` row, and only the latest transition can be
  active for derived state and stats. History is never rewritten.
- No LLM calls, no active-knowledge reads or edits, no raw prompts or
  reasoning, no unnecessary source: only the #80 binding, canonical
  findings, parsed feedback fields and source references are stored.
  There is no public export; ``stats`` emits counts only.
- The store is a local stdlib ``sqlite3`` file (the one approved
  exception to the no-DB rule, per #81/ADR-023), separate from the
  per-PR JSON memory and from approved skill/knowledge roots, with
  owner-only file permissions, bounded size, explicit retention
  pruning, schema migration and transactional, idempotent ingestion:
  a crash or restart either commits a whole collection batch
  (including its checkpoint) or none of it, and re-collection is
  duplicate-safe. Sync/registration failure never changes a review
  outcome.

Python 3.6.8 stdlib only; ``sqlite3`` availability is checked at open
and fails closed with a stable code when unavailable.
"""

from __future__ import print_function

import hashlib
import json
import os
import re
import stat
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

from oar.compat import dataclass, field
from oar.feedback import (
    FINDING_ID_RE,
    RUN_ID_RE,
    FeedbackError,
    FeedbackEvent,
    FeedbackLedger,
    OriginalFinding,
    ParsedFeedback,
    RunRecord,
    canonical_json_bytes,
    normalize_server_id,
    parse_feedback,
    public_run_id,
)

try:
    import sqlite3
except ImportError:  # pragma: no cover - exercised only without sqlite3
    sqlite3 = None  # type: ignore

__all__ = [
    "SCHEMA_VERSION",
    "CollectionResult",
    "CommentRecord",
    "FeedbackStore",
    "FeedbackStoreError",
    "collect_onedev_comments",
    "import_records",
    "parse_import_payload",
    "register_report_run",
    "sqlite_available",
]

SCHEMA_VERSION = 2
DEFAULT_MAX_STORE_BYTES = 64 * 1024 * 1024
MAX_STORE_BYTES_CEILING = 1024 * 1024 * 1024
DEFAULT_MAX_COMMENTS = 1000
MAX_COMMENTS_CEILING = 10000
DEFAULT_OVERLAP_COMMENTS = 50
MAX_IMPORT_BYTES = 4 * 1024 * 1024
MAX_IMPORT_RECORDS = 5000
_PAGE_SIZE = 100
_COMMAND = "/oar-feedback"
_CONTROL_RE = re.compile(r"[\x00-\x1f\x7f]")


class FeedbackStoreError(ValueError):
    """Store/collection failure with a stable ``code``.

    Codes: ``sqlite_unavailable``, ``store_path``, ``store_permissions``,
    ``store_full``, ``schema_unsupported``, ``store_corrupt``,
    ``unverified_contract``, ``unauthorized``, ``incomplete_pagination``,
    ``malformed_comment``, ``malformed_import``, ``duplicate_run``,
    ``collection_failed``,
    ``unknown_run``, ``unknown_finding``, ``stale_run``, ``too_large``.
    Messages never echo comment text or credentials.
    """

    def __init__(self, code, message):
        # type: (str, str) -> None
        self.code = code
        super(FeedbackStoreError, self).__init__(message)


def sqlite_available():
    # type: () -> bool
    return sqlite3 is not None


def _now_iso(now=None):
    # type: (Optional[datetime]) -> str
    moment = now or datetime.now(timezone.utc)
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    return moment.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _bounded_label(value, what, limit=256):
    # type: (object, str, int) -> str
    if not isinstance(value, str) or not value.strip():
        raise FeedbackStoreError(
            "malformed_import", "{0} must be non-empty text".format(what)
        )
    text = value.strip()
    if len(text) > limit or _CONTROL_RE.search(text):
        raise FeedbackStoreError(
            "malformed_import", "{0} is oversized or contains controls".format(what)
        )
    return text


@dataclass(frozen=True)
class CommentRecord:
    """One candidate comment with collector-verified provenance.

    ``author_id`` is the numeric OneDev user ID from the API (sync) or
    the attested author ID (local import); it is never parsed from
    ``content``. ``comment_id`` is the stable source comment ID.
    """

    comment_id: str
    author_id: str
    content: str = field(repr=False)
    created_at: str = ""
    internal_request_id: str = ""


@dataclass(frozen=True)
class CollectionResult:
    """Counts for one committed collection batch (no content)."""

    source: str
    accepted: int = 0
    duplicates: int = 0
    edited: int = 0
    deleted: int = 0
    rejected_unauthorized: int = 0
    rejected_malformed: int = 0
    rejected_unknown: int = 0
    ignored_non_feedback: int = 0
    skipped_before_overlap: int = 0
    registered_runs: int = 0
    checkpoint_comment_id: str = ""

    def to_dict(self):
        # type: () -> Dict[str, Any]
        return {
            "source": self.source,
            "accepted": self.accepted,
            "duplicates": self.duplicates,
            "edited": self.edited,
            "deleted": self.deleted,
            "rejected_unauthorized": self.rejected_unauthorized,
            "rejected_malformed": self.rejected_malformed,
            "rejected_unknown": self.rejected_unknown,
            "ignored_non_feedback": self.ignored_non_feedback,
            "skipped_before_overlap": self.skipped_before_overlap,
            "registered_runs": self.registered_runs,
            "checkpoint_comment_id": self.checkpoint_comment_id,
        }


_SCHEMA = (
    """
    CREATE TABLE IF NOT EXISTS meta (
        key TEXT PRIMARY KEY,
        value TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS review_runs (
        run_id TEXT PRIMARY KEY,
        server TEXT NOT NULL,
        project TEXT NOT NULL,
        pr_number INTEGER NOT NULL,
        binding_json TEXT NOT NULL,
        binding_digest TEXT NOT NULL,
        publication_outcome TEXT NOT NULL DEFAULT '',
        publication_marker TEXT NOT NULL DEFAULT '',
        publish_receipt_id TEXT NOT NULL DEFAULT '',
        registered_at TEXT NOT NULL,
        registration_source TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS findings (
        run_id TEXT NOT NULL REFERENCES review_runs(run_id) ON DELETE CASCADE,
        finding_id TEXT NOT NULL,
        canonical_json TEXT NOT NULL,
        digest TEXT NOT NULL,
        PRIMARY KEY (run_id, finding_id)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS feedback_events (
        event_id TEXT PRIMARY KEY,
        source TEXT NOT NULL,
        server TEXT NOT NULL DEFAULT '',
        project TEXT NOT NULL DEFAULT '',
        pr_number INTEGER NOT NULL DEFAULT 0,
        comment_id TEXT NOT NULL,
        revision_digest TEXT NOT NULL,
        run_id TEXT NOT NULL REFERENCES review_runs(run_id) ON DELETE CASCADE,
        finding_id TEXT NOT NULL DEFAULT '',
        kind TEXT NOT NULL,
        severity TEXT NOT NULL DEFAULT '',
        reason TEXT NOT NULL DEFAULT '',
        path TEXT NOT NULL DEFAULT '',
        line INTEGER,
        evidence TEXT NOT NULL DEFAULT '',
        author_id TEXT NOT NULL,
        created_at TEXT NOT NULL DEFAULT '',
        collected_at TEXT NOT NULL,
        content_digest TEXT NOT NULL,
        canonical_json TEXT NOT NULL,
        UNIQUE (source, server, project, pr_number, comment_id,
                revision_digest)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS missed_findings (
        event_id TEXT PRIMARY KEY
            REFERENCES feedback_events(event_id) ON DELETE CASCADE,
        run_id TEXT NOT NULL,
        author_id TEXT NOT NULL,
        path TEXT NOT NULL,
        line INTEGER,
        evidence TEXT NOT NULL,
        reason TEXT NOT NULL,
        content_digest TEXT NOT NULL,
        UNIQUE (run_id, author_id, content_digest)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS source_references (
        event_id TEXT PRIMARY KEY
            REFERENCES feedback_events(event_id) ON DELETE CASCADE,
        server TEXT NOT NULL,
        project TEXT NOT NULL,
        pr_number INTEGER NOT NULL,
        internal_request_id TEXT NOT NULL DEFAULT '',
        comment_id TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS comment_transitions (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        source TEXT NOT NULL,
        server TEXT NOT NULL DEFAULT '',
        project TEXT NOT NULL DEFAULT '',
        pr_number INTEGER NOT NULL DEFAULT 0,
        comment_id TEXT NOT NULL,
        author_id TEXT NOT NULL DEFAULT '',
        state TEXT NOT NULL,
        revision_digest TEXT NOT NULL DEFAULT '',
        event_id TEXT REFERENCES feedback_events(event_id)
            ON DELETE CASCADE,
        code TEXT NOT NULL DEFAULT '',
        observed_at TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS sync_checkpoints (
        server TEXT NOT NULL,
        project TEXT NOT NULL,
        pr_number INTEGER NOT NULL,
        last_comment_id TEXT NOT NULL DEFAULT '',
        updated_at TEXT NOT NULL,
        PRIMARY KEY (server, project, pr_number)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS collection_runs (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        source TEXT NOT NULL,
        server TEXT NOT NULL DEFAULT '',
        project TEXT NOT NULL DEFAULT '',
        pr_number INTEGER NOT NULL DEFAULT 0,
        provenance TEXT NOT NULL DEFAULT '',
        outcome TEXT NOT NULL,
        counts_json TEXT NOT NULL DEFAULT '{}',
        started_at TEXT NOT NULL,
        finished_at TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS collection_audit (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        at TEXT NOT NULL,
        source TEXT NOT NULL,
        server TEXT NOT NULL DEFAULT '',
        project TEXT NOT NULL DEFAULT '',
        pr_number INTEGER NOT NULL DEFAULT 0,
        comment_id TEXT NOT NULL DEFAULT '',
        author_id TEXT NOT NULL DEFAULT '',
        outcome TEXT NOT NULL,
        code TEXT NOT NULL DEFAULT ''
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_events_run ON feedback_events(run_id)",
    "CREATE INDEX IF NOT EXISTS idx_events_comment "
    "ON feedback_events(source, server, project, pr_number, comment_id)",
    "CREATE INDEX IF NOT EXISTS idx_transitions_comment "
    "ON comment_transitions(source, server, project, pr_number,"
    " comment_id, id)",
    "CREATE INDEX IF NOT EXISTS idx_runs_project "
    "ON review_runs(server, project, pr_number)",
)


class FeedbackStore(object):
    """Durable append-only feedback store (one local SQLite file).

    Opening validates path, permissions, sqlite availability, schema
    version and integrity, failing closed on anything unexpected.
    Writes are single transactions; see module docstring.
    """

    def __init__(
        self,
        path,
        *,
        max_store_bytes=DEFAULT_MAX_STORE_BYTES,
        forbidden_roots=(),
    ):
        # type: (object, int, Sequence[object]) -> None
        if sqlite3 is None:
            raise FeedbackStoreError(
                "sqlite_unavailable",
                "stdlib sqlite3 is unavailable on this Python; "
                "feedback collection fails closed (use a Python "
                "3.6.8 build with sqlite3, verified in acceptance)",
            )
        if (
            isinstance(max_store_bytes, bool)
            or not isinstance(max_store_bytes, int)
            or max_store_bytes < 1024 * 1024
            or max_store_bytes > MAX_STORE_BYTES_CEILING
        ):
            raise FeedbackStoreError(
                "store_path", "max_store_bytes is outside the supported bound"
            )
        self._max_store_bytes = max_store_bytes
        self._path = self._validate_path(path, forbidden_roots)
        self._prepare_file()
        try:
            self._conn = sqlite3.connect(
                str(self._path), timeout=30.0, isolation_level=None
            )
        except Exception as exc:
            raise FeedbackStoreError(
                "store_corrupt",
                "cannot open feedback store ({0})".format(type(exc).__name__),
            )
        self._conn.row_factory = sqlite3.Row
        try:
            self._configure()
            self._migrate()
            self._extensions()
        except BaseException:
            self._conn.close()
            raise

    # -- path / permissions / schema ------------------------------------

    @staticmethod
    def _validate_path(path, forbidden_roots):
        # type: (object, Sequence[object]) -> Path
        if not isinstance(path, (str, Path)) or not str(path).strip():
            raise FeedbackStoreError(
                "store_path", "feedback store path must be configured"
            )
        candidate = Path(str(path)).expanduser()
        if candidate.suffix.lower() == ".json":
            raise FeedbackStoreError(
                "store_path",
                "feedback store must be a SQLite file separate from "
                "the per-PR JSON memory",
            )
        if candidate.is_symlink():
            raise FeedbackStoreError(
                "store_path", "feedback store path must not be a symlink"
            )
        resolved = candidate.resolve() if hasattr(candidate, "resolve") else candidate
        for root in forbidden_roots or ():
            if not root:
                continue
            root_path = Path(str(root)).expanduser()
            try:
                root_resolved = root_path.resolve()
            except Exception:
                continue
            if resolved == root_resolved or root_resolved in resolved.parents:
                raise FeedbackStoreError(
                    "store_path",
                    "feedback store must be separate from approved "
                    "knowledge/skill roots",
                )
        return candidate

    def _prepare_file(self):
        # type: () -> None
        parent = self._path.parent
        try:
            if not parent.exists():
                parent.mkdir(parents=True, mode=0o700)
            if self._path.exists():
                if not self._path.is_file():
                    raise FeedbackStoreError(
                        "store_path", "feedback store path is not a file"
                    )
                mode = stat.S_IMODE(os.stat(str(self._path)).st_mode)
                if mode & 0o077:
                    # Access control: tighten to owner-only or fail closed.
                    try:
                        os.chmod(str(self._path), 0o600)
                    except OSError:
                        raise FeedbackStoreError(
                            "store_permissions",
                            "feedback store is group/world accessible "
                            "and cannot be tightened to owner-only",
                        )
            else:
                fd = os.open(
                    str(self._path), os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600
                )
                os.close(fd)
        except FeedbackStoreError:
            raise
        except OSError as exc:
            raise FeedbackStoreError(
                "store_path",
                "cannot prepare feedback store ({0})".format(type(exc).__name__),
            )

    def _configure(self):
        # type: () -> None
        try:
            self._conn.execute("PRAGMA foreign_keys=ON")
            self._conn.execute("PRAGMA journal_mode=WAL")
            self._conn.execute("PRAGMA synchronous=FULL")
            self._conn.execute("PRAGMA busy_timeout=30000")
            row = self._conn.execute("PRAGMA quick_check").fetchone()
        except Exception as exc:
            raise FeedbackStoreError(
                "store_corrupt",
                "feedback store integrity check failed ({0})".format(
                    type(exc).__name__
                ),
            )
        if row is None or str(row[0]).lower() != "ok":
            raise FeedbackStoreError(
                "store_corrupt", "feedback store integrity check failed"
            )

    def _extensions(self):
        """Version additive local projections separately from #81 v2."""
        extensions = {
            "candidate_history": ("""
    CREATE TABLE IF NOT EXISTS candidate_history_v1 (
        sequence INTEGER PRIMARY KEY,
        candidate_id TEXT NOT NULL,
        run_id TEXT NOT NULL,
        finding_id TEXT NOT NULL,
        rule_id TEXT NOT NULL,
        decision TEXT NOT NULL,
        event_ids TEXT NOT NULL,
        risk TEXT NOT NULL,
        observed_at TEXT NOT NULL,
        FOREIGN KEY (run_id, finding_id)
            REFERENCES findings(run_id, finding_id) ON DELETE CASCADE
    )
""",
                "CREATE INDEX IF NOT EXISTS candidate_v1_lookup "
                "ON candidate_history_v1(candidate_id, sequence)"),
            "run_metrics": ("""CREATE TABLE IF NOT EXISTS run_metrics_v1 (
                run_id TEXT PRIMARY KEY REFERENCES review_runs(run_id) ON DELETE CASCADE,
                reported_tokens INTEGER, duration_ms INTEGER
            )""",),
            "memory_audit": ("""CREATE TABLE IF NOT EXISTS memory_audit_v1 (
                run_id TEXT PRIMARY KEY REFERENCES review_runs(run_id) ON DELETE CASCADE,
                manifest TEXT NOT NULL
            )""",),
        }
        self._conn.execute("BEGIN IMMEDIATE")
        try:
            for name, statements in extensions.items():
                key = "extension." + name
                row = self._conn.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
                if row is not None:
                    if row[0] != "1" or not self._conn.execute(
                            "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",
                            (name + "_v1",)).fetchone():
                        raise FeedbackStoreError("schema_unsupported", "unknown or missing extension")
                    continue
                for statement in statements:
                    self._conn.execute(statement)
                self._conn.execute("INSERT INTO meta VALUES (?, '1')", (key,))
            self._conn.commit()
        except BaseException:
            self._conn.rollback()
            raise

    def _migrate(self):
        # type: () -> None
        try:
            version = int(
                self._conn.execute("PRAGMA user_version").fetchone()[0]
            )
        except Exception as exc:
            raise FeedbackStoreError(
                "store_corrupt",
                "cannot read feedback store schema ({0})".format(
                    type(exc).__name__
                ),
            )
        if version > SCHEMA_VERSION or version < 0:
            raise FeedbackStoreError(
                "schema_unsupported",
                "feedback store schema {0} is newer than supported {1}; "
                "refusing to open".format(version, SCHEMA_VERSION),
            )
        if version == SCHEMA_VERSION:
            tables = set(
                row[0]
                for row in self._conn.execute(
                    "SELECT name FROM sqlite_master WHERE type='table'"
                ).fetchall()
            )
            required = {
                "meta", "review_runs", "findings", "feedback_events",
                "missed_findings", "source_references",
                "comment_transitions", "sync_checkpoints",
                "collection_runs", "collection_audit",
            }
            if not required.issubset(tables):
                raise FeedbackStoreError(
                    "schema_unsupported",
                    "feedback store schema {0} is incomplete; "
                    "refusing to open".format(version),
                )
            return
        if version == 1:
            self._migrate_v1_to_v2()
            return
        # version 0: empty/new file (or pre-schema). Create the current
        # schema atomically; a non-empty file without our schema fails
        # closed instead of being silently adopted.
        tables = [
            row[0]
            for row in self._conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            ).fetchall()
        ]
        if tables:
            raise FeedbackStoreError(
                "schema_unsupported",
                "feedback store has tables but no recognized schema version",
            )
        self._conn.execute("BEGIN IMMEDIATE")
        try:
            for statement in _SCHEMA:
                self._conn.execute(statement)
            self._conn.execute(
                "INSERT INTO meta(key, value) VALUES('schema', ?)",
                ("oar.feedback_store.v2",),
            )
            self._conn.execute(
                "PRAGMA user_version={0}".format(SCHEMA_VERSION)
            )
            self._conn.execute("COMMIT")
        except BaseException:
            self._conn.execute("ROLLBACK")
            raise

    def _migrate_v1_to_v2(self):
        # type: () -> None
        """Migrate a schema-v1 store to scoped identity + transitions.

        V1 keyed events by (source, comment_id, revision) and recorded
        edited/deleted/restored in ``event_supersessions``. V2 scopes
        every event by (source, server, project, PR, comment_id) --
        backfilled from ``source_references`` -- and converts each
        event/supersession into append-only ``comment_transitions``
        so only the latest observed state is active. A v1 store in
        which two servers already collided on one comment ID cannot
        be un-merged by migration; the surviving rows keep their
        recorded source reference scope.
        """
        columns = [
            row[1]
            for row in self._conn.execute(
                "PRAGMA table_info(feedback_events)"
            ).fetchall()
        ]
        # Foreign keys must be off while the referenced table is
        # rebuilt; the pragma is a no-op inside a transaction.
        self._conn.execute("PRAGMA foreign_keys=OFF")
        try:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                # Tables first: v2 indexes reference scoped columns
                # that only exist after the events rebuild below.
                for statement in _SCHEMA:
                    if statement.lstrip().startswith("CREATE TABLE"):
                        self._conn.execute(statement)
                if columns and "server" not in columns:
                    self._rebuild_events_v2_locked()
                for statement in _SCHEMA:
                    if statement.lstrip().startswith("CREATE INDEX"):
                        self._conn.execute(statement)
                self._conn.execute(
                    "DROP TABLE IF EXISTS event_supersessions"
                )
                self._conn.execute(
                    "INSERT OR REPLACE INTO meta(key, value)"
                    " VALUES('schema', 'oar.feedback_store.v2')"
                )
                self._conn.execute(
                    "PRAGMA user_version={0}".format(SCHEMA_VERSION)
                )
                violations = self._conn.execute(
                    "PRAGMA foreign_key_check"
                ).fetchall()
                if violations:
                    raise FeedbackStoreError(
                        "schema_unsupported",
                        "feedback store migration would leave broken "
                        "references; refusing to open",
                    )
                self._conn.execute("COMMIT")
            except BaseException:
                self._conn.execute("ROLLBACK")
                raise
        finally:
            self._conn.execute("PRAGMA foreign_keys=ON")

    def _rebuild_events_v2_locked(self):
        # type: () -> None
        tables = set(
            row[0]
            for row in self._conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            ).fetchall()
        )
        supersessions = {}
        if "event_supersessions" in tables:
            for row in self._conn.execute(
                "SELECT old_event_id, reason, observed_at"
                " FROM event_supersessions"
            ).fetchall():
                supersessions.setdefault(row[0], {})[row[1]] = row[2]
        old_events = self._conn.execute(
            "SELECT e.*, COALESCE(r.server, '') AS ref_server,"
            " COALESCE(r.project, '') AS ref_project,"
            " COALESCE(r.pr_number, 0) AS ref_pr_number"
            " FROM feedback_events e"
            " LEFT JOIN source_references r ON r.event_id=e.event_id"
            " ORDER BY e.rowid"
        ).fetchall()
        self._conn.execute(
            """
            CREATE TABLE feedback_events_v2 (
                event_id TEXT PRIMARY KEY,
                source TEXT NOT NULL,
                server TEXT NOT NULL DEFAULT '',
                project TEXT NOT NULL DEFAULT '',
                pr_number INTEGER NOT NULL DEFAULT 0,
                comment_id TEXT NOT NULL,
                revision_digest TEXT NOT NULL,
                run_id TEXT NOT NULL
                    REFERENCES review_runs(run_id) ON DELETE CASCADE,
                finding_id TEXT NOT NULL DEFAULT '',
                kind TEXT NOT NULL,
                severity TEXT NOT NULL DEFAULT '',
                reason TEXT NOT NULL DEFAULT '',
                path TEXT NOT NULL DEFAULT '',
                line INTEGER,
                evidence TEXT NOT NULL DEFAULT '',
                author_id TEXT NOT NULL,
                created_at TEXT NOT NULL DEFAULT '',
                collected_at TEXT NOT NULL,
                content_digest TEXT NOT NULL,
                canonical_json TEXT NOT NULL,
                UNIQUE (source, server, project, pr_number, comment_id,
                        revision_digest)
            )
            """
        )
        for row in old_events:
            self._conn.execute(
                "INSERT INTO feedback_events_v2(event_id, source, server,"
                " project, pr_number, comment_id, revision_digest, run_id,"
                " finding_id, kind, severity, reason, path, line, evidence,"
                " author_id, created_at, collected_at, content_digest,"
                " canonical_json)"
                " VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    row["event_id"], row["source"], row["ref_server"],
                    row["ref_project"], row["ref_pr_number"],
                    row["comment_id"], row["revision_digest"],
                    row["run_id"], row["finding_id"], row["kind"],
                    row["severity"], row["reason"], row["path"],
                    row["line"], row["evidence"], row["author_id"],
                    row["created_at"], row["collected_at"],
                    row["content_digest"], row["canonical_json"],
                ),
            )
        self._conn.execute("DROP TABLE feedback_events")
        self._conn.execute(
            "ALTER TABLE feedback_events_v2 RENAME TO feedback_events"
        )
        self._conn.execute("DROP INDEX IF EXISTS idx_events_comment")
        self._conn.execute(
            "CREATE INDEX idx_events_comment ON feedback_events"
            "(source, server, project, pr_number, comment_id)"
        )
        self._conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_events_run"
            " ON feedback_events(run_id)"
        )
        # Convert history to transitions in observation order. An
        # edited revision is followed by its replacement's valid
        # transition; a deleted-then-restored event gets all three.
        for row in old_events:
            scope = (
                row["source"], row["ref_server"], row["ref_project"],
                row["ref_pr_number"], row["comment_id"],
                row["author_id"],
            )
            self._insert_transition_locked(
                scope, "valid", row["revision_digest"],
                row["event_id"], "", row["collected_at"],
            )
            marks = supersessions.get(row["event_id"], {})
            if "deleted" in marks:
                self._insert_transition_locked(
                    scope, "deleted", row["revision_digest"],
                    None, "", marks["deleted"],
                )
                if "restored" in marks:
                    self._insert_transition_locked(
                        scope, "valid", row["revision_digest"],
                        row["event_id"], "", marks["restored"],
                    )
        self._refresh_missed_locked()

    def _insert_transition_locked(self, scope, state, revision_digest,
                                  event_id, code, at):
        # type: (Tuple[str, str, str, int, str, str], str, str,
        #        Optional[str], str, str) -> None
        source, server, project, pr_number, comment_id, author_id = scope
        self._conn.execute(
            "INSERT INTO comment_transitions(source, server, project,"
            " pr_number, comment_id, author_id, state, revision_digest,"
            " event_id, code, observed_at) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
            (
                source, server, project, pr_number, comment_id,
                author_id, state, revision_digest, event_id, code, at,
            ),
        )

    def _refresh_missed_locked(self):
        # type: () -> None
        """Materialize missed_findings from currently active events.

        Deduplicated per (run, author, content) as in #80; rebuilding
        from the latest transitions keeps the table exact across
        edits away/back, deletions and restores.
        """
        self._conn.execute("DELETE FROM missed_findings")
        self._conn.execute(
            "INSERT OR IGNORE INTO missed_findings(event_id, run_id,"
            " author_id, path, line, evidence, reason, content_digest)"
            " SELECT e.event_id, e.run_id, e.author_id, e.path, e.line,"
            " e.evidence, e.reason, e.content_digest"
            " FROM feedback_events e"
            " JOIN comment_transitions t ON t.event_id=e.event_id"
            " AND t.state='valid'"
            " WHERE e.kind='missed' AND t.id = ("
            "  SELECT MAX(t2.id) FROM comment_transitions t2"
            "  WHERE t2.source=e.source AND t2.server=e.server"
            "  AND t2.project=e.project AND t2.pr_number=e.pr_number"
            "  AND t2.comment_id=e.comment_id)"
            " ORDER BY t.id"
        )

    def close(self):
        # type: () -> None
        if getattr(self, "_conn", None) is not None:
            self._conn.close()
            self._conn = None

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        self.close()
        return False

    @property
    def path(self):
        # type: () -> Path
        return self._path

    def store_bytes(self):
        # type: () -> int
        total = 0
        for suffix in ("", "-wal", "-shm"):
            candidate = Path(str(self._path) + suffix)
            try:
                if candidate.exists():
                    total += candidate.stat().st_size
            except OSError:
                pass
        return total

    def _check_size(self):
        # type: () -> None
        if self.store_bytes() > self._max_store_bytes:
            raise FeedbackStoreError(
                "store_full",
                "feedback store exceeds its configured size bound; "
                "collection fails closed (prune by retention or "
                "raise the trusted bound)",
            )

    def _check_size_locked(self):
        # type: () -> None
        page_count = int(
            self._conn.execute("PRAGMA page_count").fetchone()[0]
        )
        page_size = int(
            self._conn.execute("PRAGMA page_size").fetchone()[0]
        )
        if page_count * page_size > self._max_store_bytes:
            raise FeedbackStoreError(
                "store_full",
                "feedback store would exceed its configured size "
                "bound; batch rolled back",
            )

    # -- run registration ------------------------------------------------

    def register_run(self, record, *, source="live-review", now=None, report=None):
        # type: (RunRecord, str, Optional[datetime]) -> bool
        """Persist one immutable run + originals atomically.

        Identical re-registration (crash/restart, duplicate delivery)
        is idempotent; the same run ID with different binding,
        originals or publication identity fails closed. Returns True
        when a new row was written.
        """
        self._check_size()
        self._conn.execute("BEGIN IMMEDIATE")
        try:
            created = self._register_run_locked(record, source, _now_iso(now))
            if created and report is not None:
                telemetry = getattr(report, "telemetry", None)
                tokens = (getattr(telemetry, "reported_total_tokens", None)
                          if getattr(telemetry, "reported_complete", False) else None)
                duration = getattr(report, "duration_ms", None)
                values = tuple(v if type(v) is int and 0 <= v < 2**63 else None
                               for v in (tokens, duration))
                self._conn.execute("INSERT INTO run_metrics_v1 VALUES (?,?,?)",
                                   (record.run_id,) + values)
            audit = getattr(report, "memory_audit", "")
            if created and audit:
                self._conn.execute("INSERT INTO memory_audit_v1 VALUES (?,?)",
                                   (record.run_id, audit))
            self._check_size_locked()
            self._conn.execute("COMMIT")
            return created
        except BaseException:
            self._conn.execute("ROLLBACK")
            raise

    def _register_run_locked(self, record, source, at):
        # type: (RunRecord, str, str) -> bool
        if RUN_ID_RE.match(record.run_id or "") is None:
            raise FeedbackStoreError(
                "malformed_import", "run ID is malformed"
            )
        try:
            binding = json.loads(record.binding_json)
        except Exception:
            raise FeedbackStoreError(
                "malformed_import", "run binding is not valid JSON"
            )
        if not isinstance(binding, dict) or public_run_id(binding) != record.run_id:
            raise FeedbackStoreError(
                "malformed_import",
                "run ID does not match its canonical binding",
            )
        server = normalize_server_id(binding.get("server", ""))
        project = binding.get("project", "")
        pr_number = binding.get("pr_number")
        if (
            not isinstance(project, str)
            or not project
            or isinstance(pr_number, bool)
            or not isinstance(pr_number, int)
            or pr_number <= 0
        ):
            raise FeedbackStoreError(
                "malformed_import", "run binding project/PR is malformed"
            )
        # Finding IDs must recompute from the canonical findings, with
        # the #80 duplicate-suffix rule, so an import cannot invent an
        # address that was never published.
        seen = {}  # type: Dict[str, int]
        for original in record.findings:
            if FINDING_ID_RE.match(original.finding_id or "") is None:
                raise FeedbackStoreError(
                    "malformed_import", "finding ID is malformed"
                )
            try:
                canonical = json.loads(original.canonical_json)
            except Exception:
                raise FeedbackStoreError(
                    "malformed_import", "canonical finding is not valid JSON"
                )
            digest = hashlib.sha256(
                canonical_json_bytes(canonical)
            ).hexdigest()
            if original.digest and original.digest != digest:
                raise FeedbackStoreError(
                    "malformed_import", "canonical finding digest mismatch"
                )
            base = "F" + digest[:16]
            count = seen.get(base, 0) + 1
            seen[base] = count
            expected = base if count == 1 else "{0}-{1}".format(base, count)
            if original.finding_id != expected:
                raise FeedbackStoreError(
                    "malformed_import",
                    "finding ID does not match its canonical finding",
                )
        existing = self._conn.execute(
            "SELECT binding_json, publication_outcome, publication_marker,"
            " publish_receipt_id FROM review_runs WHERE run_id=?",
            (record.run_id,),
        ).fetchone()
        if existing is not None:
            same_publication = (
                existing["publication_outcome"] == record.publication_outcome
                and existing["publication_marker"] == record.publication_marker
                and existing["publish_receipt_id"] == record.publish_receipt_id
            )
            existing_findings = self._conn.execute(
                "SELECT finding_id, canonical_json FROM findings"
                " WHERE run_id=? ORDER BY rowid",
                (record.run_id,),
            ).fetchall()
            same_findings = [
                (row["finding_id"], row["canonical_json"])
                for row in existing_findings
            ] == [
                (item.finding_id, item.canonical_json)
                for item in record.findings
            ]
            if (
                existing["binding_json"] == record.binding_json
                and same_publication
                and same_findings
            ):
                return False
            raise FeedbackStoreError(
                "duplicate_run",
                "run ID already registered with different identity, "
                "originals or publication outcome",
            )
        self._conn.execute(
            "INSERT INTO review_runs(run_id, server, project, pr_number,"
            " binding_json, binding_digest, publication_outcome,"
            " publication_marker, publish_receipt_id, registered_at,"
            " registration_source) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
            (
                record.run_id,
                server,
                project,
                pr_number,
                record.binding_json,
                hashlib.sha256(
                    record.binding_json.encode("utf-8")
                ).hexdigest(),
                record.publication_outcome,
                record.publication_marker,
                record.publish_receipt_id,
                at,
                source,
            ),
        )
        for original in record.findings:
            self._conn.execute(
                "INSERT INTO findings(run_id, finding_id, canonical_json,"
                " digest) VALUES(?,?,?,?)",
                (
                    record.run_id,
                    original.finding_id,
                    original.canonical_json,
                    original.digest
                    or hashlib.sha256(
                        original.canonical_json.encode("utf-8")
                    ).hexdigest(),
                ),
            )
        return True

    def get_run(self, run_id):
        # type: (str) -> Optional[RunRecord]
        row = self._conn.execute(
            "SELECT * FROM review_runs WHERE run_id=?", (run_id,)
        ).fetchone()
        if row is None:
            return None
        findings = tuple(
            OriginalFinding(
                finding_id=item["finding_id"],
                canonical_json=item["canonical_json"],
                digest=item["digest"],
            )
            for item in self._conn.execute(
                "SELECT * FROM findings WHERE run_id=? ORDER BY rowid",
                (run_id,),
            ).fetchall()
        )
        return RunRecord(
            run_id=row["run_id"],
            binding_json=row["binding_json"],
            findings=findings,
            publication_outcome=row["publication_outcome"],
            publication_marker=row["publication_marker"],
            publish_receipt_id=row["publish_receipt_id"],
        )

    def checkpoint(self, server, project, pr_number):
        # type: (str, str, int) -> str
        row = self._conn.execute(
            "SELECT last_comment_id FROM sync_checkpoints"
            " WHERE server=? AND project=? AND pr_number=?",
            (normalize_server_id(server), project, pr_number),
        ).fetchone()
        return row["last_comment_id"] if row is not None else ""

    # -- collection -------------------------------------------------------

    def ingest_comments(
        self,
        comments,
        *,
        source,
        server,
        project,
        pr_number,
        allowlist,
        provenance="",
        complete_listing=False,
        overlap_comments=DEFAULT_OVERLAP_COMMENTS,
        run_records=(),
        now=None,
    ):
        # type: (Sequence[CommentRecord], str, str, str, int, Optional[Sequence[str]], str, bool, int, Sequence[RunRecord], Optional[datetime]) -> CollectionResult
        """Ingest one collection batch atomically and idempotently.

        ``allowlist`` is the trusted project-scoped set of authorized
        author IDs, or ``None`` only for an attested local import
        (provenance recorded). Per-comment rejections (unauthorized,
        malformed, unknown/stale identity) are audited without storing
        comment content and do not block other comments; fatal store
        errors roll the whole batch (and checkpoint) back.
        """
        if source not in ("onedev", "local-import"):
            raise FeedbackStoreError("malformed_import", "unknown source")
        if allowlist is None and source != "local-import":
            raise FeedbackStoreError(
                "unauthorized",
                "live collection requires a trusted allowlist",
            )
        if len(comments) > MAX_COMMENTS_CEILING:
            raise FeedbackStoreError(
                "too_large", "collection batch exceeds the comment bound"
            )
        self._check_size()
        at = _now_iso(now)
        server_norm = normalize_server_id(server)
        allowed = (
            None
            if allowlist is None
            else set(str(item) for item in allowlist)
        )
        counts = {
            "accepted": 0,
            "duplicates": 0,
            "edited": 0,
            "deleted": 0,
            "rejected_unauthorized": 0,
            "rejected_malformed": 0,
            "rejected_unknown": 0,
            "ignored_non_feedback": 0,
            "skipped_before_overlap": 0,
            "registered_runs": 0,
        }
        ordered = sorted(
            comments, key=lambda item: _comment_sort_key(item.comment_id)
        )
        self._conn.execute("BEGIN IMMEDIATE")
        try:
            for record in run_records:
                if self._register_run_locked(record, source, at):
                    counts["registered_runs"] += 1
            checkpoint_id = self.checkpoint(server_norm, project, pr_number)
            # A complete listing (what live sync always collects) is a
            # full reconciliation: every comment is re-observed, so an
            # edit anywhere -- however far behind the checkpoint --
            # is seen. The overlap window only bounds partial
            # listings, and even there a comment already known in
            # this scope is always reconciled, never skipped.
            # Local imports are explicit attested batches and are
            # likewise processed in full.
            if complete_listing or source != "onedev":
                process_from = 0
            else:
                process_from = _overlap_start(
                    [item.comment_id for item in ordered],
                    checkpoint_id,
                    overlap_comments,
                )
            known_ids = set(
                row[0]
                for row in self._conn.execute(
                    "SELECT DISTINCT comment_id FROM comment_transitions"
                    " WHERE source=? AND server=? AND project=?"
                    " AND pr_number=?",
                    (source, server_norm, project, pr_number),
                ).fetchall()
            )
            for index, comment in enumerate(ordered):
                if index < process_from and (
                    comment.comment_id not in known_ids
                ):
                    counts["skipped_before_overlap"] += 1
                    continue
                self._ingest_one_locked(
                    comment,
                    source=source,
                    server=server_norm,
                    project=project,
                    pr_number=pr_number,
                    allowed=allowed,
                    at=at,
                    counts=counts,
                )
            if complete_listing and source == "onedev":
                counts["deleted"] += self._observe_deletions_locked(
                    set(item.comment_id for item in ordered),
                    server=server_norm,
                    project=project,
                    pr_number=pr_number,
                    at=at,
                )
            new_checkpoint = checkpoint_id
            if source == "onedev" and ordered:
                candidate = ordered[-1].comment_id
                if _comment_sort_key(candidate) > _comment_sort_key(
                    checkpoint_id or "0"
                ):
                    new_checkpoint = candidate
                self._conn.execute(
                    "INSERT OR REPLACE INTO sync_checkpoints(server,"
                    " project, pr_number, last_comment_id, updated_at)"
                    " VALUES(?,?,?,?,?)",
                    (server_norm, project, pr_number, new_checkpoint, at),
                )
            self._refresh_missed_locked()
            result = CollectionResult(
                source=source,
                checkpoint_comment_id=new_checkpoint,
                **counts
            )
            self._conn.execute(
                "INSERT INTO collection_runs(source, server, project,"
                " pr_number, provenance, outcome, counts_json, started_at,"
                " finished_at) VALUES(?,?,?,?,?,?,?,?,?)",
                (
                    source,
                    server_norm,
                    project,
                    pr_number,
                    provenance[:512],
                    "committed",
                    json.dumps(result.to_dict(), sort_keys=True),
                    at,
                    at,
                ),
            )
            self._check_size_locked()
            self._conn.execute("COMMIT")
            return result
        except BaseException:
            self._conn.execute("ROLLBACK")
            raise

    def _audit_locked(self, at, source, server, project, pr_number,
                      comment, outcome, code=""):
        self._conn.execute(
            "INSERT INTO collection_audit(at, source, server, project,"
            " pr_number, comment_id, author_id, outcome, code)"
            " VALUES(?,?,?,?,?,?,?,?,?)",
            (
                at,
                source,
                server,
                project,
                pr_number,
                comment.comment_id if comment else "",
                comment.author_id if comment else "",
                outcome,
                code,
            ),
        )

    def _latest_transition_locked(self, source, server, project,
                                  pr_number, comment_id):
        return self._conn.execute(
            "SELECT * FROM comment_transitions WHERE source=? AND"
            " server=? AND project=? AND pr_number=? AND comment_id=?"
            " ORDER BY id DESC LIMIT 1",
            (source, server, project, pr_number, comment_id),
        ).fetchone()

    def _known_author_locked(self, source, server, project, pr_number,
                             comment_id):
        row = self._conn.execute(
            "SELECT author_id FROM comment_transitions WHERE source=?"
            " AND server=? AND project=? AND pr_number=?"
            " AND comment_id=? ORDER BY id ASC LIMIT 1",
            (source, server, project, pr_number, comment_id),
        ).fetchone()
        return row[0] if row is not None else None

    def _observe_transition_locked(self, comment, *, source, server,
                                   project, pr_number, state, revision,
                                   event_id, code, at, previous):
        """Append a transition iff the observed state changed.

        Returns True when a row was appended. An exact re-observation
        (same state, revision, author and code as the latest
        transition) is idempotent: no new history, no new audit row,
        so repeated syncs cannot grow the store without a change.
        """
        if (
            previous is not None
            and previous["state"] == state
            and previous["revision_digest"] == revision
            and previous["author_id"] == comment.author_id
            and previous["code"] == code
            and (previous["event_id"] or None) == (event_id or None)
        ):
            return False
        self._insert_transition_locked(
            (source, server, project, pr_number, comment.comment_id,
             comment.author_id),
            state, revision, event_id, code, at,
        )
        return True

    def _ingest_one_locked(self, comment, *, source, server, project,
                           pr_number, allowed, at, counts):
        # Comment identity is scoped: (source, server, project, PR,
        # comment_id). Nothing below may look a comment up by ID
        # alone, or two servers' comments would collide.
        if (
            not comment.comment_id
            or _CONTROL_RE.search(comment.comment_id)
            or not comment.author_id
            or _CONTROL_RE.search(comment.author_id)
            or any(ch.isspace() for ch in comment.author_id)
        ):
            counts["rejected_malformed"] += 1
            self._audit_locked(at, source, server, project, pr_number,
                               comment, "rejected", "malformed_comment_id")
            return
        revision = hashlib.sha256(
            (comment.content or "").encode("utf-8")
        ).hexdigest()
        previous = self._latest_transition_locked(
            source, server, project, pr_number, comment.comment_id
        )
        previous_state = previous["state"] if previous is not None else ""
        first = ""
        for line in (comment.content or "").replace("\r\n", "\n").split("\n"):
            if line.strip():
                first = line.strip()
                break
        is_command = (
            first == _COMMAND
            or first.startswith(_COMMAND + " ")
            or first.startswith(_COMMAND + "\t")
        )
        if not is_command:
            counts["ignored_non_feedback"] += 1
            if previous is not None:
                # Feedback edited away into ordinary text: the old
                # revision stays in history but is no longer active.
                # Ordinary comments never seen as feedback are not
                # recorded at all (data minimization).
                changed = self._observe_transition_locked(
                    comment, source=source, server=server,
                    project=project, pr_number=pr_number,
                    state="non_feedback", revision=revision,
                    event_id=None, code="", at=at, previous=previous,
                )
                if changed:
                    if previous_state == "valid":
                        counts["edited"] += 1
                    self._audit_locked(at, source, server, project,
                                       pr_number, comment, "edited_away")
            return
        known_author = self._known_author_locked(
            source, server, project, pr_number, comment.comment_id
        )
        if known_author is not None and known_author != comment.author_id:
            # Same scoped comment, different author: impossible for a
            # real OneDev comment, so the observation is untrusted.
            # Fail closed -- deactivate, keep history, audit.
            counts["rejected_malformed"] += 1
            changed = self._observe_transition_locked(
                comment, source=source, server=server, project=project,
                pr_number=pr_number, state="invalid", revision=revision,
                event_id=None, code="author_changed", at=at,
                previous=previous,
            )
            if changed:
                if previous_state == "valid":
                    counts["edited"] += 1
                self._audit_locked(at, source, server, project,
                                   pr_number, comment, "rejected",
                                   "author_changed")
            return
        if allowed is not None and comment.author_id not in allowed:
            counts["rejected_unauthorized"] += 1
            changed = self._observe_transition_locked(
                comment, source=source, server=server, project=project,
                pr_number=pr_number, state="unauthorized",
                revision=revision, event_id=None, code="unauthorized",
                at=at, previous=previous,
            )
            if changed:
                if previous_state == "valid":
                    counts["edited"] += 1
                self._audit_locked(at, source, server, project,
                                   pr_number, comment, "rejected",
                                   "unauthorized")
            return
        parsed = None
        invalid_code = ""
        try:
            parsed = parse_feedback(comment.content)
        except FeedbackError as exc:
            invalid_code = exc.code
        run = None
        if parsed is not None:
            run = self.get_run(parsed.run_id)
            if run is None:
                invalid_code = "unknown_run"
            else:
                binding = run.binding
                if (
                    binding.get("server", "") != server
                    or binding.get("project", "") != project
                    or binding.get("pr_number") != pr_number
                ):
                    invalid_code = "stale_run"
                elif parsed.kind != "missed" and (
                    parsed.finding_id
                    not in tuple(item.finding_id for item in run.findings)
                ):
                    invalid_code = "unknown_finding"
        if invalid_code:
            # Malformed / unknown / stale edit of a known comment
            # deactivates its previous valid revision; the content
            # itself is never stored, only the transition + audit.
            if invalid_code in ("unknown_run", "stale_run",
                                "unknown_finding"):
                counts["rejected_unknown"] += 1
            else:
                counts["rejected_malformed"] += 1
            changed = self._observe_transition_locked(
                comment, source=source, server=server, project=project,
                pr_number=pr_number, state="invalid", revision=revision,
                event_id=None, code=invalid_code, at=at,
                previous=previous,
            )
            if changed:
                if previous_state == "valid":
                    counts["edited"] += 1
                self._audit_locked(at, source, server, project,
                                   pr_number, comment, "rejected",
                                   invalid_code)
            return
        # Valid feedback. The revision row is stored once per scope;
        # editing back to an earlier revision (A->B->A) or restoring
        # after invalid/deleted appends a new transition pointing at
        # the existing revision instead of being swallowed as a
        # duplicate of history.
        existing = self._conn.execute(
            "SELECT * FROM feedback_events WHERE source=? AND server=?"
            " AND project=? AND pr_number=? AND comment_id=?"
            " AND revision_digest=?",
            (source, server, project, pr_number, comment.comment_id,
             revision),
        ).fetchone()
        if existing is not None:
            event_id = existing["event_id"]
        else:
            scope_digest = hashlib.sha256(
                canonical_json_bytes(
                    [source, server, project, pr_number,
                     comment.comment_id]
                )
            ).hexdigest()
            event_id = "{0}:{1}@{2}".format(
                source, scope_digest[:16], revision[:16]
            )
            canonical = canonical_json_bytes(
                parsed.canonical()
            ).decode("utf-8")
            self._conn.execute(
                "INSERT INTO feedback_events(event_id, source, server,"
                " project, pr_number, comment_id, revision_digest,"
                " run_id, finding_id, kind, severity, reason, path,"
                " line, evidence, author_id, created_at, collected_at,"
                " content_digest, canonical_json)"
                " VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    event_id,
                    source,
                    server,
                    project,
                    pr_number,
                    comment.comment_id,
                    revision,
                    parsed.run_id,
                    parsed.finding_id,
                    parsed.kind,
                    parsed.severity,
                    parsed.reason,
                    parsed.path,
                    parsed.line,
                    parsed.evidence,
                    comment.author_id,
                    comment.created_at[:64],
                    at,
                    parsed.content_digest,
                    canonical,
                ),
            )
            self._conn.execute(
                "INSERT INTO source_references(event_id, server, project,"
                " pr_number, internal_request_id, comment_id)"
                " VALUES(?,?,?,?,?,?)",
                (
                    event_id,
                    server,
                    project,
                    pr_number,
                    comment.internal_request_id[:64],
                    comment.comment_id,
                ),
            )
        changed = self._observe_transition_locked(
            comment, source=source, server=server, project=project,
            pr_number=pr_number, state="valid", revision=revision,
            event_id=event_id, code="", at=at, previous=previous,
        )
        if not changed:
            counts["duplicates"] += 1
            return
        if previous_state == "deleted" and (
            previous["revision_digest"] == revision
        ):
            # Reappearance of the exact deleted revision: restore.
            counts["duplicates"] += 1
            self._audit_locked(at, source, server, project, pr_number,
                               comment, "restored")
            return
        if previous_state == "valid":
            counts["edited"] += 1
            self._audit_locked(at, source, server, project, pr_number,
                               comment, "edited")
        counts["accepted"] += 1
        self._audit_locked(at, source, server, project, pr_number,
                           comment, "accepted")

    def _observe_deletions_locked(self, present_ids, *, server, project,
                                  pr_number, at):
        rows = self._conn.execute(
            "SELECT t.* FROM comment_transitions t"
            " WHERE t.source='onedev' AND t.server=? AND t.project=?"
            " AND t.pr_number=? AND t.id = ("
            "  SELECT MAX(t2.id) FROM comment_transitions t2"
            "  WHERE t2.source=t.source AND t2.server=t.server"
            "  AND t2.project=t.project AND t2.pr_number=t.pr_number"
            "  AND t2.comment_id=t.comment_id)",
            (server, project, pr_number),
        ).fetchall()
        deleted = 0
        for row in rows:
            if row["comment_id"] in present_ids:
                continue
            if row["state"] == "deleted":
                continue
            comment = CommentRecord(
                comment_id=row["comment_id"],
                author_id=row["author_id"],
                content="",
            )
            self._insert_transition_locked(
                ("onedev", server, project, pr_number,
                 row["comment_id"], row["author_id"]),
                "deleted", row["revision_digest"], None, "", at,
            )
            if row["state"] == "valid":
                deleted += 1
            self._audit_locked(
                at, "onedev", server, project, pr_number, comment,
                "deleted",
            )
        return deleted

    # -- derived state / stats / retention --------------------------------

    def _active_events(self, run_id=None):
        """Revision rows whose comment's latest transition is valid.

        Ordered by transition (observation) order, so an author's
        latest stance and A->B->A edits derive correctly.
        """
        query = (
            "SELECT e.* FROM feedback_events e"
            " JOIN comment_transitions t ON t.event_id=e.event_id"
            " AND t.state='valid'"
            " WHERE t.id = ("
            "  SELECT MAX(t2.id) FROM comment_transitions t2"
            "  WHERE t2.source=e.source AND t2.server=e.server"
            "  AND t2.project=e.project AND t2.pr_number=e.pr_number"
            "  AND t2.comment_id=e.comment_id)"
        )
        params = ()  # type: Tuple[Any, ...]
        if run_id is not None:
            query += " AND e.run_id=?"
            params = (run_id,)
        query += " ORDER BY t.id"
        return self._conn.execute(query, params).fetchall()

    def state_for(self, run_id, finding_id):
        """Derived #80 state from active (non-superseded) events."""
        run = self.get_run(run_id)
        if run is None:
            raise FeedbackStoreError("unknown_run", "run ID is not registered")
        ledger = FeedbackLedger()
        ledger.register_run(run)
        for row in self._active_events(run_id):
            parsed = ParsedFeedback(
                run_id=row["run_id"],
                finding_id=row["finding_id"],
                kind=row["kind"],
                severity=row["severity"],
                reason=row["reason"],
                path=row["path"],
                line=row["line"],
                evidence=row["evidence"],
            )
            ledger.append(
                FeedbackEvent(
                    parsed=parsed,
                    author_id=row["author_id"],
                    # Scoped event identity: same comment ID on
                    # another server/source can never alias here.
                    comment_id=row["event_id"],
                    created_at=row["created_at"],
                    source=row["source"],
                )
            )
        try:
            return ledger.state_for(run_id, finding_id)
        except FeedbackError as exc:
            raise FeedbackStoreError(exc.code, str(exc))

    def stats(self):
        # type: () -> Dict[str, Any]
        """Counts only; never exports reasons/evidence/content."""
        def count(sql, params=()):
            return int(self._conn.execute(sql, params).fetchone()[0])

        by_kind = {
            row["kind"]: int(row["n"])
            for row in self._conn.execute(
                "SELECT kind, COUNT(*) AS n FROM feedback_events"
                " GROUP BY kind"
            ).fetchall()
        }
        by_status = {}  # type: Dict[str, int]
        for run_row in self._conn.execute(
            "SELECT run_id FROM review_runs"
        ).fetchall():
            for finding in self._conn.execute(
                "SELECT finding_id FROM findings WHERE run_id=?",
                (run_row["run_id"],),
            ).fetchall():
                status = self.state_for(
                    run_row["run_id"], finding["finding_id"]
                ).status
                by_status[status] = by_status.get(status, 0) + 1
        checkpoints = [
            {
                "server": row["server"],
                "project": row["project"],
                "pr_number": row["pr_number"],
                "last_comment_id": row["last_comment_id"],
                "updated_at": row["updated_at"],
            }
            for row in self._conn.execute(
                "SELECT * FROM sync_checkpoints"
                " ORDER BY server, project, pr_number"
            ).fetchall()
        ]
        return {
            "schema_version": SCHEMA_VERSION,
            "store_bytes": self.store_bytes(),
            "max_store_bytes": self._max_store_bytes,
            "review_runs": count("SELECT COUNT(*) FROM review_runs"),
            "findings": count("SELECT COUNT(*) FROM findings"),
            "feedback_events": count(
                "SELECT COUNT(*) FROM feedback_events"
            ),
            "active_feedback_events": len(self._active_events()),
            "missed_findings": count(
                "SELECT COUNT(*) FROM missed_findings"
            ),
            "comment_transitions": count(
                "SELECT COUNT(*) FROM comment_transitions"
            ),
            "collection_runs": count(
                "SELECT COUNT(*) FROM collection_runs"
            ),
            "audit_rows": count("SELECT COUNT(*) FROM collection_audit"),
            "feedback_by_kind": by_kind,
            "finding_status": by_status,
            "checkpoints": checkpoints,
        }

    def prune_expired(self, retention_days, *, now=None):
        # type: (int, Optional[datetime]) -> int
        """Explicit operator retention prune of old runs (cascades).

        Never invoked automatically. Audit rows (no content) are kept;
        a meta record of the prune is written in the same transaction.
        Returns the number of runs removed.

        Before any run is deleted, every scoped comment whose latest
        transition points at an expiring run's event gets an
        append-only ``pruned`` tombstone transition (no event
        reference, so the cascade cannot remove it). Without it,
        deleting the latest transition would make an earlier
        superseded revision -- e.g. the same comment first pointing
        at a surviving run, then edited to point at the expiring
        run -- the latest again, silently resurrecting feedback
        nobody re-submitted. The tombstone keeps the surviving run
        ``unreviewed``; only a fresh observation (the comment edited
        to a surviving run, or the pruned run re-registered and the
        comment re-collected) can make feedback active again. The
        missed-findings projection is rebuilt in the same
        transaction so it stays consistent with active state.
        """
        if (
            isinstance(retention_days, bool)
            or not isinstance(retention_days, int)
            or retention_days <= 0
        ):
            raise FeedbackStoreError(
                "store_path", "retention_days must be a positive integer"
            )
        moment = now or datetime.now(timezone.utc)
        cutoff = _now_iso(moment - timedelta(days=retention_days))
        at = _now_iso(moment)
        self._conn.execute("BEGIN IMMEDIATE")
        try:
            # Tombstone first (see docstring): the latest transition
            # of each affected scoped comment must survive the
            # cascade as a ``pruned`` observation with no event, or
            # an earlier superseded revision becomes active again.
            expiring_latest = self._conn.execute(
                "SELECT t.* FROM comment_transitions t"
                " JOIN feedback_events e ON e.event_id=t.event_id"
                " JOIN review_runs r ON r.run_id=e.run_id"
                " WHERE r.registered_at < ? AND t.id = ("
                "  SELECT MAX(t2.id) FROM comment_transitions t2"
                "  WHERE t2.source=t.source AND t2.server=t.server"
                "  AND t2.project=t.project"
                "  AND t2.pr_number=t.pr_number"
                "  AND t2.comment_id=t.comment_id)",
                (cutoff,),
            ).fetchall()
            for row in expiring_latest:
                self._insert_transition_locked(
                    (row["source"], row["server"], row["project"],
                     row["pr_number"], row["comment_id"],
                     row["author_id"]),
                    "pruned", row["revision_digest"], None,
                    "retention_pruned", at,
                )
                self._audit_locked(
                    at, row["source"], row["server"], row["project"],
                    row["pr_number"],
                    CommentRecord(
                        comment_id=row["comment_id"],
                        author_id=row["author_id"],
                        content="",
                    ),
                    "pruned", "retention_pruned",
                )
            cursor = self._conn.execute(
                "DELETE FROM review_runs WHERE registered_at < ?", (cutoff,)
            )
            removed = int(cursor.rowcount or 0)
            self._refresh_missed_locked()
            self._conn.execute(
                "INSERT OR REPLACE INTO meta(key, value) VALUES(?, ?)",
                (
                    "last_prune",
                    json.dumps(
                        {
                            "at": at,
                            "retention_days": retention_days,
                            "removed_runs": removed,
                            "tombstoned_comments": len(expiring_latest),
                        },
                        sort_keys=True,
                    ),
                ),
            )
            self._conn.execute("COMMIT")
            return removed
        except BaseException:
            self._conn.execute("ROLLBACK")
            raise


def _comment_sort_key(comment_id):
    text = str(comment_id or "")
    if text.isdigit():
        return (1, int(text), "")
    return (0, 0, text)


def _overlap_start(comment_ids, checkpoint_id, overlap):
    """First index to (re)process: new comments plus an overlap window
    behind the checkpoint so edits/deletions near it are re-observed.
    Idempotency makes the overlap safe."""
    if not checkpoint_id or not comment_ids:
        return 0
    checkpoint_key = _comment_sort_key(checkpoint_id)
    first_new = len(comment_ids)
    for index, comment_id in enumerate(comment_ids):
        if _comment_sort_key(comment_id) > checkpoint_key:
            first_new = index
            break
    window = max(0, int(overlap or 0))
    return max(0, first_new - window)


def register_report_run(store, report, *, source="live-review"):
    # type: (FeedbackStore, object, str) -> str
    """Register a published/ambiguous review run; never raises.

    Returns a short status for the local report/diagnostic. Dry-run
    and definitely-failed publications are skipped so feedback cannot
    attach to an identity that was never published. Registration
    failure is reported, not silent, and does not change the review
    outcome (sync/registration independence, #81).
    """
    from oar.feedback import identity_for_report

    outcome = str(getattr(report, "publication_outcome", "") or "")
    published = bool(getattr(report, "published", False))
    if not published and outcome != "ambiguous":
        return "skipped:not-published"
    try:
        record = RunRecord.from_identity(
            identity_for_report(report),
            publication_outcome=outcome or "published",
            publication_marker=str(
                getattr(report, "publication_marker", "") or ""
            ),
            publish_receipt_id=str(
                getattr(report, "publish_receipt_id", "") or ""
            ),
        )
        created = store.register_run(record, source=source, report=report)
        return "registered" if created else "duplicate"
    except Exception as exc:  # diagnostics, never review failure
        code = getattr(exc, "code", type(exc).__name__)
        return "failed:{0}".format(code)


def collect_onedev_comments(
    client,
    *,
    request_id,
    max_comments=DEFAULT_MAX_COMMENTS,
):
    # type: (object, int, int) -> List[CommentRecord]
    """Read all PR comments through bounded, validated pagination.

    The expected row contract (stable integer ``id``, author integer
    ``userId``, text ``content``, optional ``requestId``/``date``) is
    what human acceptance must verify on OneDev 16.5.8 before a
    verified contract is recorded in trusted config. Any deviation,
    a non-advancing/duplicate page, or exceeding ``max_comments``
    fails closed as incomplete; nothing is silently truncated.
    Display-name fields, if present, are never read.
    """
    if (
        isinstance(max_comments, bool)
        or not isinstance(max_comments, int)
        or max_comments < 1
        or max_comments > MAX_COMMENTS_CEILING
    ):
        raise FeedbackStoreError(
            "too_large", "max_comments is outside the supported bound"
        )
    page_reader = getattr(client, "get_pull_request_comments_page", None)
    if page_reader is None:
        raise FeedbackStoreError(
            "unverified_contract",
            "client has no paginated PR comment read; sync fails closed",
        )
    records = []  # type: List[CommentRecord]
    seen_ids = set()
    offset = 0
    while True:
        rows = page_reader(request_id, offset=offset, count=_PAGE_SIZE)
        if not isinstance(rows, list):
            raise FeedbackStoreError(
                "incomplete_pagination",
                "PR comment page payload is not a list",
            )
        if len(rows) > _PAGE_SIZE:
            raise FeedbackStoreError(
                "incomplete_pagination",
                "PR comment page exceeds the requested page size",
            )
        for row in rows:
            record = _comment_from_onedev_row(row, request_id)
            if record.comment_id in seen_ids:
                raise FeedbackStoreError(
                    "incomplete_pagination",
                    "PR comment pagination repeated a comment ID; "
                    "the read contract is not advancing",
                )
            seen_ids.add(record.comment_id)
            records.append(record)
            if len(records) > max_comments:
                raise FeedbackStoreError(
                    "too_large",
                    "PR comment count exceeds the configured sync bound; "
                    "refusing silent truncation",
                )
        if len(rows) < _PAGE_SIZE:
            return records
        offset += len(rows)


def _comment_from_onedev_row(row, request_id):
    # type: (object, int) -> CommentRecord
    if not isinstance(row, dict):
        raise FeedbackStoreError(
            "malformed_comment", "PR comment row is not an object"
        )
    comment_id = row.get("id")
    author_id = row.get("userId")
    content = row.get("content")
    row_request = row.get("requestId")
    if (
        isinstance(comment_id, bool)
        or not isinstance(comment_id, int)
        or comment_id <= 0
        or isinstance(author_id, bool)
        or not isinstance(author_id, int)
        or author_id <= 0
        or not isinstance(content, str)
    ):
        raise FeedbackStoreError(
            "malformed_comment",
            "PR comment row lacks stable id/userId/content; "
            "author identity is unverifiable and sync fails closed",
        )
    if row_request is not None and row_request != request_id:
        raise FeedbackStoreError(
            "malformed_comment",
            "PR comment row belongs to another pull request",
        )
    created = row.get("date", row.get("createdAt", ""))
    if isinstance(created, (int, float)) and not isinstance(created, bool):
        created_text = str(int(created))
    elif isinstance(created, str):
        created_text = created[:64]
    else:
        created_text = ""
    return CommentRecord(
        comment_id=str(comment_id),
        author_id=str(author_id),
        content=content,
        created_at=created_text,
        internal_request_id=str(request_id),
    )


def parse_import_payload(raw):
    # type: (bytes) -> Tuple[List[RunRecord], List[Dict[str, Any]]]
    """Parse a trusted local import file (bounded, strict schema).

    Returns (run_records, feedback_entries) where each feedback entry
    carries its own server/project/PR context. Author IDs in the file
    are attested by the importing operator (recorded as provenance by
    the caller); they are never taken from comment content.
    """
    if not isinstance(raw, (bytes, bytearray)) or len(raw) > MAX_IMPORT_BYTES:
        raise FeedbackStoreError(
            "too_large", "import file exceeds the size bound"
        )
    try:
        payload = json.loads(bytes(raw).decode("utf-8"))
    except Exception:
        raise FeedbackStoreError(
            "malformed_import", "import file is not valid UTF-8 JSON"
        )
    if not isinstance(payload, dict) or payload.get("schema") != (
        "oar.feedback_import.v1"
    ):
        raise FeedbackStoreError(
            "malformed_import",
            "import schema must be oar.feedback_import.v1",
        )
    unknown = set(payload) - {"schema", "records"}
    records_raw = payload.get("records")
    if unknown or not isinstance(records_raw, list):
        raise FeedbackStoreError(
            "malformed_import", "import file has unknown or missing fields"
        )
    if len(records_raw) > MAX_IMPORT_RECORDS:
        raise FeedbackStoreError(
            "too_large", "import file exceeds the record bound"
        )
    runs = []  # type: List[RunRecord]
    feedback = []  # type: List[Dict[str, Any]]
    for entry in records_raw:
        if not isinstance(entry, dict):
            raise FeedbackStoreError(
                "malformed_import", "import record is not an object"
            )
        kind = entry.get("type")
        if kind == "run":
            runs.append(_run_record_from_import(entry))
        elif kind == "feedback":
            feedback.append(_feedback_entry_from_import(entry))
        else:
            raise FeedbackStoreError(
                "malformed_import", "import record type is unknown"
            )
    return runs, feedback


def _run_record_from_import(entry):
    # type: (Dict[str, Any]) -> RunRecord
    if set(entry) - {
        "type",
        "identity",
        "publication_outcome",
        "publication_marker",
        "publish_receipt_id",
    }:
        raise FeedbackStoreError(
            "malformed_import", "run import record has unknown fields"
        )
    identity = entry.get("identity")
    if not isinstance(identity, dict) or set(identity) - {
        "run_id",
        "binding",
        "finding_ids",
        "findings",
    }:
        raise FeedbackStoreError(
            "malformed_import", "run identity is malformed"
        )
    binding = identity.get("binding")
    finding_ids = identity.get("finding_ids")
    findings = identity.get("findings")
    if (
        not isinstance(binding, dict)
        or not isinstance(finding_ids, list)
        or not isinstance(findings, list)
        or len(finding_ids) != len(findings)
        or len(findings) > 1000
    ):
        raise FeedbackStoreError(
            "malformed_import", "run identity findings are malformed"
        )
    originals = []
    for finding_id, canonical in zip(finding_ids, findings):
        if not isinstance(finding_id, str) or not isinstance(canonical, dict):
            raise FeedbackStoreError(
                "malformed_import", "run identity finding is malformed"
            )
        canonical_json = canonical_json_bytes(canonical).decode("utf-8")
        originals.append(
            OriginalFinding(
                finding_id=finding_id,
                canonical_json=canonical_json,
                digest=hashlib.sha256(
                    canonical_json.encode("utf-8")
                ).hexdigest(),
            )
        )
    run_id = identity.get("run_id")
    if not isinstance(run_id, str):
        raise FeedbackStoreError(
            "malformed_import", "run identity run_id is malformed"
        )
    return RunRecord(
        run_id=run_id,
        binding_json=canonical_json_bytes(binding).decode("utf-8"),
        findings=tuple(originals),
        publication_outcome=_import_optional_text(
            entry.get("publication_outcome", ""), "publication_outcome", 128
        ),
        publication_marker=_import_optional_text(
            entry.get("publication_marker", ""), "publication_marker", 512
        ),
        publish_receipt_id=_import_optional_text(
            entry.get("publish_receipt_id", ""), "publish_receipt_id", 256
        ),
    )


def _import_optional_text(value, what, limit):
    # type: (object, str, int) -> str
    if value is None:
        return ""
    if not isinstance(value, str) or len(value) > limit or _CONTROL_RE.search(
        value
    ):
        raise FeedbackStoreError(
            "malformed_import", "{0} is malformed".format(what)
        )
    return value


def _feedback_entry_from_import(entry):
    # type: (Dict[str, Any]) -> Dict[str, Any]
    if set(entry) - {
        "type",
        "server",
        "project",
        "pr_number",
        "author_id",
        "comment_id",
        "created_at",
        "content",
    }:
        raise FeedbackStoreError(
            "malformed_import", "feedback import record has unknown fields"
        )
    pr_number = entry.get("pr_number")
    if (
        isinstance(pr_number, bool)
        or not isinstance(pr_number, int)
        or pr_number <= 0
    ):
        raise FeedbackStoreError(
            "malformed_import", "feedback pr_number is malformed"
        )
    content = entry.get("content")
    if not isinstance(content, str):
        raise FeedbackStoreError(
            "malformed_import", "feedback content must be text"
        )
    try:
        server = normalize_server_id(entry.get("server", ""))
    except FeedbackError as exc:
        raise FeedbackStoreError("malformed_import", str(exc))
    return {
        "server": server,
        "project": _bounded_label(entry.get("project"), "project", 512),
        "pr_number": pr_number,
        "comment": CommentRecord(
            comment_id=_bounded_label(
                _id_text(entry.get("comment_id")), "comment_id", 256
            ),
            author_id=_bounded_label(
                _id_text(entry.get("author_id")), "author_id", 128
            ),
            content=content,
            created_at=_import_optional_text(
                entry.get("created_at", ""), "created_at", 64
            ),
        ),
    }


def _id_text(value):
    # type: (object) -> object
    if isinstance(value, int) and not isinstance(value, bool) and value > 0:
        return str(value)
    return value


def import_records(store, runs, feedback_entries, *, attested_by,
                   file_digest, allowlists=None, now=None):
    # type: (FeedbackStore, Sequence[RunRecord], Sequence[Dict[str, Any]], str, str, Optional[Mapping[str, Sequence[str]]], Optional[datetime]) -> List[CollectionResult]
    """Commit a trusted local import, grouped by PR context.

    Each PR-context group is one atomic batch. When a trusted
    allowlist exists for the project it is enforced; otherwise the
    operator attestation (``attested_by`` + file digest, recorded in
    provenance) is the authorization basis.
    """
    attested = _bounded_label(attested_by, "attested_by", 128)
    provenance = "local-import attested_by={0} file_sha256={1}".format(
        attested, file_digest[:64]
    )
    groups = {}  # type: Dict[Tuple[str, str, int], List[CommentRecord]]
    order = []
    for entry in feedback_entries:
        key = (entry["server"], entry["project"], entry["pr_number"])
        if key not in groups:
            groups[key] = []
            order.append(key)
        groups[key].append(entry["comment"])
    results = []
    if not order:
        # Runs-only import still commits atomically with provenance.
        return [store.ingest_comments(
            [],
            source="local-import",
            server="",
            project="",
            pr_number=0,
            allowlist=None,
            provenance=provenance,
            run_records=runs,
            now=now,
        )]
    first = True
    for key in order:
        server, project, pr_number = key
        allowlist = None
        if allowlists is not None and project in allowlists:
            allowlist = allowlists[project]
        results.append(
            store.ingest_comments(
                groups[key],
                source="local-import",
                server=server,
                project=project,
                pr_number=pr_number,
                allowlist=allowlist,
                provenance=provenance,
                run_records=runs if first else (),
                now=now,
            )
        )
        first = False
    return results
