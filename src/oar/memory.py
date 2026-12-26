"""Read-only bounded snapshots of canonical adjudications."""
import json
import stat
import tempfile
from contextlib import closing
from datetime import timedelta
from pathlib import Path
from typing import NamedTuple, Tuple

from .feedback_store import SCHEMA_VERSION, _now_iso, sqlite3
from .feedback import FeedbackEvent, FeedbackLedger, ParsedFeedback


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


class Page(NamedTuple):
    evidence: Tuple[Evidence, ...]
    omission: str = ""


def _identity(path):
    try:
        info = path.lstat()
    except FileNotFoundError:
        return None
    if not stat.S_ISREG(info.st_mode):
        raise ValueError("unsafe store")
    return (info.st_dev, info.st_ino, info.st_mtime_ns, info.st_ctime_ns, info.st_size)


def _copy(db, target):
    # Never open the live database through SQLite. A WAL reader can create
    # sidecars or update shared memory even when the main file is read-only.
    paths = [Path(str(db) + tail) for tail in ("", "-wal", "-journal")]
    before = [_identity(p) for p in paths]
    if not before[0] or before[2]:
        return "unavailable"
    if sum(item[-1] for item in before if item) > 64 * 1024 * 1024:
        return "store-budget"
    for path, info in zip(paths, before):
        if info is None:
            continue
        dest = target if path == db else Path(str(target) + "-wal")
        with path.open("rb") as src, dest.open("xb") as dst:
            left = info[-1]
            while left:
                block = src.read(min(65536, left))
                if not block:
                    return "changed"
                dst.write(block)
                left -= len(block)
    if before != [_identity(p) for p in paths]:
        return "changed"
    return ""


_EVENTS = """
    SELECT e.event_id, e.author_id, e.kind, e.severity, e.source, e.server,
           e.project, e.pr_number
      FROM feedback_events e JOIN comment_transitions t ON e.event_id=t.event_id
     WHERE e.run_id=? AND e.finding_id=? AND t.state='valid'
       AND t.id=(SELECT MAX(x.id) FROM comment_transitions x
                  WHERE x.source=e.source AND x.server=e.server
                    AND x.project=e.project AND x.pr_number=e.pr_number
                    AND x.comment_id=e.comment_id)
     ORDER BY t.id LIMIT 101
"""


def _scan(conn, server, project, prs, path, rule, actors, now, days, limit):
    conn.execute("PRAGMA temp_store=MEMORY")
    conn.execute("PRAGMA query_only=ON")
    work = [5000]

    def exhausted():
        work[0] -= 1
        return work[0] <= 0

    conn.set_progress_handler(exhausted, 1000)
    conn.execute("BEGIN")
    if conn.execute("PRAGMA user_version").fetchone()[0] != SCHEMA_VERSION:
        return Page((), "schema")
    # SQLite JSON1 is optional on 3.6. Filter before ordering/limiting
    # through a bounded callback, only for findings with source events.
    filter_bytes = [2 * 1024 * 1024]

    def relevant(raw):
        if raw is None:
            filter_bytes[0] = -1
            return 0
        filter_bytes[0] -= len(raw)
        if filter_bytes[0] < 0:
            return 0
        finding = json.loads(raw.decode("utf-8"))
        paths = (path,) if isinstance(path, str) else path
        rules = (rule,) if isinstance(rule, str) else rule
        return int(finding["path"] in paths and any(
            value in finding["rule_ids"] for value in rules))

    conn.create_function("oar_relevant", 1, relevant)
    rows = conn.execute("""
        SELECT r.run_id, r.registered_at, r.pr_number, f.finding_id, f.digest,
               length(CAST(f.canonical_json AS BLOB)), f.rowid
          FROM review_runs r JOIN findings f ON r.run_id=f.run_id
         WHERE r.server=? AND r.project=? AND r.pr_number IN ({})
           AND r.registered_at BETWEEN ? AND ?
           AND r.publication_outcome IN ('summary_only', 'complete', 'published')
           AND EXISTS (SELECT 1 FROM feedback_events e WHERE e.run_id=f.run_id
                       AND e.finding_id=f.finding_id AND e.source='onedev')
           AND oar_relevant(CASE WHEN length(CAST(f.canonical_json AS BLOB)) <= 65536
                                 THEN CAST(f.canonical_json AS BLOB) END)
         ORDER BY r.registered_at DESC, r.run_id, f.finding_id LIMIT 1025
    """.format(",".join("?" for _ in prs)),
        (server, project) + prs + (_now_iso(now - timedelta(days=days)), _now_iso(now)))
    result = []
    if filter_bytes[0] < 0:
        return Page((), "filter-budget")
    remaining = filter_bytes[0]
    scanned = event_count = 0
    while True:
        batch = rows.fetchmany(32)
        if not batch:
            return Page(tuple(result))
        for run, registered, pr, fid, digest, size, rowid in batch:
            scanned += 1
            remaining -= size
            if scanned > 1024 or size > 65536 or remaining < 0:
                return Page(tuple(result), "finding-budget")
            raw = conn.execute("SELECT canonical_json FROM findings WHERE rowid=?",
                               (rowid,)).fetchone()[0]
            finding = json.loads(raw)
            if finding["path"] != path or rule not in finding["rule_ids"]:
                continue
            events = []
            for eid, actor, kind, severity, source, srv, proj, number in conn.execute(
                    _EVENTS, (run, fid)):
                event_count += 1
                remaining -= sum(len(v.encode("utf-8")) for v in
                                 (eid, actor, kind, severity, source, srv, proj))
                if len(events) >= 100 or event_count > 500 or remaining < 0:
                    return Page(tuple(result), "event-budget")
                if (actor not in actors or source != "onedev"
                        or (srv, proj, number) != (server, project, pr)):
                    events = []
                    break
                events.append(FeedbackEvent(ParsedFeedback(run, fid, kind, severity),
                                            actor, eid))
            state = FeedbackLedger.adjudicate(events)
            if state.status in ("confirmed", "false-positive"):
                result.append(Evidence(server, project, pr, run, fid, digest,
                                       path, rule, state.status, registered,
                                       tuple(e.comment_id for e in events)))
                if len(result) == limit:
                    return Page(tuple(result), "limit")


def query(database, *, server, project, pr_number, path, rule, actors,
          now, days=90, limit=10, authorized_prs=None, dry_run=False):
    """Trusted project-specific PR scope replaces the exact PR default."""
    prs = (pr_number,) if authorized_prs is None else authorized_prs
    if (any(not isinstance(x, str) or not x or len(x) > 1024
            for x in (server, project, path, rule))
            or type(pr_number) is not int or pr_number <= 0
            or not isinstance(prs, tuple) or len(prs) > 64
            or any(type(p) is not int or not 0 < p < 2**63 for p in prs)
            or type(limit) is not int or not 1 <= limit <= 50
            or type(days) is not int or not 1 <= days <= 365
            or not isinstance(actors, (list, tuple, frozenset))
            or not actors or any(not isinstance(a, str) or not a.isdigit()
                                 for a in actors)):
        raise ValueError("invalid memory scope or budget")
    if dry_run or not prs or sqlite3 is None:
        return Page((), "disabled")
    db = Path(database)
    if not db.is_absolute() or not db.is_file():
        return Page((), "unavailable")
    try:
        with tempfile.TemporaryDirectory(prefix="oar-memory-") as folder:
            copy = Path(folder) / "snapshot"
            reason = _copy(db, copy)
            if reason:
                return Page((), reason)
            with closing(sqlite3.connect(str(copy), timeout=0.1)) as conn:
                return _scan(conn, server, project, prs, path, rule, actors,
                             now, days, limit)
    except (OSError, sqlite3.Error, ValueError, TypeError, KeyError, RecursionError):
        return Page((), "unavailable")


def snapshot(database, **kwargs):
    return query(database, **kwargs).evidence
