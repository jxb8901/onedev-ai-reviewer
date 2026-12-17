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
| Execution status | `COMPLETED`, `INCOMPLETE`, `FAILED`, `STALE` | diagnostics (OAR-06) |
| Review verdict | `NO_FINDINGS`, `CHANGES_SUGGESTED`, `CHANGES_REQUIRED`, `UNDETERMINED` | this module |

## Schema (`oar.review_result.v1`)

Required top-level fields:

- `schema_id` — must be `oar.review_result.v1`
- `schema_version` — integer `1`
- `execution_status` — diagnostics status string
- `verdict` — advisory verdict string
- `summary` — non-empty human summary
- `coverage` — object with `mandatory_complete` (bool), `truncated` (bool);
  optional `omitted` (string array) and `detail`
- `findings` — array (may be empty)

Optional:

- `knowledge_suggestions` — array of structured knowledge proposals
  (`action` add/update/remove, `target`, optional `proposed_text`,
  `rationale`, `related_finding`)

Each finding requires `severity`, `summary`, `evidence` and repository-relative
`path`. Optional `id`, `start_line`, `end_line` (positive ints;
`end_line` requires `start_line` and must be ≥ it).

Severities: `info`, `suggestion`, `warning`, `required`.
`warning` / `required` imply verdict `CHANGES_REQUIRED` when the run
completed with full coverage.

Unknown keys are rejected. Oversize payloads and oversize string fields
are rejected (never silently truncated).

## Consistency rules

1. `coverage.truncated=true` is always rejected (truncated ≠ empty findings).
2. `COMPLETED` requires `mandatory_complete=true` and empty `omitted`.
3. Verdict must match status + coverage + findings:
   - non-`COMPLETED` or incomplete coverage → `UNDETERMINED`
   - `COMPLETED` + no findings → `NO_FINDINGS`
   - `COMPLETED` + only `info`/`suggestion` → `CHANGES_SUGGESTED`
   - `COMPLETED` + any `warning`/`required` → `CHANGES_REQUIRED`
4. Paths reject absolute forms, `..` traversal, empty/`.` segments and NUL
   (aligned with the Git adapter path rules).
5. Malformed or truncated JSON fails parse — never treated as
   `NO_FINDINGS`.

Empty valid findings (`COMPLETED` + `NO_FINDINGS` + `findings: []` +
complete coverage) are distinct from incomplete/failed/stale results
(`UNDETERMINED`).

## CLI

Synthetic only (no network):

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

No publisher, memory store, orchestrator integration or live model parse
in this issue. Knowledge suggestions are validated structure only; AI must
never modify knowledge (architecture).
