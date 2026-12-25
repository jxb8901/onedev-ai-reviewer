# Structured review result validation (OAR-08)

Status: versioned JSON schema and stdlib validator implemented. Synthetic
fixtures only; this module does **not** call a model or OneDev. Live
gateway output shapes remain unverified.

## Purpose

Validate model/orchestrator review JSON before memory or publication
(ADR-006). Invalid output never passes. Execution status stays separate
from the advisory verdict (ADR-014 / architecture).

| Kind | Values | Owner |
|---|---|---|
| Execution status | `COMPLETED`, `INCOMPLETE`, `FAILED`, `STALE` | diagnostics (OAR-06); actual run evidence also owned by the review engine (OAR-07) |
| Review verdict | `NO_FINDINGS`, `CHANGES_SUGGESTED`, `CHANGES_REQUIRED`, `UNDETERMINED` | this module (canonical result schema) |

OAR-08 owns the canonical result document. Temporary structural validators
in OAR-07 must be removed at integration (no parallel schemas).

## Schema (`oar.review_result.v1`)

Required top-level fields (no defaults):

- `schema_id` — must be `oar.review_result.v1`
- `schema_version` — integer `1`
- `execution_status` — diagnostics status string
- `verdict` — advisory verdict string
- `summary` — non-empty human summary
- `coverage` — object with `mandatory_complete` (bool), `truncated` (bool);
  optional `omitted` (string array) and `detail`
- `findings` — array (may be empty)

Optional:

- `knowledge_suggestions` — array of structured skill proposals (#49).
  Each item requires `id`, `action` (`add`/`update`/`remove`), `target`
  (skill ID or `skill_id/reference_id`), `related_findings`, `title`,
  `proposed_content` and `rationale`. Optional `rule_ids` preserve
  traceability. Path targets and the previous `proposed_text` /
  `related_finding` shape are rejected. See [suggestions.md](suggestions.md).

Each finding requires `severity`, `summary`, `evidence` and repository-relative
`path`. Optional `id`, `start_line`, `end_line` (positive ints;
`end_line` requires `start_line` and must be ≥ it) and optional
`rule_ids` (stable operator-defined identifiers). Legacy findings
without `rule_ids` remain valid. Navigation URLs are not result
fields: #42 derives anchors from the review diff after validation
and never accepts a model-supplied URL. Unknown or duplicate rule IDs fail
closed. The review engine additionally rejects citations whose exact
skill/reference content was not supplied in that run. Catalog metadata
alone is not supply. Generic findings are not force-mapped.

Severities: `info`, `suggestion`, `warning`, `required`.
`warning` / `required` imply verdict `CHANGES_REQUIRED` when the run
completed with full coverage.

Unknown keys are rejected. Oversize payloads and oversize string fields
are rejected (never silently truncated). JSON parsing rejects duplicate
object keys at every nesting level and nonstandard constants
(`NaN` / `Infinity`).

## Consistency rules

**Decided (Jeff 2026-12-18 Asia/Hong_Kong):** severities
`info`/`suggestion`/`warning`/`required`; truncated coverage always
rejected; `validate-result` exit 0 for well-formed documents including
incomplete fixtures.

1. Truncated **JSON** always fails validation (never empty findings).
2. Truncated **coverage** (`coverage.truncated=true`) is always rejected.
   Incomplete reviews use `mandatory_complete=false` and/or `omitted`;
   diagnostics/orchestrator own truncated-run signaling.
3. `COMPLETED` requires `mandatory_complete=true` and empty `omitted`.
4. Verdict must match status + coverage + findings:
   - non-`COMPLETED` or incomplete coverage → `UNDETERMINED`
   - `COMPLETED` + no findings → `NO_FINDINGS`
   - `COMPLETED` + only `info`/`suggestion` → `CHANGES_SUGGESTED`
   - `COMPLETED` + any `warning`/`required` → `CHANGES_REQUIRED`
5. Paths reject absolute forms, `..` traversal, empty/`.` segments and NUL
   (aligned with the Git adapter path rules).

Empty valid findings (`COMPLETED` + `NO_FINDINGS` + `findings: []` +
complete coverage) are distinct from incomplete/failed/stale results
(`UNDETERMINED`).

## Public vs trusted validation errors

Model output is untrusted. Public `ValidationError` text uses a fixed
phrase plus a legitimate field path only (for example
`findings[0].severity`). Untrusted values (unknown key names, raw schema
IDs, status strings, finding IDs) are not echoed publicly; they may appear
only in `trusted_detail` / `trusted_message()` after OAR-06 redaction for
local operators.

## CLI

Synthetic only (no network). File reads are bounded to
`MAX_RESULT_BYTES + 1`:

```sh
PYTHONPATH=src python3 -m oar validate-result --fixture empty-completed
PYTHONPATH=src python3 -m oar validate-result --fixture truncated-json
PYTHONPATH=src python3 -m oar validate-result --input /path/to/result.json
```

Exit codes: `0` valid document, `1` validation failure, `2` usage/IO error.
Valid incomplete/failed fixtures still exit `0` (the document is well-formed);
callers that need execution-status exit codes should read
`execution_status` or use diagnostics (OAR-06).

## Non-goals

No publisher, memory store, or full orchestrator integration in this issue.
Knowledge suggestions are validated structure only; AI must never modify
knowledge (architecture). The review engine additionally checks targets
against the approved run catalog and supplied rule IDs. Aligning OAR-07’s
temporary validator onto this schema is an integration step, not scope
expansion here.

## Coverage reason and limitations (#75)

Canonical `coverage` gains additive optional `reason` (structured
code; see review-engine doc) and `limitations` (at most 8 bounded
strings). Legacy payloads without them remain valid and serialize
byte-stably; `COMPLETED` forbids a non-empty reason but allows
limitations. `coverage.truncated=true` is still always rejected; the
reason code carries the truncation/output-length distinction.
Limitations are local diagnostics and are never published.
