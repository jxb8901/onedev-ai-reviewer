# Human feedback and continuous knowledge evolution

Approved direction; future functionality, not a V0.2 RC2 gate. Issues #80–#84.

## Feedback contract (V0.3, #80/#81)
Publish a stable review run ID and finding ID in every Chinese summary, including custom templates. Bind to trusted server/project/PR, source/target/merge-base SHA, model/profile, knowledge revision and actual supplied digests. Preserve original finding and publication outcome. Distinguish repeated runs and models.
```text
/oar-feedback R2305-A81C F01 confirmed
/oar-feedback R2305-A81C F02 false-positive
Reason: transaction ownership is upstream.
/oar-feedback R2305-A81C F03 partial
Reason: only the timeout branch is affected.
/oar-feedback R2305-A81C F03 severity P2
Reason: monitoring only.
/oar-feedback R2305-A81C F04 accepted-risk
Reason: approved project constraint.
/oar-feedback R2305-A81C missed
Path: example.java:156
Reason: correlation map is not cleaned on timeout.
```
Illustrative syntax, not current CLI. Require reason for false-positive, partial, severity, accepted-risk and missed. Accepted risk is a real finding, not a false positive. Unreviewed is unknown. Corrections/revocations append-only; conflicting decisions require authorized adjudication, never last-writer-wins. No automatic promotion.

Verify OneDev 16.5.8 comment read/pagination/author identity and authorization in live environment before enabling sync. Trusted project-scoped reviewer/maintainer allowlist; never trust display name or comment claims. Fail closed on unverifiable identity, offer trusted local CLI import with provenance. Strict bounded parser; all comment text untrusted data. No new UI or native inline dependency. Incremental collection with overlap/checkpoint, idempotency, edits/deletions/revocations, transactional crash recovery. SQLite stdlib local store separate from existing per-PR JSON and skill roots; verify Python 3.6.8 sqlite availability. Logical review_runs, findings, feedback, missed_findings, knowledge_candidates, knowledge_revisions, evaluations. Minimize sensitive data, no raw prompts/reasoning or public export; access/retention/size controls.

## Memory (V0.4, #82)
Retrieve only authorized, adjudicated, relevant evidence by project/scope/path/rule; exclude revoked/conflicting/unverified records. Optional bounded context, immutable snapshot, no extra review LLM calls, no override of mandatory enterprise policy. Candidate store isolated from active knowledge. Feedback coverage, precision on adjudicated findings, false discovery proportion, severity accuracy, known-defect recall on labeled corpus; distinguish model/profile/knowledge revision, tokens and latency. Unreviewed findings are not true positives.

## Evolution (V0.5 #83, V0.6 #84)
Separate opt-in batch pipeline: collect -> consolidate -> validate -> evaluate -> approve -> publish -> monitor/rollback. Candidates preserve source evidence and stable rule IDs; scope general/enterprise/project/memory. Compare old/new on matched model/profile/diff, human-labeled positive/negative/edge and independent held-out cases; no critical security/transaction regression; insufficient evidence blocks promotion. Human-approved internal Git PR, separate read/write credentials, immutable pinned revisions, stale-base rejection, atomic activation and rollback audit. V0.6 default disabled, allowlisted low-risk non-semantic edits/verified reference additions only; semantic/security/transaction/severity/exception/deletion changes always human approval. No automatic application code edits or PR merges.

Proposed CLI (not implemented): oar feedback sync/stats, oar evolve analyze/evaluate/propose; reuse existing planned knowledge publish/rollback commands. Cron/Control-M, no daemon, external DB, vector DB or framework. Separate bounded evolution budgets, failure independent of normal review. #40 unique offline package/checksum/delta acceptance, Python 3.6.8 and maintained Python tests, human acceptance each phase.
