# Local quality counts

Run `oar feedback stats --config config.json --server https://example.invalid --project group/name --limit 25 --offset 0`.
Omitting all four scope and paging options retains the original counts.
For a future authenticated UI, authorize the server and project per request
before calling oar.analytics.quality_page. Never pass through arbitrary
browser scope or expose the output publicly. No web endpoint is enabled here.

Metrics describe one ordered page of published findings, newest registration
first then run and finding IDs. Limit 1–50. An offset is valid only against
unchanged data. Use next_offset until null. Do not average page percentages.
The reader uses the same temporary storage precautions as memory.md.
It rejects unsupported schemas and oversized pages without partial counts.

Coverage is active verified feedback (including severity-only and partial)
over all page findings. Conflicts, revocations and unverifiable authors
remain in the total only. Precision counts confirmed plus accepted risk
over those plus false positives. FDP counts false positives over that same
denominator. Partial does not establish a binary verdict. Severity accuracy
requires a matching-scale original P0–P3 and an explicit active severity,
excluding conflicts and false positives. Legacy critical/major/minor/info
labels have no approved conversion and are excluded. Empty denominators
give null. The severity_incomparable count and severity_reason explain missing
comparisons. Recall without labels and cost without pricing remain null.

The versioned run_metrics_v1 extension stores only complete reported
token totals and review duration in milliseconds at first registration.
It follows the owning run on prune. Legacy and incomplete observations
are unknown. Page and group totals sum known values only and include
separate sample counts. Run metrics and run_groups use a separate
ordered page of published runs, including reviews without findings. Each
run contributes once. The shared offset and limit apply independently to
both lists. next_offset advances until both are exhausted. Separate
next_run_offset and next_finding_offset indicate individual exhaustion. These are never project-wide totals.
See memory.md for the extension backup and rollback contract.
 Model request and response,
profile and knowledge revision are grouped separately by local SHA-256
fingerprints. Fingerprints are linkable and must stay private.

## Restricted intranet page

GET /quality serves only a blank filter. Each same-origin POST rechecks
the claimed account, then uses the one approved project. All reachable
users must be permitted to see the displayed IDs, dispositions, severities
and aggregate fingerprints, regardless of username. Filter by one positive
PR number or leave blank. The default page size is 25. Enter the next offset
shown and recheck the account on each page. Fold out the details to inspect
the same grouped counts, denominators, unknowns and usage as the CLI.
No browser session or ledger mutation. Disable the service if any of these
limited fields are sensitive to any member of the reachable audience.
