# Versioned delivery and operator acceptance policy (#40)

**Mandatory for every operator acceptance delivery**, including development builds, bug fixes and improvements. This policy does not authorize merges, tags, formal releases or human sign-off.

## Version identity and packaging

- Allocate the next unused development version (e.g. 0.1.0.dev1, .dev2, etc.) before building the acceptance package; use RC/final numbering only with the appropriate approval. Verify prior allocations. Never reuse a delivered version for different content.
- One delivered version identifies one clean approved main commit and an immutable offline package/checksum. Align VERSION, runtime __version__, installed oar --version, archive filename/root, PACKAGE_META, changelog and acceptance document. Record the full source SHA in package metadata and delivery evidence, not as a self-referential hash in a tracked file. No dirty override or version mismatch.
- Ordinary per-PR CI packages remain developer evidence, not operator acceptance packages. Run combined regression CI before handoff. Preserve Python 3.6.8 compatibility and disclose exact runtime test evidence and limitations.
- Provide a complete offline Linux archive, SHA256, and matching acceptance document. Retain the immutable assets through acceptance or arrange an approved immutable retained handoff; do not rely solely on expiring three-day CI artifacts.

## Mandatory per-version document

Track docs/acceptance/<version>.md and include it in the archive. Provide its direct commit-pinned link with the archive/checksum. The document must include:
1. Version, scope, previous delivered/accepted baseline, PR/issues and release notes, known defects, limitations and config changes.
2. Prerequisites and numbered executable checksum/version verification, installation/upgrade, configuration, smoke, regression and rollback steps; preserve external config/data/logs.
3. Each manual case ID, mandatory/optional designation, purpose, prerequisites/test data, exact command (synthetic placeholders), expected output/exit status, expected write count, actual result, PASS/FAIL/BLOCKED/N/A (reason required), and local evidence reference.
4. Human reviewer/date, acceptance decision and outstanding blockers. Start unexecuted cases as PENDING, never prefill PASS. Keep actual enterprise evidence and sign-off details private. Public docs and comments use sanitized summaries only.

## Defect and improvement loop

Record the tested version and case in the issue. Fix via focused reviewed PR and regression tests. After approved merge, allocate a fresh version, build the complete package and new acceptance document, rerun changed/dependent cases and essential smoke. Carry forward prior unchanged evidence only with explicit impact assessment and human approval; never inherit acceptance automatically. Keep full release-gate cases in the checklist with their evidence/status. Human acceptance, CI and merge are separate decisions. Formal release requires #13 and explicit approval.

## First integrated handoff

After approved #35 and #39 merges, deliver one version from main (proposed next unused 0.1.0.dev1). Include OneDev version/query, diagnostic redaction/debug, fixed/adaptive budget, timeout and validation failure checks, DeepSeek dry-run, Qwen baseline, auto-clone/reuse, stale/fail-closed, fixed bilingual review without language configuration/CLI options and one real bilingual advisory publication (#36/#13). Avoid duplicate publication and unnecessary LLM calls; real model language compliance remains human-verified. Complete #13's remaining mandatory representative PR cases. No need to deploy separate PR packages.

**Allocated:** `0.1.0.dev1` — see [docs/acceptance/0.1.0.dev1.md](acceptance/0.1.0.dev1.md).
Prior tree identity `0.1.0.dev0` was never delivered as an operator
acceptance package.

## Delivery gate

Enforce version/document/package consistency through existing packaging/CI tests (#40), without adding runtime dependencies or services. The handoff message contains version, full source SHA, CI evidence, exact download/checksum and acceptance document links, known limitations and previous version superseded. Do not hand off a build without the required document.
