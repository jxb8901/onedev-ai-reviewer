# Versioned delivery and operator acceptance policy (#40)

**Mandatory for every operator acceptance delivery**, including development builds, bug fixes and improvements. This policy does not authorize merges, tags, formal releases or human sign-off.

## Version identity and packaging

- Allocate the next unused development version (e.g. 0.1.0.dev1, .dev2, etc.) before building the acceptance package; use RC/final numbering only with the appropriate approval. Verify prior allocations. Never reuse a delivered version for different content.
- One delivered version identifies one clean approved main commit and an immutable offline package/checksum. Align VERSION, runtime __version__, installed oar --version, archive filename/root, PACKAGE_META, changelog and acceptance document. Record the full source SHA in package metadata and delivery evidence, not as a self-referential hash in a tracked file. No dirty override or version mismatch.
- Ordinary per-PR CI packages remain developer evidence, not operator acceptance packages. Run the full combined automated regression suite on the delivered clean main commit before every handoff, not only tests for the delta. Preserve Python 3.6.8 compatibility and disclose exact runtime test evidence and limitations.
- Provide a complete offline Linux archive, SHA256, and matching acceptance document. Retain the immutable assets through acceptance or arrange an approved immutable retained handoff; do not rely solely on expiring three-day CI artifacts.

## Mandatory per-version document

Track docs/acceptance/<version>.md and include it in the archive. Provide its direct commit-pinned link with the archive/checksum. The document must include:
1. Version, scope, previous delivered/accepted baseline, PR/issues and release notes, known defects, limitations and config changes.
2. Numbered executable checksum/version verification, installation/upgrade, configuration-preservation and essential smoke steps for the new package, plus rollback readiness/instructions. Preserve external config/data/logs. A full rollback rehearsal is repeated only if affected or still required by the cumulative gate.
3. Delta manual execution checklist: new/modified features, dependent or affected regressions, and essential new-package smoke. Each case has ID, mandatory/optional designation, purpose, prerequisites/test data, exact command or observation (synthetic placeholders), expected result/exit status/write count, actual result, PASS/FAIL/BLOCKED/N/A (reason required), and local evidence reference. Do not copy the entire historical checklist into every version; one execution may provide evidence for several observations.
4. Prior-evidence impact assessment and cumulative gate reference, human reviewer/date, version-specific acceptance decision and outstanding blockers. Start unexecuted delta cases PENDING, never prefill PASS. Keep actual enterprise evidence and sign-off details private. Public docs and comments use sanitized summaries only.

## Delta acceptance and cumulative release gate

- The first integrated baseline requires its complete baseline acceptance. A subsequent dev/RC handoff requires full automated regression, new-package verification and essential manual smoke, and only the manual cases covering the added/changed/affected behavior. Repeat other manual tests when the impact assessment or a still-open required gate warrants it, not merely because a version changed.
- Maintain the full cumulative milestone checklist in #13 (or the corresponding human-owned gate for a later milestone). This is separate from the per-version execution checklist. Track required cases, accepted evidence and pending/failed/blocked cases across deliveries. Preserve historical version guides and evidence; never erase outstanding mandatory cases or require duplicating the whole gate in each version guide.
- Reuse earlier evidence only if it is already human-accepted and demonstrably unaffected. Document old version and case ID, exact archive checksum/source SHA, outcome and local evidence reference, impact rationale/dependencies, reuse or recheck decision, approver/date. No automatic inheritance, no new PASS for unexecuted cases. Superseded requirements require new evidence; untested, failed or blocked mandatory cases remain open in the cumulative gate. If an open case blocks the current delta, resolve it before accepting that delta.
- Full regression CI covers unaffected synthetic safety and compatibility cases every delivery. Recheck affected live behavior, including dependencies, without weakening the safety or runtime gate. Use one authorized review for multiple observations; avoid unnecessary LLM requests and duplicate live comment publication. Mock evidence is never a substitute for a required real contract/UI check.
- Human delta acceptance, CI, merge and formal release approval are distinct. At the RC/final release gate, reconcile the cumulative evidence against the latest source/version, rerun affected/essential or unresolved mandatory checks and complete all outstanding blockers; only the human may approve formal release. A successful dev delta does not imply formal release acceptance.

## Defect and improvement loop

Record the tested version and case in the issue. Fix via focused reviewed PR and regression tests. Allocate a fresh unused version, build the complete immutable package from approved clean main after full regression CI, supply a new version-specific delta guide and retest changed/dependent cases plus essential smoke. Human confirms the delta explicitly; update cumulative evidence only after impact assessment and approval. Never reuse a delivered version or automatically extend a prior pass.

## First integrated handoff (historical baseline)

The delivered 0.1.0.dev1 baseline combined #35 and #39. Its immutable guide/delivery record remains historical evidence. #57 supersedes the previous fixed bilingual presentation: dev2 verifies the new Traditional Chinese-only presentation, including real OneDev UI rendering, while unaffected prior evidence may be reused under the above rules. #13 retains both model aliases' live checks/publications, five representative real PRs, external knowledge/context limits and all other release-gate requirements. No separate PR builds for operator acceptance.

## Delivery gate

Enforce version/document/package consistency through existing packaging/CI tests (#40), without adding runtime dependencies or services. The handoff message contains version, full source SHA, CI evidence, exact download/checksum and acceptance document links, known limitations and previous version superseded. Do not hand off a build without the required document.
