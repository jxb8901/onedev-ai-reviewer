# Minimal full review engine (OAR-07)

Status: orchestration implemented with mock/simulated LLM evidence
only. The live gateway protocol, OneDev contracts, model IDs and
limits remain **unverified**; no live transport exists. All examples
are synthetic.

## Flow

`ReviewEngine.run(review, model=..., publish=False)`:

1. Validate immutable identity (project, PR number, full source /
   target / merge-base commit ids) and bounds. Oversized title,
   description, requirements, diff, changed-path count, or knowledge
   is `INCOMPLETE` — never silently truncated, and the LLM is not
   called. An empty diff is incomplete coverage, not "no findings".
2. Load knowledge through the `KnowledgeProvider` seam (OAR-10, #11;
   default is explicitly empty). Selected names and a SHA-256 digest
   of name+content are recorded.
3. Build the prompt: trusted system rules plus a JSON user payload.
   PR title/description/diff sit under `untrusted_pr_data` and are
   data, never instructions; they cannot control credentials,
   endpoints, model selection, tools, or publication. Knowledge is
   reference material and cannot override the system rules or output
   schema. There are no tools, no memory, and no agent loop.
4. Call the injected `LLMClient` once. Requested/actual model, mode
   (`mock`/`simulated` only), request ID, and usage are recorded;
   missing attribution is a failure.
5. Validate model output through the `ResultValidator` seam
   (OAR-08, #9; default `BasicStructuralValidator` accepts only
   version-1 JSON with summary, `coverage: "complete"`, and bounded
   findings with valid severity, changed path, and line).
6. Derive the verdict from findings only after successful
   validation: critical/major → `CHANGES_REQUIRED`, other findings →
   `CHANGES_SUGGESTED`, none with complete coverage → `NO_FINDINGS`.

Execution status (`COMPLETED`/`INCOMPLETE`/`FAILED`/`STALE`) is
separate from verdict. Every failure — knowledge, LLM, validation,
stale check, publication — yields verdict `UNDETERMINED`; an error
is never reported as no findings. Stage, run ID, SHAs, model, and
request ID are preserved on the report, with the original exception
chained as `__cause__` for trusted local diagnostics (structured
diagnostics proper are OAR-06, #7). Report rendering contains no PR
content.

## Publication

Dry-run is the default and never calls the publisher. Publication
requires all of: explicit `publish=True`, an injected `Publisher`
(OAR-09, #10; none is configured in this build), and an injected
`ShaProvider`. Immediately before publishing, current source and
target SHAs are re-read; any movement makes the result `STALE`,
verdict `UNDETERMINED`, and nothing is published. A publisher
exception is `FAILED` with publication state unknown (retry
ambiguity is OAR-09's to document/resolve); the engine never claims
published or clean after such a failure. Advisory only: no formal
approval, no merge, no code modification.

## CLI

```sh
PYTHONPATH=src python3 -m oar review \
  --project group/name --pr-number 7 \
  --source-sha <40-hex> --target-sha <40-hex> \
  --merge-base-sha <40-hex> \
  --diff-file synthetic.patch --changed-path app.py
```

Uses trusted config/model-alias selection (OAR-05) and the synthetic
mock LLM (optionally `--mock-response-file` with a synthetic JSON
response). `--publish` is explicit-only and currently fails closed
because no publisher is configured. Exit codes: 0 completed, 1
incomplete/failed/stale, 2 usage/config/input errors.
