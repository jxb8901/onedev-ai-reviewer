# Read-only memory snapshots

Pass the trusted absolute #81 path, canonical server, project, PR, exact
finding path and rule, current numeric actor strings and UTC clock to
oar.memory.snapshot. Only active OneDev adjudications are eligible. The
newest 200 original findings within the age window are considered before
path and rule filtering. This intentionally favors omission. The result is
an immutable tuple with original IDs, digest and ordered active event IDs,
without comment text. A transaction fixes one view across concurrent edits.
A five-million SQLite instruction budget and 100 ms lock timeout bound work.
Callers must discard the snapshot on errors, including SQLite interruption.

No schema change. Missing and incompatible stores yield no evidence. Stop
writers and take a private verified SQLite backup before #81 opens and
migrates a v1 store. Validate schema and counts on a copy. To revert, stop
all clients and restore the matching backup and old binary together into
a clean directory without stale journal files. Reconcile later events from
authoritative sources. Never decrement user_version. Existing #81 prune
controls retention. Disabling this reader requires no database rollback.
