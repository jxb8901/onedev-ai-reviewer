# Review presentation design

Status: approved, planned; #36 V0.1.0 and #37 V0.2.0. Not a claim of implemented configuration support.

## V0.1.0 (#36)

All reviews use Traditional Chinese + English, with Chinese first and English immediately following for each summary and finding. No language configuration, CLI language option, locale selection, monolingual mode or additional languages. Existing configuration is unchanged. Use one fixed system prompt and one built-in bilingual Markdown format. Preserve existing JSON string fields, keys/enums, severity, finding counts, paths, SHAs, code identifiers, machine-readable status and publication marker. Headings, verdict/severity display labels, advisory notices and coverage/omission disclosures are bilingual. Measure the exact prompt and maintain output bounds, escaping, redaction and publication guards. No translation request, retry or new dependency; bilingual output may consume more completion tokens.

Synthetic example: `oar review --project group/example --pr-number 7 --publish`.

## V0.2.0 (#37)

Optional `review.instructions_file` and `publication.template_file` default to null; project profiles integrate with knowledge selection. Explicit trusted paths, bounded UTF-8 reads, documented deterministic precedence; PR content cannot control them. Additional instructions cannot override immutable safety/schema requirements and count toward prompt budget. Templates support only allowlisted placeholders: `{{verdict}}`, `{{summary}}`, `{{findings}}`, `{{findings_count}}`, `{{model}}`, `{{duration}}`, `{{token_usage}}`, `{{source_sha}}`, `{{target_sha}}`, `{{coverage}}`. No executable expressions, loops, includes or third-party engine. Reject unknown placeholders and invalid/oversized files. Mandatory advisory notice, attribution, coverage, omission disclosure and marker cannot be suppressed. Escape and redact report-derived values; preserve size bounds and fail-closed publication guards.

## Acceptance

Python 3.6.8 standard library only. Test existing configuration compatibility, absence of language settings/flags, fixed bilingual output, single finding per issue, UTF-8, prompt measurement, unchanged schema/verdict, injection escaping, redaction, bounds, no extra LLM calls and no weakened stale/coverage checks. #13 includes one real bilingual advisory publication with human verification. #37 is not a V0.1.0 gate. Use synthetic examples only.

## Revised product direction (epic #47)
OAR is a lightweight, policy-controlled, knowledge-driven, auditable advisory review engine, not a replacement for OneDev native AI agents. P0 #37 trusted profiles/instructions (templates secondary), #48 knowledge selection/manifest, #52 stable rule IDs and validated finding references, #53 lightweight A/B benchmark. P1 #42 navigation, #30 opt-in probe, #49 suggestions; P2 #43 native inline only if supported and selected, not a mandatory release feature when maintainer defers it. This supersedes inline-first ordering. #50/#51 mandatory delivery/acceptance; V0.1.0 unchanged. Baseline pilot after V0.1.0 acceptance before major investment; repeat with knowledge and use results to decide scope. See [benchmark protocol](review-benchmark.md). Supplied evidence is not proof of model reasoning or compliance. V0.3 memory and V0.4 bounded source expansion remain core; reuse native CI rather than duplicate platform automation.
