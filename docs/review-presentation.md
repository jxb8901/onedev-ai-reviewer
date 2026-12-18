# Review presentation design

Status: approved, planned; #36 V0.1.0 and #37 V0.2.0. Not a claim of implemented configuration support.

## V0.1.0 (#36)

Optional configuration:
```json
{"review":{"language":"zh-TW-en"}}
```
Supported locales: `zh-TW-en` (default, Traditional Chinese + English), `zh-CN-en` (Simplified Chinese + English), `en`, `zh-CN`, `zh-TW`. Omitted config defaults to bilingual. CLI `--language` overrides config. Invalid locale fails before network calls. Generate localized summary and findings in the existing single LLM request using trusted locale instructions; include these in exact prompt measurement. Localize built-in Markdown headings, verdict/severity display labels and advisory notice. Keep canonical JSON keys/enums, machine-readable CLI status, paths, SHAs, code identifiers and publication marker unchanged. No translation request, retry or new dependency. Preserve explicit English-only behavior. Bilingual output pairs Chinese then English inside each existing summary/finding string field, with one finding/location/severity and one LLM request. Use bilingual labels and notices; do not duplicate findings or change schema. Keep bounds and account for increased completion usage.

Synthetic example: `oar review --project group/example --pr-number 7 --language zh-TW-en --publish`.

## V0.2.0 (#37)

Optional `review.instructions_file` and `publication.template_file` default to null; project profiles integrate with knowledge selection. Explicit trusted paths, bounded UTF-8 reads, documented deterministic precedence; PR content cannot control them. Additional instructions cannot override immutable safety/schema requirements and count toward prompt budget. Templates support only allowlisted placeholders: `{{verdict}}`, `{{summary}}`, `{{findings}}`, `{{findings_count}}`, `{{model}}`, `{{duration}}`, `{{token_usage}}`, `{{source_sha}}`, `{{target_sha}}`, `{{coverage}}`. No executable expressions, loops, includes or third-party engine. Reject unknown placeholders and invalid/oversized files. Mandatory advisory notice, attribution, coverage, omission disclosure and marker cannot be suppressed. Escape and redact report-derived values; preserve size bounds and fail-closed publication guards.

## Acceptance

Python 3.6.8 standard library only. Test default compatibility, all locales, CLI override, invalid inputs, UTF-8, prompt measurement, unchanged schema/verdict, injection escaping, redaction, bounds, no extra LLM calls and no weakened stale/coverage checks. #13 includes one real default bilingual advisory publication with human verification. #37 is not a V0.1.0 gate. Use synthetic examples only.
