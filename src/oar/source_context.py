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
from oar.compat import dataclass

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
    "ImmutableSourceContext",
    "validate_source_path",
]
