# Minimal full review engine (OAR-07)

Status: orchestration implemented. Synthetic CLI uses the mock LLM;
live CLI (#33) wires the OpenAI-compatible adapter, OneDev identity,
Git merge-base diff, CommentPublisher and SHA recheck. Enterprise
OneDev/gateway contracts, model IDs and limits remain **unverified**
until #13. Public examples stay synthetic.

## Flow

`ReviewEngine.run(review, model=..., publish=False)`:

1. Validate immutable identity (project, PR number, full source /
   target / merge-base commit ids), OAR-04 diff evidence, and bounds.
   Truncated, unlabelled/incomplete, byte-length-mismatched or empty
   diffs, and empty changed-path lists, are `INCOMPLETE` before any
   LLM call; a completeness claim additionally requires an explicit
   non-empty evidence source and an explicit byte length.
   `ReviewInput.from_diff_result` carries identity,
   truncation/empty flags, byte length and paths from OAR-04.
   Oversized title, description, requirements, diff, changed-path
   count/size, knowledge items/names, or the aggregate serialized
   prompt is `INCOMPLETE` — never silently truncated. The aggregate
   prompt is also checked against the configured model context limit
   conservatively without a tokenizer (one token per byte plus an
   output reserve).
2. Load knowledge through the `KnowledgeProvider` seam (OAR-10, #11;
   `FileKnowledgeProvider` when a trusted root/selection is configured,
   otherwise explicitly empty). Trusted skills (#48) use the same seam
   and may be combined with legacy knowledge files. Selected names and
   a SHA-256 digest of name+content are recorded; optional omissions
   appear on the knowledge/skill manifest (see [knowledge.md](knowledge.md)
   and [skills.md](skills.md)).
3. Build the prompt: trusted system rules plus a JSON user payload.
   PR title/description/diff sit under `untrusted_pr_data` and are
   data, never instructions; they cannot control credentials,
   endpoints, model selection, tools, language, or publication.
   Knowledge is reference material and cannot override the system
   rules or output schema. Trusted operator instructions and the
   selected profile (#37) may supplement those rules; they cannot
   replace safety, schema or locale requirements, and they count
   toward the prompt budget. A fixed Traditional Chinese locale
   instruction (#57) always appends last so summary/finding text is
   Traditional Chinese (one finding per issue) inside the same
   single request; reviewer-authored evidence explanations are
   Traditional Chinese; original code, identifiers and literal
   source excerpts stay unchanged; finding messages state the
   problem and, where supported, a concise correction;
   JSON keys/enums stay English. There is no language config or
   `--language` flag. `measure_prompt_bytes` includes the
   instruction. Stderr discloses `review_text: zh-TW Chinese only`.
   `tool_protocol` defaults to the selected model capability
   evidence `selected_protocol` when a profile omits it (explicit
   profile selection wins); with no capability protocol the review
   stays single-shot with protocol `none`. Under `json` or
   `native`, the shared controller may retrieve optional skills by
   catalog ID. When trusted
   `review.source_tools` / profile `source_tools` policy additionally
   enables source tools (#88, enabled by default in V0.3), the same
   controller offers `get_file_content` / `list_files` / `search_code`
   over the fixed old merge-base / new source commits after the
   complete diff and mandatory context; enabled-but-unavailable source
   evidence fails closed with no silent fallback. There is no memory,
   no agent loop, and no translation call. Elapsed review time on the published comment is measured
   from review start to result ready, excluding publication.
4. Call the injected `LLMClient` through the shared tool
   controller (#54). Protocol `none` (explicit, or the
   capability-evidence default when none is verified) is one
   completion and no tools. Json/native may offer `get_skill` /
   `get_reference`, plus the #88 source tools when trusted policy
   enables them. Live json/native still requires #30 evidence.
   Cumulative #79 budgets are shared across skill/source calls and
   recovery attempts; attempt-local delivered evidence resets on
   retry and undelivered evidence is never manifested or reused.
   The engine
   validates the response contract itself (an injected client
   returning a response object directly cannot bypass OAR-03
   policy): `finish_reason` must be exactly `stop`
   (`length`/truncation is `INCOMPLETE` with the finish reason
   preserved, other finish reasons fail), usage fields that are
   present must be non-negative integers, content non-empty, and
   requested/actual model, mode (`mock`/`simulated`/`live`), and
   request ID recorded; missing attribution is a failure. See
   [tools.md](tools.md).
5. Validate model output through the `ResultValidator` seam
   (OAR-08, #9; default `BasicStructuralValidator` accepts only
   version-1 JSON with summary, `coverage: "complete"`, and bounded
   findings with valid severity, changed path, and line; optional
   `rule_ids` are allowed). The engine independently enforces coverage
   and finding validity, so an injected validator returning incomplete
   coverage or invalid findings can never yield `COMPLETED`/`NO_FINDINGS`
   or publish. Optional finding `rule_ids` must match rule content
   actually supplied in that run (#52). Catalog-only or budget-omitted
   rules cannot be cited. Optional finding `source_refs` (#88, at most
   8) must match actually delivered citable source evidence exactly
   (side/full commit/path/range/digest); denied, absent, undelivered
   or invented refs fail validation with zero writes. Related
   unchanged source supports rationale only and never becomes the
   finding location or inline anchor; missing optional evidence is a
   #75 limitation (count only in publication). Generic findings are
   not force-mapped.
   Optional `knowledge_suggestions` (#49) may accompany findings on the
   same completion. Targets must be approved skill or reference IDs.
   Invalid optional suggestions are isolated with sanitized rejection
   paths; otherwise valid findings, coverage gates and verdict stay
   available for publication. Dynamic #55 retrieval, when enabled, still
   uses the shared controller; suggestions do not add an LLM call.
   Finding path checks are unconditional: empty changed paths
   disable nothing. After validation, #42 maps each finding onto
   verified diff hunks for summary navigation; unverified lines stay
   in the finding list and do not change the verdict. The system
   prompt asks the model for source-commit path/line, merge-base
   location only for a whole-file deletion, and `line: null` when no
   reliable source line exists. Ordinary LLM/knowledge/publisher exceptions and
   malformed publisher receipts are normalized into structured
   reports with the original cause preserved.
6. Derive the verdict from findings only after successful
   validation: critical/major → `CHANGES_REQUIRED`, other findings →
   `CHANGES_SUGGESTED`, none with complete coverage → `NO_FINDINGS`.

Execution status and structured diagnostics are OAR-06
(`oar.diagnostics.ExecutionStatus`/`DiagnosticSession`/
`exit_code_for`), integrated rather than duplicated; the report
carries the `DiagnosticReport`. Known secret values (caller-supplied,
e.g. read via `api_key_env` in the CLI), the system/user prompt,
knowledge content, and the model response are registered in the
session redaction context, so public and trusted diagnostic views
(including cause text) redact them while legitimate paths, SHAs,
model and request IDs are preserved. Stage failures are recorded
through adapter-aware `record_exception`, preserving HTTP status,
finish reason, model/request ID metadata and `INCOMPLETE` status
instead of promoting it to `FAILED`. Context/knowledge incomplete
failures attach allowlisted diagnostics on the failing stage and
surface them on the public console summary as `reason=` plus
`bound_kind=` (`fixed_input` for engine input caps such as
`MAX_DIFF_BYTES`, `adaptive_budget` for ADR-012 context planning,
`evidence` for completeness gates). Fixed bounds report
`actual_*`/`limit_*` only; adaptive overflow also reports estimated
prompt/mandatory token bounds, base/effective/max/server limits,
output reserve, and safety margin — never prompt or diff bodies.
Validate-stage failures similarly expose `validation_kind=`
(`schema` / `coverage` / `finding_evidence`), `rule=`, `field_path=`,
`expected=`, and safe `actual_type` / `actual_count` / `actual_shape`
(never raw model JSON or enterprise diffs); validation stays
fail-closed with no automatic repair; bounded restart of the whole
attempt is the #79 recovery policy below, not validator repair.
Engine LLM/OneDev failures also emit a redacted trusted failure block
(endpoint/method/TLS/cause via the existing formatters); `review
--debug` adds the redacted traceback chain. Known secrets include
HTTP Basic `base64(username:token)` encodings.
Status is separate from verdict.
Every failure yields verdict `UNDETERMINED`; an error is never
reported as no findings. Result output (escaped summary/findings,
legitimate paths/SHAs preserved) is separate from the OAR-06 public
diagnostic summary; log fields are display-escaped/redacted by
OAR-06 helpers.

## Publication

Dry-run is the default and never calls the publisher. Publication
requires all of: explicit `publish=True`, an injected `Publisher`
(OAR-09 / live CLI wires `CommentPublisher`), and an injected
`ShaProvider` (live CLI: `OneDevShaProvider`). Immediately before
publishing, current source and target SHAs are re-read; any movement
makes the result `STALE`, verdict `UNDETERMINED`, and nothing is
published. A publisher receipt with an empty ID is malformed and
fails; a publisher exception is `FAILED` with publication state
unknown (retry ambiguity is OAR-09's to document/resolve); the engine
never claims published or clean after such a failure. Advisory only:
no formal approval, no merge, no code modification. Mock/simulated
results are refused by `CommentPublisher` when the transport is
`OneDevCommentTransport`.

## CLI

Live mode (project + PR; no manual SHAs/diff) — dry-run default:

```sh
PYTHONPATH=src python3 -m oar review \
  --project group/name --pr-number 128 \
  --repo /path/to/trusted/clone \
  --config /etc/oar/config.json --model deepseek
# Explicit publish (one attributed comment after SHA recheck):
PYTHONPATH=src python3 -m oar review \
  --project group/name --pr-number 128 \
  --repo /path/to/trusted/clone \
  --config /etc/oar/config.json --model deepseek --publish
```

Requires `OAR_ONEDEV_URL` / `OAR_ONEDEV_USER` / `OAR_ONEDEV_TOKEN` and
the selected model's `api_key_env`. Resolves identity via OneDev,
verifies commits and merge-base via Git (`oar-04-git-diff` evidence),
calls the OpenAI-compatible adapter once, and refuses stale /
incomplete / failed / undetermined results before any write.

Live mode resolves authoritative source/target tips with **`git ls-remote`**
on the PR `sourceBranch` / `targetBranch` against trusted remotes (not
historical OneDev update tip hashes; OneDev branches REST is unavailable
on 16.5.8). Configure `repository.root` (+ optional `projects` mapping)
or pass `--repo`. Missing mapped repos auto `clone --bare` when
`allow_fetch` / `--fetch` is set; required objects are fetched under lock
(never checkout). Remote URL identity is validated; cross-project PRs use
separate remotes.

Synthetic / mock mode (explicit `--mode mock`, SHAs + diff; never publishes):

```sh
PYTHONPATH=src python3 -m oar review --mode mock \
  --project group/name --pr-number 7 \
  --source-sha <40-hex> --target-sha <40-hex> \
  --merge-base-sha <40-hex> \
  --diff-file synthetic.patch --changed-path app.py --diff-complete
```

Synthetic diff evidence is caller-supplied and explicitly labelled
unverified. `--publish` on the synthetic path is refused. Exit codes
follow OAR-06 `exit_code_for`: 0 completed, 1 incomplete, 2 failed
(and usage/config/input errors), 3 stale.

Default review runs write concise progress and a usage summary to
stderr. `--debug` adds per-call telemetry. `--show-reasoning` requires
`--debug` and is suppressed unless stderr is a trusted interactive
terminal outside CI. Stdout remains the review report. Missing usage
is reported as unknown. See [diagnostics.md](diagnostics.md).

## Coverage semantics (#75)

`complete` means every supplied changed path/hunk in the
evidence-gated diff was reviewed. Missing external context alone
(unchanged files, callers, tests, linked issues, requirements detail,
optional knowledge/skills not supplied) is not incomplete: the model
reports `complete` with bounded `coverage_limitations`. The
published summary labels this as supplied-diff completeness
（完整（所提供差異）) and, when limitations exist, shows only a
bounded limitation count with a full-context-confidence caveat;
limitation text itself is never published. Incomplete
requires a structured `model_*` `coverage_reason`; engine-detected
sources use distinct codes (`diff_truncated`,
`diff_evidence_incomplete`, `input_budget`,
`mandatory_context_incomplete`, `tool_budget`, `output_length`,
`unspecified` for legacy payloads). Independently validated partial
findings from an incomplete result are preserved for local viewing
only, marked incomplete/unverified, never published and never a
passing verdict. Bounded recovery (#79, below) may restart the
attempt for model-declared incomplete coverage of the fully supplied
diff; it never publishes a partial result.
Evidence must be verbatim contiguous whole lines from the supplied
diff (#76), and rule citations copy the exact declared case (#77).

## Bounded review recovery (#79)

Trusted `review.recovery` (`enabled` default `true`, `max_retries`
default `1`, hard-bounded to `0..3`) permits a bounded restart of the
whole review attempt. `max_retries` counts extra attempts; one shared
allowance covers transport and validation failures together, and the
adapter/tool controller never retry internally, so there is no nested
amplification. Disabled (or `max_retries=0` for retries) preserves
single-attempt behaviour; no profile, PR content or model output can
change the setting.

Before validation, one unambiguous single JSON fenced object
(```` ```json ```` or untagged, nothing outside the fence) is
deterministically unwrapped; ambiguous fences, prose, arrays and
other tags are not, and the strict schema still applies to the inner
object. This is not repair.

Eligible failures only: malformed/empty model JSON, model-declared
incomplete coverage of the fully supplied diff, output-length
truncation when the cumulative budget permits another attempt, and
transient HTTP 429/5xx (bounded exponential backoff 0.5s doubling,
capped at 8s). No retry for missing/truncated input, invalid config,
Git/auth or other 4xx, timeouts, schema/finding-evidence violations,
exhausted budget, or publication (publication is never retried and
runs at most once, after the final validated complete result and the
stale-SHA recheck; dry-run still writes nothing).

A restarted attempt reuses the same immutable diff, model, profile,
knowledge, prompt and protocol verbatim; knowledge is not reloaded.
Attempt-local tool supplies and rule citations are rolled back to the
pre-attempt baseline, while cumulative call/tool/round/token/time
accounting is preserved and checked before every LLM call (tool-loop
calls included). Actual tool rounds are tracked independently of
tool calls and never refresh: a restarted attempt whose round budget
is exhausted gets an explicit `max_rounds=0`, so only a final
no-tool response can succeed and any tool turn fails without
executing. Tool protocols keep their existing cumulative controller
caps across attempts instead of refreshing them; protocol `none` is
capped at the per-call bounds times the attempt allowance. Unknown
usage is accounted conservatively (estimated input, sent output cap)
and cumulative reported usage stays unknown if any call is unknown.
Only the final validated complete result can complete or publish.
Sanitized per-attempt telemetry (`review_recovery:` lines and the
snapshot `recovery_attempts`) records attempt, outcome, reason,
retry decision, HTTP/finish/validation labels, the response shape
label (`none`/`empty`/`json_object`/`json_array`/`json_scalar`/
`fenced_json`/`text`) and its byte length, backoff and cumulative
counters only — never prompts, bodies or tool payloads.
