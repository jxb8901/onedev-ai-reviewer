# Human feedback and continuous knowledge evolution

Approved direction. #80 (stable identity and feedback protocol) is
implemented in `0.3.0.dev2`; authorized collection/storage (#81)
is implemented in `0.3.0.dev4` (stacked on #80; live sync
fail-closed until the OneDev contract probe is recorded, see
below); memory/analytics #82, optional Web Service/Feedback UI
#98 and Webhook #99, evolution #83/#84. No active knowledge is
edited by any of this.

## Feedback contract (V0.3, #80 identity; #81 collection)

`src/oar/feedback.py` is the canonical identity/protocol contract
that #81 (collection/SQLite), #82 (memory/analytics) and #88
(source-aware integration) build on. It is pure and deterministic:
no I/O, no LLM call, no knowledge access.

### Stable identity

- Every Chinese summary publishes a public **run ID**
  (`R` + 24 hex chars) as mandatory renderer chrome and a public
  **finding ID** (`F` + 16 hex chars, deterministic `-2`/`-3`
  suffixes for byte-identical duplicates in one run) on every
  finding block; inline comments carry the same pair. Custom
  summary templates use finite placeholders and the renderer-owned
  identity block plus idempotency marker are appended when a
  template omits them, so a template can never drop the feedback
  address. The raw internal run nonce is never published.
- The run ID derives from the canonical binding: trusted server
  identity (normalized OneDev base URL; empty only for synthetic
  runs, credentials/query/fragment rejected), project/PR,
  source/target/merge-base SHAs, requested model alias, actual
  model, profile ID (empty = none), trusted-instructions digest,
  knowledge revision (empty = none pinned), the actual supplied
  knowledge item name/digest pairs plus overall knowledge digest,
  rule digest and supplied rule IDs, execution mode, and a digest
  of the internal per-run nonce. Repeat reviews, other models,
  profiles, servers, SHAs or knowledge therefore never collide;
  re-rendering one report is stable.
- The finding ID derives from the canonical finding alone
  (canonical severity, path, line range, normalized
  message/evidence, exact rule IDs; internal `F1`-style ids are
  excluded), so the same canonical finding is recognisable across
  runs/models for later analytics, while the *(run ID, finding ID)*
  pair is the unique feedback address. #88 source-aware findings
  bind through this same canonical form; delivered-source evidence
  identity stays #86/#88's manifest concern and must not fork a
  second finding identity.

### Grammar

```text
/oar-feedback RUN FINDING confirmed
/oar-feedback RUN FINDING false-positive
Reason: transaction ownership is upstream.
/oar-feedback RUN FINDING partial
Reason: only the timeout branch is affected.
/oar-feedback RUN FINDING severity P2
Reason: monitoring only.
/oar-feedback RUN FINDING accepted-risk
Reason: approved project constraint.
/oar-feedback RUN FINDING revoked
Reason: withdrawing my earlier feedback.
/oar-feedback RUN missed
Path: src/Example.java:156
Evidence: correlation map entry is created here.
Reason: correlation map is not cleaned on timeout.
```

One comment carries exactly one command. Reason is required for
false-positive, partial, severity, accepted-risk, revoked and
missed; missed also requires a repository-relative `Path`
(optional `:line`) and `Evidence`. Accepted-risk is a real finding,
never a false positive. The parser is strict and bounded (size,
lines, labels, ID formats, severity `P0`–`P3`): leading prose,
code fences, second commands, unknown labels/kinds and control
characters are rejected, and reason/evidence text is inert data —
never executed, evaluated, or sent to a shell or LLM.

### Append-only semantics

Original findings and the run binding are immutable records
(`RunRecord`, including publication outcome/marker/receipt).
Corrections and revocations are new append-only events with
trusted provenance (author/comment-revision IDs supplied by the
#81 collector, never parsed from comment text). Exact redelivery
is idempotent; the same comment revision with different content is
rejected, so edits must arrive as new revision events. Unknown run
or finding IDs and stale server/project/PR context fail closed.
State derivation: no feedback is `unreviewed` (unknown, not a true
positive); disposition and severity are orthogonal dimensions, so
each author holds one stance per dimension and a severity
correction never erases that author's disposition (or vice versa);
`revoked` withdraws the author's stance on both dimensions, and a
later event re-establishes only the dimension it states;
disagreement between authors is `conflicting` per dimension (never
last-writer-wins, adjudication is a later authorized step), with
the unambiguous dimension still readable; all-revoked is `revoked`.
Missed findings deduplicate per author/content.

### Collection and storage (#81 implemented, 0.3.0.dev4)

`src/oar/feedback_store.py` (ADR-023) persists the #80 binding and
canonical finding JSON unchanged in a local stdlib SQLite store:
`review_runs`, `findings`, `feedback_events`, `missed_findings`,
`source_references`, `comment_transitions`, `sync_checkpoints`,
`collection_runs` and `collection_audit` (schema v2; a v1 store is
migrated in place). Comment identity is scoped by (source, canonical
server, project, PR, comment ID), so the same numeric comment ID on
two servers -- or in a local import -- can never collide. Distinct
content revisions are stored once; every observed state change
(valid, invalid, non-feedback, unauthorized, deleted) is an
append-only transition, and only a comment's latest transition can
be active for derived state and stats. Editing back to an earlier
revision reactivates it, and editing feedback away into ordinary,
malformed or unknown text deactivates it without rewriting history. The store file is
owner-only (`0600`), separate from per-PR JSON and approved
knowledge/skill roots (both enforced), with schema migration
(future/corrupt stores refused), a configured size bound enforced
inside the batch transaction, and explicit operator retention
prune (`oar feedback prune --confirm`; never automatic). Pruning
first appends a `pruned` tombstone transition for every comment
whose latest transition points at an expiring run, so deleting
that run can never resurrect an earlier superseded revision
(e.g. a comment edited from a surviving run to the expiring run
stays inactive for the surviving run, across restart and
re-sync, until a fresh observation). No raw
prompts/reasoning or unnecessary source is stored; `oar feedback
stats` emits counts only and there is no public export.

Authorization comes only from trusted config: a project-scoped
allowlist of numeric OneDev user IDs. The author ID is read from
the API `userId` field (sync) or attested by the importing
operator (local import, with importer identity and file digest
recorded as provenance; a configured allowlist is still
enforced). Display names and claims inside comment text are never
read for authorization.

Live sync is explicit (`oar feedback sync --project … --pr-number
…`) and **fails closed** until trusted config records an
operator-verified contract (`feedback.verified_contract`: exact
server origin + exact version) after human acceptance probes the
actual OneDev 16.5.8 PR comment read/pagination, stable comment
ID, author ID and edit/delete observability. The collector
validates bounded pagination (duplicate/non-advancing pages,
unverifiable authors and bound overflow are incomplete, never
silently truncated), then ingests one transaction per batch
including the incremental checkpoint. Live sync collects a
complete listing, which is reconciled in full: an edit anywhere,
however far behind the checkpoint, is observed (the configured
overlap window only bounds partial listings, and even there an
already-known feedback comment is always reconciled). Edits,
edit-aways, deletions and restores are append-only transitions;
unauthorized/malformed/unknown/stale comments are audited without
storing their content, and removing an author from the allowlist
deactivates their feedback on the next sync until restored. Crash/restart therefore commits a whole
batch or none of it. Published/ambiguous live runs register
identity, originals and publication outcome automatically when
feedback is enabled (the V0.3 default; explicit
`feedback.enabled: false` opts out, and a dry-run/unpublished run
does not open, create or migrate the store); registration/sync
failure is a visible local
diagnostic and never changes a review outcome. No LLM calls, no
active knowledge changes.

Trusted local fallback: `oar feedback import --input file.json
--attested-by <operator>` with the bounded strict
`oar.feedback_import.v1` schema (run records whose identity is
recomputed from the #80 binding/canonical findings, plus feedback
records with attested author/comment IDs and PR context).

## Memory (V0.4, #82)
Retrieve only authorized, adjudicated, relevant evidence by project/scope/path/rule; exclude revoked/conflicting/unverified records. Optional bounded context, immutable snapshot, no extra review LLM calls, no override of mandatory enterprise policy. Candidate store isolated from active knowledge. Feedback coverage, precision on adjudicated findings, false discovery proportion, severity accuracy, known-defect recall on labeled corpus; distinguish model/profile/knowledge revision, tokens and latency. Unreviewed findings are not true positives.

## Evolution (V0.5 #83, V0.6 #84)
Separate opt-in batch pipeline: collect -> consolidate -> validate -> evaluate -> approve -> publish -> monitor/rollback. Candidates preserve source evidence and stable rule IDs; scope general/enterprise/project/memory. Compare old/new on matched model/profile/diff, human-labeled positive/negative/edge and independent held-out cases; no critical security/transaction regression; insufficient evidence blocks promotion. Human-approved internal Git PR, separate read/write credentials, immutable pinned revisions, stale-base rejection, atomic activation and rollback audit. V0.6 default disabled, allowlisted low-risk non-semantic edits/verified reference additions only; semantic/security/transaction/severity/exception/deletion changes always human approval. No automatic application code edits or PR merges.

Implemented CLI: `oar feedback sync/import/stats/prune` (#81).
Proposed later: oar evolve analyze/evaluate/propose; reuse existing planned knowledge publish/rollback commands. Cron/Control-M, no mandatory daemon, external DB, vector DB or framework. The approved optional V0.4 feedback service is independent of CLI/evolution jobs. Separate bounded evolution budgets, failure independent of normal review. #40 unique offline package/checksum/delta acceptance, Python 3.6.8 and maintained Python tests, human acceptance each phase.

## Optional Web Feedback (V0.4, #98/#99)
See [Feedback Web design](feedback-web.md). Renderer-owned links contain public run/finding identifiers only and open an authenticated GET form; OneDev 17.1+ OIDC is the sole required P0 browser authentication mode, with verified numeric author mapping and project/allowlist authorization; deliberate CSRF-protected POST validates canonical grammar/bound scope with trusted reviewer identity. Legacy 16.5.8 CLI remains independent; PAT/proxy identity auth deferred, no passwords or automatic fallback. New web-ui provenance uses the same #81 ledger and SQLite transactions, immutable originals, cross-channel same-author stance, orthogonal severity and disposition, conflict/revocation, audit and retention. Do not create duplicate bot feedback commands; OneDev comment sync retains its own authority. #99 verified signed webhook is only a secure, bounded hint for #81 REST reconciliation, never author proof; unverified or failed collection retains CLI/scheduled fallback. #82 provides shared scoped analytics (not a second interpretation by UI). V0.5/0.6 #83/#84 optional governance pages use existing validated approval, internal Git proposal, pin/rollback and risk policy; no automatic promotion or new review calls. Human probes and versioned offline delivery per #40.

## V0.4 work breakdown (Epic #103)
#82 decomposes into A1 #104 canonical queries/snapshot over #81, A2 #106 deterministic bounded review integration, A3 #108 shared analytics/CLI, A4 #109 isolated candidates with provenance, dedup, retention and risk. A2 must not add LLM calls, alter mandatory skills/policy or expose cross-project evidence. A3 exposes sample sizes and coverage; unreviewed findings are unknown, accepted risk is not a false positive, partial and severity outcomes have documented denominators, recall only on labeled corpus. #98 B3 #110 uses the same ledger, and B4 #111 reads A3; C1 #99 reconciles comments. Neither web nor memory activates knowledge. #112 regression/RC and #113 human acceptance compare memory on/off on matched PR/model/profile/revision, including false findings and known-defect recall; no numeric threshold has been approved. See [roadmap](roadmap.md) and Epic #103.
