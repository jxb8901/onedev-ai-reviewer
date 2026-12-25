# Inline review comments — V0.2.0 P1

Approved roadmap change: #42 Phase A and #43 Phase B precede custom templates and knowledge suggestions (#37). V0.1.0 remains unchanged. No memory/context expansion prerequisite.

## Phase A — verified anchors and navigation

Reuse existing review results and immutable merge-base/source/target diff evidence. Verify path, side, line/range and commit from actual diff hunks, including renames/additions/deletions. Never trust model-supplied URLs or line positions without verification. Generate supported, same-origin navigation links only from trusted configuration and encoded verified anchor values. Verify URL format on OneDev 16.5.8. If unknown or ambiguous, retain the finding and plain location with a reason. Preserve one Chinese summary comment, one LLM request, dry-run and publication guards.

Implemented in `0.2.0.dev9`:

- Anchors are computed from the review unified diff and immutable source/merge-base SHAs. Live wire `path`/`line` and canonical `path`/`start_line`/`end_line` are both accepted. There is no parallel result schema and no model URL field.
- Upstream OneDev `v16.5.8` source maps blob pages at `/{project}/~files` with indexed revision/path segments (`BaseUrlMapper`, `ProjectBlobPage`) and `position=source-` plus `PlanarRange` (`fromRow.col-toRow.col-tabWidth`, 1-based in the URL). Pull-request file changes map at `/{project}/~pulls/{number}/changes` with `old-commit`, `new-commit`, `path-filter` and `mark`. Phase A emits the immutable blob URL.
- Live findings have no side field. The source-side contract treats `line` as the new/source file line. The review system prompt, including default and json/native tool-mode prompts, tells the model to report source-commit path/line, use merge-base only for a whole-file deletion, and set `line` to null when no reliable source line exists. Old-side anchors are used only for verified deletions. A deleted line in a modified file stays a plain location.
- Links use the trusted `OAR_ONEDEV_URL` (live review) and encoded verified values only. Missing URL, binary files, out-of-range lines, unsafe paths, malformed hunks and ambiguous matches keep the finding with a plain location and a Traditional Chinese reason.
- Source-derived clickable links are labelled 來源推導連結，尚未實機驗證. The live internal 16.5.8 host was not probed. Do not treat the source-derived format as a verified production contract until a human opens the links on that host.

## Phase B — conditional native publication

Tagged OneDev `v16.5.8` source has no Code Comment create API. Tagged `v16.8.0` adds `GET /pulls/{id}/code-comments` and `POST /code-comments`. That source inspection is not a live host contract. No undocumented UI automation, DB writes, server patches or automatic upgrade.

Implemented in `0.2.0.dev11` behind trusted config, not a CLI flag:

- `publication.inline_comments.enabled` defaults to false; `max_comments` defaults to 20. `verified_contract` defaults to null.
- Enabling inline comments alone never authorizes writes. Dry-run and `--publish` stay authoritative. Inline writes also require an operator-verified deployment contract scoped to the actual server origin and exact live version.
- When enabled and that contract matches, OAR reuses #42 verified anchors, posts the Chinese summary first, then eligible inline comments using the 16.8.0 payload (`projectId`, `content`, `mark`, `compareContext`).
- Version `>=16.8` plus a GET list is not verification. Later versions are not assumed supported. If the contract is missing or does not match, or the list path is missing, publication stays summary-only with an explicit diagnostic and does not attempt undocumented writes.
- Identity and SHA are rechecked immediately before the summary write and each inline write. A missing freshness callback fails closed for inline publication. Stop on stale, definite or ambiguous failure. Receipts, the correlation marker and planned/created/skipped/capped/failed/unknown/not_attempted counts are reported. No blind retry, deletion or atomicity claim. Unanchorable or capped findings remain in the summary.

The live 16.8 host contract remains unverified until a human-approved test PR.

## Acceptance

Synthetic tests: anchors and side/line validation, renames/deletes/binary paths, URL encoding/escaping, fallback, one LLM request, dry-run zero writes, summary compatibility, supported/unsupported API, bounded writes, stale during publication, partial success and ambiguity, redaction and Chinese rendering. Human validates actual navigation and native UI placement/receipts on supported host. Python 3.6.8 stdlib. Each operator handoff follows #40 and the versioned acceptance policy. No production data in public repository. No merge/release approval implied.

## Revised product direction (epic #47)
OAR is a lightweight, policy-controlled, knowledge-driven, auditable advisory review engine, not a replacement for OneDev native AI agents. P0 #37 trusted profiles/instructions (templates secondary), #48 knowledge selection/manifest, #52 stable rule IDs and validated finding references, #53 lightweight A/B benchmark. P1 #42 navigation, #30 opt-in probe, #49 suggestions; P2 #43 native inline only if supported and selected, not a mandatory release feature when maintainer defers it. This supersedes inline-first ordering. #50/#51 mandatory delivery/acceptance; V0.1.0 unchanged. Baseline pilot after V0.1.0 acceptance before major investment; repeat with knowledge and use results to decide scope. See [benchmark protocol](review-benchmark.md). Supplied evidence is not proof of model reasoning or compliance. V0.3 memory and V0.4 bounded source expansion remain core; reuse native CI rather than duplicate platform automation.

Anchor resolution (#76) is deterministic: verbatim contiguous
evidence may resolve a missing/invalid line only on a unique exact
match within the verified file and eligible side. Ambiguous,
paraphrased, truncated, conflicting or wrong-side evidence falls back
to a verified file-only summary link with a bounded reason; such
findings are skipped for inline comments. Empty/whitespace (or
missing/non-string) production evidence is invalid supplied evidence
(`evidence_missing`) with the same file-only fallback -- only an
internal `evidence=None` call keeps legacy line-only anchoring, and
production publication/inline paths never synthesize it. Inline
eligibility and API gates are unchanged, and inline comments print
the resolved anchor.
