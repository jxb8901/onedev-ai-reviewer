# Roadmap
| Version | Scope |
|---|---|
| 0.1.0 | Foundation: CLI, OneDev/gateway probes, mock, Git diff, validation, summary, model alias, basic knowledge/budget, diagnostics, offline package/doctor, automated integration and RC, human acceptance |
| 0.2.0 | Skills & bounded tool calling: trusted skill registry/catalog, retrieval, shared controller, profiles, rule traceability, benchmark, verified navigation, optional inline/templates/suggestions/probe |
| 0.3.0 | Intelligent source analysis: read-only Git tools, dynamic context expansion, cross-module reasoning and cumulative budgets; stable finding identity and authorized feedback collection (#80/#81) |
| 0.4.0 | Memory & Feedback: structured PR memory, bounded retrieval, feedback analytics and candidate provenance (#82); optional Feedback Web Service/UI and links with OneDev 17.1+ OIDC (#98), webhook collection (#99) |
| 0.5.0 | Knowledge Evolution: consolidation, validation, A/B evaluation, human-approved Git proposals, versioned publication and rollback; optional governed candidate UI (#83) |
| 0.6.0 | Controlled Autonomous Learning: opt-in low-risk policy approval, periodic evolution, continuous evaluation and rollback; optional governance/audit UI (#84) |
| 0.7.0 | Quality and operations: benchmark extensions, optional second opinion, upgrade/rollback/retention |
| 1.0.0 | Production acceptance and security review |

## V0.1.0 delivery and acceptance

Epic #1. Development issues #2–#12; #13 is human-only acceptance, not a coding task. Bootstrap #2 first; then #3–#7, #9 and #11 as dependencies allow; #8 integrates core, #10 publisher. #12 packaging can start early but final RC waits for all development.

1. Codex/developers complete #2–#12, local tests, independent review and human merge. #12 owns automated end-to-end integration, offline installation tests and acceptance documentation.
2. Authorized release owner publishes GitHub prerelease v0.1.0-rc1 with complete offline Linux tar.gz, SHA256 checksum, version/source commit and acceptance guide. Mock tests are sufficient for RC preparation only; disclose live blockers. No production data in public assets.
3. Human maintainer runs #13 in the internal environment: install, doctor, actual OneDev/gateway contracts, both model aliases, dry-run/publish, diagnostics and at least five representative PR reviews. No Codex assignment or dedicated PR for #13.
4. Defects become separate issues and focused PRs; missing gateway/OneDev contracts return to #4/#3. Publish complete rc2/rc3 packages and repeat affected checks as needed.
5. Only after explicit human approval publish formal v0.1.0 with offline assets and checksums, then close #13 and epic #1.

Each subsequent version should provide a complete offline release package and corresponding manual acceptance guide. No formal release on mock evidence alone. No dates committed.

## V0.1.0 runtime compatibility gate
#29 coordinates runtime and transport compatibility across existing development issues; no duplicate implementation. Require Python 3.6.8 and maintained Python full synthetic tests, ordinary-user offline installation, independent HTTPS settings and single OpenAI-compatible adapter. RC must disclose missing test evidence; formal release requires #13 live Python integration and human approval.

## Full-review-first and model budgets
Full review is the default; add previous findings when memory is available and bounded read-only AI context expansion in 0.3.0. Keep budget/coverage checks; oversized reviews remain INCOMPLETE rather than silently dropping mandatory content. Chunking and incremental review are optional, evidence-driven enhancements, not V1 release prerequisites. Cross-module reasoning remains a full-review goal.
Generic sample defaults (illustrative, not deployment claims): qwen server_context_limit=262144, context_length=131072; deepseek server_context_limit=1048576, context_length=262144; both max_output_tokens=16000 and safety_margin_ratio=0.15. The DeepSeek working target requires long-input validation; use 131072 or a lower validated budget until then. Reported limits are not verified usable capacity; never automatically increase configured limits. Per-request adaptive budgeting is allowed only within an explicitly configured, operator-validated cap. Use fictional model IDs and endpoints.
Optional bounded capability probe #30 in 0.2.0; not a 0.1.0 gate.

V0.1.0 #29 includes optional max_context_length and local adaptive budgeting, with sample/schema, regression tests and RC guide. No extra LLM calls or persistent state; #30 remains optional in V0.2.0. Operator validates caps before enabling expansion.

## Mandatory V0.1.0 live review release gate (#33)
#33 integrates existing OneDev/Git, #29/#31 live adapter and adaptive budget, review engine, validation, SHA recheck and publisher into the actual CLI. Live review by project/PR number, dry-run default and explicit publish; no manual SHA/diff, no mock publication. #33 and blocking fixes including #32 must merge with full automated CLI E2E evidence on Python 3.6.8 and maintained Python before final acceptance RC. Reuse #12 offline packaging/checksum process. #13 remains human-only: verify both live aliases, real comment publication, at least five representative PRs and explicit approval before formal release. #30 remains optional.

## Approved review localization and customization
V0.1.0 #57: fixed Traditional Chinese review content and Markdown, numbered separated findings, and a compact model/token/elapsed line, without language configuration or selection; this supersedes #36. Include a Chinese-only live publication case in #13. V0.2.0 #37: trusted external instructions, custom Markdown templates and project profiles. #37 is not a V0.1.0 gate. See [review presentation design](review-presentation.md).

## Mandatory versioned acceptance delivery (#40)
Every human acceptance iteration, including bugfixes/improvements, requires a unique immutable version, full offline package/checksum and matching `docs/acceptance/<version>.md`. Next handoff integrates #35 and #39 on main. See [release acceptance policy](release-acceptance-policy.md).

## V0.2.0 inline review comments (P1 navigation, P2 conditional native)
#42 Phase A: verified diff anchors and supported code navigation links in the existing Chinese summary. #43 Phase B: optional native inline comments behind trusted `publication.inline_comments`. Writes require an operator-verified contract for the actual server and version; `enabled` alone is not evidence. OneDev 16.5.8 has no create API. Unsupported or unverified live behavior stays summary-only. The live 16.8 contract remains unverified until a human probe. Prioritize knowledge governance and benchmark ahead of native inline publication. No dependency on V0.4.0 memory or V0.3.0 context expansion. V0.1.0 acceptance remains unchanged. See [inline review design](inline-review.md).

## V0.2.0 delivery (epic #47)
Former V0.1.x feature scope is consolidated into V0.2.0; V0.1.0 acceptance and corrective releases remain independent. Reuse #42/#43 (navigation P1, native P2 API-gated), #37 (profiles/instructions/templates), #30 (opt-in capability probe). #48 owns deterministic knowledge selection and manifest, optional AI selection POC; #49 owns human-reviewed knowledge suggestions; #50 integrated regression and immutable offline RC; #51 human-only acceptance and explicit release approval. #30 can proceed independently; #48 coordinates with #37; prioritize #37/#48/#52/#53 before native inline work. Optional AI selection is not a release gate. Unsupported native inline API requires maintainer decision, no undocumented workaround. Follow #40 for every acceptance handoff.

## Revised product direction (epic #47)
OAR is a lightweight, policy-controlled, knowledge-driven, auditable advisory review engine, not a replacement for OneDev native AI agents. P0 #37 trusted profiles/instructions (templates secondary), #48 knowledge selection/manifest, #52 stable rule IDs and validated finding references, #53 lightweight A/B benchmark. P1 #42 navigation, #30 opt-in probe, #49 suggestions; P2 #43 native inline only if supported and selected, not a mandatory release feature when maintainer defers it. This supersedes inline-first ordering. #50/#51 mandatory delivery/acceptance; V0.1.0 unchanged. Baseline pilot after V0.1.0 acceptance before major investment; repeat with knowledge and use results to decide scope. See [benchmark protocol](review-benchmark.md). Supplied evidence is not proof of model reasoning or compliance. V0.4 memory and V0.3 bounded source expansion remain core; reuse native CI rather than duplicate platform automation.

## Approved AI Chat alignment and skills evolution
Primary comparator: OneDev built-in AI Chat code review without workspace or coding agent. V0.2 P0 #37/#48/#52/#53/#54/#55; P1 #30/#42/#49; P2 #43 conditional; #50/#51 mandatory. #48 evolves knowledge to skills; #54 shared bounded controller; #55 read-only skill retrieval replaces standalone AI selection POC. #30 verifies tool protocol per alias; explicit JSON fallback. V0.3 adds source tools; V0.4 structured memory; V0.5 assisted knowledge evolution; optional advanced LLM strategies deferred until benchmark warrants. Cumulative limits begin in V0.2 with controller, not deferred. V0.1 release gate unchanged. No workspace, coding agent, shell, autonomous edits or new runtime dependencies. See architecture and ADR-020.


## V0.2.0 P0 LLM observability (#56)
Add #56 to mandatory core alongside #54/#55; #30 verifies reasoning/usage/continuation capabilities, #53 reuses telemetry, #50/#51 cover regression/live acceptance. Non-streaming debug and cumulative usage only. Streaming/SSE deferred to future consideration, no assigned version or release gate. V0.1 acceptance unchanged.


## Latest approved priorities: #30 P0 / #53 P4 optional
#30 Phase 0 short per-alias capability probe and versioned dev1, native and explicit JSON tool round trip, reasoning/usage/continuation; expensive limits tests optional. #53 P4 optional, may defer entirely; no benchmark baseline/harness/results gate for development, RC or release. #50/#51 mandatory without #53. Supersedes earlier conflicting priorities.

## Approved knowledge evolution roadmap

V0.3 source tools unchanged; add P0 feedback protocol and collection (#80/#81). V0.4 adds structured memory retrieval, analytics and candidate collection (#82), optional Feedback UI/service (#98) and webhook-triggered collection (#99) without changing active skills. V0.5 consolidates and evaluates candidates, proposes internal Git changes and publishes only human-approved revisions. V0.6 adds explicitly enabled low-risk automatic approval with independent evaluation and rollback. See [architecture](architecture.md#approved-knowledge-evolution-direction-v04v06) for trust boundaries and phase acceptance. Existing advanced LLM strategies and trusted CI/comment automation remain backlog items without a newly assigned version; preserve existing concurrency/freshness safeguards. V0.2 RC1 and #51 unchanged; #53 remains P4 optional for V0.2. Implementation issues #80–#84 created; no dates committed.

## Human feedback delivery sequence
#80 stable identity/protocol -> #81 authorized collection/SQLite (V0.3 P0) -> #82 memory/retrieval/analytics + #98 optional Web UI + #99 optional Webhook (V0.4) -> #83 assisted evolution (V0.5) -> #84 controlled autonomous evolution (V0.6). See [design](feedback-evolution.md). No change to V0.2 RC2 scope or #51 gate. OneDev 16.5.8 live read/authorization contract must be verified; trusted local import fallback. #53 remains optional for V0.2; evolution evaluation is required in V0.5.


## V0.3.0 delivery (epic #85)
Two parallel tracks: source-aware review (#86 immutable Git source access -> #87 bounded file/list/search tools -> #88 review integration, delivered evidence and cumulative budgets); feedback (#80 run/finding identity -> #81 authorized OneDev collection and local SQLite). Proposed integrated handoffs: dev1 #86/#80; dev2 #87/#81; dev3 #88 with both tracks; #89 integrated regression and immutable offline RC1; #90 human-only cumulative acceptance and GA approval after #51. Use one integration branch from approved V0.2 baseline; #40 applies to every handoff, version numbers are proposed until allocated. Source tools opt-in, none remains single-shot per attempt, JSON/native per verified alias. No memory retrieval/evolution, arbitrary execution, symbol index, chunking or automatic trigger in V0.3; optional file diff deferred pending evidence. See #85 for dependencies and acceptance; no dates committed.

## V0.4 Feedback Center delivery (approved)
After #90 accepted V0.3 baseline, #82 (P0 memory/analytics) and #98 (P0 optional Web Service/authenticated feedback forms and links; OneDev 17.1+ OIDC only) may develop in parallel; integrate the #82 read model into #98 Findings/Feedback/Overview. #99 (P1, after #98/#81) adds optional verified OneDev webhook-triggered collection with existing CLI/periodic full reconciliation fallback. Default disabled, no normal review dependency, no extra LLM calls or automatic knowledge updates; #98 preserves 16.5.8 CLI compatibility and validates upgraded OneDev contracts; PAT/trusted-proxy identity auth deferred P4, no local password accounts.  no new external DB/agent/worker stack. V0.5 #83 extends optional candidate/evaluation/approval UI, V0.6 #84 adds policy/revision/audit/rollback UI under existing governance. See [Feedback Web design](feedback-web.md). Unique version/checksum, offline handoff and delta human acceptance per #40; proposed delivery sequence and release gates are specified below (actual version numbers are allocated at handoff). No dates committed; V0.3/RC2 scope unchanged.

## V0.4.0 delivery (Epic #103; [Milestone V0.4.0](https://github.com/jxb8901/onedev-ai-reviewer/milestone/2))

### Delivery plan (proposed versions; no committed dates)
One integration branch (created only after #90 acceptance) from accepted V0.3 baseline. Parallel Track A (#82) and Track B (#98); integrate in the following order. Every operator handoff follows #40 and uses unique immutable offline package, checksum, matching version/source identity, full combined CI and delta manual acceptance; do not allocate/reuse numbers prematurely.

| Handoff | Scope | Gate |
|---|---|---|
| dev1 | A1 #104; B1 #105 | SQLite compatibility / optional service startup |
| dev2 | A2 #106; B2 #107 | Memory review integration / OIDC contract |
| dev3 | A3 #108; A4 #109; B3 #110 | Canonical analytics, candidates and feedback loop |
| dev4 | B4 #111; C1 #99 | Dashboard and webhook reconciliation |
| dev5 | D1 #112 | Integrated regression, migration/rollback and package |
| RC1 | #112 after development gates | Clean immutable RC and cumulative acceptance matrix |
| GA | D2 #113 | Explicit human acceptance and formal release approval |

### Parent scope and task checklist
- [ ] #82 — Track A
  - [ ] #104
  - [ ] #106
  - [ ] #108
  - [ ] #109
- [ ] #98 — Track B
  - [ ] #105
  - [ ] #107
  - [ ] #110
  - [ ] #111
- [ ] #99 — C1 webhook (P1; existing issue reused)
- [ ] #112 — D1 regression and RC
- [ ] #113 — D2 human-only acceptance and GA

### Constraints and release gates
- Accepted V0.3 #80/#81/#90 required before development baseline. Preserve CLI Python 3.6.8 / OneDev 16.5.8; web runtime maintained, production WSGI and OIDC client subject to explicit dependency approval. Web disabled by default, no CLI dependency; only OneDev 17.1+ OIDC required, real upgraded contract verified before enablement; PAT/proxy auth deferred P4, no passwords. Webhook separately authenticated, default disabled; fallback CLI/Cron/Control-M.
- Reuse canonical SQLite ledger and one shared model; deterministic bounded optional immutable memory; no extra review LLM calls, no cross-project leak, no override of mandatory skills/policy. No automatic review triggers, active knowledge modification/promotion, external database, vector DB, worker pool, React/Node/Docker, or autonomous coding. Candidate evolution deferred #83/#84.
- #112 requires full automated regression, upgrade/rollback and offline package; #113 human-only live acceptance with matched memory on/off cases, both aliases, sample sizes, recall only labeled cases, no predetermined quantitative threshold. Optional web/webhook deployment disabled until verified; if implementation or acceptance scope is deferred, explicit maintainer decision required. No mock-only formal release, no automatic approval.
