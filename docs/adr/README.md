# Architecture decision records
Approved baseline; implementation details and feasibility remain subject to tests.

## ADR-001: Stateless engine
**Status:** Accepted

**Decision:** Single process per review; persistent state external; no daemon or database.

**Consequence:** Keep the implementation within the approved baseline; verify relevant failure modes and document limitations before release.

## ADR-002: PR-owned review memory
**Status:** Accepted

**Decision:** PR identity owns memory across models; local JSON is authoritative for machine state, OneDev comments human-facing. Supersedes comment-only storage.

**Consequence:** Keep the implementation within the approved baseline; verify relevant failure modes and document limitations before release.

## ADR-003: External file-based knowledge
**Status:** Accepted

**Decision:** Local Markdown, optional internal Git only, no app RBAC in V1, samples only in package. Human-approved maintenance; structured suggestions; selection and digest manifest.

**Consequence:** Keep the implementation within the approved baseline; verify relevant failure modes and document limitations before release.

## ADR-004: Gateway adapter
**Status:** Accepted

**Decision:** Model-independent interface; mock plus single OpenAI-compatible non-streaming adapter. Operator curl success supports protocol choice; Python live acceptance remains pending. See ADR-019.

**Consequence:** Keep the implementation within the approved baseline; verify relevant failure modes and document limitations before release.

## ADR-005: Commit-based identity
**Status:** Accepted

**Decision:** Source/target SHA and merge base, profile/model and run identity; stale check before publish.

**Consequence:** Keep the implementation within the approved baseline; verify relevant failure modes and document limitations before release.

## ADR-006: Structured results
**Status:** Accepted

**Decision:** Validated JSON, evidence, coverage, execution status separate from verdict; invalid output never passes.

**Consequence:** Keep the implementation within the approved baseline; verify relevant failure modes and document limitations before release.

## ADR-007: No model execution
**Status:** Accepted

**Decision:** No model shell, arbitrary filesystem, code execution or write tools.

**Consequence:** Keep the implementation within the approved baseline; verify relevant failure modes and document limitations before release.

## ADR-008: Diagnostics first
**Status:** Accepted

**Decision:** Preserve exception cause, stage and correlation; redact secrets and avoid raw prompts.

**Consequence:** Keep the implementation within the approved baseline; verify relevant failure modes and document limitations before release.

## ADR-009: Human merge
**Status:** Accepted

**Decision:** Advisory findings only initially; never auto-merge or modify code.

**Consequence:** Keep the implementation within the approved baseline; verify relevant failure modes and document limitations before release.

## ADR-010: Trusted execution
**Status:** Accepted

**Decision:** Trusted config and CI, least privilege, untrusted PR data, internal gateway only.

**Consequence:** Keep the implementation within the approved baseline; verify relevant failure modes and document limitations before release.

## ADR-011: Local JSON state
**Status:** Accepted

**Decision:** Atomic writes, per-PR concurrency, publication recovery and retention; no database.

**Consequence:** Keep the implementation within the approved baseline; verify relevant failure modes and document limitations before release.

## ADR-012: Bounded context
**Status:** Accepted

**Decision:** Model limits, output reserve, mandatory context, manifest, optional evidence-driven chunking; incomplete if coverage insufficient. Accepted adaptive per-request budget within trusted configured cap; see detailed policy below.

**Consequence:** Keep the implementation within the approved baseline; verify relevant failure modes and document limitations before release.

## ADR-013: Read-only expansion
**Status:** Accepted

**Decision:** Bounded model requests for commit-scoped files; validate paths and budgets; no commands.

**Consequence:** Keep the implementation within the approved baseline; verify relevant failure modes and document limitations before release.

## ADR-014: Human-controlled verdict
**Status:** Accepted

**Decision:** Separate execution and verdict; disputed findings remain open until evidence/human decision; no formal approval initially.

**Consequence:** Keep the implementation within the approved baseline; verify relevant failure modes and document limitations before release.

## ADR-015: Offline installation
**Status:** Accepted

**Decision:** Complete app package with documented host prerequisites; external data preserved; no production knowledge in archive.

**Consequence:** Keep the implementation within the approved baseline; verify relevant failure modes and document limitations before release.

## ADR-016: Git content access
**Status:** Accepted

**Decision:** Normal clone/fetch, bare cache later, immutable commit reads; no OneDev internal storage. Amendment (#74): Git HTTPS clone/fetch/`ls-remote` use the trusted OneDev TLS policy scoped per subprocess to the exact origin (see ADR-019); failures carry classified sanitized diagnostics and an opt-in doctor probe reuses the same path.

**Consequence:** Keep the implementation within the approved baseline; verify relevant failure modes and document limitations before release.

## ADR-017: External profiles
**Status:** Accepted

**Decision:** Trusted external profiles, mandatory/configured/optional knowledge, focus and budgets.

**Consequence:** Keep the implementation within the approved baseline; verify relevant failure modes and document limitations before release.

## ADR-018: Model-independent engine
**Status:** Accepted

**Decision:** Aliases and explicit precedence; actual model attribution; shared PR memory; optional fallback and second opinion.

**Consequence:** Keep the implementation within the approved baseline; verify relevant failure modes and document limitations before release.

## ADR-019: Legacy runtime and configurable HTTPS transport
**Status:** Accepted

**Decision:** RHEL 8.10, Python 3.6.8, Git 2.43.7, distribution OpenSSL 1.1.1k; stdlib-only runtime, ordinary-user offline installation, no bundled interpreter. Independent per-service SSL contexts; verification on by default, custom CA supported, explicit approved verify=false and optional security level, warnings in doctor/logs, no automatic downgrade or OS policy change. Never forward credentials across origins. The OneDev settings also govern Git HTTPS subprocesses for the exact configured origin only (#74), without mutating global Git or OS policy. Single OpenAI-compatible adapter with configurable endpoint, per-alias credentials and no model discovery dependency.

**Consequence:** Actual Python 3.6.8 tests and maintained Python tests required; vendor security patch status and live integration must be verified. Initial context/output configuration is not a verified service limit. Track #29; no private deployment data in public repository.

## Full-review-first and model budgets
Full review is the default; add previous findings when memory is available and bounded read-only AI context expansion in 0.4.0. Keep budget/coverage checks; oversized reviews remain INCOMPLETE rather than silently dropping mandatory content. Chunking and incremental review are optional, evidence-driven enhancements, not V1 release prerequisites. Cross-module reasoning remains a full-review goal.
Generic sample defaults (illustrative, not deployment claims): qwen server_context_limit=262144, context_length=131072; deepseek server_context_limit=1048576, context_length=262144; both max_output_tokens=16000 and safety_margin_ratio=0.15. The DeepSeek working target requires long-input validation; use 131072 or a lower validated budget until then. Reported limits are not verified usable capacity; never automatically increase configured limits. Per-request adaptive budgeting is allowed only within an explicitly configured, operator-validated cap. Use fictional model IDs and endpoints.
Optional bounded capability probe #30 in 0.1.x; not a 0.1.0 gate.

## Adaptive Context Budget (#29, ADR-012)

- Optional per-model max_context_length defaults to context_length (disabled expansion). Optional server_context_limit is a reported ceiling, not verified usable capacity. Validate positive integer limits, context_length <= max_context_length <= server_context_limit when supplied, finite 0 <= safety_margin_ratio < 1, positive output reserve and positive base input budget. Reject invalid configuration.
- Generic sample max_context_length: qwen 196608, deepseek 524288. These are illustrative targets; operators must lower or omit the cap until long-input validation permits it. No private deployment identifiers.
- Before each already-planned LLM call, estimate the complete serialized message context (including mandatory and selected optional content, template overhead allowance). Let P be estimated input, O output/reasoning reserve, r safety margin. Choose the smallest integer C >= context_length satisfying P + O + ceil(C*r) <= C, bounded by max_context_length. Equivalently C=max(context_length, ceil((P+O)/(1-r))) with exact rounding verification. Use consistent decimal/integer rounding at boundaries. No tiered expansion, extra LLM calls, retries for expansion, persistent state, config mutation or model switching. Only max_tokens and normal request fields go to gateway; local context limits are not sent.
- If the full prompt exceeds the cap, remove only optional context using existing relevance policy, recompute; if mandatory context still exceeds cap, return INCOMPLETE/UNDETERMINED without sending an oversized request. Never silently truncate required diff/knowledge/findings. Existing call/time/token limits still apply. Gateway context rejection is diagnosed, not a trigger for automatic cap changes.
- Record base, cap, effective context, estimated input, output reserve, margin, expansion flag, omissions and actual usage when available in existing diagnostics/summary; do not add state files. Reasoning accounting remains subject to live verification.
- Acceptance: Python 3.6.8 stdlib tests for omitted cap/backward compatibility, normal fit, exact boundary, expansion, cap overflow with optional pruning, mandatory overflow/no LLM call, invalid config, no model switch/config write/additional call, safe diagnostics and both sample aliases. Update shipped sample/schema and existing RC acceptance guide; #30 remains optional and does not automatically change caps.

## ADR-020: Skill-driven bounded review engine
**Status:** Accepted product direction; phased implementation.

**Decision:** Target OneDev built-in AI Chat code review, not workspace agents. Evolve ADR-003 knowledge into trusted read-only skills with progressive disclosure, mandatory deterministic loading and optional in-review retrieval. Shared bounded controller (#54) and skill tools (#55) in V0.2; source tools V0.3 (#87 tools, #88 trusted live integration (source tools enabled by default in V0.3, explicit `enabled: false` opts out; tool protocol defaults to model capability evidence, default-on with no capability protocol degrades to single-shot with a diagnostic, explicitly enabled with `none` fails closed) through the same controller with delivered-evidence manifest/citation validation and cumulative budgets), structured memory V0.4, optional advanced LLM verification V0.5. Native tool protocol only after per-alias verification; explicit JSON fallback. Preserve ADR-004 non-streaming adapter, ADR-007 no model execution, adaptive context and mandatory evidence. Enforce cumulative limits from first tool-enabled release; no shell, writes, agent framework or new runtime dependencies. Structured validation remains mandatory; semantic quality measured via #53. Supersedes conflicting earlier selector/milestone wording.


## ADR-021: Non-streaming LLM observability
**Status:** Accepted.

**Decision:** V0.2 #56 provides per-call debug and cumulative telemetry without additional model calls. Preserve stdout report and stderr diagnostics. Explicit reasoning display only for gateway-returned content in authorized trusted interactive terminal, never CI/non-TTY or persisted/published. Required continuation transient and verified per alias. Separate estimates, reported usage and unknowns; no double counting. Streaming/SSE deferred without assigned version. Reuse existing adapter, controller and benchmark telemetry; Python 3.6.8 stdlib.

## ADR-022: Stable finding identity and human feedback protocol
**Status:** Accepted (#80, 0.3.0.dev2).

**Decision:** Public run IDs derive from the canonical trusted binding (server/project/PR, source/target/merge-base SHAs, requested/actual model, profile, instructions digest, knowledge revision and actual supplied digests, mode, internal-nonce digest); public finding IDs derive from the canonical finding alone, with the (run, finding) pair as the unique feedback address. Both are published in every Chinese summary, including custom templates, via renderer-owned identity chrome. Human feedback uses the strict bounded `/oar-feedback` grammar; comment text is inert data, never executed or sent to an LLM. Originals are immutable, corrections/revocations append-only, cross-author disagreement is conflicting (never last-writer-wins), accepted-risk is distinct from false-positive, and unreviewed is unknown. #81 persists this contract unchanged; #88 reuses the canonical finding identity for source-aware findings.

**Consequence:** Keep the implementation within the approved baseline; verify relevant failure modes and document limitations before release.

## ADR-023: Authorized feedback collection and local SQLite store
**Status:** Accepted (#81, 0.3.0.dev4).

**Decision:** Feedback collection is enabled by default in V0.3 (explicit `feedback.enabled: false` opts out; the SQLite store defaults to `feedback.sqlite3` beside the trusted config file, normalized to an absolute path including for a cwd config, and the review and feedback CLIs resolve the same store). Collection itself remains an explicit batch CLI (`oar feedback sync/import/stats/prune`), never a daemon; published/ambiguous runs register automatically, but a dry-run/unpublished run does not even open the store (no creation or migration). The one approved exception to the no-DB rule is a local stdlib `sqlite3` file (no external service), owner-only, separate from per-PR JSON and approved knowledge/skill roots, with schema migration, size/retention controls and transactional idempotent ingestion (checkpoint committed with its batch; overlap reprocessing is duplicate-safe). Authorization is a trusted project-scoped numeric user-ID allowlist; author identity comes from the OneDev API `userId` or an attested local import with provenance, never display names or comment claims. Live sync fails closed until an operator-verified comment read/pagination/author contract for the exact server and version is recorded in trusted config, mirroring the #43 inline gate; no live 16.5.8 contract is claimed before that probe. Comment identity is scoped by (source, canonical server, project, PR, comment ID) so identical comment IDs on different servers or in local imports never collide; distinct revisions are stored once and every observed valid/invalid/non-feedback/unauthorized/deleted state change is an append-only transition (schema v2, v1 stores migrated), with only the latest transition active -- editing back reactivates an earlier revision and editing feedback away deactivates it. A complete sync listing is reconciled in full regardless of checkpoint overlap, and known feedback comments are reconciled even in partial listings. Conflicts stay conflicting (never last-writer-wins), and rejections are audited without storing content. Published/ambiguous runs register publication identity/outcome; registration/sync failure never changes a review outcome. No LLM calls, no active knowledge edits, no public export (counts-only stats).

**Consequence:** Keep the implementation within the approved baseline; verify relevant failure modes and document limitations before release.

## ADR-024: Optional Feedback Web Service and event-driven collection
**Status:** Accepted product direction, future V0.4+ (#98/#99); no implementation or live contract claim. ADR-023 covers #81 SQLite.

**Decision:** Narrow exception to ADR-001/no-daemon rule: independently deployed, disabled-by-default, lightweight Feedback Web Service using a maintained approved runtime and HTTPS reverse proxy; existing Python 3.6.8-compatible single-process CLI never depends on it. Plain server-rendered UI, no external DB or frontend framework; reuse #80/#81 store and #82 analytics. Renderer links carry public IDs only, authenticated scope-checked GET form and CSRF-protected deliberate POST, immutable web-ui provenance and shared canonical state. OneDev webhook is optional verified signed sync hint; re-read authoritative REST comments via #81, periodic/CLI reconciliation fallback. OneDev 17.1+ OIDC is the sole required P0 browser authentication: confidential client, approved maintained OIDC library, code flow + S256 PKCE, verified issuer/subject-to-OneDev numeric actor mapping and separate project/allowlist authorization. PAT/trusted-proxy identity auth deferred P4, no password accounts or automatic fallback. Trusted HTTPS proxy, safe diagnostics, independent bounded OAR session, no secret URLs, no automatic LLM review or knowledge activation. #83/#84 optional governance UI uses the same authorization/approval/evaluation/revision/rollback domain rules and CLI recovery.

**Consequence:** Preserve offline CLI installation and #40 acceptance, V0.3/RC2 boundaries, source and LLM tool restrictions. Additional runtime dependencies require approval; verify exact upgraded OneDev 17.1+ OIDC, links, identity, webhook and deployment before enablement; preserve legacy 16.5.8 CLI and regress its contracts on upgraded server. See [Feedback Web design](../feedback-web.md).

**Delivery tracking (V0.4, Epic #103):** #82 A1 #104/A2 #106/A3 #108/A4 #109; #98 B1 #105/B2 #107/B3 #110/B4 #111; #99 C1; #112/#113 integrated RC and human-only acceptance. See [roadmap](../roadmap.md). This splits implementation/acceptance without revising ADR-023/024 or authorizing dependencies or production enablement.
