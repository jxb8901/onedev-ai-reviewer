# Bounded source tools and source-aware review (#87/#88, 0.3.0.dev3/dev5)

Read-only tools for the model, registered on the shared tool
registry/policy (#54) over one immutable source context (#86).
#87 delivered the library-level tools; #88 (0.3.0.dev5) wires them
into live review behind trusted policy (below). The optional
file-diff convenience tool is deferred and is not a release gate.

## Live integration (#88)

- Policy: trusted `review.source_tools` config and/or profile
  `source_tools` boolean/object override, **enabled by default**
  in V0.3 (explicit `enabled: false` preserves V0.2 behaviour
  exactly, including prompt and registry).
  Profile fields override config field-by-field; a boolean profile
  value overrides only `enabled`. PR content and model output can
  never enable or widen it.
- Protocol: `tool_protocol` defaults to the selected model
  capability evidence `selected_protocol` when a profile omits it
  (explicit profile selection wins). Live json/native requires
  verified per-alias capability evidence. Default-on source tools
  with no capability protocol stay single-shot per attempt with a
  diagnostic; explicitly enabled source tools with protocol
  `none`, or enabled-but-unavailable source evidence
  (no/mismatched immutable context, synthetic mock mode,
  unverified capability), fail closed with no silent fallback.
  The live wiring constructs the Git client's `CommitIdentity`
  for the immutable source context (the diagnostics identity
  type is a different class and is rejected).
- Flow: the complete verified diff, mandatory instructions and
  skills are supplied first. Skill tools and source tools are then
  offered through the existing #54/#55 controller in one registry
  (no separate agent/selector). The model may inspect related
  classes, callers, tests and config at the fixed old merge-base /
  new source commits, and must not claim full-repository review.
  No tool call is made when no additional evidence is needed.
- Budgets/recovery: #79 cumulative rounds, requests, input/output
  tokens, time, tool-result and serialized limits are shared across
  skill and source calls and across recovery attempts; the final
  response reserve is retained. Attempt-local skill/source state
  resets on retry, and undelivered or failed-attempt evidence is
  never reused. Only the final validated complete result may
  publish, at most once, after the existing freshness check.
- Manifest: only actually delivered evidence is recorded — tool,
  side, full commit SHA, path/scope, range, digest, status,
  truncation and exhaustiveness — with no raw source text. A tool
  result staged in a turn whose subsequent LLM completion fails is
  dropped, not manifested.
- Citations: a finding may carry at most 8 `source_refs`, each an
  exact delivered identity (`side`, `commit_sha`, `path`,
  `start_line`, `end_line`, `content_digest`). Denied, absent,
  undelivered, invented or altered refs fail finding-evidence
  validation with zero writes. Rule citations and changed-diff
  anchor safeguards are unchanged: the finding path must still be a
  changed path, and related unchanged source may support rationale
  in the Traditional Chinese summary but never silently becomes
  the finding location or inline PR anchor.
- Coverage: missing optional source evidence (denied, truncated or
  non-exhaustive results) is a limitation under #75, recorded
  locally with only the count published. Incomplete required
  coverage remains INCOMPLETE/UNDETERMINED with zero writes.
  Telemetry, freshness/publication and canonical feedback identity
  are preserved; source refs bind into finding identity only when
  present, so legacy finding IDs are unchanged.

## Tools

All results are one canonical JSON object string. `side` is exactly
`old` (captured merge-base commit) or `new` (captured source commit);
refs, short SHAs, `HEAD`, remote URLs, filesystem paths and the
working tree are never accepted or read.

| Tool | Arguments | Result |
|---|---|---|
| `get_file_content` | `side`, `path`, optional 1-based inclusive `start_line`/`end_line` | #86 status (`complete`/`absent`/`denied`/`truncated`), evidence identity (side, full SHA, path, returned line range, `sha256:` digest), whole-file digest/counts, `text` |
| `list_files` | `side`, optional `prefix`, `offset` (default 0), `limit` (default 50, max 200) | entries in deterministic immutable tree order (`path`, `kind`, `mode`, `object_id`, `size_bytes`, entry-level `readable`, `reason_code`), `returned`, `has_more`, `next_offset`, `total_entries` when known, `enumeration_complete` |
| `search_code` | `side`, literal `query` (max 256 chars), optional `prefix`, `offset` (default 0), `limit` (default 50, max 200) | matches in tree order, then line, then column, each with bounded excerpt and evidence identity digesting the exact full line; `has_more`/`next_offset`, `scan_complete`, `exhaustive`, attempted/readable/omitted counts, `omitted_by_reason`, `matches_seen` |

`prefix` is a safe repository-relative tree prefix or one exact file;
there is no glob. Search is a literal, case-sensitive per-line
substring match: no regex, shell, symbol index, parser or database.
Repeated occurrences on one line are separate matches with distinct
columns.

## Bounds and truthful truncation

Trusted `SourceToolLimits` (hard ceilings in code) cap the serialized
output bytes (default 32 KiB), page/result counts, offset, query
length, tree entries scanned (default 5000), bytes scanned (default
16 MiB) and excerpt size (default 200 chars). The effective output
cap is the smaller of the trusted limit and the controller's
per-result `max_result_bytes`, and the whole serialized JSON including
framing is validated against it. Oversized results shrink truthfully:
fewer whole lines (shrunk from the first read with the slice identity
recomputed over the exact kept lines; never a line fragment and never
re-read from Git, so one tool call cannot reset its read deadline or
amplify blob I/O),
fewer entries/matches, shorter excerpts, adjusted
`has_more`/`next_offset` and `truncated` status with
`reason_code=output_budget`. A single entry/match/line that cannot fit
is dropped explicitly with `next_offset=null` rather than looping.

Argument types and unknown arguments are rejected by the shared
registry policy. Semantic problems return bounded JSON instead of
raising, without echoing invalid input: `invalid_side`,
`invalid_path` (traversal, absolute, option-injection/pathspec-magic,
backslash, control characters, `.git` segments), `invalid_query`,
`invalid_pagination`, `invalid_line_range`, `symlink`, `gitlink`,
`non_regular`, `binary`, `unsupported_encoding`, `oversized_file`,
`malformed_object`, `timeout`, `git_failure`. Absent paths/scopes are
`absent`, distinct from denied.

Search omissions are explicit: binary, oversized, non-regular and
unsupported-encoding files are counted in `omitted_by_reason`, never
silently skipped. `files_attempted` counts blobs actually read and
`bytes_scanned` reserves each attempted blob's full size against the
scan byte budget before reading it, including blobs then denied as
binary/unsupported-encoding, so decode-denied I/O cannot bypass the
hard cap; `files_scanned` counts only successfully decoded text. `exhaustive` is true only when the whole scope was
scanned, nothing was omitted and no match/output cap stopped the
result; a `truncated` or non-exhaustive result must never be treated
as exhaustive search. List pagination is deterministic over the
immutable tree order; `total_entries` is `null` when the bounded
enumeration window did not cover the whole scope.

Search post-processing is inside the same overall deadline: a line's
evidence digest is computed once per line (not per match), the match
loop checks the deadline periodically including when the page fills
or a large offset is being skipped, and an overrun returns
`truncated`/`timeout` with the partial matches already collected
rather than `result_budget`. All Git reads are local object reads
through the trusted Git client
(argv-only, scrubbed environment, hooks/replace-objects/lazy-fetch
disabled, bounded stdout/stderr, overall deadline). No checkout,
fetch, network, writes or reviewed-code execution. The #74 TLS policy
is neither needed nor bypassed.

## Registration

```python
from oar.source_tools import build_source_tool_registry

registry = build_source_tool_registry(
    context, max_result_bytes=limits.max_result_bytes
)
# Or register into an existing (e.g. skill-tool) registry:
build_source_tool_registry(context, registry=existing_registry)
```

Duplicate tool names fail closed through the registry policy.
