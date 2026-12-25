"""Immutable read-only source context for one verified PR (#86).

This is the Phase A source-track prerequisite for V0.3.0.  It is a
minimal adapter over the existing verified PR repository
(:class:`oar.clients.git.GitRepository`) and the captured immutable
:class:`oar.clients.git.CommitIdentity`.  It deliberately provides no
checkout, no fetch, no arbitrary refs, no remote URLs, no filesystem
reads, no shell and no writes: a caller may ask only for the explicit
``old`` side (the captured merge-base commit) or the explicit ``new``
side (the captured source commit), plus a repository-relative path and
an optional 1-based line range.

Later stages (#87 bounded source tools, #88 source-aware review) build
on the shared result/evidence contract defined here:

- ``complete``   -- every requested existing line was returned;
- ``absent``     -- the path (or requested line range) is not present
  at the approved commit;
- ``denied``     -- a bounded, sanitized refusal (invalid side/path/
  line range, symlink/gitlink/non-regular entry, binary or unsupported
  encoding, oversized file, malformed object, timeout, Git failure);
- ``truncated``  -- the file was readable but the result line/byte cap
  cut the returned slice at a line boundary.

Returned content carries a :class:`SourceEvidenceIdentity` (side, full
commit SHA, path, returned line range, SHA-256 content digest) so
evidence can be cited and re-verified without trusting model text.

All Git subprocesses go through the existing trusted Git client
internals (argv-only, scrubbed environment, hooks disabled,
``GIT_NO_REPLACE_OBJECTS``/``GIT_NO_LAZY_FETCH``, bounded stdout/
stderr, whole-command deadline).  This adapter never starts a network
operation, so the #74 TLS policy is neither needed nor bypassed: the
repository and its objects were verified by the existing clone/fetch
path before this context is constructed.  Error messages are fixed
sanitized strings; raw stderr, internal repository paths and
credentials never appear in results.
"""

import hashlib
import math
import time
from typing import Any, Dict, List, Optional, Tuple

from oar.clients.git import (
    CommitIdentity,
    GitError,
    GitRepository,
    is_full_sha,
    validate_repo_relative_path,
)
from oar.compat import dataclass, field

# Explicit sides: the only revisions a caller may name.  Refs, short
# SHAs, HEAD, branch names and arbitrary commit ids are not sides.
SOURCE_SIDE_OLD = "old"  # captured merge-base commit
SOURCE_SIDE_NEW = "new"  # captured source (PR head) commit
SOURCE_SIDES = (SOURCE_SIDE_OLD, SOURCE_SIDE_NEW)

STATUS_COMPLETE = "complete"
STATUS_ABSENT = "absent"
STATUS_DENIED = "denied"
STATUS_TRUNCATED = "truncated"
SOURCE_STATUSES = (
    STATUS_COMPLETE,
    STATUS_ABSENT,
    STATUS_DENIED,
    STATUS_TRUNCATED,
)

# Bounded denial reason codes (stable strings for later tools).
REASON_INVALID_SIDE = "invalid_side"
REASON_INVALID_PATH = "invalid_path"
REASON_INVALID_LINE_RANGE = "invalid_line_range"
REASON_PATH_ABSENT = "path_absent"
REASON_LINE_RANGE_ABSENT = "line_range_absent"
REASON_SYMLINK = "symlink"
REASON_GITLINK = "gitlink"
REASON_NON_REGULAR = "non_regular"
REASON_BINARY = "binary"
REASON_UNSUPPORTED_ENCODING = "unsupported_encoding"
REASON_OVERSIZED_FILE = "oversized_file"
REASON_RESULT_BUDGET = "result_budget"
REASON_MALFORMED_OBJECT = "malformed_object"
REASON_TIMEOUT = "timeout"
REASON_GIT_FAILURE = "git_failure"
REASON_IDENTITY_MISMATCH = "identity_mismatch"
REASON_INVALID_IDENTITY = "invalid_identity"
REASON_INVALID_LIMITS = "invalid_limits"
REASON_INVALID_QUERY = "invalid_query"
REASON_INVALID_PAGINATION = "invalid_pagination"
REASON_OUTPUT_BUDGET = "output_budget"
REASON_SCAN_BUDGET = "scan_budget"
REASON_ENTRY_BUDGET = "entry_budget"

DEFAULT_MAX_FILE_BYTES = 2 * 1024 * 1024
DEFAULT_MAX_RESULT_BYTES = 128 * 1024
DEFAULT_MAX_LINES = 2000
DEFAULT_MAX_PATH_CHARS = 1024
DEFAULT_DEADLINE_S = 30.0

# Hard caps: trusted configuration may tighten limits, and may raise
# them only within these bounds, so a misconfiguration cannot turn the
# adapter into an unbounded reader.
HARD_MAX_FILE_BYTES = 16 * 1024 * 1024
HARD_MAX_RESULT_BYTES = 1024 * 1024
HARD_MAX_LINES = 10000
HARD_MAX_PATH_CHARS = 4096
HARD_MAX_DEADLINE_S = 300.0
HARD_MAX_ENTRIES = 20000
HARD_MAX_MATCHES = 500
HARD_MAX_OFFSET = 100000
HARD_MAX_QUERY_CHARS = 1024
HARD_MAX_BYTES_SCANNED = 64 * 1024 * 1024
HARD_MAX_EXCERPT_CHARS = 1000
HARD_MAX_TREE_BYTES = 8 * 1024 * 1024

# Search match loop: check the overall deadline at least this often
# (in occurrences on one line), so a single very long line with many
# matches cannot run past the deadline until the line or page ends.
_SEARCH_DEADLINE_CHECK_EVERY = 64

_REGULAR_MODES = frozenset({"100644", "100664", "100755"})
_TREE_MODE = "040000"
_SYMLINK_MODE = "120000"
_GITLINK_MODE = "160000"

# Fixed sanitized messages: never interpolate supplied paths, stderr,
# repository locations or credentials into a result.
_MESSAGES = {
    REASON_INVALID_SIDE: "side must be exactly 'old' or 'new'",
    REASON_INVALID_PATH: "path is not an allowed repository-relative path",
    REASON_INVALID_LINE_RANGE: "line range is invalid",
    REASON_PATH_ABSENT: "path is absent at the approved commit",
    REASON_LINE_RANGE_ABSENT: "requested lines are absent at the approved commit",
    REASON_SYMLINK: "symlink paths are not readable as source",
    REASON_GITLINK: "gitlink/submodule paths are not readable as source",
    REASON_NON_REGULAR: "path is not a regular file at the approved commit",
    REASON_BINARY: "binary files are not readable as source text",
    REASON_UNSUPPORTED_ENCODING: "file encoding is not supported (UTF-8 only)",
    REASON_OVERSIZED_FILE: "file exceeds the configured source size limit",
    REASON_RESULT_BUDGET: "result exceeds the configured line/byte limit",
    REASON_MALFORMED_OBJECT: "git object metadata is malformed",
    REASON_TIMEOUT: "source read exceeded its deadline",
    REASON_GIT_FAILURE: "git source read failed",
    REASON_IDENTITY_MISMATCH: "captured commit identity does not match repository",
    REASON_INVALID_IDENTITY: "captured commit identity is invalid",
    REASON_INVALID_LIMITS: "source limits are invalid",
    REASON_INVALID_QUERY: "search query is invalid",
    REASON_INVALID_PAGINATION: "pagination arguments are invalid",
    REASON_OUTPUT_BUDGET: "serialized result exceeds the output limit",
    REASON_SCAN_BUDGET: "search scan budget was exhausted",
    REASON_ENTRY_BUDGET: "tree entry budget was exhausted",
}


class SourceContextError(Exception):
    """Trusted-configuration failure while building a source context.

    Request-level problems (model-supplied side/path/line range and
    per-file denials) are returned as ``denied`` results instead; this
    exception is only for an unusable repository/identity/limits
    combination that trusted code must fix.  ``reason_code`` is one of
    the stable ``REASON_*`` strings and the message is sanitized.
    """

    def __init__(self, reason_code):
        # type: (str) -> None
        self.reason_code = reason_code
        super(SourceContextError, self).__init__(
            _MESSAGES.get(reason_code, "source context error")
        )


@dataclass(frozen=True)
class SourceLimits(object):
    """Bounded read limits (trusted configuration only)."""

    max_file_bytes: int = DEFAULT_MAX_FILE_BYTES
    max_result_bytes: int = DEFAULT_MAX_RESULT_BYTES
    max_lines: int = DEFAULT_MAX_LINES
    max_path_chars: int = DEFAULT_MAX_PATH_CHARS
    deadline_s: float = DEFAULT_DEADLINE_S

    def __post_init__(self):
        # type: () -> None
        int_limits = (
            ("max_file_bytes", self.max_file_bytes, HARD_MAX_FILE_BYTES),
            ("max_result_bytes", self.max_result_bytes, HARD_MAX_RESULT_BYTES),
            ("max_lines", self.max_lines, HARD_MAX_LINES),
            ("max_path_chars", self.max_path_chars, HARD_MAX_PATH_CHARS),
        )
        for _name, value, hard_cap in int_limits:
            if (
                not isinstance(value, int)
                or isinstance(value, bool)
                or value <= 0
                or value > hard_cap
            ):
                raise SourceContextError(REASON_INVALID_LIMITS)
        if (
            not isinstance(self.deadline_s, (int, float))
            or isinstance(self.deadline_s, bool)
            or not math.isfinite(float(self.deadline_s))
            or float(self.deadline_s) <= 0
            or float(self.deadline_s) > HARD_MAX_DEADLINE_S
        ):
            raise SourceContextError(REASON_INVALID_LIMITS)


@dataclass(frozen=True)
class SourceEvidenceIdentity(object):
    """Shared identity for one returned source slice (#86/#87/#88).

    ``start_line``/``end_line`` are the 1-based inclusive lines actually
    returned, or ``None`` when no lines were returned (empty file).
    ``content_digest`` is ``sha256:<hex>`` over the exact returned
    text encoded as UTF-8, so a citation can be re-verified against
    the same immutable commit without trusting the quoting caller.
    """

    side: str = ""
    commit_sha: str = ""
    path: str = ""
    start_line: Optional[int] = None
    end_line: Optional[int] = None
    content_digest: str = ""

    def to_dict(self):
        # type: () -> Dict[str, Any]
        return {
            "side": self.side,
            "commit_sha": self.commit_sha,
            "path": self.path,
            "start_line": self.start_line,
            "end_line": self.end_line,
            "content_digest": self.content_digest,
        }

    # Diagnostics-safe alias: identity fields are allowlisted.
    def public_dict(self):
        # type: () -> Dict[str, Any]
        return self.to_dict()


@dataclass(frozen=True)
class SourceReadResult(object):
    """One bounded source read outcome.

    ``text`` is a string for ``complete``/``truncated`` and ``None``
    for ``absent``/``denied``.  ``path``/``side``/``commit_sha`` echo
    only validated values; an invalid side or path is reported as
    ``None`` rather than echoing unbounded or control-bearing input.
    ``file_digest`` (when the whole file was read) binds the slice to
    the exact blob at the approved commit.
    """

    status: str = ""
    side: Optional[str] = None
    commit_sha: Optional[str] = None
    path: Optional[str] = None
    text: Optional[str] = None
    identity: Optional[SourceEvidenceIdentity] = None
    reason_code: Optional[str] = None
    message: str = ""
    total_lines: Optional[int] = None
    file_bytes: Optional[int] = None
    file_digest: Optional[str] = None

    @property
    def complete(self):
        # type: () -> bool
        return self.status == STATUS_COMPLETE

    @property
    def truncated(self):
        # type: () -> bool
        return self.status == STATUS_TRUNCATED

    def to_dict(self, include_text=False):
        # type: (bool) -> Dict[str, Any]
        """Sanitized mapping; raw source only on explicit request."""
        out = {
            "status": self.status,
            "side": self.side,
            "commit_sha": self.commit_sha,
            "path": self.path,
            "reason_code": self.reason_code,
            "message": self.message,
            "total_lines": self.total_lines,
            "file_bytes": self.file_bytes,
            "file_digest": self.file_digest,
            "identity": self.identity.to_dict() if self.identity else None,
            "text_bytes": (
                len(self.text.encode("utf-8")) if self.text is not None else None
            ),
            "truncated": self.truncated,
        }
        if include_text:
            out["text"] = self.text
        return out

    def public_dict(self):
        # type: () -> Dict[str, Any]
        return self.to_dict(include_text=False)



@dataclass(frozen=True)
class SourceTreeEntry(object):
    """One immutable tree entry from a bounded enumeration (#87).

    ``kind`` is ``file``/``symlink``/``gitlink``/``directory``/``other``.
    ``readable`` is entry-level only: a readable regular file may still
    be denied as binary/unsupported-encoding when its content is read.
    ``path`` is ``None`` only for a non-UTF-8 tree path, which cannot
    be cited or read through the validated path contract.
    """

    path: Optional[str] = None
    kind: str = "other"
    mode: str = ""
    object_id: str = ""
    size_bytes: Optional[int] = None
    readable: bool = False
    reason_code: Optional[str] = None

    def to_dict(self):
        # type: () -> Dict[str, Any]
        return {
            "path": self.path,
            "kind": self.kind,
            "mode": self.mode,
            "object_id": self.object_id,
            "size_bytes": self.size_bytes,
            "readable": self.readable,
            "reason_code": self.reason_code,
        }


@dataclass(frozen=True)
class SourceListResult(object):
    """Bounded tree enumeration in deterministic tree order (#87).

    ``truncated`` means more entries exist beyond the returned window
    (entry or stdout budget); a truncated enumeration is never a
    complete listing.  ``total_entries`` is known only when the whole
    scope was enumerated.
    """

    status: str = ""
    side: Optional[str] = None
    commit_sha: Optional[str] = None
    prefix: Optional[str] = None
    entries: Tuple[SourceTreeEntry, ...] = ()
    truncated: bool = False
    reason_code: Optional[str] = None
    message: str = ""
    total_entries: Optional[int] = None

    def to_dict(self):
        # type: () -> Dict[str, Any]
        return {
            "status": self.status,
            "side": self.side,
            "commit_sha": self.commit_sha,
            "prefix": self.prefix,
            "entries": [entry.to_dict() for entry in self.entries],
            "truncated": self.truncated,
            "reason_code": self.reason_code,
            "message": self.message,
            "total_entries": self.total_entries,
        }

    def public_dict(self):
        # type: () -> Dict[str, Any]
        return self.to_dict()


@dataclass(frozen=True)
class SourceSearchMatch(object):
    """One literal occurrence; identity digests the exact full line."""

    path: str = ""
    line: int = 0
    column: int = 0
    excerpt: str = ""
    excerpt_start_column: int = 1
    excerpt_truncated: bool = False
    line_chars: int = 0
    identity: Optional[SourceEvidenceIdentity] = None

    def to_dict(self):
        # type: () -> Dict[str, Any]
        return {
            "path": self.path,
            "line": self.line,
            "column": self.column,
            "excerpt": self.excerpt,
            "excerpt_start_column": self.excerpt_start_column,
            "excerpt_truncated": self.excerpt_truncated,
            "line_chars": self.line_chars,
            "identity": self.identity.to_dict() if self.identity else None,
        }


@dataclass(frozen=True)
class SourceSearchResult(object):
    """Bounded literal search outcome (#87).

    ``scan_complete`` means every in-scope entry was examined within
    the entry/byte/deadline budgets.  ``exhaustive`` additionally
    requires that no file was omitted (binary, oversized, non-regular,
    unsupported encoding, malformed) and no match cap stopped the
    scan; anything else must not be treated as exhaustive search.

    ``files_attempted`` counts blobs whose read was actually attempted
    and ``bytes_scanned`` reserves each attempted blob's full size
    against the scan byte budget before reading it, including blobs
    then denied as binary/unsupported-encoding/malformed (or cut by
    timeout/Git failure): decode-denied I/O is never free.
    ``files_scanned`` counts only blobs successfully decoded as text.
    """

    status: str = ""
    side: Optional[str] = None
    commit_sha: Optional[str] = None
    scope: Optional[str] = None
    matches: Tuple[SourceSearchMatch, ...] = ()
    has_more: bool = False
    scan_complete: bool = False
    exhaustive: bool = False
    reason_code: Optional[str] = None
    message: str = ""
    entries_examined: int = 0
    files_attempted: int = 0
    files_scanned: int = 0
    bytes_scanned: int = 0
    files_omitted: int = 0
    omitted_by_reason: Dict[str, int] = field(default_factory=dict)
    matches_seen: int = 0

    @property
    def truncated(self):
        # type: () -> bool
        return self.status == STATUS_TRUNCATED

    def to_dict(self):
        # type: () -> Dict[str, Any]
        return {
            "status": self.status,
            "side": self.side,
            "commit_sha": self.commit_sha,
            "scope": self.scope,
            "matches": [match.to_dict() for match in self.matches],
            "has_more": self.has_more,
            "scan_complete": self.scan_complete,
            "exhaustive": self.exhaustive,
            "truncated": self.truncated,
            "reason_code": self.reason_code,
            "message": self.message,
            "entries_examined": self.entries_examined,
            "files_attempted": self.files_attempted,
            "files_scanned": self.files_scanned,
            "bytes_scanned": self.bytes_scanned,
            "files_omitted": self.files_omitted,
            "omitted_by_reason": dict(self.omitted_by_reason),
            "matches_seen": self.matches_seen,
        }

    def public_dict(self):
        # type: () -> Dict[str, Any]
        out = self.to_dict()
        out["matches"] = [
            {
                "path": match.path,
                "line": match.line,
                "column": match.column,
                "identity": match.identity.to_dict() if match.identity else None,
            }
            for match in self.matches
        ]
        return out


def _digest(data):
    # type: (bytes) -> str
    return "sha256:" + hashlib.sha256(data).hexdigest()


def validate_source_path(path, max_path_chars=DEFAULT_MAX_PATH_CHARS):
    # type: (object, int) -> str
    """Validate a model/caller-supplied repository-relative path.

    Stricter than the generic Git path check: option-injection and
    pathspec-magic prefixes, backslashes (ambiguous traversal),
    control characters, ``.git`` segments and over-long paths are all
    denied without rewriting the supplied string.  Glob characters are
    safe because the Git client always uses a literal pathspec.
    Raises :class:`SourceContextError` with ``invalid_path``.
    """
    if not isinstance(path, str) or not path:
        raise SourceContextError(REASON_INVALID_PATH)
    if len(path) > max_path_chars:
        raise SourceContextError(REASON_INVALID_PATH)
    try:
        path.encode("utf-8")
    except UnicodeEncodeError:
        raise SourceContextError(REASON_INVALID_PATH)
    for ch in path:
        code = ord(ch)
        if code < 32 or code == 127:
            raise SourceContextError(REASON_INVALID_PATH)
    if "\\" in path or path.startswith(":"):
        raise SourceContextError(REASON_INVALID_PATH)
    try:
        validate_repo_relative_path(path)
    except GitError:
        raise SourceContextError(REASON_INVALID_PATH)
    for segment in path.split("/"):
        if (
            segment.startswith("-")
            or segment.startswith(":")
            or segment.lower() == ".git"
        ):
            raise SourceContextError(REASON_INVALID_PATH)
    return path


def _valid_line_bound(value):
    # type: (object) -> bool
    return value is None or (
        isinstance(value, int) and not isinstance(value, bool) and value >= 1
    )



def validate_search_query(query, max_query_chars=HARD_MAX_QUERY_CHARS):
    # type: (object, int) -> str
    """Validate a literal search query (never a regex or command)."""
    if not isinstance(query, str) or not query:
        raise SourceContextError(REASON_INVALID_QUERY)
    if len(query) > max_query_chars:
        raise SourceContextError(REASON_INVALID_QUERY)
    try:
        query.encode("utf-8")
    except UnicodeEncodeError:
        raise SourceContextError(REASON_INVALID_QUERY)
    for ch in query:
        code = ord(ch)
        if (code < 32 and ch != "\t") or code == 127:
            raise SourceContextError(REASON_INVALID_QUERY)
    return query


def _bounded_int(value, minimum, maximum):
    # type: (object, int, int) -> bool
    return (
        isinstance(value, int)
        and not isinstance(value, bool)
        and minimum <= value <= maximum
    )


class ImmutableSourceContext(object):
    """Read-only source access bound to one verified PR identity.

    Construction verifies, against the supplied repository only, that
    the captured source/target/merge-base ids are full object ids of
    existing commits and that the captured merge-base really is the
    unique merge-base of the captured target and source.  A context
    therefore cannot be pointed at an arbitrary revision, another
    project, a ref, or the working tree after construction; ``old``
    always means the captured merge-base and ``new`` always means the
    captured source commit.
    """

    def __init__(self, repository, identity, limits=None):
        # type: (GitRepository, CommitIdentity, Optional[SourceLimits]) -> None
        if not isinstance(repository, GitRepository):
            raise SourceContextError(REASON_INVALID_IDENTITY)
        if not isinstance(identity, CommitIdentity):
            raise SourceContextError(REASON_INVALID_IDENTITY)
        if limits is None:
            limits = SourceLimits()
        if not isinstance(limits, SourceLimits):
            raise SourceContextError(REASON_INVALID_LIMITS)
        self._repository = repository
        self._limits = limits
        shas = {}
        for name, value in (
            ("source", identity.source_sha),
            ("target", identity.target_sha),
            ("merge_base", identity.merge_base_sha),
        ):
            if not isinstance(value, str) or not is_full_sha(value.strip()):
                raise SourceContextError(REASON_INVALID_IDENTITY)
            shas[name] = value.strip().lower()
        # Same object-id length for all three (no mixed SHA-1/SHA-256).
        if len({len(v) for v in shas.values()}) != 1:
            raise SourceContextError(REASON_INVALID_IDENTITY)
        self._identity = CommitIdentity(
            source_sha=shas["source"],
            target_sha=shas["target"],
            merge_base_sha=shas["merge_base"],
        )
        deadline = time.monotonic() + float(limits.deadline_s)
        try:
            for sha in (shas["source"], shas["target"], shas["merge_base"]):
                resolved = self._resolve_commit(sha, deadline)
                if resolved != sha:
                    raise SourceContextError(REASON_IDENTITY_MISMATCH)
            base = self._merge_base(shas["target"], shas["source"], deadline)
        except SourceContextError:
            raise
        except GitError as exc:
            raise SourceContextError(self._reason_for_git_error(exc))
        if base != shas["merge_base"]:
            raise SourceContextError(REASON_IDENTITY_MISMATCH)

    @property
    def identity(self):
        # type: () -> CommitIdentity
        return self._identity

    @property
    def limits(self):
        # type: () -> SourceLimits
        return self._limits

    @property
    def old_sha(self):
        # type: () -> str
        return self._identity.merge_base_sha

    @property
    def new_sha(self):
        # type: () -> str
        return self._identity.source_sha

    def read(self, side, path, start_line=None, end_line=None):
        # type: (object, object, object, object) -> SourceReadResult
        """Read one bounded slice from the ``old`` or ``new`` side.

        Never raises for request-level or per-file problems; those are
        ``absent``/``denied``/``truncated`` results with a stable
        reason code and a sanitized message.
        """
        if side not in SOURCE_SIDES:
            return self._result(STATUS_DENIED, None, None, None,
                                REASON_INVALID_SIDE)
        commit_sha = self.old_sha if side == SOURCE_SIDE_OLD else self.new_sha
        try:
            rel = validate_source_path(path, self._limits.max_path_chars)
        except SourceContextError:
            return self._result(STATUS_DENIED, side, commit_sha, None,
                                REASON_INVALID_PATH)
        if (
            not _valid_line_bound(start_line)
            or not _valid_line_bound(end_line)
            or (
                start_line is not None
                and end_line is not None
                and end_line < start_line
            )
        ):
            return self._result(STATUS_DENIED, side, commit_sha, rel,
                                REASON_INVALID_LINE_RANGE)
        deadline = time.monotonic() + float(self._limits.deadline_s)
        try:
            return self._read_at(
                side, commit_sha, rel, start_line, end_line, deadline
            )
        except _Denied as denied:
            return self._result(
                STATUS_DENIED, side, commit_sha, rel, denied.reason_code,
                file_bytes=denied.file_bytes,
            )
        except GitError as exc:
            return self._result(
                STATUS_DENIED, side, commit_sha, rel,
                self._reason_for_git_error(exc),
            )


    def list_entries(self, side, prefix=None, max_entries=5000):
        # type: (object, object, object) -> SourceListResult
        """Enumerate at most ``max_entries`` entries in tree order.

        ``prefix`` is an optional safe repository-relative tree prefix
        or one exact file; omitted means the whole tree.  Symlink,
        gitlink and other non-regular entries are listed explicitly
        with ``readable=False``; they are never traversed or read.
        """
        if side not in SOURCE_SIDES:
            return self._list_result(
                STATUS_DENIED, None, None, None, REASON_INVALID_SIDE
            )
        commit_sha = self.old_sha if side == SOURCE_SIDE_OLD else self.new_sha
        if not _bounded_int(max_entries, 1, HARD_MAX_ENTRIES):
            return self._list_result(
                STATUS_DENIED, side, commit_sha, None, REASON_INVALID_LIMITS
            )
        rel, error = self._validate_scope(prefix)
        if error is not None:
            return self._list_result(
                STATUS_DENIED, side, commit_sha, None, error
            )
        deadline = time.monotonic() + float(self._limits.deadline_s)
        try:
            absent = self._scope_absent(commit_sha, rel, deadline)
            if absent:
                return self._list_result(
                    STATUS_ABSENT, side, commit_sha, rel, REASON_PATH_ABSENT
                )
            entries, enum_truncated = self._enumerate(
                commit_sha, rel, max_entries, deadline
            )
        except _Denied as denied:
            return self._list_result(
                STATUS_DENIED, side, commit_sha, rel, denied.reason_code
            )
        except GitError as exc:
            return self._list_result(
                STATUS_DENIED, side, commit_sha, rel,
                self._reason_for_git_error(exc),
            )
        if enum_truncated:
            return self._list_result(
                STATUS_TRUNCATED, side, commit_sha, rel,
                REASON_ENTRY_BUDGET, entries=tuple(entries),
                truncated=True, total_entries=None,
            )
        return self._list_result(
            STATUS_COMPLETE, side, commit_sha, rel, None,
            entries=tuple(entries), truncated=False,
            total_entries=len(entries),
        )

    def search(self, side, query, prefix=None, offset=0, max_matches=100,
               max_entries=5000, max_bytes_scanned=16 * 1024 * 1024,
               max_excerpt_chars=200):
        # type: (...) -> SourceSearchResult
        """Literal, case-sensitive, per-line substring search (#87).

        Matches are returned in deterministic tree order, then line,
        then column; ``offset``/``max_matches`` page over occurrences.
        No regex, glob, shell, index or parser is involved.  Binary,
        oversized, non-regular and unsupported-encoding files are
        counted as omitted by reason, never silently skipped, and any
        budget stop makes the result truncated and non-exhaustive.
        Each attempted blob's size is reserved against
        ``max_bytes_scanned`` before it is read, so binary or
        unsupported-encoding blobs consume the budget they cost.
        The evidence digest of a line is computed once per line, not
        per match, and the match loop checks the overall deadline
        periodically (including when the page fills), so one long
        line with many matches cannot bypass the deadline; a timeout
        is reported as truncated/timeout with the partial matches
        already collected, never as result_budget.
        """
        if side not in SOURCE_SIDES:
            return self._search_result(
                STATUS_DENIED, None, None, None, REASON_INVALID_SIDE
            )
        commit_sha = self.old_sha if side == SOURCE_SIDE_OLD else self.new_sha
        try:
            literal = validate_search_query(query)
        except SourceContextError:
            return self._search_result(
                STATUS_DENIED, side, commit_sha, None, REASON_INVALID_QUERY
            )
        if (
            not _bounded_int(offset, 0, HARD_MAX_OFFSET)
            or not _bounded_int(max_matches, 1, HARD_MAX_MATCHES)
        ):
            return self._search_result(
                STATUS_DENIED, side, commit_sha, None,
                REASON_INVALID_PAGINATION,
            )
        if (
            not _bounded_int(max_entries, 1, HARD_MAX_ENTRIES)
            or not _bounded_int(max_bytes_scanned, 1, HARD_MAX_BYTES_SCANNED)
            or not _bounded_int(max_excerpt_chars, 16, HARD_MAX_EXCERPT_CHARS)
        ):
            return self._search_result(
                STATUS_DENIED, side, commit_sha, None, REASON_INVALID_LIMITS
            )
        rel, error = self._validate_scope(prefix)
        if error is not None:
            return self._search_result(
                STATUS_DENIED, side, commit_sha, None, error
            )
        deadline = time.monotonic() + float(self._limits.deadline_s)
        matches = []  # type: List[SourceSearchMatch]
        omitted = {}  # type: Dict[str, int]
        entries_examined = 0
        files_attempted = 0
        files_scanned = 0
        bytes_scanned = 0
        matches_seen = 0
        has_more = False
        scan_complete = False
        stop_reason = None  # type: Optional[str]
        git_failed = False
        try:
            if self._scope_absent(commit_sha, rel, deadline):
                return self._search_result(
                    STATUS_ABSENT, side, commit_sha, rel, REASON_PATH_ABSENT
                )
            entries, enum_truncated = self._enumerate(
                commit_sha, rel, max_entries, deadline
            )
        except _Denied as denied:
            return self._search_result(
                STATUS_DENIED, side, commit_sha, rel, denied.reason_code
            )
        except GitError as exc:
            return self._search_result(
                STATUS_DENIED, side, commit_sha, rel,
                self._reason_for_git_error(exc),
            )
        effective_max = min(
            self._limits.max_file_bytes,
            self._repository.config.max_blob_bytes,
        )
        for entry in entries:
            if has_more or stop_reason is not None or git_failed:
                break
            entries_examined += 1
            if time.monotonic() > deadline:
                stop_reason = REASON_TIMEOUT
                break
            if entry.path is None or not entry.readable:
                reason = entry.reason_code or REASON_NON_REGULAR
                omitted[reason] = omitted.get(reason, 0) + 1
                continue
            size = entry.size_bytes or 0
            if size > effective_max:
                omitted[REASON_OVERSIZED_FILE] = (
                    omitted.get(REASON_OVERSIZED_FILE, 0) + 1
                )
                continue
            if bytes_scanned + size > max_bytes_scanned:
                stop_reason = REASON_SCAN_BUDGET
                break
            # Reserve the full blob size before reading: a blob denied
            # at decode time (binary/unsupported encoding) was still
            # read, so it must consume the scan byte budget.
            files_attempted += 1
            bytes_scanned += size
            try:
                text = self._read_entry_text(entry, size, deadline)
            except _Denied as denied:
                if denied.reason_code == REASON_TIMEOUT:
                    stop_reason = REASON_TIMEOUT
                    break
                omitted[denied.reason_code] = (
                    omitted.get(denied.reason_code, 0) + 1
                )
                continue
            except GitError as exc:
                reason = self._reason_for_git_error(exc)
                if reason == REASON_TIMEOUT:
                    stop_reason = REASON_TIMEOUT
                else:
                    git_failed = True
                    stop_reason = reason
                break
            files_scanned += 1
            for line_no, line in enumerate(_split_lines(text), 1):
                start = 0
                # Evidence identity for this line, computed lazily on
                # the first returned match and reused for every other
                # match on the line: re-encoding/hashing (or copying)
                # a near-maximum-size line per match would multiply
                # the work by the match count.
                content_len = (
                    len(line) - 1 if line.endswith("\n") else len(line)
                )
                line_digest = None
                occurrences = 0
                while True:
                    index = line.find(literal, start)
                    if index < 0:
                        break
                    occurrences += 1
                    matches_seen += 1
                    digest_computed = False
                    if matches_seen > offset:
                        if len(matches) < max_matches:
                            if line_digest is None:
                                if time.monotonic() > deadline:
                                    stop_reason = REASON_TIMEOUT
                                    break
                                line_digest = _digest(
                                    line.encode("utf-8")
                                )
                                digest_computed = True
                            matches.append(self._match(
                                side, commit_sha, entry.path, line_no,
                                index, line, content_len, line_digest,
                                max_excerpt_chars,
                            ))
                        else:
                            # Page full: still check the deadline, so
                            # an overrun is timeout, not result_budget.
                            has_more = True
                            stop_reason = (
                                REASON_TIMEOUT
                                if time.monotonic() > deadline
                                else REASON_RESULT_BUDGET
                            )
                            break
                    start = index + max(1, len(literal))
                    if (
                        digest_computed
                        or occurrences % _SEARCH_DEADLINE_CHECK_EVERY == 0
                    ) and time.monotonic() > deadline:
                        stop_reason = REASON_TIMEOUT
                        break
                if has_more or stop_reason is not None:
                    break
                if time.monotonic() > deadline:
                    stop_reason = REASON_TIMEOUT
                    break
        else:
            # Loop finished without break: complete unless enumeration
            # itself was cut by the entry/stdout budget.
            if stop_reason is not None or has_more or git_failed:
                pass
            elif enum_truncated:
                stop_reason = REASON_ENTRY_BUDGET
            else:
                scan_complete = True
        files_omitted = sum(omitted.values())
        exhaustive = bool(
            scan_complete and not has_more and files_omitted == 0
        )
        common = dict(
            matches=tuple(matches), has_more=has_more,
            scan_complete=scan_complete, exhaustive=exhaustive,
            entries_examined=entries_examined,
            files_attempted=files_attempted,
            files_scanned=files_scanned, bytes_scanned=bytes_scanned,
            files_omitted=files_omitted, omitted_by_reason=omitted,
            matches_seen=matches_seen,
        )
        if git_failed:
            return self._search_result(
                STATUS_DENIED, side, commit_sha, rel, stop_reason, **common
            )
        if has_more or not scan_complete:
            return self._search_result(
                STATUS_TRUNCATED, side, commit_sha, rel, stop_reason,
                **common
            )
        return self._search_result(
            STATUS_COMPLETE, side, commit_sha, rel, None, **common
        )

    # --- internals -----------------------------------------------------

    def _result(self, status, side, commit_sha, path, reason_code,
                text=None, identity=None, total_lines=None,
                file_bytes=None, file_digest=None):
        # type: (...) -> SourceReadResult
        return SourceReadResult(
            status=status,
            side=side,
            commit_sha=commit_sha,
            path=path,
            text=text,
            identity=identity,
            reason_code=reason_code,
            message=_MESSAGES.get(reason_code, "") if reason_code else "",
            total_lines=total_lines,
            file_bytes=file_bytes,
            file_digest=file_digest,
        )


    def _list_result(self, status, side, commit_sha, prefix, reason_code,
                     entries=(), truncated=False, total_entries=None):
        # type: (...) -> SourceListResult
        return SourceListResult(
            status=status, side=side, commit_sha=commit_sha, prefix=prefix,
            entries=entries, truncated=truncated, reason_code=reason_code,
            message=_MESSAGES.get(reason_code, "") if reason_code else "",
            total_entries=total_entries,
        )

    def _search_result(self, status, side, commit_sha, scope, reason_code,
                       **kwargs):
        # type: (...) -> SourceSearchResult
        return SourceSearchResult(
            status=status, side=side, commit_sha=commit_sha, scope=scope,
            reason_code=reason_code,
            message=_MESSAGES.get(reason_code, "") if reason_code else "",
            **kwargs
        )

    def _validate_scope(self, prefix):
        # type: (object) -> Tuple[Optional[str], Optional[str]]
        if prefix is None:
            return (None, None)
        try:
            rel = validate_source_path(prefix, self._limits.max_path_chars)
        except SourceContextError:
            return (None, REASON_INVALID_PATH)
        return (rel, None)

    def _scope_absent(self, commit_sha, rel, deadline):
        # type: (str, Optional[str], float) -> bool
        """True if scope is absent; raises _Denied for non-traversable."""
        if rel is None:
            return False
        segments = rel.split("/")
        for index in range(1, len(segments)):
            ancestor = "/".join(segments[:index])
            entry = self._tree_entry(commit_sha, ancestor, deadline)
            if entry is None:
                return True
            denied = self._entry_denial(entry[0], entry[1], ancestor=True)
            if denied is not None:
                raise _Denied(denied)
        entry = self._tree_entry(commit_sha, rel, deadline)
        if entry is None:
            return True
        obj_type, mode, _sha = entry
        if obj_type == "tree" and mode == _TREE_MODE:
            return False
        denied = self._entry_denial(obj_type, mode, ancestor=False)
        if denied is not None:
            raise _Denied(denied)
        return False

    def _enumerate(self, commit_sha, rel, max_entries, deadline):
        # type: (...) -> Tuple[List[SourceTreeEntry], bool]
        per_entry = self._limits.max_path_chars * 4 + 128
        max_stdout = min(
            HARD_MAX_TREE_BYTES,
            max(64 * 1024, (max_entries + 1) * per_entry),
        )
        raw_entries, enum_truncated = self._repository.tree_entries_at(
            commit_sha, rel, max_stdout_bytes=max_stdout,
            timeout_s=self._remaining(deadline),
        )
        self._check_deadline(deadline)
        if not isinstance(raw_entries, (list, tuple)):
            raise _Denied(REASON_MALFORMED_OBJECT)
        entries = []
        seen_paths = set()
        effective_max = min(
            self._limits.max_file_bytes,
            self._repository.config.max_blob_bytes,
        )
        for raw in raw_entries:
            try:
                obj_type, mode, object_id, size, path = raw
            except (TypeError, ValueError):
                raise _Denied(REASON_MALFORMED_OBJECT)
            if (
                obj_type not in ("blob", "tree", "commit")
                or not isinstance(mode, str)
                or len(mode) != 6
                or any(ch not in "01234567" for ch in mode)
                or not isinstance(object_id, str)
                or not is_full_sha(object_id)
                or len(object_id) != len(commit_sha)
                or not isinstance(path, str)
                or not path
                or (
                    size is not None
                    and (
                        not isinstance(size, int)
                        or isinstance(size, bool)
                        or size < 0
                    )
                )
                or (obj_type == "blob" and size is None)
            ):
                raise _Denied(REASON_MALFORMED_OBJECT)
            if path in seen_paths:
                raise _Denied(REASON_MALFORMED_OBJECT)
            seen_paths.add(path)
            if rel is not None and not (
                path == rel or path.startswith(rel + "/")
            ):
                raise _Denied(REASON_MALFORMED_OBJECT)
            entries.append(self._tree_entry_result(
                obj_type, mode, object_id.lower(), size, path, effective_max
            ))
            if len(entries) > max_entries:
                return (entries[:max_entries], True)
        return (entries, bool(enum_truncated))

    def _tree_entry_result(self, obj_type, mode, object_id, size, path,
                           effective_max):
        # type: (...) -> SourceTreeEntry
        try:
            path.encode("utf-8")
            shown_path = path  # type: Optional[str]
        except UnicodeEncodeError:
            shown_path = None
        if obj_type == "commit" or mode == _GITLINK_MODE:
            kind, reason = "gitlink", REASON_GITLINK
        elif mode == _SYMLINK_MODE:
            kind, reason = "symlink", REASON_SYMLINK
        elif obj_type == "tree" or mode == _TREE_MODE:
            kind, reason = "directory", REASON_NON_REGULAR
        elif obj_type == "blob" and mode in _REGULAR_MODES:
            kind, reason = "file", None
        else:
            kind, reason = "other", REASON_NON_REGULAR
        readable = kind == "file" and shown_path is not None
        if readable:
            try:
                validate_source_path(path, self._limits.max_path_chars)
            except SourceContextError:
                readable, reason = False, REASON_INVALID_PATH
        if shown_path is None and reason is None:
            reason = REASON_INVALID_PATH
        if readable and size is not None and size > effective_max:
            readable, reason = False, REASON_OVERSIZED_FILE
        return SourceTreeEntry(
            path=shown_path, kind=kind, mode=mode, object_id=object_id,
            size_bytes=size, readable=readable, reason_code=reason,
        )

    def _read_entry_text(self, entry, size, deadline):
        # type: (SourceTreeEntry, int, float) -> str
        effective_max = min(
            self._limits.max_file_bytes,
            self._repository.config.max_blob_bytes,
        )
        data = self._repository.read_blob_id(
            entry.object_id, effective_max,
            timeout_s=self._remaining(deadline),
        )
        self._check_deadline(deadline)
        if not isinstance(data, (bytes, bytearray)) or len(data) != size:
            raise _Denied(REASON_MALFORMED_OBJECT, file_bytes=size)
        text = self._decode(bytes(data), size)
        # Decode is post-processing inside the same overall deadline.
        self._check_deadline(deadline)
        return text

    @staticmethod
    def _match(side, commit_sha, path, line_no, index, line,
               content_len, content_digest, max_excerpt_chars):
        # type: (...) -> SourceSearchMatch
        # ``content_len`` excludes the trailing newline; slicing the
        # excerpt straight from ``line`` avoids copying a whole long
        # line per match, and ``content_digest`` is the per-line
        # digest computed once by the caller.
        start = max(0, index - max_excerpt_chars // 4)
        end = min(content_len, start + max_excerpt_chars)
        if end - start < max_excerpt_chars and start > 0:
            start = max(0, end - max_excerpt_chars)
        identity = SourceEvidenceIdentity(
            side=side, commit_sha=commit_sha, path=path,
            start_line=line_no, end_line=line_no,
            content_digest=content_digest,
        )
        return SourceSearchMatch(
            path=path, line=line_no, column=index + 1,
            excerpt=line[start:end], excerpt_start_column=start + 1,
            excerpt_truncated=(start > 0 or end < content_len),
            line_chars=content_len, identity=identity,
        )

    @staticmethod
    def _reason_for_git_error(exc):
        # type: (GitError) -> str
        if getattr(exc, "classification", None) == "timeout":
            return REASON_TIMEOUT
        if getattr(exc, "stage", None) == "stdout_budget":
            return REASON_OVERSIZED_FILE
        return REASON_GIT_FAILURE

    def _remaining(self, deadline):
        # type: (float) -> float
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise _Denied(REASON_TIMEOUT)
        return remaining

    def _check_deadline(self, deadline):
        # type: (float) -> None
        if time.monotonic() > deadline:
            raise _Denied(REASON_TIMEOUT)

    def _resolve_commit(self, sha, deadline):
        # type: (str, float) -> str
        out = self._repository._run(
            ["rev-parse", "--verify", "--quiet", sha + "^{commit}"],
            stage="source_resolve_commit",
            timeout_s=self._remaining(deadline),
        )
        self._check_deadline(deadline)
        resolved = out.stdout.strip().lower()
        if not is_full_sha(resolved):
            raise SourceContextError(REASON_MALFORMED_OBJECT)
        return resolved

    def _merge_base(self, target_sha, source_sha, deadline):
        # type: (str, str, float) -> str
        out = self._repository._run(
            ["merge-base", "--all", target_sha, source_sha],
            stage="source_merge_base",
            timeout_s=self._remaining(deadline),
        )
        self._check_deadline(deadline)
        bases = [
            line.strip().lower()
            for line in out.stdout.splitlines()
            if line.strip()
        ]
        if len(bases) != 1 or not is_full_sha(bases[0]):
            raise SourceContextError(REASON_IDENTITY_MISMATCH)
        return bases[0]

    def _tree_entry(self, commit_sha, rel, deadline):
        # type: (str, str, float) -> Optional[Tuple[str, str, str]]
        entry = self._repository.tree_entry_at(
            commit_sha, rel, timeout_s=self._remaining(deadline)
        )
        self._check_deadline(deadline)
        if entry is None:
            return None
        # Defensive validation: never trust tree metadata blindly, so a
        # malformed object listing is a bounded denial, not a read.
        try:
            obj_type, mode, blob_sha = entry
        except (TypeError, ValueError):
            raise _Denied(REASON_MALFORMED_OBJECT)
        if (
            obj_type not in ("blob", "tree", "commit")
            or not isinstance(mode, str)
            or len(mode) != 6
            or any(ch not in "01234567" for ch in mode)
            or not isinstance(blob_sha, str)
            or not is_full_sha(blob_sha)
            or len(blob_sha) != len(commit_sha)
        ):
            raise _Denied(REASON_MALFORMED_OBJECT)
        return (obj_type, mode, blob_sha.lower())

    def _read_at(self, side, commit_sha, rel, start_line, end_line, deadline):
        # type: (...) -> SourceReadResult
        segments = rel.split("/")
        # Validate every ancestor: a symlink/gitlink/non-tree ancestor
        # must not be traversed, even if the final path would resolve.
        for index in range(1, len(segments)):
            ancestor = "/".join(segments[:index])
            entry = self._tree_entry(commit_sha, ancestor, deadline)
            if entry is None:
                return self._result(
                    STATUS_ABSENT, side, commit_sha, rel, REASON_PATH_ABSENT
                )
            obj_type, mode, _sha = entry
            denied = self._entry_denial(obj_type, mode, ancestor=True)
            if denied is not None:
                raise _Denied(denied)
        entry = self._tree_entry(commit_sha, rel, deadline)
        if entry is None:
            return self._result(
                STATUS_ABSENT, side, commit_sha, rel, REASON_PATH_ABSENT
            )
        obj_type, mode, blob_sha = entry
        denied = self._entry_denial(obj_type, mode, ancestor=False)
        if denied is not None:
            raise _Denied(denied)

        header_type, size = self._repository.blob_header(
            blob_sha, timeout_s=self._remaining(deadline)
        )
        self._check_deadline(deadline)
        if header_type != "blob" or not isinstance(size, int) or size < 0:
            raise _Denied(REASON_MALFORMED_OBJECT)
        effective_max = min(
            self._limits.max_file_bytes,
            self._repository.config.max_blob_bytes,
        )
        if size > effective_max:
            raise _Denied(REASON_OVERSIZED_FILE, file_bytes=size)
        data = self._repository.read_blob_id(
            blob_sha, effective_max, timeout_s=self._remaining(deadline)
        )
        self._check_deadline(deadline)
        if not isinstance(data, (bytes, bytearray)) or len(data) != size:
            raise _Denied(REASON_MALFORMED_OBJECT, file_bytes=size)
        data = bytes(data)
        text = self._decode(data, size)
        # Post-processing (decode/slice/digest) is inside the same
        # overall deadline: a read that only finishes slicing after
        # the deadline is a timeout denial, never a late success.
        self._check_deadline(deadline)
        result = self._slice(
            side, commit_sha, rel, text, data, start_line, end_line,
            deadline=deadline,
        )
        self._check_deadline(deadline)
        return result

    @staticmethod
    def _entry_denial(obj_type, mode, ancestor):
        # type: (str, str, bool) -> Optional[str]
        if obj_type == "commit" or mode == _GITLINK_MODE:
            return REASON_GITLINK
        if mode == _SYMLINK_MODE:
            return REASON_SYMLINK
        if ancestor:
            if obj_type != "tree" or mode != _TREE_MODE:
                return REASON_NON_REGULAR
            return None
        if obj_type != "blob" or mode not in _REGULAR_MODES:
            return REASON_NON_REGULAR
        return None

    @staticmethod
    def _decode(data, size):
        # type: (bytes, int) -> str
        if data.startswith(b"\xff\xfe") or data.startswith(b"\xfe\xff"):
            raise _Denied(REASON_UNSUPPORTED_ENCODING, file_bytes=size)
        if b"\x00" in data:
            raise _Denied(REASON_BINARY, file_bytes=size)
        try:
            return data.decode("utf-8")
        except UnicodeDecodeError:
            raise _Denied(REASON_UNSUPPORTED_ENCODING, file_bytes=size)

    def _slice(self, side, commit_sha, rel, text, data, start_line, end_line,
               deadline=None):
        # type: (...) -> SourceReadResult
        if deadline is not None:
            self._check_deadline(deadline)
        lines = _split_lines(text)  # type: List[str]
        total = len(lines)
        file_digest = _digest(data)
        first = start_line if start_line is not None else 1
        last = end_line if end_line is not None else total
        if total == 0:
            if start_line is not None and start_line > 1:
                return self._result(
                    STATUS_ABSENT, side, commit_sha, rel,
                    REASON_LINE_RANGE_ABSENT, total_lines=0,
                    file_bytes=len(data), file_digest=file_digest,
                )
            identity = SourceEvidenceIdentity(
                side=side, commit_sha=commit_sha, path=rel,
                start_line=None, end_line=None,
                content_digest=_digest(b""),
            )
            return self._result(
                STATUS_COMPLETE, side, commit_sha, rel, None, text="",
                identity=identity, total_lines=0, file_bytes=len(data),
                file_digest=file_digest,
            )
        if first > total:
            return self._result(
                STATUS_ABSENT, side, commit_sha, rel,
                REASON_LINE_RANGE_ABSENT, total_lines=total,
                file_bytes=len(data), file_digest=file_digest,
            )
        last = min(last, total)
        selected = []  # type: List[str]
        selected_bytes = 0
        truncated = False
        for line_no in range(first, last + 1):
            if deadline is not None and (line_no - first) % 1024 == 1023:
                self._check_deadline(deadline)
            line = lines[line_no - 1]
            line_bytes = len(line.encode("utf-8"))
            if (
                len(selected) >= self._limits.max_lines
                or selected_bytes + line_bytes > self._limits.max_result_bytes
            ):
                truncated = True
                break
            selected.append(line)
            selected_bytes += line_bytes
        returned_text = "".join(selected)
        if selected:
            identity = SourceEvidenceIdentity(
                side=side, commit_sha=commit_sha, path=rel,
                start_line=first,
                end_line=first + len(selected) - 1,
                content_digest=_digest(returned_text.encode("utf-8")),
            )
        else:
            # A single requested line larger than the result cap: report
            # truncation with no partial-line evidence rather than
            # returning a misleading line fragment.
            identity = None
            truncated = True
        if truncated:
            return self._result(
                STATUS_TRUNCATED, side, commit_sha, rel,
                REASON_RESULT_BUDGET, text=returned_text,
                identity=identity, total_lines=total,
                file_bytes=len(data), file_digest=file_digest,
            )
        return self._result(
            STATUS_COMPLETE, side, commit_sha, rel, None,
            text=returned_text, identity=identity, total_lines=total,
            file_bytes=len(data), file_digest=file_digest,
        )


class _Denied(SourceContextError):
    """Internal bounded-denial carrier (converted to a result)."""

    def __init__(self, reason_code, file_bytes=None):
        # type: (str, Optional[int]) -> None
        super(_Denied, self).__init__(reason_code)
        self.file_bytes = file_bytes


def _split_lines(text):
    # type: (str) -> List[str]
    """Split on ``\\n`` only, keeping endings; no phantom final line."""
    if not text:
        return []
    parts = text.split("\n")
    lines = [part + "\n" for part in parts[:-1]]
    if parts[-1]:
        lines.append(parts[-1])
    return lines


__all__ = [
    "SOURCE_SIDE_OLD",
    "SOURCE_SIDE_NEW",
    "SOURCE_SIDES",
    "STATUS_COMPLETE",
    "STATUS_ABSENT",
    "STATUS_DENIED",
    "STATUS_TRUNCATED",
    "SOURCE_STATUSES",
    "SourceContextError",
    "SourceLimits",
    "SourceEvidenceIdentity",
    "SourceReadResult",
    "SourceTreeEntry",
    "SourceListResult",
    "SourceSearchMatch",
    "SourceSearchResult",
    "ImmutableSourceContext",
    "validate_source_path",
    "validate_search_query",
]
