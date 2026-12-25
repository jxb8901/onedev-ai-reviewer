# Structured diagnostics (OAR-06)

Status: library and synthetic self-check implemented. Diagnostics span
all stages (architecture); this module is the shared correlation and
safe-logging surface. It does **not** claim a live OneDev or gateway
contract. Public fixtures are synthetic only.

## Execution status vs verdict

Architecture separates:

| Kind | Values | Owner |
|---|---|---|
| Execution status | `COMPLETED`, `INCOMPLETE`, `FAILED`, `STALE` | diagnostics (this module) |
| Review verdict | `NO_FINDINGS`, `CHANGES_SUGGESTED`, `CHANGES_REQUIRED`, `UNDETERMINED` | result validation (OAR-08; see [review-result.md](review-result.md)) |

Incomplete coverage, hard failure and stale identity must never be
treated as success. A completed run with no findings is still
`COMPLETED` with a separate verdict (later).

## Process exit codes

| Status | Exit code |
|---|---|
| `COMPLETED` | 0 |
| `INCOMPLETE` | 1 |
| `FAILED` | 2 |
| `STALE` | 3 |

**Confirmed for trusted CI** (Jeff 2026-12-18 Asia/Hong_Kong).
`oar diagnostics-demo` uses this mapping now. Existing subcommands
(`onedev-probe`, `git-diff`, `doctor`) keep their current conventions
until the review orchestrator adopts the shared table
(`onedev-probe`: COMPLETED→0, else→1; `git-diff`: error/truncated→1;
`doctor`: fail→1, unverified→2).

`DiagnosticSession.finalize()` derives status from stages + coverage.
An explicit status may only demote (worsen) that evidence — never
promote COMPLETED over incomplete/failed/stale stages or empty runs.
`CoverageInfo.mandatory_complete` defaults to **False**; callers must
set it True only after coverage is verified. Mandatory stage lists belong
to the review orchestrator (not this module).

## Correlated fields

A `DiagnosticReport` carries:

- **run_id** — opaque correlation id (`new_run_id()`)
- **stage** — per-stage records (`config`, `onedev`, `git`, `llm`, …)
- **identity** — source / target / merge-base SHAs (public view: lengths
  and short prefixes only)
- **model** / **actual_model** / **request_id**
- **duration_ms** — wall time for the session
- **coverage** — mandatory complete flag, truncation, omission reasons
- **http_status** and **cause_type** on failed stages
- chained exception text only in **trusted** views, still redacted

## Public vs trusted

- `public_dict()` / `to_json()` / `console_summary()` / default log lines:
  allowlisted keys, display-escaped identifiers, secret and prompt
  redaction, no full enterprise SHAs.
- `trusted_dict()`: exact identifiers and redacted cause text for local
  operators. Still must not be pasted into public issues or CI artifacts
  that leave the enterprise.

Raw prompts and credentials are never included by default. Pass known
secrets and prompt bodies into `DiagnosticSession` so redaction can
strip them from messages and causes.

## CLI self-check

Synthetic only (no network):

```sh
PYTHONPATH=src python3 -m oar diagnostics-demo --scenario failed
PYTHONPATH=src python3 -m oar diagnostics-demo --scenario incomplete --output /tmp/oar-diag.json
```

Scenarios: `completed` (exit 0), `incomplete` (1), `failed` (2),
`stale` (3). Failed scenario injects a synthetic token and prompt into
the exception path to prove redaction on the public JSON.

## Adapters

OneDev, Git and LLM adapters already attach stage / HTTP / request
metadata on their errors. `DiagnosticSession.record_exception()` reads
those attributes and optional `public_dict()` allowlists when present.
Full orchestrator wiring arrives with the review engine (OAR-07).

### Doctor / OneDev / LLM trusted local diagnostics (#32)

`oar doctor --connect` and LLM probe failures emit concise trusted local
lines: request method/path (and URL when known), HTTP status, Content-Type,
TLS verify/CA/security level, error message, and a redacted cause-type
chain. `oar doctor --debug` adds a full redacted traceback chain.
Credentials, `Authorization`, API keys, and raw request/response bodies
are never included. Public `public_dict()` views stay allowlisted and lean.

Version endpoints alone may accept bare version text or a JSON string;
all other OneDev APIs keep the strict JSON contract.

## LLM interaction observability (#56)

Review diagnostics stay on stderr. The stdout review report is unchanged.

- Default: concise `review_progress` / `review_call` / `review_usage` lines.
- `--debug`: per-call fields for alias, protocol, counters, latency,
  finish reason, validation, context base/cap/effective, output reserve,
  margin, estimated category tokens, remaining budget, reported usage
  and cumulative totals. Existing `--debug` traceback chains remain.
- Estimates, gateway-reported usage and unknown values stay distinct.
  Missing or malformed usage is `unknown`, never a fabricated zero.
  Reasoning and cache token subsets are reported separately and are not
  added to totals. Failed or unknown calls are accounted conservatively.
- `--debug --show-reasoning` may display gateway-returned reasoning only
  on a trusted interactive terminal. CI and non-TTY runs suppress it.
- Raw reasoning, prompts and tool payloads are never persisted or
  published. Secrets and terminal controls are redacted/sanitized.
- `--capability-evidence PATH` consumes a sanitized #30 probe report
  for the profile-resolved model alias (CLI / `OAR_MODEL` / profile
  default / config default). When the flag is omitted, review loads
  `models.<alias>.capability_evidence` if configured. A report for a
  different alias fails closed. An invalid CLI override does not fall
  back to the configured path. Unknown capability stays unknown. No
  extra LLM calls. No streaming.
- Debug `est_instructions` includes trusted profile and instruction
  text. Debug `est_skills` counts supplied #48 skill content, including
  skills selected by the active profile. Those bytes also count toward
  the prompt budget.

See [llm-gateway.md](llm-gateway.md) and [review-engine.md](review-engine.md).

Coverage diagnostics (#75) expose the structured `coverage_reason`
and limitation count (never limitation text), finish reason, and
bounded diff/prompt/context/output limit evidence where available, so
model-declared incomplete, diff truncation, input/tool budget and
output-length truncation are distinguishable without raw source,
secrets or reasoning.
