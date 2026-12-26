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
give null. No labeled defect corpus or per-run tokens, latency or cost
is present in v2, so those fields remain null. Model request and response,
profile and knowledge revision are grouped separately by local SHA-256
fingerprints. Fingerprints are linkable and must stay private.
