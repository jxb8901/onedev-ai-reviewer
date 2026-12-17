# Architecture baseline V1.0
Status: approved product direction; implementation phased. Public GitHub / main / Apache-2.0. Initial target OneDev 16.5.8 Community on Linux; gateway protocol, model IDs, token limits and host Python version remain unverified.

## Boundaries
Single-process Python CLI, no Docker, DB, autonomous coding, auto-fix, auto-merge, agent framework or mandatory external service. Trusted execution host; no untrusted PR code execution. All production data stays inside enterprise. Public repository and CI contain only generic code and synthetic fixtures.

## Components
Trigger (CLI, trusted CI, eventual PR comment) -> orchestration -> OneDev REST, Git read-only adapter, context/knowledge loader, LLM adapter -> validation -> advisory publisher and local state. Diagnostics span all stages. Suggested src/oar modules: cli, config, models, diagnostics, reviewer, context, memory, publisher, clients/{onedev,git,llm}. Add only as needed.

## Review
Capture project/PR IDs, source and target SHA, merge base, requirements, diff and coverage. Use merge-base-to-source diff; do not assume checkout HEAD is source. Read changed files and related tests at exact commits. Read linked issue and acceptance criteria; explicitly report missing requirements. Full diff plus prior findings first; incremental later, final full review before human merge. Rebase/force push/target movement requires re-evaluation. Recheck both SHAs before publish; label results with exact SHAs; race after check remains possible unless API supports atomic guard. Separate execution status COMPLETED/INCOMPLETE/FAILED/STALE from verdict NO_FINDINGS/CHANGES_SUGGESTED/CHANGES_REQUIRED/UNDETERMINED. No formal approval or merge in initial release.

## Context
Reserve output/reasoning and safety margin within configured model limits. Mandatory instructions, knowledge, requirements, diff and open findings cannot silently disappear. Optional knowledge and related source ranked by relevance; log omissions. V0.1 reject oversized requests as incomplete; V1 bounded file/module chunks, coverage and cross-module consolidation; report cross-module limitations. Limit calls, tokens, time and context expansion rounds (initial target 2–3). Model may request repository-relative file IDs/paths only; validate against allowed commit tree, reject traversal and symlinks; no shell or arbitrary filesystem access.

## Knowledge
External local Markdown directory, no required Git or app-level RBAC in V1. Basic OS permissions and project scoping; optional internal Git managed outside OAR. Package contains samples only. Mandatory/configured/optional selection; manual first, filename/import rules next, optional AI selection from bounded catalog returning IDs, deterministic fallback. No AI dynamic summarization by default. Prefer complete rules/files; record digest of actual prompt content, selected/skipped files and reasons. Digest is not recoverable history. Structured knowledge suggestions (add/update/remove, target, proposed text, rationale, related finding) in PR comments; human maintenance only.

## Memory
Local JSON per project/PR, stable finding IDs shared across models; human-readable comments on OneDev. Atomic writes, per-PR concurrency control, bounded retention, backup and recovery; publication failure must be recoverable without duplicate comments where API permits. No independent snapshot/lease subsystem. Open/resolved/reopened/obsolete; accepted/dismissed require verified authorized human decision. Omission never resolves a finding. Disputed is an additional flag; preserve evidence and history. Store model attribution per finding and round, source/target SHA, context manifest, profile/prompt version, run ID and publication status.

## Models and profiles
Configurable aliases qwen/deepseek (actual IDs unknown). Explicit selection > profile default > project default > global default. Explicit unavailable model fails; optional default fallback disclosed. Record requested and actual model, usage, latency, finish reason and request ID if available. Shared PR memory; optional second opinion later, disagreement not automatic dismissal. External profiles and focus; model selection and context budget controlled by trusted configuration.

## Triggers
CLI first, trusted CI automatic PR creation/update and manual run later. Comment commands /oar, /oar-qwen, /oar-deepseek, full/final options subject to 16.5.8 event feasibility. Authorize callers, ignore bot/self events, deduplicate and bound concurrency. No new listener unless explicitly approved if native mechanism unavailable. Human comments as evidence; interactive finding commands later.

## Deployment
Use Git clone/fetch interface, not OneDev internal storage; local bare cache later, read immutable commits without checkout. Suggested /opt/oar runtime, /etc/oar config, /data/oar knowledge/profiles/reviews/cache, /var/log/oar logs; configurable. Offline tar.gz with runtime, samples, installer and doctor; document host Python/Git prerequisites, no network downloads. Preserve data on upgrade/uninstall, support rollback and retention. Least privilege bot and trusted execution separate from PR-controlled CI; TLS verification, secrets via environment, no external telemetry. Diagnostics preserve causes and redact sensitive content.

## Acceptance
Mock and real acceptance separate. Verify actual API/auth, model IDs, limits, Linux prerequisites and trusted CI before production. Benchmark synthetic and internal representative PRs with human-confirmed findings; no real data published. See roadmap and ADRs.
