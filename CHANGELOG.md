# Changelog

All notable changes to OneDev AI Reviewer (OAR) are documented here.
Public entries describe synthetic/mock capabilities only; live OneDev and
gateway contracts remain unverified until internal probes succeed.

## [0.3.0-rc1] — V0.3.0 release candidate 1

Issues #89/#90 (parent epic #85; related #40): identity-only RC
allocation on the integrated `0.3.0.dev6` delivery (#86 immutable
source context, #80 stable finding/feedback identity, #87 bounded
source tools, #81 authorized feedback collection/SQLite, #88
source-aware review with default-on source tools/feedback and
capability-default tool protocol, #89 integrated regression),
after the accepted V0.2.0 baseline. No runtime behaviour change
from dev6. This is an RC for #90 human acceptance, **not** formal
0.3.0 or GA; only explicit human approval under #90 authorizes
formal release, and any fix after acceptance starts uses a fresh
rc2/rcN version and package (RC1 is immutable). Historical
acceptance documents (dev1–dev6 and earlier) are preserved
unchanged. No live OneDev, API or gateway behaviour is claimed
from synthetic tests, and no normal CI artifact is an operator
package; the operator package is built with `--acceptance` from
the merged delivered clean commit and retained with its checksum
and the [RC1 cumulative acceptance guide](docs/acceptance/0.3.0-rc1.md)
(checklist PENDING).

## [0.3.0.dev6] — V0.3.0 development delta 6 (integrated regression)

Issue #89 (parent epic #85; related #40): integrated regression and
versioned offline delivery preparation, stacked on #88
(`0.3.0.dev5`) after #86 (`0.3.0.dev1`), #80 (`0.3.0.dev2`), #87
(`0.3.0.dev3`) and #81 (`0.3.0.dev4`) on the `v0.3.0` integration
branch, reconciling the V0.2 accepted baseline and its regression
fixes. This delivery allocates the next unused immutable dev
version (`0.3.0.dev6`) and is **not RC1**: RC1 is allocated only
after this delta merges and all development gates pass on the
delivered clean commit; #90 human acceptance remains separate and
RC preparation does not authorize GA. Historical acceptance
documents (including dev1–dev5 and the V0.2 RC1/RC2 guides) are
preserved unchanged. No live OneDev, API or gateway behaviour is
claimed from synthetic tests, and no normal CI artifact is an
operator package.

- Integrated synthetic regression
  (`tests/test_v030_integrated_regression.py`): delivery identity
  and historical-guide preservation; CLI end-to-end source+skill
  retrieval with delivered-evidence citation, dry-run zero writes
  (no comment, no feedback-store registration), single authorized
  publication per run with automatic feedback registration,
  repeated-run identity (fresh run ID, stable finding ID) and
  multi-model identity separation, feedback import authorization (allowlisted accepted,
  non-allowlisted rejected) and sync fail-closed without a verified
  contract, stale-PR and partial/invalid-result zero writes, and
  cumulative recovery/tool budgets across mixed skill+source calls.
- Offline lifecycle: package-builder archives install, upgrade,
  downgrade, uninstall (preserve) and reinstall in temporary
  prefixes without overwriting operator config, knowledge,
  profiles, logs or the feedback store byte-for-byte; archive
  checksum, `VERSION`, `PACKAGE_META.txt` and installed
  `oar --version` agree.
- SQLite feedback store: schema v1→v2 migration with a pre-migration
  backup, restore-to-v1 and re-migration, backup/restore of a v2
  store, and non-destructive refusal of a newer-than-supported
  schema (rollback = restore the retained backup; see the dev6
  guide). Downgrading the package does not delete or rewrite the
  store.
- Default-on integration (reconciled onto the final dev5):
  source tools and feedback/SQLite are enabled by default, the
  tool protocol defaults to model capability evidence, default-on
  with no capability protocol degrades to single-shot with a
  diagnostic, and explicitly enabled source tools with protocol
  `none` (or enabled-but-unavailable evidence) fail closed. The
  integrated CLI regression additionally covers the default
  feedback store beside the config file across config-path
  expressions (relative `conf/config.json`, a bare cwd
  `config.json`, and absolute — all read back the same review
  registration, never `conf/conf/`), and a default-on dry-run
  that neither creates nor migrates the SQLite store.
- Regressions found by the integrated CLI scenario and fixed in
  dev5 (this delta carries the regression coverage): live
  source-tool runs always failed closed because the live path
  built the diagnostics `CommitIdentity` instead of the Git
  client's identity type required by the immutable source
  context; and a dry-run with feedback enabled opened (creating
  or migrating) the SQLite store despite registering nothing —
  the store is now opened only for published/ambiguous
  outcomes, so dry-run writes nothing.
- Matching [integrated delta acceptance guide](docs/acceptance/0.3.0.dev6.md)
  (checklist PENDING) with the cumulative dev1–dev6 matrix and RC1
  entry criteria. This is not formal 0.3.0 and not RC1.

## [0.3.0.dev5] — V0.3.0 development delta 5

Issue #88 (parent epic #85; related #40): integrate source-aware
review, evidence validation and cumulative budgets on the `v0.3.0`
integration branch. Merge order: #86 (`0.3.0.dev1`), #80
(`0.3.0.dev2`), #87 (`0.3.0.dev3`), #81 (`0.3.0.dev4`), then this
#88 delta (`0.3.0.dev5`); #89 integrated regression stacks on this
delta and #90 human acceptance remains required. No live OneDev or
gateway behaviour is claimed from synthetic tests.

- Trusted policy: `review.source_tools` in config and a
  boolean/object `source_tools` override in trusted profiles,
  enabled by default in V0.3 (explicit `enabled: false` preserves
  V0.2 behaviour). `tool_protocol` defaults to the selected model
  capability evidence `selected_protocol` when a profile omits it;
  explicit profile selection wins, default-on with no capability
  protocol stays single-shot with a diagnostic, and explicitly
  enabled with `none` fails closed. Live use still
  requires verified per-alias capability evidence. Protocol `none`
  remains single-shot per attempt, and enabled-but-unavailable
  source evidence fails closed instead of silently falling back.
- One shared controller: the complete verified diff, mandatory
  instructions and skills are supplied first, then skill tools and
  #87 source tools are offered through the existing #54/#55
  controller (no separate agent/selector). Related classes, callers,
  tests and config may be inspected only at the fixed old
  merge-base / new source commits; full-repository review is never
  claimed.
- Cumulative budgets/recovery: #79 rounds, requests, input/output,
  time, tool-result and serialized limits are shared across skill
  and source calls and recovery attempts, with the final response
  reserve retained. Attempt-local skill/source state resets on
  retry; undelivered or failed-attempt evidence is never reused.
- Evidence manifest/citations: only actually delivered evidence is
  recorded (tool, side, full commit, path/range, digest, status and
  truncation/exhaustiveness; no raw source). Finding `source_refs`
  (at most 8) must match delivered citable evidence exactly;
  denied/absent/undelivered/invented refs fail validation with zero
  writes. Rule citations and changed-diff anchor safeguards are
  unchanged: related unchanged source may support rationale in the
  Traditional Chinese summary but never silently becomes the
  finding location or inline PR anchor. Missing optional evidence
  is a limitation (#75); incomplete required coverage remains
  INCOMPLETE/UNDETERMINED with zero writes. Freshness, publication,
  telemetry and canonical feedback identity are preserved, with
  source refs bound into finding identity only when present.
- Feedback/SQLite is likewise enabled by default in V0.3
  (explicit `feedback.enabled: false` opts out; allowlist and
  verified-contract gates unchanged). The store defaults to
  `feedback.sqlite3` beside the trusted config file, normalized
  to an absolute path at load time -- including a relative
  `conf/config.json` (never `conf/conf/`) and a bare cwd
  `config.json` (beside it, not the home data directory) -- and
  relative `store_path` values resolve the same way, so the
  review path and `oar feedback` always open the same store.
  A dry-run/unpublished run does not open, create or migrate
  the store (`skipped:not-published`).
- Matching [delta acceptance guide](docs/acceptance/0.3.0.dev5.md).
  This is not formal 0.3.0.

## [0.3.0.dev4] — V0.3.0 development delta 4

Issue #81 (parent epic #85; related #40): authorized OneDev
feedback collection and durable SQLite store, on the `v0.3.0`
integration branch after #86 (`0.3.0.dev1`), #80
(`0.3.0.dev2`) and #87 (`0.3.0.dev3`); version-identity
entries reconciled against the merged dev3 delta on this
same PR. Live OneDev comment collection is **not**
claimed verified: sync fails closed until human acceptance
probes the 16.5.8 comment read/pagination/author contract and
trusted config records it for the exact server/version.

- Store (`src/oar/feedback_store.py`, ADR-023): local stdlib
  SQLite (the approved #81 exception to the no-DB rule; no
  external service), owner-only file, schema migration with
  future/corrupt refusal, size bound with batch rollback,
  explicit retention prune (a `pruned` tombstone transition is
  appended before deleting an expiring run, so pruning the latest
  cross-run target never resurrects a superseded revision),
  separate from per-PR JSON and
  approved knowledge/skill roots. Persists review_runs,
  findings, feedback events, missed_findings, source
  references, publication identity/outcome, sync checkpoints,
  collection runs and audit; no raw prompts/reasoning or
  unnecessary source, counts-only stats, no public export.
- Collection: explicit `oar feedback sync` with trusted
  project-scoped numeric user-ID allowlist (author from the API
  `userId`, never display name or comment claims), bounded
  validated pagination (non-advancing/duplicate pages and
  unverifiable authors fail closed, never silent truncation),
  incremental checkpoint (complete listings reconciled in full;
  overlap bounds partial listings only and never skips a known
  feedback comment), duplicate-safe idempotency, comment identity
  scoped by source/server/project/PR so identical comment IDs on
  different servers never collide, edits/edit-aways/deletions/
  restores as append-only state transitions (schema v2, v1 stores
  migrated; only the latest transition is active),
  revocations/conflicts auditable, never silent
  last-writer-wins. Per-comment unauthorized/malformed/
  unknown/stale rejections are audited without storing content.
  One transaction per batch including checkpoint, so
  crash/restart commits all or nothing.
- Trusted local fallback: attested `oar feedback import`
  (`oar.feedback_import.v1`, bounded strict schema, run identity
  recomputed from the #80 binding/canonical findings,
  allowlist enforced when configured, importer + file digest
  provenance recorded).
- Review integration: published/ambiguous live runs register
  identity/originals/publication outcome automatically when
  trusted `feedback` config is enabled (enabled by default in
  V0.3 from dev5, SQLite store defaulting beside the config file;
  explicit `enabled: false` opts out);
  registration failure is a visible local diagnostic
  (`feedback_registration:`) and never changes the review or
  publication outcome. No LLM calls, no active knowledge edits.
- Matching [delta acceptance guide](docs/acceptance/0.3.0.dev4.md).
  This is not formal 0.3.0: #88 integration, #89 integrated
  regression and #90 human acceptance remain required.

## [0.3.0.dev3] — V0.3.0 development build 3

Issue #87 (parent epic #85; related #40), on the `v0.3.0`
integration branch after #86 (`0.3.0.dev1`) and #80
(`0.3.0.dev2`). Matching
[delta acceptance guide](docs/acceptance/0.3.0.dev3.md). Human
acceptance has not been executed; the checklist starts PENDING.
Version note: reconciled against the merged `0.3.0.dev2` (#80)
identity entries before merge; #81 follows as `0.3.0.dev4`.

- Bounded source tools (`src/oar/source_tools.py`):
  `get_file_content(side, path, optional line range)`,
  `list_files(side, optional safe prefix, offset/limit)` and
  `search_code(side, literal query, optional prefix, offset/limit)`
  registered on the shared read-only tool registry/policy (#54) over
  the #86 immutable source context. Explicit `old`/`new` side only;
  no arbitrary regex, shell, glob, network, refs, working tree or
  path access; no symbol index, parser or separate DB. The optional
  file-diff convenience tool remains deferred (not a release gate).
- Deterministic tree-order listing/pagination and literal
  case-sensitive search (tree order, line, column; repeated
  occurrences separate) with truthful `has_more`/`next_offset`,
  `scan_complete`/`exhaustive`, attempted/readable/omitted counts
  (attempted bytes include decode-denied blobs) and
  `omitted_by_reason`. Binary, oversized, non-regular and
  unsupported-encoding files are explicit omissions/denials; truncated
  or non-exhaustive results are never exhaustive search.
- Trusted `SourceToolLimits` with hard ceilings cap page/result
  counts, offset, query length, entries/bytes scanned and excerpt
  size. Every serialized result including JSON framing is validated
  against the effective output cap and shrunk truthfully (whole
  lines/entries/matches, shorter excerpts) rather than overflowing.
  Evidence identity (side, full SHA, path, line range, digest) is
  reused from #86; search match identity digests the exact full line
  (computed once per line, not per match), and the search match loop
  checks the overall deadline periodically, including at the page
  limit, reporting overruns as truncated/timeout with partial
  evidence.
- `src/oar/source_context.py` gains bounded tree enumeration and
  literal search; `src/oar/clients/git.py` gains a full-object-id
  `tree_entries_at` primitive (one bounded `ls-tree -r -l -z` local
  object read, literal prefix, partial output explicitly truncated).
  No LLM, publication, configuration or CLI changes; live-review
  wiring is #88.
- Synthetic tests (`tests/test_source_tools.py`) cover registry
  contract, old/new/range/rename/deletion, traversal/injection,
  symlink/gitlink/binary/encoding denials, literal vs regex search,
  repeated matches, huge results, entry/byte scan budgets,
  deterministic pagination, excerpt/output framing bounds, timeout
  (including long-line many-match and mock-clock deadline cases) and
  sanitized Git failure, malformed entries and zero mutation, on
  Python 3.6.8-compatible stdlib only.

## [0.3.0.dev2] — V0.3.0 development delta 2

Issue #80 (parent epic #85; related #40): stable finding identity
and human feedback protocol. Merge order: #86 (`0.3.0.dev1`)
lands on `v0.3.0` first; this delta builds on that integrated
baseline. Authorized OneDev collection and durable SQLite storage
remain #81; no live feedback ingestion is claimed.

- Identity (`src/oar/feedback.py`): every Chinese summary
  publishes a public run ID (`R` + 24 hex) as mandatory
  renderer chrome and a public finding ID (`F` + 16 hex) on every
  finding block and inline comment, including custom summary
  templates (finite placeholders; identity block and marker are
  appended when a template omits them). The run ID binds trusted
  server/project/PR, source/target/merge-base SHAs,
  requested/actual model, profile, trusted-instructions digest,
  knowledge revision and actual supplied knowledge item digests;
  repeat runs and multiple models never collide and the raw
  internal run nonce is never published. Finding IDs derive from
  the canonical finding, so identical findings are recognisable
  across runs while the (run, finding) pair is the unique
  feedback address; #88 reuses this canonical identity.
- Protocol: strict bounded `/oar-feedback RUN FINDING
  confirmed|false-positive|partial|severity P0..P3|accepted-risk|revoked`
  and `/oar-feedback RUN missed` with `Path:`/`Evidence:`; reason
  required for negative/partial/severity/risk/revoked/missed;
  accepted-risk is not a false positive. Comment text is inert
  data, never executed or sent to an LLM. Originals are
  immutable, corrections/revocations append-only, cross-author
  disagreement is conflicting (never last-writer-wins), and
  unreviewed/revoked/unknown/stale states are distinguished.
- No extra LLM calls, no active knowledge edits, no config
  changes. Matching [delta acceptance guide](docs/acceptance/0.3.0.dev2.md).
  This is not formal 0.3.0: #81 collection, #89 integrated
  regression and #90 human acceptance remain required.


## [0.3.0.dev1] — V0.3.0 development build 1

Issue #86 (parent epic #85; related #40), first source-track
prerequisite on the `v0.3.0` integration branch, based on the
immutable `0.2.0-rc2` baseline. Matching
[delta acceptance guide](docs/acceptance/0.3.0.dev1.md). Human
acceptance has not been executed; the checklist starts PENDING.

- Immutable source context (`src/oar/source_context.py`): a minimal
  read-only adapter over the existing verified PR repository and the
  captured `CommitIdentity`. Construction re-verifies that the
  source/target/merge-base ids are full object ids of existing
  commits in that repository and that the captured merge-base is the
  unique merge-base of the captured target and source. Callers may
  name only the explicit `old` side (merge-base) or `new` side
  (source), a repository-relative path and an optional 1-based line
  range — no refs, short SHAs, HEAD, remote URLs, filesystem paths,
  shell, checkout, fetch or working-tree reads.
- Path/tree validation rejects traversal, absolutes, option-injection
  and pathspec-magic prefixes, backslashes, control characters and
  `.git` segments, and denies symlink, gitlink/submodule, directory
  and other non-regular entries (including symlink/gitlink
  ancestors), binary content, non-UTF-8 encoding and oversized files
  with bounded, sanitized denials. Executable regular files remain
  readable; glob characters in names are matched literally.
- Shared result/evidence contract for #87/#88: `complete`, `absent`,
  `denied` and `truncated` (line/byte result cap, cut at a line
  boundary) are distinguished with stable reason codes, and returned
  content carries evidence identity (side, full commit SHA, path,
  returned line range, SHA-256 content digest) plus whole-file digest
  and line/byte counts. Public result mappings exclude raw source
  text, internal repository paths, stderr and credentials.
- Git access reuses the existing trusted subprocess internals
  (argv-only, scrubbed environment, hooks disabled, replace-objects
  and lazy fetch disabled, bounded stdout/stderr) with a per-read
  overall deadline threaded through `ls-tree`/`cat-file` object
  reads: sequential subprocesses (including the two `cat-file`
  header calls) share one monotonic deadline and receive only the
  remaining time, and decode/slice post-processing is checked
  against the same deadline, so timeouts cannot accumulate past
  the caller's bound. The adapter starts no network operation, so
  the #74 TLS policy is neither needed nor bypassed. No LLM,
  tool-controller,
  publication, configuration or CLI changes.
- Synthetic tests (`tests/test_source_context.py`) cover old/new
  revisions, changed working tree/HEAD ignored, deleted/renamed/
  added files, traversal and option injection, symlink/gitlink
  (including ancestors), binary/unsupported-encoding/oversized
  files, truncation, invalid sides/refs/identities, timeout and
  sanitized Git failures, malformed objects, repository scoping and
  no mutation, on Python 3.6.8-compatible stdlib only.
## [0.2.0-rc2] — V0.2.0 release candidate 2

Issues #74/#75/#76/#77/#79 in one PR (RC1 acceptance blockers under #51;
related #40): align OneDev Git TLS policy and improve Git diagnostics /
doctor (#74); clarify diff coverage semantics and diagnose incomplete
reviews (#75); deterministic diff anchor resolution (#76); uppercase
Rule IDs (#77). Live review
previously failed before diff/LLM/publication at `ls-remote` (Git exit
128, weak EE certificate) because REST used the configured
`tls.onedev` policy while Git HTTPS used host defaults.

- Scoped TLS: `ls-remote`, bare clone, controlled fetch and publish
  freshness checks apply the trusted `tls.onedev` verify / `ca_file` /
  `security_level` settings to the exact configured OneDev HTTPS
  origin only, per subprocess, via URL-scoped
  `git -c http.<origin>.sslVerify/sslCAInfo/sslCipherList` overrides.
  Verification stays on by default; `verify=false` only when explicitly
  configured (with warnings), never as an automatic downgrade or
  insecure retry. Redirects are refused for the scoped origin and
  submodule recursion is disabled, so the policy cannot leak to other
  remotes. Global/system/repository Git config and OS crypto policy
  are never mutated; the operator credential helper still applies and
  REST tokens are never injected. `GIT_SSL_*` / `GIT_CONFIG*` /
  askpass environment overrides are dropped. The permanent fix remains
  replacing the weak server certificate with a compliant certificate
  and trusted CA; any `verify=false` exception is temporary, approved
  and must be removed afterwards.
- Diagnostics: Git failures expose stage, exit status, command, safe
  remote/ref and a bounded sanitized stderr excerpt, classified as
  TLS / authentication / authorization / DNS / connectivity / timeout /
  missing-ref / unknown where evidence permits. Credentials, URL
  userinfo, tokens and sensitive query values never appear in normal,
  debug or doctor output. Fail-closed review/publication is unchanged.
- Doctor: explicit opt-in read-only `oar doctor --check git --project
  <path> [--git-ref <ref>]` runs the same `ls-remote` policy path; it
  is not part of the default/offline suite, makes no LLM calls and no
  OneDev writes.
- Synthetic tests cover verify=true/default, approved verify=false,
  custom CA, unrelated-origin/redirect isolation, no persistent Git
  config mutation, ls-remote/clone/fetch consistency, credential-helper
  preservation, classification/redaction and the doctor probe.
- Coverage semantics (#75): `complete` means every supplied changed
  path/hunk in the evidence-gated diff was reviewed; missing external
  context alone is not incomplete and is recorded as bounded
  `coverage_limitations` (limitation text never published; the
  summary labels coverage as supplied-diff completeness and shows
  only a bounded limitation count, so full-context confidence is
  not overstated). Model-declared incomplete
  carries a structured `model_*` `coverage_reason`; engine sources are
  distinguished (`diff_truncated`, `input_budget`, `tool_budget`,
  `output_length`, …). Independently validated partial findings are
  preserved for local viewing only, marked incomplete/unverified,
  never published and never a passing verdict. Reports/diagnostics
  expose coverage reason/limitation count, finish reason, reported
  usage and bounded diff/prompt/context/output limit evidence.
- Anchor resolution (#76): evidence must be verbatim contiguous whole
  lines from the verified diff. A missing/invalid line with a unique
  exact evidence match resolves deterministically; a valid line whose
  evidence does not match exactly at that range, and ambiguous /
  paraphrased / truncated / wrong-side evidence, fall back to a
  verified file-only link with a bounded reason and provenance.
  Empty/whitespace (or missing/non-string) production evidence is
  invalid supplied evidence (`evidence_missing`), not legacy
  absence; only internal `evidence=None` keeps line-only anchoring.
  Unverified model lines are no longer re-displayed. Inline
  eligibility/API gates are not weakened; inline comments print the
  resolved anchor.
- Uppercase Rule IDs (#77): rule ID validation is now
  `[A-Za-z][A-Za-z0-9_-]{0,63}` with exact case-sensitive identity;
  lowercase IDs remain valid and are never normalized. Skill, profile
  and reference IDs stay lowercase. Exact duplicates and case-only
  collisions are rejected with skill + ID diagnostics. The starter
  knowledge guide's eight skills / 92 rules now use conventional
  uppercase IDs (`GEN-001`, `SQL-001`, `JAVA-001`, …) and are
  validated through the actual loader in tests. Deployed knowledge is
  not rewritten automatically; older builds reject uppercase IDs.
- Bounded review recovery (#79): trusted `review.recovery`
  (`enabled` default true, `max_retries` default 1, hard-bounded
  0..3) restarts the whole attempt under one shared allowance across
  transport and validation failures, with no adapter/controller
  internal retries. One unambiguous single JSON fenced object is
  deterministically unwrapped before strict schema validation.
  Eligible only: malformed/empty JSON, model-declared incomplete
  coverage of the fully supplied diff, output length when the
  cumulative budget permits, and transient HTTP 429/5xx with bounded
  backoff. No retry for missing/truncated input, invalid config,
  Git/auth, schema/finding-evidence failures, timeouts, exhausted
  budget or publication. Restarts reuse the immutable diff/model/
  profile/knowledge/prompt/protocol, roll back attempt-local tool
  supplies/citations, preserve cumulative call/token/time accounting
  checked before every call (unknown usage conservative), and only
  the final validated complete result can publish (at most once;
  dry-run zero writes). Sanitized per-attempt recovery telemetry.
  Disabled preserves single-attempt behaviour.
  Matching [delta acceptance guide](docs/acceptance/0.2.0-rc2.md).
  This is not formal 0.2.0: #51 human acceptance/approval is still
  required, RC1 stays immutable, and further fixes use rc3/rcN. No
  live OneDev/Git success is claimed until human verification.

## [0.2.0-rc1] — V0.2.0 release candidate 1

Release-candidate preparation for human acceptance #51 (parent #47),
based on the integrated regression delivery `0.2.0.dev12` (#50). No
runtime behavior change from `0.2.0.dev12`; this version aligns VERSION,
runtime, README, changelog, acceptance index and the matching
[acceptance guide](docs/acceptance/0.2.0-rc1.md) for the #51 cumulative gate:
both aliases, at least five representative real PRs, V0.1.0 regression,
verified links, native inline only on an operator-verified supported
contract, profiles/templates, knowledge selection/suggestions, #52
traceability, #30 capability matrix, #56 observability and a bounded
opt-in synthetic probe. #53 remains optional and non-gating; #43 needs a
recorded maintainer decision only if unsupported/deferred. This is not a
formal 0.2.0 release: explicit human approval under #51 is still
required, and any fix after acceptance starts uses a fresh rc2/rcN
version. Live gateway and OneDev contracts are not claimed from
synthetic tests.

## [0.2.0.dev12] — V0.2.0 integrated regression and offline delivery

Issue #50 (parent #47): integrated regression over the merged V0.2.0
builds `0.2.0.dev1`–`0.2.0.dev11` — #30 capability probe/evidence,
#54 bounded tool controller, #48 skill registry/catalog/manifest,
#37 trusted profiles/instructions, #56 LLM observability, #55 skill
retrieval, #52 rule IDs, #67 configured capability evidence, #42
verified anchors/navigation, #49 knowledge suggestions and optional
#43 native inline publication. Adds
`tests/test_integrated_regression.py`: one synthetic live-CLI scenario
for both aliases combining profile selection, mandatory/optional
skills, explicit JSON retrieval, rule-ID validation, a knowledge
suggestion, Traditional Chinese presentation, stderr debug telemetry
and dry-run zero writes, plus publish with inline enabled but
unverified falling back to exactly one summary comment. Delivery
identity (VERSION, runtime, README, changelog, acceptance index and
guide, packaged synthetic samples) is regression-tested. No runtime
behavior change. #53 remains optional and is not a delivery gate.
This is a development acceptance build, not a formal RC: RC/final
numbering and release approval stay with human acceptance #51.
Matching [acceptance guide](docs/acceptance/0.2.0.dev12.md). Does not
reuse `0.2.0.dev1` through `0.2.0.dev11`. Live gateway and OneDev
contracts are not claimed from synthetic tests.

## [0.2.0.dev11] — V0.2.0 optional native inline publication

Issue #43 Phase B (parent #47): trusted
`publication.inline_comments.enabled` (default false) and
`max_comments` (default 20, integer 1..100). Enabling inline comments
alone never authorizes writes. Dry-run and existing `--publish`
authorization stay authoritative. Disabled or omitted config keeps
summary-only publication. Inline writes also require
`publication.inline_comments.verified_contract` recording the
operator-verified server origin and exact version. Version strings
must match exactly after trimming; a suffix or extra component is
not a match. A recorded and live version below 16.8.0 stays
summary-only. Version `>=16.8` plus a GET list is not verification,
and later versions are not assumed supported. Unsupported or unverified live behavior stays
summary-only with an explicit diagnostic and never attempts
undocumented writes.
Eligible findings reuse #42 verified anchors; unanchorable or capped
findings remain in the Chinese summary. Knowledge suggestions from
#49 stay in that summary. No extra LLM call. Identity and SHA are
rechecked immediately before the summary and each inline write.
Publication receipts, the correlation marker and inline counts are
reported. Publication failures keep the review verdict. No blind
retry or deletion. The live 16.8 host contract is
**not** verified. This build does not reuse `0.2.0.dev2` through
`0.2.0.dev10`. Matching
[acceptance guide](docs/acceptance/0.2.0.dev11.md). This package
includes the merged #49 knowledge-suggestion build `0.2.0.dev10`
and the #42 Phase A build `0.2.0.dev9`.

## [0.2.0.dev10] — V0.2.0 knowledge suggestions

Issue #49 (parent #47): after knowledge selection, a review may emit
structured advisory suggestions with id, action, target, related
findings, title, proposed content and rationale. Targets are skill
IDs and approved reference IDs. Path targets, executable assets and
unknown IDs are isolated so otherwise valid findings stay
available and publishable.
Optional `rule_ids` preserve traceability against supplied rule
content. Suggestion headings, labels and action display labels are
Traditional Chinese, matching finding presentation. Schema keys,
action enums and IDs stay unchanged. Humans edit knowledge; OAR never
writes skills. Rejection diagnostics keep the original suggestion
index across isolation passes.
Suggestions use the same review completion and do not add an LLM
call by default. Paths, schema and bounds are validated and output
is escaped. Findings and publication guards are unchanged. This
build includes #42 Phase A from 0.2.0.dev9. Does not reuse
`0.2.0.dev2` through `0.2.0.dev9`. Matching
[acceptance guide](docs/acceptance/0.2.0.dev10.md). Live gateway and
OneDev contracts are not claimed.

## [0.2.0.dev9] — V0.2.0 verified finding anchors and code navigation

Issue #42 Phase A (parent #47): derive path, side, line/range and
immutable commit anchors from merge-base-to-source diff hunks,
including renames, additions, deletions, binary files and special-
character paths. Live wire findings (`path`/`line`) and canonical
result findings (`path`/`start_line`/`end_line`) are inspected
without a parallel schema. The default, sample and json/native
system prompts instruct the model to report source-commit path/line,
use merge-base only for a whole-file deletion, and set `line` to
null when no reliable source line exists. Model-supplied URLs and
unverified lines never become links. Live findings use a source-side contract;
old-side anchors are used only for verified deletions. The
Traditional Chinese summary keeps every finding; clickable blob
locations are added only when the hunk anchor and a trusted OneDev
base URL produce an encoded same-origin URL, and those links are
labelled as source-derived and unverified. Otherwise the finding
stays with a plain path/line and a reason. Summary-only publishing,
no extra LLM call, one POST, dry-run, coverage, stale guards,
redaction and bounded rendering are unchanged. Native inline
publication remains Phase B (#43).

The blob URL shape is taken from upstream OneDev `v16.5.8` source
(`/{project}/~files/{commit}/{path}?position=source-...`). The live
internal host link contract is **not** verified. This build does not
reuse `0.2.0.dev2` through `0.2.0.dev8`. Matching
[acceptance guide](docs/acceptance/0.2.0.dev9.md). This package
includes the merged #67 configured capability-evidence build
`0.2.0.dev8`.

## [0.2.0.dev8] — V0.2.0 configured per-alias capability evidence

Issue #67: each existing model alias may set an optional trusted
`capability_evidence` path. After CLI/`OAR_MODEL`/profile/config alias
resolution, review uses explicit `--capability-evidence`, then the
configured path for that alias, then absent. Relative configured paths
resolve against the `config.json` directory; absolute paths work.
There is no directory scan or cross-alias fallback. The existing
bounded regular-file reader, strict schema, alias validation,
redaction and live protocol gate are reused. An invalid CLI override
does not fall back. Missing, invalid or mismatched evidence, or an
unverified requested capability, fails closed for live `json`/`native`
before LLM calls or publication. Protocol `none` without evidence
stays single-shot. Explicit evidence keeps existing validation.
Evidence does not select or enable a protocol. Mock behavior and
reasoning continuation policy are unchanged. Doctor validates
configured evidence offline with sanitized diagnostics and does not
mutate config. No automatic probe, model switch, extra LLM call or
new persistent state. Matching
[acceptance guide](docs/acceptance/0.2.0.dev8.md). Does not reuse
`0.2.0.dev2` through `0.2.0.dev7`. Live gateway and OneDev contracts
are not claimed.

## [0.2.0.dev7] — V0.2.0 rule IDs and finding traceability

Issue #52 (parent #47): stable operator-defined skill `rule_ids`,
duplicate and invalid ID rejection, and a digest of the exact supplied
rule content. Findings may optionally cite `rule_ids`. Citations are
validated against skill/reference bodies actually supplied in that
run, including dynamically delivered `get_skill` / `get_reference`
content, not against catalog metadata alone. Catalog-only, unknown,
denied, undelivered, and budget-omitted rule IDs fail closed. Generic
findings are not force-mapped. If the supplied-rule manifest exceeds
the prompt budget or a fixed item/byte bound, the engine prunes the
whole optional skill group, including required references, and
reconciles the manifest. That attach measurement uses the review tool
protocol, so a near-limit `json` or `native` prompt prunes the same
optional group instead of failing the later prompt check. Supplied coverage is not treated as proof of
reasoning or compliance. Legacy findings without `rule_ids` remain
valid. Traditional Chinese rendering, stale publication guards and
redaction are unchanged. This build includes #55 retrieval from
0.2.0.dev6. Does not reuse `0.2.0.dev2` through `0.2.0.dev6`. Matching
[acceptance guide](docs/acceptance/0.2.0.dev7.md). Live gateway and
OneDev contracts are not claimed.

## [0.2.0.dev6] — V0.2.0 read-only skill retrieval

Issue #55 (parent #47): `get_skill` and `get_reference` retrieve
authorized catalog IDs only. Mandatory skills and required references
still load deterministically. Optional skills and optional references
may be retrieved on demand during review when a trusted profile
explicitly selects `json` or `native`. Default review stays
single-shot with protocol `none` when no tool is needed. The
controller never switches protocols. Supplies are committed after the
following LLM completion succeeds. A later failed turn aborts only the
undelivered batch; earlier delivered skills stay supplied. Omission reasons and tool results (without skill bodies) are
recorded on the #48 manifest, including SHA256 digests from the run
snapshot. Tool-enabled review uses the adapter output cap and does not
invent a 16000-token default. Paths, scripts,
writes, vector DBs and agent frameworks are rejected. Live `json` /
`native` still require verified per-alias #30 evidence; unknown stays
blocked. This build includes the merged #54 controller, #48 registry,
#37 profiles and #56 debug CLI. It does not implement #52 finding
rule-reference validation. Matching
[acceptance guide](docs/acceptance/0.2.0.dev6.md). Does not reuse
`0.2.0.dev2`, `0.2.0.dev3`, `0.2.0.dev4` or `0.2.0.dev5`. Live gateway
and OneDev contracts are not claimed.

## [0.2.0.dev5] — V0.2.0 Phase 1 LLM observability

Issue #56 (parent #47): non-streaming LLM interaction telemetry.
Default review runs emit concise progress and a usage summary on
stderr; `--debug` adds per-call diagnostics. The stdout review report
is unchanged. Estimates, gateway-reported usage and unknown values stay
distinct; missing or malformed usage is `unknown`, never a fabricated
zero. Reasoning and cache token subsets are not added to totals.
Failed and unknown calls are accounted conservatively. `--debug
--show-reasoning` displays only gateway-returned reasoning on a
trusted interactive terminal and is suppressed in CI/non-TTY. Raw
reasoning, prompts and tool payloads are not persisted or published.
`--capability-evidence` consumes sanitized #30 probe JSON for the
profile-resolved model alias; required reasoning continuation stays in
transient memory only when that evidence says `required`. Debug
`est_instructions` includes trusted profile/instruction text and
`est_skills` counts supplied #48 skill registry content, including
profile-selected skills. No extra LLM calls and no streaming. Live and
mock `oar review` stay single-shot. This build includes the merged
0.2.0.dev2 tool controller (#54), 0.2.0.dev3 skill registry (#48), and
0.2.0.dev4 trusted profiles (#37). Matching
[acceptance guide](docs/acceptance/0.2.0.dev5.md) covers the merged
#54, #48 and #37 conditions plus this #56 delta. Live gateway and
OneDev contracts are not claimed. Does not reuse `0.2.0.dev2`,
`0.2.0.dev3` or `0.2.0.dev4`.

## [0.2.0.dev4] — V0.2.0 trusted profiles and review instructions

Issue #37 P0: trusted project profiles and bounded UTF-8 review
instructions. Profile selection is explicit CLI `--profile`, then
trusted project mapping, then default profile. Model selection is
explicit CLI / `OAR_MODEL` / profile default / config default.
Instructions supplement immutable safety, schema and the fixed
Traditional Chinese locale contract; they count toward the prompt
budget and do not add an LLM call. This package includes the merged
#54 tool controller and #48 skill registry. Profiles select skill
roots and IDs through that registry. Live and mock review stay
single-shot with protocol `none`; non-`none` tool protocols fail
closed. Skill and combined provider prompt estimates include trusted
operator instructions. Profile and instruction files open
non-blocking and must be regular files. Custom Markdown templates remain deferred. No language
selector. Matching
[acceptance guide](docs/acceptance/0.2.0.dev4.md). Live OneDev and
gateway contracts are not claimed. Does not reuse `0.2.0.dev2` or
`0.2.0.dev3`.

## [0.2.0.dev3] — V0.2.0 skill registry, catalog and manifest

Issue #48 (parent #47): trusted read-only skill directories with
`SKILL.md`, optional `skill.json` metadata, bounded catalog IDs, tags
and simple path/import matching. Mandatory skills and required
references load deterministically; optional skills may be selected by
ID and match rules. SHA256 manifests record supplied content, selection
and omission reasons, and estimated tokens. Legacy `knowledge` file
lists remain supported. Catalog/load CLI: `oar skill-catalog` and
`oar skill-load`. Skill-root and ID fields are the contract later #37
profiles should select. This build includes the merged 0.2.0.dev2 tool
controller (#54). It does not implement #37, #55 or #56, does not add
an AI selector call, and does not change Traditional Chinese review
presentation. Matching
[acceptance guide](docs/acceptance/0.2.0.dev3.md). Does not reuse
`0.2.0.dev1` or `0.2.0.dev2`.

## [0.2.0.dev2] — V0.2.0 Phase 1 tool controller

Issue #54 (parent #47): shared bounded read-only tool controller with
explicit `none` / `json` / `native` protocols, allowlisted registry,
strict arguments, cumulative call/tool/token/time/result bounds,
duplicate detection, cancellation, final-response reserve, and
fail-closed protocol mismatch. Review follow-up clamps each request
`max_tokens` to the trusted model output cap, caller cap, remaining
cumulative budget and context cap, accounts
missing usage with the sent cap, reserves final capacity before tools,
rechecks cancellation and deadlines around completions and handlers,
includes native schemas in the input estimate, rejects explicit
protocols with an empty registry, and treats malformed JSON tool
envelopes as failures. The OpenAI-compatible adapter can
serialize tool messages when the controller opts in; default parse
still rejects `finish_reason=tool_calls`. Live and mock `oar review`
stay single-shot. Native mode is not enabled. JSON review fallback is
not enabled. #56 telemetry, #48 skills and #37 profiles are not in
this package. Matching
[acceptance guide](docs/acceptance/0.2.0.dev2.md). Live gateway and
OneDev contracts are not claimed. Does not allocate `0.1.0.devN`.

## [0.2.0.dev1] — V0.2.0 Phase 0 capability probe

Probe `--output` uses exclusive create after the existing preflight so a
file or symlink created during the probe cannot overwrite config or an
existing report. Cross-mode capability/limits flags are rejected with
exit 2 and no gateway call.

Issue #30 (parent #47): opt-in `oar doctor --model ALIAS --probe-capabilities`
and explicit `--probe-limits` with operator caps. Synthetic native tool
and JSON fallback round trips, reasoning/usage capture without raw
content, capability matrix (`verified_supported` / `verified_unsupported`
/ `unknown`), bounded budgets, and no automatic review probes or config
mutation. Review presentation remains the 0.1.0.dev2 Traditional Chinese
output from #57. Matching
[acceptance guide](docs/acceptance/0.2.0.dev1.md). Repository identity
uses PEP 440 `0.2.0.dev1` for issue shorthand `0.2.0-dev1`. Live gateway
and OneDev contracts are not claimed. Not a V0.1 gate. Does not allocate
`0.1.0.devN`.

## [0.1.0.dev2] — development acceptance candidate

Issue #57: human-facing review Markdown is Traditional Chinese only
and supersedes the bilingual presentation from #36. Findings render
as numbered independent blocks; the visible comment uses a compact
model/token/elapsed line instead of a large metadata table.
Reviewer-authored evidence explanations are requested in Traditional
Chinese while literal source excerpts stay unchanged; finding
messages keep the problem and any suggested correction under a
neutral 問題及建議 label. Review
safety, stale checks, idempotency and diagnostics stay in place.
This candidate includes a matching acceptance guide. Live OneDev
rendering remains unverified until operator acceptance. No formal
release is claimed; #13 remains human-owned.

## [0.1.0.dev1] — development acceptance candidate

Integrated #35 and #39 after #33 live CLI integration. Fixed Traditional
Chinese + English review, OneDev 16.5.8 version/query compatibility,
bounded doctor probes and trusted diagnostic redaction. This handoff
implements #40 version consistency and manual acceptance requirements:
exact runtime/package version, source commit, checksum, retained main CI
artifact, and [version-specific acceptance](docs/acceptance/0.1.0.dev1.md).
No formal release or live acceptance is claimed; #13 remains human-owned.

## [0.1.0.dev0] — foundation development baseline

Foundation work toward v0.1.0-rc1 (issues #12 / OAR-11, #29 runtime baseline).

### Added

- Fixed Traditional Chinese + English bilingual review text (#36):
  one trusted locale instruction and one bilingual Markdown catalog
  for every review (Chinese first, English next in the same
  summary/finding string fields; one finding per issue). Renderer
  preserves a controlled paragraph break between language parts
  (escape each part independently); coverage/omission/truncation
  explanatory labels are bilingual. No language config, `--language`,
  or locale selection. Canonical JSON enums/paths/SHAs/marker and CLI
  machine-readable status stay English. Prompt budget measures the
  exact serialized prompt including the instruction; stderr discloses
  higher output-token use. Live bilingual OneDev publication deferred
  to #13/#40.
- Offline Linux package build (`packaging/build_offline_tarball.py`),
  install/uninstall scripts, and host layout defaults
  (`/opt/oar`, `/etc/oar`, `/data/oar`, `/var/log/oar`).
- Expanded `oar doctor`: prerequisites (Python/Git), config validation,
  LLM mock probe, optional OneDev connectivity when credentials are set.
- Automated synthetic acceptance suite and package-exclusion checks.
- INSTALL, ACCEPTANCE and TROUBLESHOOTING guides; sample prompts/schemas.
- Shared `urllib` HTTP/TLS helpers, independent OneDev/LLM SSL contexts,
  OpenAI-compatible non-streaming `chat/completions` adapter, Python
  3.6.8 syntax/API floor, and CI synthetic gate on CPython 3.6 (OAR-29).
- Adaptive per-request context budget (ADR-012): `context_length` /
  `max_context_length` / `server_context_limit` / `safety_margin_ratio`,
  Decimal-exact ceiling/margin, unified `max_output_tokens` + reasoning
  reserve (cross-validated with knowledge), optional usage, and doctor
  wiring of trusted per-service TLS (OAR-29 review follow-up).
- Live PR review CLI integration (#33): live is the default review and
  doctor LLM mode; explicit `--mode mock` / `--llm mock` for offline;
  project + PR + `repository.root` mapping or `--repo`; authoritative
  tips via `git ls-remote` on source/target branches; automatic locked
  bare clone + controlled fetch when `allow_fetch`; verified merge-base
  diff, OpenAI client, adaptive budget, CommentPublisher + SHA recheck,
  dry-run default and explicit `--publish`; mock path never publishes
  to OneDev; synthetic HTTP/Git CLI E2E acceptance.
- Comment publish requires authenticated `userId` from `GET /users/me`
  (resolved only on explicit `--publish`, before the final freshness
  check, fail closed) then a single `POST /pull-request-comments`
  with `requestId`/`userId`/`content` and no intervening identity
  reads for OneDev 16.5.8 (#33 operator write-contract finding).

### Fixed

- OneDev 16.5.8 version endpoints: accept bare version text and JSON
  string; reject HTML/empty/malformed/unexpected JSON types; keep strict
  JSON for all other APIs (#32).
- Doctor/OneDev/LLM trusted diagnostics: method/path/URL, HTTP status,
  Content-Type, TLS settings, redacted cause chains; optional `--debug`
  traceback; no credential/body leakage (#32).
- Doctor LLM probe budget: `min(2048, configured max_output_tokens)`, one
  request, fail closed on length; report effective max_tokens / model /
  finish_reason / usage; live probe success ≠ contract acceptance (#32).
- PR resolve query uses direct `group/project#N` reference syntax with
  uniqueness and identity validation; UI number stays CLI input; internal
  id used for `/pulls/{id}` (#32).

### Notes

- Formal GitHub prerelease `v0.1.0-rc1` waits until blocking fixes
  (including #32) land and a maintainer publishes the asset. Mock /
  synthetic evidence alone is not a production release.
- Live gateway protocol and OneDev REST contracts are **unverified**.
  Operator live acceptance remains #13.
