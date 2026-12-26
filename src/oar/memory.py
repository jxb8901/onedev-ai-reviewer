"""Read-only bounded snapshots of canonical adjudications."""
import json
import sqlite3
from contextlib import closing
from datetime import timedelta
from pathlib import Path
from typing import NamedTuple, Tuple

from .feedback_store import FeedbackStore, SCHEMA_VERSION, _now_iso


class Evidence(NamedTuple):
    server: str
    project: str
    pr_number: int
    run_id: str
    finding_id: str
    digest: str
    path: str
    rule: str
    status: str
    registered_at: str
    event_ids: Tuple[str, ...]


class _Reader:
    """Share #81 derivation without opening a writable FeedbackStore."""
    get_run = FeedbackStore.get_run
    _active_events = FeedbackStore._active_events
    state_for = FeedbackStore.state_for

    def __init__(self, conn):
        self._conn = conn


def snapshot(database, *, server, project, pr_number, path, rule, actors,
             now, days=90, limit=10):
    """Return immutable evidence for one trusted scope and current allowlist."""
    if (any(not isinstance(x, str) or not x or len(x) > 1024
            for x in (server, project, path, rule))
            or type(pr_number) is not int or pr_number <= 0
            or type(limit) is not int or not 1 <= limit <= 50
            or type(days) is not int or not 1 <= days <= 365
            or not isinstance(actors, (list, tuple, frozenset))
            or not actors or any(not isinstance(a, str) or not a.isdigit()
                                 for a in actors)):
        raise ValueError("invalid memory scope or budget")
    db = Path(database)
    if not db.is_absolute() or db.is_symlink() or not db.is_file():
        return ()
    with closing(sqlite3.connect(db.as_uri() + "?mode=ro", uri=True,
                                 timeout=0.1)) as conn:
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA query_only=ON")
        budget = [5000]

        def exhausted():
            budget[0] -= 1
            return budget[0] <= 0

        conn.set_progress_handler(exhausted, 1000)
        conn.execute("BEGIN")
        if conn.execute("PRAGMA user_version").fetchone()[0] != SCHEMA_VERSION:
            return ()
        reader = _Reader(conn)
        rows = conn.execute("""
            SELECT r.run_id, r.registered_at, f.finding_id, f.digest,
                   f.canonical_json
              FROM review_runs r JOIN findings f ON r.run_id=f.run_id
             WHERE r.server=? AND r.project=? AND r.pr_number=?
               AND r.registered_at BETWEEN ? AND ?
               AND r.publication_outcome IN ('summary_only', 'complete', 'published')
             ORDER BY r.registered_at DESC, r.run_id, f.finding_id LIMIT 200
        """, (server, project, pr_number, _now_iso(now - timedelta(days=days)),
              _now_iso(now)))
        result = []
        for row in rows:
            finding = json.loads(row["canonical_json"])
            if finding["path"] != path or rule not in finding["rule_ids"]:
                continue
            run, fid = row["run_id"], row["finding_id"]
            events = [e for e in reader._active_events(run) if e["finding_id"] == fid]
            if not events or len(events) > 100 or any(
                    e["author_id"] not in actors or e["source"] != "onedev"
                    or (e["server"], e["project"], e["pr_number"]) !=
                    (server, project, pr_number) for e in events):
                continue
            state = reader.state_for(run, fid)
            if state.status in ("confirmed", "false-positive"):
                result.append(Evidence(server, project, pr_number, run, fid,
                                       row["digest"], path, rule, state.status,
                                       row["registered_at"],
                                       tuple(e["event_id"] for e in events)))
                if len(result) == limit:
                    break
        return tuple(result)
