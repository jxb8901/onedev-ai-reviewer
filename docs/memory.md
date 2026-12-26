# Read-only memory snapshots

Use oar.memory.query with the trusted absolute #81 path, canonical server,
project, current PR, exact path and rule, current numeric actor strings
and UTC clock. By default only the current PR is searched. An explicit
trusted project-specific authorized_prs tuple replaces that scope with up
to 64 historical PR numbers. Empty denies all. Never derive it from PR data.

Only active OneDev confirmed and false-positive adjudications are returned.
The immutable page carries original IDs, digest and ordered active event IDs,
without text. Read page.omission even when results are nonempty. A limit
means the result cap was reached, not proof of further matches. Process
32 relevant rows at a time in registration time descending and run/finding ID order,
at most 1024 matched findings, 64 KiB per finding and 2 MiB total JSON and selected
event strings. Fetch only matching finding events in transition order,
up to 100 per finding and 500 overall. Never adjudicate a partial history.
SQLite work is capped at approximately five million VM instructions.

Dry runs skip all memory I/O. For live reads reserve a trusted private
temporary area outside the checkout and knowledge roots. Only a bounded
local regular file and its WAL (64 MiB combined) are copied into an
owner-only temporary directory. SQLite opens the copy, never the original.
A rollback journal, source metadata change during copy, unsupported schema,
unavailable SQLite or read failure omits memory. This assumes a trusted
local filesystem with reliable change timestamps. Temporary copies contain
sensitive data and are cleaned on normal exit. Protect and clear abandoned
temporary directories after process crashes. Do not use these as backups.

The combined 64 MiB file budget matches the default ledger ceiling but
is lower than the optional 1 GiB configured maximum. Larger stores report
store-budget without creating a copy. Event existence and exact path/rule
matching precede the result limit, without requiring SQLite JSON1. The
2 MiB budget includes filter input and repeated matched JSON materialization.
Exhaustion returns filter-budget and no partial ranking.

No schema change. Missing and incompatible stores yield no evidence. Stop
writers and take a private verified SQLite backup before #81 opens and
migrates a v1 store. Validate schema and counts on a copy. To revert, stop
all clients and restore the matching backup and old binary together into
a clean directory without stale journal files. Reconcile later events from
authoritative sources. Never decrement user_version. Existing #81 prune
controls retention. Disabling this reader requires no database rollback.

## Optional live review (#106)

To opt in, configure feedback.allowlist for the project and set
feedback.memory_prs to a project map such as {"group/name": [7, 12]}.
This permits those source PRs for subsequent published reviews across
that project, on the configured server only. Omit the setting or remove a
project to disable. The current PR has no automatic grant. Never populate
these trusted settings from a checkout, model output or comment.

After fitting the original prompt and supplied rule manifest, the engine
queries once for changed paths and supplied rules (at most 128 each).
Each historical finding contributes only its first matching sorted rule,
a zero-based changed-path index and its past disposition. No source text,
actor names or feedback reasons enter this block. History is optional,
cannot supply a new rule and is omitted if the entire block does not fit
the existing prompt limits, eight records or 2 KiB. No extra model call.
Knowledge attribution includes a digest of the ordered evidence in the
memory item name and bounded omission codes in knowledge_skipped.
No eligible rule means no lookup. Dry runs never read history.

### Protected attribution

Dynamic tool protocols and source tools reserve the entire remaining budget
and omit memory before lookup. For published runs with memory configured,
the owner-only #81 store records a memory_audit_v1 manifest atomically on
first registration. Read manifest by consuming run_id locally only. It
contains inclusion and omission flags, the UTC lookup time for queries,
and ordered source run/finding IDs, finding digest, status and event IDs
when selected. The memory item suffix is SHA-256 of the UTF-8 Python
json.dumps of refs using default separators. Never publish the manifest.
History withdrawal does not change a past observation. Retention follows
the consuming run via cascade, even after earlier source evidence expires.
Registration failures are reported separately and leave no durable audit.

Additive projections use independent extension.* version keys in meta.
Back up the stopped ledger before opening with this version. Unknown
versions fail closed. Legacy v2 clients ignore extensions. Restore the
matching backup and binary for a complete storage rollback.

### Open RC acceptance item (#106)

Memory currently does **not** participate in JSON/native tool reviews
or when source tools are enabled. The dynamic-budget omission is a
conservative exclusion, not a calculated reservation. Synthetic published
reviews exercise dynamic retrieval under both protocols. On the actual
operator workflow, record the selected aliases/protocol, dropped memory,
mandatory policy/skill coverage, context accounting and calls with memory
on and off. If the intended workflow requires simultaneous retrieval,
keep this gate open until cumulative-budget integration is validated.
Do not weaken mandatory policy, skill or source limits to pass this gate.
