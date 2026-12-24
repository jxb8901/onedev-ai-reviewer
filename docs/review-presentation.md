# Review presentation design

Status: approved; #57 supersedes the V0.1.0 bilingual presentation from #36. #37 P0 profiles and trusted instructions are implemented on this V0.2.0 package; custom templates remain deferred. Not a claim of implemented language configuration support.

## V0.1.0 (#57)

All human-facing reviews use Traditional Chinese only. No language configuration, CLI language option, locale selection, bilingual mode or additional languages. Existing configuration is unchanged. Use one fixed system prompt and one built-in Traditional Chinese Markdown format. Preserve existing JSON string fields, keys/enums, severity, finding counts, paths, SHAs, code identifiers, machine-readable status and publication marker. Headings, verdict/severity display labels, advisory notices and coverage disclosures are Traditional Chinese. Summary and finding messages are requested in Traditional Chinese; reviewer-authored evidence explanations are Traditional Chinese; original code, identifiers, literal source excerpts and model names stay as supplied. Each numbered finding is an independent Markdown block with blank lines before and after, separating severity, file/line, evidence and a neutral 問題及建議 section for the issue and any suggested correction. Multiline model text is normalized and Markdown is escaped in prose; evidence is shown in a renderer-owned fence so original code remains intact. The visible comment keeps coverage, verdict and the advisory notice as concise review content, plus one compact line for actual model, prompt/completion/total tokens and elapsed review time in seconds. Missing usage or time is marked unavailable. The large metadata table is not shown; SHA, request/run IDs, digest, idempotency marker and stale checks stay in existing machine-readable mechanisms and diagnostics. Measure the exact prompt and maintain output bounds, escaping, redaction and publication guards. No translation request, retry or new dependency.

Synthetic example: `oar review --project group/example --pr-number 7 --publish`.

## V0.2.0 (#49)

Finding presentation and knowledge suggestion headings, labels and
action display labels are fixed Traditional Chinese. Schema keys,
action enums, IDs, paths, code and literal excerpts stay unchanged.
There is no language configuration, CLI selector or extra LLM call.
See [suggestions.md](suggestions.md).

## V0.2.0 (#37)

Optional `review.instructions_file` defaults to null; project profiles integrate with the current knowledge layout. Explicit trusted paths, bounded UTF-8 reads, documented deterministic precedence; PR content cannot control them. Additional instructions cannot override immutable safety/schema requirements or the fixed Traditional Chinese locale instruction, and they count toward prompt budget. Custom templates (`publication.template_file`) remain deferred; when implemented they must keep the Traditional Chinese publication contract, allowlisted placeholders only, and mandatory advisory notice, attribution, coverage, omission disclosure and marker. See [profiles.md](profiles.md).

## Acceptance

Python 3.6.8 standard library only. Test existing configuration compatibility, absence of language settings/flags, fixed Traditional Chinese output, numbered separated findings including zero/one/multiple, UTF-8, prompt measurement, unchanged schema/verdict, injection escaping, redaction, bounds, no extra LLM calls and no weakened stale/coverage checks. Real OneDev rendering, including 4+ findings, remains a human acceptance check. #37 is not a V0.1.0 gate. Use synthetic examples only.

## Revised product direction (epic #47)
OAR is a lightweight, policy-controlled, knowledge-driven, auditable advisory review engine, not a replacement for OneDev native AI agents. P0 #37 trusted profiles/instructions (templates secondary), #48 knowledge selection/manifest, #52 stable rule IDs and validated finding references, #53 lightweight A/B benchmark. P1 #42 navigation, #30 opt-in probe, #49 suggestions; P2 #43 native inline only if supported and selected, not a mandatory release feature when maintainer defers it. This supersedes inline-first ordering. #50/#51 mandatory delivery/acceptance; V0.1.0 unchanged. Baseline pilot after V0.1.0 acceptance before major investment; repeat with knowledge and use results to decide scope. See [benchmark protocol](review-benchmark.md). Supplied evidence is not proof of model reasoning or compliance. V0.3 memory and V0.4 bounded source expansion remain core; reuse native CI rather than duplicate platform automation.
