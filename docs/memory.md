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
