# Inline review comments — V0.2.0 P1

Approved roadmap change: #42 Phase A and #43 Phase B precede custom templates and knowledge suggestions (#37). V0.1.0 remains unchanged. No memory/context expansion prerequisite.

## Phase A — verified anchors and navigation

Reuse existing review results and immutable merge-base/source/target diff evidence. Verify path, side, line/range and commit from actual diff hunks, including renames/additions/deletions. Never trust model-supplied URLs or line positions without verification. Generate supported, same-origin navigation links only from trusted configuration and encoded verified anchor values. Verify URL format on OneDev 16.5.8. If unknown or ambiguous, retain the finding and plain location with a reason. Preserve one bilingual summary comment, one LLM request, dry-run and publication guards.

## Phase B — conditional native publication

First inspect exact tagged OneDev source and run approved human API probes. OD-3147 suggests native REST CRUD was added in 16.8.0; 16.5.8 support is unverified. If unsupported, mark native publication BLOCKED and seek maintainer decision. No private UI endpoints, browser automation, DB writes, server patches or automatic upgrade.

Once verified, reuse anchors and validated findings; retain authoritative summary and unanchorable findings. Explicit opt-in for multiple writes (exact CLI contract to be agreed). Build bounded deterministic plan, resolve authenticated identity, check PR identity and current source/target SHAs immediately before first and every subsequent write. Stop on stale, definite or ambiguous failure. Record per-item receipt/outcome and not-attempted items, correlate with immutable attribution and marker; no blind retry, auto-delete or atomicity claim. Separate review verdict from publication outcome. Manual reconciliation of ambiguous/partial writes. No automated resolve/reopen, replies or historical finding tracking in this phase.

## Acceptance

Synthetic tests: anchors and side/line validation, renames/deletes/binary paths, URL encoding/escaping, fallback, one LLM request, dry-run zero writes, summary compatibility, supported/unsupported API, bounded writes, stale during publication, partial success and ambiguity, redaction and bilingual rendering. Human validates actual navigation and native UI placement/receipts on supported host. Python 3.6.8 stdlib. Each operator handoff follows #40 and the versioned acceptance policy. No production data in public repository. No merge/release approval implied.
