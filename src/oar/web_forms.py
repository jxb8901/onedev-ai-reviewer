"""Generate inert text only. Never open the source ledger with SQLite."""
import html
import tempfile
from contextlib import closing
from pathlib import Path
from urllib.parse import quote

from .config import resolve_feedback_store_path
from .feedback import FINDING_ID_RE, RUN_ID_RE, parse_feedback
from .memory import SCHEMA_VERSION, _copy, sqlite3


def _target(path):
    prefix, route, run, fid = path.split("/")
    if (prefix or route != "feedback" or not RUN_ID_RE.fullmatch(run)
            or (fid != "missed" and not FINDING_ID_RE.fullmatch(fid))):
        raise ValueError("invalid target")
    return run, fid


def form(path):
    _, fid = _target(path)
    if fid == "missed":
        controls = ('<input type="hidden" name="kind" value="missed">'
                    '<label>路徑及行號<input name="path" required></label>'
                    '<label>證據<input name="evidence" required></label>')
    else:
        choices = [("confirmed", "確認"), ("false-positive", "誤報"),
                   ("partial", "部分正確"), ("accepted-risk", "接受風險"),
                   ("revoked", "撤回"), ("severity", "調整嚴重程度")]
        controls = ('<label>處置<select name="kind">' +
                    "".join('<option value="{}">{}</option>'.format(k, label)
                            for k, label in choices) +
                    '</select></label><label>嚴重程度<select name="severity">'
                    '<option>P0</option><option>P1</option><option>P2</option>'
                    '<option>P3</option></select></label>')
    return ('<h1>準備 OneDev 回饋</h1><p>帳戶名稱可被冒用。此處不會發佈或記錄回饋。</p>'
            '<form method="post"><label>帳戶<input name="username" required></label>' +
            controls + '<label>理由（確認以外必填）<input name="reason"></label>'
            '<button>產生留言</button></form>')


def _pr(audience, run, fid):
    with tempfile.TemporaryDirectory(prefix="oar-form-") as directory:
        target = Path(directory) / "snapshot"
        if _copy(Path(resolve_feedback_store_path(audience.config)), target):
            raise ValueError("store unavailable")
        with closing(sqlite3.connect(str(target), timeout=0.1)) as conn:
            conn.execute("PRAGMA query_only=ON")
            if conn.execute("PRAGMA user_version").fetchone()[0] != SCHEMA_VERSION:
                raise ValueError("schema")
            row = conn.execute("""
                SELECT pr_number FROM review_runs WHERE server=? AND project=?
                AND run_id=? AND publication_outcome IN ('complete','published','summary_only')
                AND (?='missed' OR EXISTS (SELECT 1 FROM findings
                     WHERE run_id=? AND finding_id=?))
            """, (audience.server, audience.project, run, fid, run, fid)).fetchone()
            if not row or type(row[0]) is not int or row[0] <= 0:
                raise ValueError("unavailable")
            return row[0]


def prepare(audience, path, fields):
    run, fid = _target(path)
    if any("\n" in v or "\r" in v for v in fields.values()):
        raise ValueError("unexpected newline")
    kind = fields.pop("kind")
    reason = fields.pop("reason", "").strip()
    lines = ["/oar-feedback " + run + " " + fid]
    if fid == "missed":
        lines.extend(["Path: " + fields.pop("path"), "Evidence: " + fields.pop("evidence")])
    else:
        lines[0] += " " + kind
        severity = fields.pop("severity", "")
        if kind == "severity":
            lines[0] += " " + severity
    if reason:
        lines.append("Reason: " + reason)
    text = "\n".join(lines)
    if fields or parse_feedback(text).kind != kind:
        raise ValueError("invalid comment")
    pr = _pr(audience, run, fid)
    url = "{}/{}/~pulls/{}".format(audience.server, quote(audience.project), pr)
    return ('<h1>尚未發佈</h1><p>複製下方完整留言，在 OneDev 以本人帳戶登入並發佈。</p>'
            '<textarea rows="10" readonly>{}</textarea><p>'
            '<a rel="noreferrer" href="{}">前往 OneDev 合併請求</a></p>').format(
                html.escape(text), html.escape(url, quote=True))
