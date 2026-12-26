"""Local page of adjudication counts. No finding text or actor identifiers."""
import hashlib
import json
import tempfile
from contextlib import closing
from pathlib import Path

from .config import resolve_feedback_store_path
from .feedback import (FeedbackEvent, FeedbackLedger, ParsedFeedback,
                       SEVERITY_VALUES, normalize_server_id)
from .memory import _copy, _EVENTS, SCHEMA_VERSION, sqlite3


def _ratio(numerator, denominator):
    return {"numerator": numerator, "denominator": denominator,
            "value": numerator / denominator if denominator else None}


def _bucket(binding):
    # Group aliases without exporting internal model or profile names.
    return tuple(hashlib.sha256(binding[key].encode("utf-8")).hexdigest()
                 if binding.get(key) else None
                 for key in ("requested_model", "actual_model", "profile_id",
                             "knowledge_revision"))


def _metrics(items):
    positive = sum(s.status in ("accepted-risk", "confirmed") for s, _ in items)
    negative = sum(s.status == "false-positive" for s, _ in items)
    covered = sum(s.status in ("accepted-risk", "confirmed", "false-positive",
                               "partial", "severity") for s, _ in items)
    comparable = [(s.severity, original) for s, original in items
                  if s.status not in ("conflicting", "false-positive")
                  and s.severity and original in SEVERITY_VALUES]
    incomparable = sum(bool(s.severity) and original not in SEVERITY_VALUES
                       and s.status not in ("conflicting", "false-positive")
                       for s, original in items)
    return dict(findings=len(items), coverage=_ratio(covered, len(items)),
                precision=_ratio(positive, positive + negative),
                fdp=_ratio(negative, positive + negative),
                severity_accuracy=_ratio(sum(a == b for a, b in comparable),
                                         len(comparable)),
                severity_incomparable=incomparable,
                severity_reason=("unmapped-scale" if incomparable else
                                 None if comparable else "no-comparable-labels"),
                known_defect_recall=None)


def _run_metrics(runs):
    tokens = [row[0] for row in runs if row[0] is not None]
    durations = [row[1] for row in runs if row[1] is not None]
    return dict(attributed_runs=len(runs),
                tokens=sum(tokens) if tokens else None, token_samples=len(tokens),
                latency_ms=sum(durations) if durations else None,
                latency_samples=len(durations), cost=None)


def _read(conn, server, project, actors, offset, limit, pr_number, details):
    conn.execute("PRAGMA temp_store=MEMORY")
    conn.execute("PRAGMA query_only=ON")
    work = [5000]

    def stop():
        work[0] -= 1
        return work[0] <= 0

    conn.set_progress_handler(stop, 1000)
    conn.execute("BEGIN")
    if conn.execute("PRAGMA user_version").fetchone()[0] != SCHEMA_VERSION:
        raise ValueError("unsupported analytics schema")
    has_metrics = conn.execute(
        "SELECT 1 FROM meta WHERE key='extension.run_metrics' AND value='1'").fetchone()
    rows = conn.execute("""
        SELECT r.run_id, f.finding_id, r.pr_number, r.rowid, f.rowid,
               length(CAST(r.binding_json AS BLOB)), length(CAST(f.canonical_json AS BLOB))
        FROM review_runs r JOIN findings f ON f.run_id=r.run_id
        WHERE r.server=? AND r.project=? AND (? IS NULL OR r.pr_number=?)
          AND r.publication_outcome IN ('summary_only','complete','published')
        ORDER BY r.registered_at DESC, r.run_id, f.finding_id LIMIT ? OFFSET ?
    """, (server, project, pr_number, pr_number, limit + 1, offset))
    groups = {}
    runs = {}
    items = []
    remaining = 2 * 1024 * 1024
    events_left = 500
    more = False
    for run, fid, pr, rid, rowid, size, length in rows:
        if len(items) == limit:
            more = True
            break
        remaining -= size + length
        if remaining < 0 or max(size, length) > 65536:
            raise ValueError("analytics byte limit exceeded")
        binding = conn.execute("SELECT binding_json FROM review_runs WHERE rowid=?",
                               (rid,)).fetchone()[0]
        raw = conn.execute("SELECT canonical_json FROM findings WHERE rowid=?",
                           (rowid,)).fetchone()[0]
        events = []
        for eid, actor, kind, severity, source, srv, proj, number in conn.execute(
                _EVENTS, (run, fid)):
            events_left -= 1
            if events_left < 0 or len(events) >= 100:
                raise ValueError("analytics event limit exceeded")
            if (actor not in actors or source != "onedev"
                    or (srv, proj, number) != (server, project, pr)):
                events = []
                break
            events.append(FeedbackEvent(ParsedFeedback(run, fid, kind, severity),
                                        actor, eid))
        item = (FeedbackLedger.adjudicate(events), json.loads(raw)["severity"])
        if details is not None:
            from .feedback import RUN_ID_RE, FINDING_ID_RE
            if not RUN_ID_RE.fullmatch(run) or not FINDING_ID_RE.fullmatch(fid):
                raise ValueError("invalid public identifier")
            details.append(dict(run=run, finding=fid, pr=pr, status=item[0].status,
                                severity=item[1] if item[1] in (
                                    "critical", "major", "minor", "info") + SEVERITY_VALUES else None,
                                correction=item[0].severity if item[0].severity in SEVERITY_VALUES else None))
        items.append(item)
        key = _bucket(json.loads(binding))
        groups.setdefault(key, []).append(item)
    # Run pages are independent of finding multiplicity, including zero.
    run_rows = conn.execute("""
        SELECT run_id, rowid, length(CAST(binding_json AS BLOB))
        FROM review_runs WHERE server=? AND project=? AND (? IS NULL OR pr_number=?)
          AND publication_outcome IN ('summary_only','complete','published')
        ORDER BY registered_at DESC, run_id LIMIT ? OFFSET ?
    """, (server, project, pr_number, pr_number, limit + 1, offset))
    run_more = False
    for index, (run, rid, size) in enumerate(run_rows):
        if index == limit:
            run_more = True
            break
        remaining -= size
        if remaining < 0 or size > 65536:
            raise ValueError("analytics byte limit exceeded")
        binding = conn.execute("SELECT binding_json FROM review_runs WHERE rowid=?",
                               (rid,)).fetchone()[0]
        metrics = conn.execute(
            "SELECT reported_tokens, duration_ms FROM run_metrics_v1 WHERE run_id=?",
            (run,)).fetchone() if has_metrics else None
        runs.setdefault(_bucket(json.loads(binding)), []).append(metrics or (None, None))
    dimensions = ("requested_model_hash", "actual_model_hash", "profile_hash",
                  "knowledge_revision_hash")
    return dict(offset=offset, next_offset=offset + limit if more or run_more else None,
                next_finding_offset=offset + limit if more else None,
                next_run_offset=offset + limit if run_more else None,
                run_metrics=_run_metrics([x for group in runs.values() for x in group]),
                run_groups=[dict(dimensions=dict(zip(dimensions, key)), metrics=_run_metrics(values))
                            for key, values in runs.items()],
                page_metrics=_metrics(items),
                groups=[dict(dimensions=dict(zip(dimensions, key)), metrics=_metrics(values))
                        for key, values in groups.items()])


def quality_page(config, server, project, *, offset=0, limit=25, pr_number=None, include_findings=False):
    """The service must authorize the caller for the project before calling."""
    server = normalize_server_id(server or "")
    actors = config.feedback.allowlist_for(project)
    if (not config.feedback.enabled or not server or not actors or not project
            or (pr_number is not None and (type(pr_number) is not int or not 0 < pr_number < 2**63))
            or type(limit) is not int or not 1 <= limit <= 50
            or type(offset) is not int or not 0 <= offset <= 1000000):
        raise ValueError("invalid or unauthorized analytics scope")
    if sqlite3 is None:
        raise ValueError("analytics requires SQLite")
    try:
        with tempfile.TemporaryDirectory(prefix="oar-quality-") as folder:
            target = Path(folder) / "snapshot"
            if _copy(Path(resolve_feedback_store_path(config)), target):
                raise ValueError("unavailable")
            with closing(sqlite3.connect(str(target), timeout=0.1)) as conn:
                details = [] if include_findings else None
                page = _read(conn, server, project, actors, offset, limit, pr_number, details)
                if include_findings:
                    page["findings"] = details
                return page
    except (OSError, sqlite3.Error, ValueError, TypeError, KeyError, AttributeError,
            RecursionError):
        raise ValueError("analytics unavailable or page budget exhausted") from None
