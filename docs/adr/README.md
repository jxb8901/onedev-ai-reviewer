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

**Decision:** Model limits, output reserve, mandatory context, manifest, optional evidence-driven chunking; incomplete if coverage insufficient.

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

**Decision:** Normal clone/fetch, bare cache later, immutable commit reads; no OneDev internal storage.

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

**Decision:** RHEL 8.10, Python 3.6.8, Git 2.43.7, distribution OpenSSL 1.1.1k; stdlib-only runtime, ordinary-user offline installation, no bundled interpreter. Independent per-service SSL contexts; verification on by default, custom CA supported, explicit approved verify=false and optional security level, warnings in doctor/logs, no automatic downgrade or OS policy change. Never forward credentials across origins. Single OpenAI-compatible adapter with configurable endpoint, per-alias credentials and no model discovery dependency.

**Consequence:** Actual Python 3.6.8 tests and maintained Python tests required; vendor security patch status and live integration must be verified. Initial context/output configuration is not a verified service limit. Track #29; no private deployment data in public repository.

## Full-review-first and model budgets
Full review is the default; add previous findings when memory is available and bounded read-only AI context expansion in 0.4.0. Keep budget/coverage checks; oversized reviews remain INCOMPLETE rather than silently dropping mandatory content. Chunking and incremental review are optional, evidence-driven enhancements, not V1 release prerequisites. Cross-module reasoning remains a full-review goal.
Generic sample defaults (illustrative, not deployment claims): qwen server_context_limit=262144, context_length=131072; deepseek server_context_limit=1048576, context_length=262144; both max_output_tokens=16000 and safety_margin_ratio=0.15. The DeepSeek working target requires long-input validation; use 131072 or a lower validated budget until then. Reported limits are not verified usable capacity; never auto-increase. Use fictional model IDs and endpoints.
Optional bounded capability probe #30 in 0.1.x; not a 0.1.0 gate.
