"""Explicit, collection-only candidate evidence. Never read by review."""
import hashlib
import json

from .feedback import FeedbackEvent, FeedbackLedger, ParsedFeedback, normalize_server_id
from .feedback_store import FeedbackStoreError, _now_iso, sqlite3
from .memory import _EVENTS


_HISTORY = """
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
"""


def collect(store, *, server, project, pr_number, run_id, finding_id, rule, actors):
    """Reconcile one target. Caller must supply trusted current allowlist."""
    server = normalize_server_id(server)
    if not server or not project or type(pr_number) is not int or pr_number <= 0:
        raise ValueError("invalid candidate scope")
    conn = store._conn
    try:
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute("""
            SELECT f.canonical_json FROM findings f
            JOIN review_runs r ON r.run_id=f.run_id
            WHERE r.server=? AND r.project=? AND r.pr_number=? AND r.run_id=?
              AND f.finding_id=? AND length(CAST(f.canonical_json AS BLOB))<=65536
              AND r.publication_outcome IN ('summary_only','complete','published')
        """, (server, project, pr_number, run_id, finding_id)).fetchone()
        if not row or not rule or rule not in json.loads(row[0])["rule_ids"]:
            raise ValueError("candidate target unavailable")
        events = []
        for eid, actor, kind, severity, source, srv, proj, number in conn.execute(
                _EVENTS, (run_id, finding_id)):
            if len(events) >= 100:
                raise ValueError("candidate event limit exceeded")
            if (not actors or actor not in actors or source != "onedev"
                    or (srv, proj, number) != (server, project, pr_number)):
                events = []
                break
            events.append(FeedbackEvent(ParsedFeedback(run_id, finding_id, kind, severity),
                                        actor, eid))
        decision = FeedbackLedger.adjudicate(events).status
        key = hashlib.sha256(json.dumps([server, project, pr_number, run_id,
                                         finding_id, rule]).encode("utf-8")).hexdigest()
        conn.execute(_HISTORY)
        conn.execute("CREATE INDEX IF NOT EXISTS candidate_v1_lookup "
                     "ON candidate_history_v1(candidate_id, sequence)")
        prior = conn.execute("SELECT decision,event_ids FROM candidate_history_v1 "
                             "WHERE candidate_id=? ORDER BY sequence DESC LIMIT 1",
                             (key,)).fetchone()
        if decision not in ("confirmed", "false-positive", "accepted-risk", "partial"):
            if prior is None:
                conn.rollback()
                return "ineligible"
            decision = "withdrawn:" + decision
        ids = json.dumps([event.comment_id for event in events])
        if prior and tuple(prior) == (decision, ids):
            conn.rollback()
            return "unchanged"
        conn.execute("""
            INSERT INTO candidate_history_v1
            (candidate_id,run_id,finding_id,rule_id,decision,event_ids,risk,observed_at)
            VALUES (?,?,?,?,?,?,?,?)
        """, (key, run_id, finding_id, rule, decision, ids, "human-required", _now_iso()))
        store._check_size_locked()
        conn.commit()
        return "withdrawn" if decision.startswith("withdrawn:") else "collected"
    except sqlite3.Error:
        conn.rollback()
        raise FeedbackStoreError("candidate_store", "candidate transaction failed") from None
    except Exception:
        conn.rollback()
        raise
