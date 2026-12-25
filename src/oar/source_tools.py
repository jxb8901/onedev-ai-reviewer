"""Bounded read-only source tools for the model (#87).

Registers ``get_file_content``, ``list_files`` and ``search_code`` on
the shared read-only tool registry/policy (#54) over one
:class:`oar.source_context.ImmutableSourceContext` (#86).  This is a
library-level registry builder only: wiring source tools into live
review (prompt, budgets, citations) is #88, and no review behaviour
changes here.

Exact contracts (all results are one canonical JSON object string):

- ``get_file_content(side, path, start_line?, end_line?)`` -- ``side``
  is exactly ``old`` (captured merge-base) or ``new`` (captured
  source); ``path`` is a validated repository-relative path; the
  optional 1-based inclusive line range defaults to the whole file.
  Returns the #86 status (``complete``/``absent``/``denied``/
  ``truncated``), evidence identity (side, full commit SHA, path,
  returned line range, ``sha256:`` digest), whole-file digest/counts
  and ``text`` (``null`` when absent/denied or dropped for the output
  budget, with ``output_truncated=true`` and no identity then).
- ``list_files(side, prefix?, offset?, limit?)`` -- ``prefix`` is an
  optional safe repository-relative tree prefix or one exact file
  (omitted = whole tree; no glob).  Entries are in deterministic
  immutable tree order and include symlink/gitlink/other entries
  explicitly with ``readable=false``.  ``offset`` defaults to 0 and
  ``limit`` to the trusted default page size.  Returns ``entries``,
  ``returned``, ``has_more``, ``next_offset`` (``null`` when no
  continuation is available), ``total_entries`` (``null`` when the
  enumeration window did not cover the whole scope) and
  ``enumeration_complete``.
- ``search_code(side, query, prefix?, offset?, limit?)`` -- ``query``
  is a literal, case-sensitive substring (never regex/shell/glob),
  matched per line; ``prefix`` optionally scopes to a tree prefix or
  exact file.  Matches are ordered by tree order, line, then column,
  each with path/line/column, a bounded excerpt (explicit
  ``excerpt_truncated``) and evidence identity digesting the exact
  full line.  Returns ``has_more``/``next_offset`` for match paging
  plus ``scan_complete``, ``exhaustive``, attempted/readable/omitted
  counts (attempted bytes include decode-denied blobs) and
  ``omitted_by_reason`` (binary/oversized/non-regular/unsupported
  encoding are explicit, never silently skipped).  A truncated or
  non-exhaustive result must never be treated as exhaustive search.

Bounds: argument types/unknown arguments are rejected by the shared
registry policy; semantic denials (invalid side/path/query/pagination,
traversal, symlink/gitlink, binary, oversized) are returned as bounded
JSON ``denied``/``absent`` results without echoing invalid input, so
the model can adapt within its existing call budget.  Trusted
:class:`SourceToolLimits` cap page/result counts, offset, query length,
entries/bytes scanned and excerpt size with hard ceilings.  Every
serialized result, including JSON framing, is validated against the
effective output byte cap (the smaller of the trusted limit and the
registry ``max_result_bytes`` supplied by the controller): content is
shrunk truthfully (fewer lines/entries/matches, shorter excerpts,
adjusted ``has_more``/``next_offset``, ``truncated`` status) rather
than overflowing or silently cutting a line.  No shell, network,
refs, working tree, writes, symbol index, parser or database.
"""

import hashlib
import json
from typing import Any, Dict, Mapping, Optional

from oar.compat import dataclass
from oar.source_context import (
    REASON_INVALID_PAGINATION,
    REASON_INVALID_QUERY,
    REASON_OUTPUT_BUDGET,
    REASON_RESULT_BUDGET,
    STATUS_COMPLETE,
    STATUS_DENIED,
    STATUS_TRUNCATED,
    ImmutableSourceContext,
    SourceEvidenceIdentity,
)
from oar.tools import ToolRegistry, ToolSpec

TOOL_GET_FILE_CONTENT = "get_file_content"
TOOL_LIST_FILES = "list_files"
TOOL_SEARCH_CODE = "search_code"
SOURCE_TOOL_NAMES = (TOOL_GET_FILE_CONTENT, TOOL_LIST_FILES, TOOL_SEARCH_CODE)

DEFAULT_MAX_OUTPUT_BYTES = 32 * 1024
DEFAULT_LIST_LIMIT = 50
DEFAULT_MAX_LIST_LIMIT = 200
DEFAULT_SEARCH_LIMIT = 50
DEFAULT_MAX_SEARCH_LIMIT = 200
DEFAULT_MAX_OFFSET = 10000
DEFAULT_MAX_QUERY_CHARS = 256
DEFAULT_MAX_ENTRIES_SCANNED = 5000
DEFAULT_MAX_BYTES_SCANNED = 16 * 1024 * 1024
DEFAULT_MAX_EXCERPT_CHARS = 200

HARD_MAX_OUTPUT_BYTES = 256 * 1024
MIN_OUTPUT_BYTES = 512
HARD_MAX_PAGE_LIMIT = 500
HARD_MAX_OFFSET = 100000
HARD_MAX_QUERY_CHARS = 1024
HARD_MAX_ENTRIES_SCANNED = 20000
HARD_MAX_BYTES_SCANNED = 64 * 1024 * 1024
HARD_MAX_EXCERPT_CHARS = 1000

_MESSAGES = {
    REASON_INVALID_PAGINATION: "pagination arguments are invalid",
    REASON_INVALID_QUERY: "search query is invalid",
    REASON_OUTPUT_BUDGET: "serialized result exceeds the output limit",
    REASON_RESULT_BUDGET: "result exceeds the configured limit",
}


@dataclass(frozen=True)
class SourceToolLimits(object):
    """Trusted source-tool bounds (never model-controlled)."""

    max_output_bytes: int = DEFAULT_MAX_OUTPUT_BYTES
    default_list_limit: int = DEFAULT_LIST_LIMIT
    max_list_limit: int = DEFAULT_MAX_LIST_LIMIT
    default_search_limit: int = DEFAULT_SEARCH_LIMIT
    max_search_limit: int = DEFAULT_MAX_SEARCH_LIMIT
    max_offset: int = DEFAULT_MAX_OFFSET
    max_query_chars: int = DEFAULT_MAX_QUERY_CHARS
    max_entries_scanned: int = DEFAULT_MAX_ENTRIES_SCANNED
    max_bytes_scanned: int = DEFAULT_MAX_BYTES_SCANNED
    max_excerpt_chars: int = DEFAULT_MAX_EXCERPT_CHARS

    def __post_init__(self):
        # type: () -> None
        bounds = (
            ("max_output_bytes", self.max_output_bytes,
             MIN_OUTPUT_BYTES, HARD_MAX_OUTPUT_BYTES),
            ("default_list_limit", self.default_list_limit,
             1, HARD_MAX_PAGE_LIMIT),
            ("max_list_limit", self.max_list_limit, 1, HARD_MAX_PAGE_LIMIT),
            ("default_search_limit", self.default_search_limit,
             1, HARD_MAX_PAGE_LIMIT),
            ("max_search_limit", self.max_search_limit,
             1, HARD_MAX_PAGE_LIMIT),
            ("max_offset", self.max_offset, 0, HARD_MAX_OFFSET),
            ("max_query_chars", self.max_query_chars,
             1, HARD_MAX_QUERY_CHARS),
            ("max_entries_scanned", self.max_entries_scanned,
             1, HARD_MAX_ENTRIES_SCANNED),
            ("max_bytes_scanned", self.max_bytes_scanned,
             1, HARD_MAX_BYTES_SCANNED),
            ("max_excerpt_chars", self.max_excerpt_chars,
             16, HARD_MAX_EXCERPT_CHARS),
        )
        for name, value, minimum, maximum in bounds:
            if (
                not isinstance(value, int)
                or isinstance(value, bool)
                or value < minimum
                or value > maximum
            ):
                raise ValueError("{0} is outside its trusted bounds".format(name))
        if self.default_list_limit > self.max_list_limit:
            raise ValueError("default_list_limit must be <= max_list_limit")
        if self.default_search_limit > self.max_search_limit:
            raise ValueError("default_search_limit must be <= max_search_limit")


def _serialize(payload):
    # type: (Mapping[str, Any]) -> str
    return json.dumps(
        payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")
    )


def _split_lines(text):
    # type: (str) -> Any
    """Split on ``\n`` only, keeping endings; no phantom final line."""
    if not text:
        return []
    parts = text.split("\n")
    lines = [part + "\n" for part in parts[:-1]]
    if parts[-1]:
        lines.append(parts[-1])
    return lines


def _serialized_bytes(payload):
    # type: (Mapping[str, Any]) -> int
    return len(_serialize(payload).encode("utf-8"))


def _denied_payload(tool, reason_code, side=None, commit_sha=None):
    # type: (str, str, Optional[str], Optional[str]) -> Dict[str, Any]
    return {
        "tool": tool,
        "status": STATUS_DENIED,
        "side": side,
        "commit_sha": commit_sha,
        "reason_code": reason_code,
        "message": _MESSAGES.get(reason_code, "request denied"),
        "truncated": False,
    }


class _SourceTools(object):
    """Handlers bound to one immutable context and trusted limits."""

    def __init__(self, context, limits, max_output_bytes):
        # type: (ImmutableSourceContext, SourceToolLimits, int) -> None
        self._context = context
        self._limits = limits
        self._cap = max_output_bytes

    # --- shared helpers -------------------------------------------------

    def _finish(self, payload):
        # type: (Dict[str, Any]) -> str
        """Serialize within the cap, or a minimal explicit denial."""
        text = _serialize(payload)
        if len(text.encode("utf-8")) <= self._cap:
            return text
        fallback = _denied_payload(
            str(payload.get("tool", "")),
            REASON_OUTPUT_BUDGET,
            side=payload.get("side") if isinstance(payload.get("side"), str) else None,
            commit_sha=(
                payload.get("commit_sha")
                if isinstance(payload.get("commit_sha"), str) else None
            ),
        )
        fallback["status"] = STATUS_TRUNCATED
        fallback["truncated"] = True
        return _serialize(fallback)

    def _page(self, arguments, default_limit, max_limit):
        # type: (Mapping[str, Any], int, int) -> Optional[Any]
        """(offset, limit) or None when pagination is invalid."""
        offset = arguments.get("offset", 0)
        limit = arguments.get("limit", default_limit)
        if (
            not isinstance(offset, int) or isinstance(offset, bool)
            or not isinstance(limit, int) or isinstance(limit, bool)
            or offset < 0 or offset > self._limits.max_offset
            or limit < 1 or limit > max_limit
        ):
            return None
        return (offset, limit)

    # --- get_file_content ----------------------------------------------

    def get_file_content(self, arguments):
        # type: (Mapping[str, Any]) -> str
        result = self._context.read(
            arguments.get("side"),
            arguments.get("path"),
            arguments.get("start_line"),
            arguments.get("end_line"),
        )
        payload = self._file_payload(result, output_truncated=False)
        # Shrink by whole lines from the text already read until the
        # serialized framing fits; never cut a line fragment and never
        # re-read Git (a re-read would reset the read deadline and
        # amplify blob I/O within one tool call).  The slice identity
        # is recomputed over the exact kept lines.
        text = result.text
        identity = result.identity
        while _serialized_bytes(payload) > self._cap:
            if identity is None or text is None:
                break
            lines = _split_lines(text)
            if len(lines) <= 1 or identity.start_line is None:
                payload = self._file_payload(
                    result, output_truncated=True, drop_text=True
                )
                break
            keep = max(1, len(lines) // 2)
            text = "".join(lines[:keep])
            identity = SourceEvidenceIdentity(
                side=identity.side,
                commit_sha=identity.commit_sha,
                path=identity.path,
                start_line=identity.start_line,
                end_line=identity.start_line + keep - 1,
                content_digest=(
                    "sha256:"
                    + hashlib.sha256(text.encode("utf-8")).hexdigest()
                ),
            )
            payload = self._file_payload(
                result, output_truncated=True,
                text_override=text, identity_override=identity,
            )
        return self._finish(payload)

    def _file_payload(self, result, output_truncated, drop_text=False,
                      text_override=None, identity_override=None):
        # type: (Any, bool, bool, Any, Any) -> Dict[str, Any]
        status = result.status
        truncated = result.truncated or output_truncated
        if output_truncated and status == STATUS_COMPLETE:
            status = STATUS_TRUNCATED
        return {
            "tool": TOOL_GET_FILE_CONTENT,
            "status": status,
            "side": result.side,
            "commit_sha": result.commit_sha,
            "path": result.path,
            "reason_code": (
                REASON_OUTPUT_BUDGET if output_truncated
                else result.reason_code
            ),
            "message": (
                _MESSAGES[REASON_OUTPUT_BUDGET] if output_truncated
                else result.message
            ),
            "truncated": truncated,
            "output_truncated": output_truncated,
            "total_lines": result.total_lines,
            "file_bytes": result.file_bytes,
            "file_digest": result.file_digest,
            "identity": (
                None if drop_text
                else (
                    identity_override.to_dict()
                    if identity_override is not None
                    else (result.identity.to_dict() if result.identity else None)
                )
            ),
            "text": (
                None if drop_text
                else (text_override if text_override is not None else result.text)
            ),
        }

    # --- list_files ------------------------------------------------------

    def list_files(self, arguments):
        # type: (Mapping[str, Any]) -> str
        page = self._page(
            arguments,
            self._limits.default_list_limit,
            self._limits.max_list_limit,
        )
        if page is None:
            return self._finish(_denied_payload(
                TOOL_LIST_FILES, REASON_INVALID_PAGINATION
            ))
        offset, limit = page
        window = offset + limit + 1
        if window > self._limits.max_entries_scanned + 1:
            return self._finish(_denied_payload(
                TOOL_LIST_FILES, REASON_INVALID_PAGINATION
            ))
        result = self._context.list_entries(
            arguments.get("side"),
            arguments.get("prefix"),
            max_entries=min(window, 20000),
        )
        entries = [entry.to_dict() for entry in result.entries]
        page_entries = entries[offset:offset + limit]
        has_more = len(entries) > offset + limit or (
            result.truncated and len(entries) <= offset + limit
        )
        enumeration_complete = not result.truncated
        status = result.status
        reason_code = result.reason_code
        message = result.message
        if status == STATUS_TRUNCATED and has_more and len(entries) > offset + limit:
            # More entries beyond this page is ordinary pagination with
            # a continuation, not a truncated result.
            status = STATUS_COMPLETE
            reason_code = None
            message = ""
        payload = {
            "tool": TOOL_LIST_FILES,
            "status": status,
            "side": result.side,
            "commit_sha": result.commit_sha,
            "prefix": result.prefix,
            "reason_code": reason_code,
            "message": message,
            "truncated": status == STATUS_TRUNCATED,
            "entries": page_entries,
            "offset": offset,
            "limit": limit,
            "returned": len(page_entries),
            "has_more": has_more,
            "next_offset": (
                (offset + len(page_entries))
                if has_more and page_entries
                else None
            ),
            "total_entries": result.total_entries,
            "enumeration_complete": enumeration_complete,
        }
        while _serialized_bytes(payload) > self._cap and payload["entries"]:
            payload["entries"] = payload["entries"][:-1]
            payload["returned"] = len(payload["entries"])
            payload["has_more"] = True
            payload["next_offset"] = offset + payload["returned"]
            payload["status"] = STATUS_TRUNCATED
            payload["truncated"] = True
            payload["reason_code"] = REASON_OUTPUT_BUDGET
            payload["message"] = _MESSAGES[REASON_OUTPUT_BUDGET]
            if not payload["entries"]:
                # One entry alone exceeds the cap: no truthful progress
                # is possible at this output limit.
                payload["next_offset"] = None
        return self._finish(payload)

    # --- search_code -----------------------------------------------------

    def search_code(self, arguments):
        # type: (Mapping[str, Any]) -> str
        page = self._page(
            arguments,
            self._limits.default_search_limit,
            self._limits.max_search_limit,
        )
        if page is None:
            return self._finish(_denied_payload(
                TOOL_SEARCH_CODE, REASON_INVALID_PAGINATION
            ))
        offset, limit = page
        query = arguments.get("query")
        if isinstance(query, str) and len(query) > self._limits.max_query_chars:
            return self._finish(_denied_payload(
                TOOL_SEARCH_CODE, REASON_INVALID_QUERY
            ))
        result = self._context.search(
            arguments.get("side"),
            query,
            prefix=arguments.get("prefix"),
            offset=offset,
            max_matches=limit,
            max_entries=self._limits.max_entries_scanned,
            max_bytes_scanned=self._limits.max_bytes_scanned,
            max_excerpt_chars=self._limits.max_excerpt_chars,
        )
        payload = {
            "tool": TOOL_SEARCH_CODE,
            "status": result.status,
            "side": result.side,
            "commit_sha": result.commit_sha,
            "prefix": result.scope,
            "reason_code": result.reason_code,
            "message": result.message,
            "truncated": result.truncated,
            "matches": [match.to_dict() for match in result.matches],
            "offset": offset,
            "limit": limit,
            "returned": len(result.matches),
            "has_more": result.has_more,
            "next_offset": (
                offset + len(result.matches) if result.has_more else None
            ),
            "scan_complete": result.scan_complete,
            "exhaustive": result.exhaustive,
            "entries_examined": result.entries_examined,
            "files_attempted": result.files_attempted,
            "files_scanned": result.files_scanned,
            "bytes_scanned": result.bytes_scanned,
            "files_omitted": result.files_omitted,
            "omitted_by_reason": dict(result.omitted_by_reason),
            "matches_seen": result.matches_seen,
        }
        # Shrink excerpts first, then drop matches truthfully.
        while _serialized_bytes(payload) > self._cap and any(
            len(match["excerpt"]) > 32 for match in payload["matches"]
        ):
            for match in payload["matches"]:
                if len(match["excerpt"]) > 32:
                    keep = max(32, len(match["excerpt"]) // 2)
                    match["excerpt"] = match["excerpt"][:keep]
                    match["excerpt_truncated"] = True
            payload["status"] = STATUS_TRUNCATED
            payload["truncated"] = True
            payload["exhaustive"] = False
            payload["reason_code"] = REASON_OUTPUT_BUDGET
            payload["message"] = _MESSAGES[REASON_OUTPUT_BUDGET]
        while _serialized_bytes(payload) > self._cap and payload["matches"]:
            payload["matches"] = payload["matches"][:-1]
            payload["returned"] = len(payload["matches"])
            payload["has_more"] = True
            payload["next_offset"] = offset + payload["returned"]
            payload["status"] = STATUS_TRUNCATED
            payload["truncated"] = True
            payload["exhaustive"] = False
            payload["reason_code"] = REASON_OUTPUT_BUDGET
            payload["message"] = _MESSAGES[REASON_OUTPUT_BUDGET]
            if not payload["matches"]:
                payload["next_offset"] = None
        return self._finish(payload)


def build_source_tool_registry(context, limits=None, max_result_bytes=None,
                               registry=None):
    # type: (...) -> ToolRegistry
    """Register the three source tools on the shared registry.

    ``max_result_bytes`` is the controller's per-result cap; the
    effective serialized-output cap is the smaller of it and the
    trusted ``limits.max_output_bytes``.  Passing an existing
    ``registry`` (for example the skill-tool registry) registers into
    it so #88 can offer one combined allowlist; duplicate names fail
    closed through the registry policy.
    """
    if not isinstance(context, ImmutableSourceContext):
        raise ValueError("an ImmutableSourceContext is required")
    if limits is None:
        limits = SourceToolLimits()
    if not isinstance(limits, SourceToolLimits):
        raise ValueError("SourceToolLimits are required")
    cap = limits.max_output_bytes
    if max_result_bytes is not None:
        if (
            not isinstance(max_result_bytes, int)
            or isinstance(max_result_bytes, bool)
            or max_result_bytes < MIN_OUTPUT_BYTES
        ):
            raise ValueError(
                "max_result_bytes must be at least {0}".format(MIN_OUTPUT_BYTES)
            )
        cap = min(cap, max_result_bytes)
    if registry is None:
        registry = ToolRegistry()
    tools = _SourceTools(context, limits, cap)

    side_schema = {"type": "string", "enum": ["old", "new"]}
    registry.register(
        ToolSpec(
            name=TOOL_GET_FILE_CONTENT,
            description=(
                "Read a bounded slice of one file at the old (merge-base) "
                "or new (source) commit. Optional 1-based inclusive "
                "start_line/end_line. Returns JSON with status "
                "complete/absent/denied/truncated, evidence identity and "
                "text; truncated results are not the whole file."
            ),
            parameters={
                "type": "object",
                "properties": {
                    "side": side_schema,
                    "path": {"type": "string"},
                    "start_line": {"type": "integer", "minimum": 1},
                    "end_line": {"type": "integer", "minimum": 1},
                },
                "required": ["side", "path"],
                "additionalProperties": False,
            },
            required=("side", "path"),
            allowed=("side", "path", "start_line", "end_line"),
            arg_types={
                "side": str, "path": str,
                "start_line": int, "end_line": int,
            },
        ),
        tools.get_file_content,
    )
    registry.register(
        ToolSpec(
            name=TOOL_LIST_FILES,
            description=(
                "List tree entries at the old or new commit in "
                "deterministic tree order, optionally under a safe "
                "repository-relative prefix (tree prefix or exact file, "
                "no glob). offset defaults to 0, limit defaults to {0} "
                "(max {1}). Returns JSON entries with kind/readable, "
                "has_more/next_offset and total_entries when the whole "
                "scope was enumerated.".format(
                    limits.default_list_limit, limits.max_list_limit
                )
            ),
            parameters={
                "type": "object",
                "properties": {
                    "side": side_schema,
                    "prefix": {"type": "string"},
                    "offset": {
                        "type": "integer", "minimum": 0,
                        "maximum": limits.max_offset,
                    },
                    "limit": {
                        "type": "integer", "minimum": 1,
                        "maximum": limits.max_list_limit,
                    },
                },
                "required": ["side"],
                "additionalProperties": False,
            },
            required=("side",),
            allowed=("side", "prefix", "offset", "limit"),
            arg_types={
                "side": str, "prefix": str, "offset": int, "limit": int,
            },
        ),
        tools.list_files,
    )
    registry.register(
        ToolSpec(
            name=TOOL_SEARCH_CODE,
            description=(
                "Literal case-sensitive substring search (never regex) "
                "at the old or new commit, optionally scoped by a safe "
                "prefix. offset defaults to 0, limit defaults to {0} "
                "(max {1}); query max {2} characters. Returns JSON "
                "matches with evidence identity plus scan_complete/"
                "exhaustive and omitted counts; truncated or "
                "non-exhaustive results are not exhaustive search.".format(
                    limits.default_search_limit,
                    limits.max_search_limit,
                    limits.max_query_chars,
                )
            ),
            parameters={
                "type": "object",
                "properties": {
                    "side": side_schema,
                    "query": {
                        "type": "string",
                        "maxLength": limits.max_query_chars,
                    },
                    "prefix": {"type": "string"},
                    "offset": {
                        "type": "integer", "minimum": 0,
                        "maximum": limits.max_offset,
                    },
                    "limit": {
                        "type": "integer", "minimum": 1,
                        "maximum": limits.max_search_limit,
                    },
                },
                "required": ["side", "query"],
                "additionalProperties": False,
            },
            required=("side", "query"),
            allowed=("side", "query", "prefix", "offset", "limit"),
            arg_types={
                "side": str, "query": str, "prefix": str,
                "offset": int, "limit": int,
            },
        ),
        tools.search_code,
    )
    return registry


__all__ = [
    "TOOL_GET_FILE_CONTENT",
    "TOOL_LIST_FILES",
    "TOOL_SEARCH_CODE",
    "SOURCE_TOOL_NAMES",
    "SourceToolLimits",
    "build_source_tool_registry",
]
