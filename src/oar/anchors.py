"""Verified finding anchors and OneDev navigation URLs (#42 Phase A).

Anchors are derived only from immutable merge-base/source/target identity
and actual unified-diff hunks. Model-supplied URLs and unverified lines
are never trusted. Navigation links are built from a trusted OneDev base
URL plus encoded verified values.

The URL *shape* is taken from upstream OneDev ``v16.5.8`` source
(``BaseUrlMapper``, ``ProjectBlobPage``, ``BlobRenderer``,
``PlanarRange``). That is not a live host contract: public CI and this
module do not probe an internal 16.5.8 instance. Callers keep plain
path/line locations when a verified same-origin URL cannot be built.

Stdlib only. Python 3.6.8 compatible.
"""

from __future__ import print_function

import re
from oar.compat import dataclass
from typing import Dict, List, Optional, Sequence, Tuple
from urllib.parse import quote, urlparse, urlunparse

from oar.clients.onedev import validate_base_url

# Bound parser work independently of the review prompt budget.
MAX_DIFF_FILES = 5000
MAX_HUNK_LINES = 200000
MAX_PATH_CHARS = 512
MAX_URL_CHARS = 2048

SIDE_NEW = "new"
SIDE_OLD = "old"

REASON_NO_DIFF = "diff_unavailable"
REASON_PATH_NOT_IN_DIFF = "path_not_in_diff"
REASON_BINARY = "binary_file"
REASON_NO_LINE = "line_missing"
REASON_OUT_OF_RANGE = "line_out_of_range"
REASON_AMBIGUOUS = "ambiguous_anchor"
REASON_UNTRUSTED_URL = "untrusted_or_missing_base_url"
REASON_UNSAFE_PATH = "unsafe_path"
REASON_LINK_CONTRACT = "link_contract_unverified"
REASON_MALFORMED = "malformed_diff_hunk"

_SHA_RE = re.compile(r"^[0-9a-f]{40}([0-9a-f]{24})?$")
_HUNK_RE = re.compile(
    r"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@"
)
_SAFE_URL_RE = re.compile(r"^https?://[^\s<>\"'\\]+$")


@dataclass(frozen=True)
class DiffFile:
    """One path in a merge-base-to-source unified diff."""

    old_path: str
    new_path: str
    status: str
    binary: bool
    new_lines: Tuple[int, ...]
    old_lines: Tuple[int, ...]
    new_line_text: Tuple[Tuple[int, str], ...]
    old_line_text: Tuple[Tuple[int, str], ...]
    malformed: bool = False


@dataclass(frozen=True)
class FindingAnchor:
    """Verified location for one finding, or a fail-closed reason."""

    path: str
    start_line: Optional[int]
    end_line: Optional[int]
    side: str
    commit_sha: str
    anchored: bool
    reason: str = ""
    display_path: str = ""

    def plain_location(self) -> str:
        path = self.display_path or self.path
        if (
            isinstance(self.start_line, int)
            and not isinstance(self.start_line, bool)
            and self.start_line > 0
        ):
            if (
                isinstance(self.end_line, int)
                and not isinstance(self.end_line, bool)
                and self.end_line > self.start_line
            ):
                return "{0}:{1}-{2}".format(path, self.start_line, self.end_line)
            return "{0}:{1}".format(path, self.start_line)
        return path


def parse_unified_diff(diff_text: str) -> Tuple[DiffFile, ...]:
    """Parse a Git unified diff into per-file hunk line maps.

    Hunk bodies are consumed before ``---`` / ``+++`` header checks so
    source lines that begin with ``-- `` or ``++ `` stay hunk content.
    Declared hunk old/new counts are tracked. Truncated or malformed
    hunks mark the file unusable for anchors.
    """
    if not isinstance(diff_text, str) or not diff_text:
        return ()
    files = []  # type: List[DiffFile]
    current = None  # type: Optional[_FileBuilder]
    hunk_old = 0
    hunk_new = 0
    old_left = 0
    new_left = 0
    in_hunk = False
    line_count = 0

    def close_hunk():
        nonlocal in_hunk
        if current is not None and in_hunk and (old_left or new_left):
            current.malformed = True
        in_hunk = False

    for raw in diff_text.splitlines():
        line_count += 1
        if line_count > MAX_HUNK_LINES:
            if current is not None:
                current.malformed = True
            break
        if raw.startswith("diff --git "):
            close_hunk()
            if current is not None:
                files.append(current.freeze())
                if len(files) >= MAX_DIFF_FILES:
                    current = None
                    break
            old_path, new_path = _parse_diff_git_paths(raw[11:])
            current = _FileBuilder(old_path, new_path)
            continue
        if current is None:
            continue
        if in_hunk:
            if raw.startswith("\\"):
                continue
            if old_left == 0 and new_left == 0:
                in_hunk = False
            else:
                if not raw:
                    current.malformed = True
                    in_hunk = False
                    continue
                prefix = raw[0]
                body = raw[1:]
                if prefix == " " and old_left > 0 and new_left > 0:
                    current.add_context(hunk_old, hunk_new, body)
                    hunk_old += 1
                    hunk_new += 1
                    old_left -= 1
                    new_left -= 1
                elif prefix == "-" and old_left > 0:
                    current.add_old(hunk_old, body)
                    hunk_old += 1
                    old_left -= 1
                elif prefix == "+" and new_left > 0:
                    current.add_new(hunk_new, body)
                    hunk_new += 1
                    new_left -= 1
                else:
                    current.malformed = True
                    in_hunk = False
                if in_hunk and old_left == 0 and new_left == 0:
                    in_hunk = False
                continue
        if raw.startswith("rename from "):
            current.old_path = _unquote_git_path(raw[12:])
            current.status = "R"
            continue
        if raw.startswith("rename to "):
            current.new_path = _unquote_git_path(raw[10:])
            current.status = "R"
            continue
        if raw.startswith("deleted file mode "):
            current.status = "D"
            continue
        if raw.startswith("new file mode "):
            current.status = "A"
            continue
        if raw.startswith("Binary files ") or raw.startswith("GIT binary patch"):
            current.binary = True
            continue
        if raw.startswith("--- "):
            path = _strip_ab_prefix(_unquote_git_path(raw[4:]))
            if path and path != "/dev/null":
                current.old_path = path
            elif path == "/dev/null":
                current.status = "A"
            continue
        if raw.startswith("+++ "):
            path = _strip_ab_prefix(_unquote_git_path(raw[4:]))
            if path and path != "/dev/null":
                current.new_path = path
            elif path == "/dev/null":
                current.status = "D"
            continue
        match = _HUNK_RE.match(raw)
        if match:
            hunk_old = int(match.group(1))
            hunk_new = int(match.group(3))
            old_left = int(match.group(2)) if match.group(2) is not None else 1
            new_left = int(match.group(4)) if match.group(4) is not None else 1
            in_hunk = True
            continue
    close_hunk()
    if current is not None and len(files) < MAX_DIFF_FILES:
        files.append(current.freeze())
    return tuple(files)


def locate_finding(
    *,
    path: str,
    line: Optional[int] = None,
    start_line: Optional[int] = None,
    end_line: Optional[int] = None,
    diff_text: str = "",
    source_sha: str = "",
    merge_base_sha: str = "",
    diff_files: Optional[Sequence[DiffFile]] = None,
) -> FindingAnchor:
    """Map a finding onto verified hunk evidence.

    ``line`` is the live wire field; ``start_line`` / ``end_line`` are
    the canonical result fields. Neither a model URL nor an unverified
    line can produce an anchored location.
    """
    display = path if isinstance(path, str) else ""
    start, end = _normalize_range(line, start_line, end_line)
    if not _safe_repo_path(display):
        return FindingAnchor(
            path=display,
            start_line=start,
            end_line=end,
            side="",
            commit_sha="",
            anchored=False,
            reason=REASON_UNSAFE_PATH,
            display_path=display,
        )
    files = tuple(diff_files) if diff_files is not None else parse_unified_diff(diff_text)
    if not files:
        return FindingAnchor(
            path=display,
            start_line=start,
            end_line=end,
            side="",
            commit_sha="",
            anchored=False,
            reason=REASON_NO_DIFF,
            display_path=display,
        )
    matches = [
        item
        for item in files
        if display == item.new_path or display == item.old_path
    ]
    if not matches:
        return FindingAnchor(
            path=display,
            start_line=start,
            end_line=end,
            side="",
            commit_sha="",
            anchored=False,
            reason=REASON_PATH_NOT_IN_DIFF,
            display_path=display,
        )
    if len(matches) > 1:
        # Prefer the unique new-path match; otherwise fail closed.
        new_matches = [item for item in matches if display == item.new_path]
        if len(new_matches) == 1:
            matches = new_matches
        else:
            return FindingAnchor(
                path=display,
                start_line=start,
                end_line=end,
                side="",
                commit_sha="",
                anchored=False,
                reason=REASON_AMBIGUOUS,
                display_path=display,
            )
    item = matches[0]
    display_path = item.new_path if item.status != "D" else (item.old_path or item.new_path)
    if item.malformed:
        return FindingAnchor(
            path=display_path,
            start_line=start,
            end_line=end,
            side="",
            commit_sha="",
            anchored=False,
            reason=REASON_MALFORMED,
            display_path=display_path,
        )
    if item.binary:
        return FindingAnchor(
            path=display_path,
            start_line=start,
            end_line=end,
            side="",
            commit_sha="",
            anchored=False,
            reason=REASON_BINARY,
            display_path=display_path,
        )
    if start is None:
        # File-level finding: path is in the diff, but no line to pin.
        side, commit, blob_path = _file_side_commit(
            item, source_sha=source_sha, merge_base_sha=merge_base_sha
        )
        if not commit or not blob_path:
            return FindingAnchor(
                path=display_path,
                start_line=None,
                end_line=None,
                side="",
                commit_sha="",
                anchored=False,
                reason=REASON_NO_LINE,
                display_path=display_path,
            )
        return FindingAnchor(
            path=blob_path,
            start_line=None,
            end_line=None,
            side=side,
            commit_sha=commit,
            anchored=True,
            reason="",
            display_path=display_path,
        )
    new_ok = _range_covered(start, end, item.new_lines)
    old_ok = _range_covered(start, end, item.old_lines)
    # Live wire findings have no side field. Source-side contract:
    # interpret the finding line as the new/source file unless the
    # path is a verified deletion. Old-side anchors are used only for
    # that deletion. Modified-file old-only or conflicting side/text
    # matches stay unanchored.
    if item.status == "D":
        if not old_ok:
            return FindingAnchor(
                path=display_path,
                start_line=start,
                end_line=end,
                side="",
                commit_sha="",
                anchored=False,
                reason=REASON_OUT_OF_RANGE,
                display_path=display_path,
            )
        chosen = SIDE_OLD
    elif new_ok:
        # Source-side contract: a verified new-side line is the live
        # finding location even if the same number also appears on the
        # old side with different text.
        chosen = SIDE_NEW
    elif old_ok:
        return FindingAnchor(
            path=display_path,
            start_line=start,
            end_line=end,
            side="",
            commit_sha="",
            anchored=False,
            reason=REASON_AMBIGUOUS,
            display_path=display_path,
        )
    else:
        return FindingAnchor(
            path=display_path,
            start_line=start,
            end_line=end,
            side="",
            commit_sha="",
            anchored=False,
            reason=REASON_OUT_OF_RANGE,
            display_path=display_path,
        )
    if chosen == SIDE_NEW:
        commit = _full_sha(source_sha)
        blob_path = item.new_path
    else:
        commit = _full_sha(merge_base_sha)
        blob_path = item.old_path or item.new_path
    if not commit or not _safe_repo_path(blob_path):
        return FindingAnchor(
            path=display_path,
            start_line=start,
            end_line=end,
            side="",
            commit_sha="",
            anchored=False,
            reason=REASON_NO_DIFF,
            display_path=display_path,
        )
    return FindingAnchor(
        path=blob_path,
        start_line=start,
        end_line=end if end is not None else start,
        side=chosen,
        commit_sha=commit,
        anchored=True,
        reason="",
        display_path=display_path,
    )


def build_blob_url(
    *,
    base_url: str,
    project: str,
    anchor: FindingAnchor,
    diff_files: Optional[Sequence[DiffFile]] = None,
    allow_http: bool = False,
) -> Tuple[str, str]:
    """Return ``(url, reason)``. ``url`` is empty when linking is refused."""
    if not anchor.anchored:
        return "", anchor.reason or REASON_NO_DIFF
    trusted = _trusted_base(base_url, allow_http=allow_http)
    if not trusted:
        return "", REASON_UNTRUSTED_URL
    if not _safe_project_path(project):
        return "", REASON_UNSAFE_PATH
    if not _full_sha(anchor.commit_sha) or not _safe_repo_path(anchor.path):
        return "", REASON_UNSAFE_PATH
    segments = [trusted.rstrip("/")]
    for part in project.strip("/").split("/"):
        segments.append(quote(part, safe=""))
    segments.append("~files")
    segments.append(quote(anchor.commit_sha, safe=""))
    for part in anchor.path.split("/"):
        segments.append(quote(part, safe=""))
    url = "/".join(segments)
    if anchor.start_line is not None:
        position = _source_position(
            anchor, diff_files=diff_files if diff_files is not None else ()
        )
        if position:
            url = url + "?position=" + quote(position, safe="-.")
    if len(url) > MAX_URL_CHARS or _SAFE_URL_RE.fullmatch(url) is None:
        return "", REASON_UNTRUSTED_URL
    parsed = urlparse(url)
    base_parsed = urlparse(trusted)
    if parsed.scheme != base_parsed.scheme or parsed.netloc != base_parsed.netloc:
        return "", REASON_UNTRUSTED_URL
    if parsed.username or parsed.password:
        return "", REASON_UNTRUSTED_URL
    return url, ""


def navigation_reason_label(reason: str) -> str:
    """Traditional Chinese fallback reason for the summary location line."""
    labels = {
        REASON_NO_DIFF: "缺少可驗證的差異證據",
        REASON_PATH_NOT_IN_DIFF: "路徑不在本次差異中",
        REASON_BINARY: "二進位檔無法對應行號",
        REASON_NO_LINE: "未提供可驗證行號",
        REASON_OUT_OF_RANGE: "行號不在差異區塊中",
        REASON_AMBIGUOUS: "位置對應不明確",
        REASON_UNTRUSTED_URL: "未設定受信任的 OneDev 位址",
        REASON_UNSAFE_PATH: "路徑未通過安全檢查",
        REASON_LINK_CONTRACT: "連結格式尚未經實機驗證",
        REASON_MALFORMED: "差異區塊不完整或格式無效",
    }
    if not reason:
        return ""
    return labels.get(reason, "無法建立已驗證連結")


def _source_position(
    anchor: FindingAnchor, *, diff_files: Sequence[DiffFile]
) -> str:
    start = anchor.start_line
    end = anchor.end_line if anchor.end_line is not None else start
    if start is None or end is None:
        return ""
    start_col = 1
    end_col = 1
    text_map = {}  # type: Dict[int, str]
    for item in diff_files:
        if anchor.side == SIDE_NEW and (
            anchor.path == item.new_path or anchor.path == item.old_path
        ):
            text_map = dict(item.new_line_text)
            break
        if anchor.side == SIDE_OLD and (
            anchor.path == item.old_path or anchor.path == item.new_path
        ):
            text_map = dict(item.old_line_text)
            break
    start_text = text_map.get(start, "")
    end_text = text_map.get(end, "")
    if start_text:
        start_col = 1
    if end_text:
        end_col = max(1, len(end_text))
    # PlanarRange.toString() is 1-based row.column and default tabWidth 1
    # (OneDev 16.5.8 / commons PlanarRange). source- prefix from BlobRenderer.
    return "source-{0}.{1}-{2}.{3}-1".format(start, start_col, end, end_col)


def _normalize_range(
    line: Optional[int],
    start_line: Optional[int],
    end_line: Optional[int],
) -> Tuple[Optional[int], Optional[int]]:
    start = start_line if _positive_int(start_line) else None
    if start is None and _positive_int(line):
        start = line
    end = end_line if _positive_int(end_line) else start
    if start is not None and end is not None and end < start:
        return start, start
    return start, end


def _positive_int(value: object) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and value > 0


def _range_covered(start: int, end: int, lines: Sequence[int]) -> bool:
    present = set(lines)
    if start > end:
        return False
    for number in range(start, end + 1):
        if number not in present:
            return False
    return True


def _file_side_commit(
    item: DiffFile, *, source_sha: str, merge_base_sha: str
) -> Tuple[str, str, str]:
    if item.status == "D":
        return SIDE_OLD, _full_sha(merge_base_sha), item.old_path or item.new_path
    return SIDE_NEW, _full_sha(source_sha), item.new_path or item.old_path


def _full_sha(value: str) -> str:
    if isinstance(value, str) and _SHA_RE.fullmatch(value.lower()):
        return value.lower()
    return ""


def _safe_repo_path(path: str) -> bool:
    if not isinstance(path, str) or not path or len(path) > MAX_PATH_CHARS:
        return False
    if "\0" in path or path.startswith("/") or path.startswith("~"):
        return False
    if len(path) >= 2 and path[1] == ":" and path[0].isalpha():
        return False
    parts = path.split("/")
    if any(part in ("", ".", "..") for part in parts):
        return False
    return True


def _safe_project_path(project: str) -> bool:
    if not isinstance(project, str) or not project.strip() or len(project) > 256:
        return False
    text = project.strip().strip("/")
    if not text or "\0" in text or "\\" in text:
        return False
    parts = text.split("/")
    if any(part in ("", ".", "..") for part in parts):
        return False
    if any(any(ch.isspace() or ord(ch) < 32 for ch in part) for part in parts):
        return False
    return True


def _trusted_base(base_url: str, *, allow_http: bool) -> str:
    if not isinstance(base_url, str) or not base_url.strip():
        return ""
    text = base_url.strip()
    if any(ch.isspace() or ch == "\0" for ch in text):
        return ""
    try:
        parsed = validate_base_url(text, allow_http=allow_http)
    except ValueError:
        return ""
    if parsed.query or parsed.fragment:
        return ""
    # Drop userinfo already rejected; keep optional context path.
    cleaned = urlunparse(
        (parsed.scheme, parsed.netloc, parsed.path.rstrip("/"), "", "", "")
    )
    return cleaned.rstrip("/")


def _parse_diff_git_paths(rest: str) -> Tuple[str, str]:
    rest = rest.strip()
    if rest.startswith('"'):
        first, remainder = _split_quoted(rest)
        second = remainder.strip()
        if second.startswith('"'):
            second, _unused = _split_quoted(second)
        return _strip_ab_prefix(_unquote_git_path(first)), _strip_ab_prefix(
            _unquote_git_path(second)
        )
    # Unquoted: "a/path b/path". Paths may contain spaces; split on " b/"
    # from the right when the left starts with "a/".
    if rest.startswith("a/") and " b/" in rest:
        left, right = rest.rsplit(" b/", 1)
        return left[2:], right
    parts = rest.split(" ")
    if len(parts) >= 2:
        return _strip_ab_prefix(parts[0]), _strip_ab_prefix(parts[-1])
    return "", ""


def _split_quoted(text: str) -> Tuple[str, str]:
    if not text.startswith('"'):
        return text, ""
    i = 1
    escaped = False
    while i < len(text):
        ch = text[i]
        if escaped:
            escaped = False
        elif ch == "\\":
            escaped = True
        elif ch == '"':
            return text[: i + 1], text[i + 1 :]
        i += 1
    return text, ""


def _unquote_git_path(value: str) -> str:
    text = value.strip()
    if len(text) >= 2 and text[0] == '"' and text[-1] == '"':
        inner = text[1:-1]
        out = []  # type: List[str]
        i = 0
        while i < len(inner):
            ch = inner[i]
            if ch != "\\" or i + 1 >= len(inner):
                out.append(ch)
                i += 1
                continue
            nxt = inner[i + 1]
            mapping = {
                "n": "\n",
                "t": "\t",
                "r": "\r",
                '"': '"',
                "\\": "\\",
            }
            if nxt in mapping:
                out.append(mapping[nxt])
                i += 2
                continue
            if nxt.isdigit() and i + 3 < len(inner) and inner[i + 2].isdigit() and inner[i + 3].isdigit():
                out.append(chr(int(inner[i + 1 : i + 4], 8)))
                i += 4
                continue
            out.append(nxt)
            i += 2
        try:
            return "".join(out).encode("latin1").decode("utf-8")
        except (UnicodeDecodeError, UnicodeEncodeError):
            return "".join(out)
    return text


def _strip_ab_prefix(path: str) -> str:
    if path.startswith("a/") or path.startswith("b/"):
        return path[2:]
    return path


class _FileBuilder(object):
    def __init__(self, old_path: str, new_path: str) -> None:
        self.old_path = old_path
        self.new_path = new_path
        self.status = "M"
        self.binary = False
        self.malformed = False
        self._new_lines = []  # type: List[int]
        self._old_lines = []  # type: List[int]
        self._new_text = {}  # type: Dict[int, str]
        self._old_text = {}  # type: Dict[int, str]

    def add_context(self, old_line: int, new_line: int, text: str) -> None:
        self.add_old(old_line, text)
        self.add_new(new_line, text)

    def add_old(self, line: int, text: str) -> None:
        if line > 0:
            self._old_lines.append(line)
            self._old_text[line] = text

    def add_new(self, line: int, text: str) -> None:
        if line > 0:
            self._new_lines.append(line)
            self._new_text[line] = text

    def freeze(self) -> DiffFile:
        status = self.status
        if status == "M":
            if self.old_path and self.new_path and self.old_path != self.new_path:
                status = "R"
        return DiffFile(
            old_path=self.old_path,
            new_path=self.new_path,
            status=status,
            binary=self.binary,
            new_lines=tuple(self._new_lines),
            old_lines=tuple(self._old_lines),
            new_line_text=tuple(sorted(self._new_text.items())),
            old_line_text=tuple(sorted(self._old_text.items())),
            malformed=self.malformed,
        )


__all__ = [
    "DiffFile",
    "FindingAnchor",
    "REASON_AMBIGUOUS",
    "REASON_BINARY",
    "REASON_LINK_CONTRACT",
    "REASON_MALFORMED",
    "REASON_NO_DIFF",
    "REASON_NO_LINE",
    "REASON_OUT_OF_RANGE",
    "REASON_PATH_NOT_IN_DIFF",
    "REASON_UNSAFE_PATH",
    "REASON_UNTRUSTED_URL",
    "SIDE_NEW",
    "SIDE_OLD",
    "build_blob_url",
    "locate_finding",
    "navigation_reason_label",
    "parse_unified_diff",
]
