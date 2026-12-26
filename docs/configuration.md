# Configuration & model aliases (OAR-05)

Status: trusted JSON configuration and alias selection implemented.
Gateway protocol, actual model IDs and context limits remain
**unverified**; sample values are fictional (`example.invalid`) and the
only working adapter is the mock. See [llm-gateway.md](llm-gateway.md).

## Trust boundary

Only trusted operator configuration, the operator's environment and
explicit CLI flags control endpoints, credentials and model selection.
PR content is data and can never select a model, endpoint or credential.

There is **no implicit config discovery**: a file is loaded only from an
explicit `--config PATH` or the `OAR_CONFIG` environment variable, so
running inside an untrusted checkout cannot silently pick up its config.
With neither, built-in defaults apply: aliases `qwen` and `deepseek`
enabled, model IDs/endpoints unknown (`null`), no credentials.
`OAR_CONFIG` (or `--config`) set but **empty** is a hard error, distinct
from unset — it does not fall back to built-in defaults.

## Schema

See [`config.example.json`](../config.example.json) (mock/fictional).
Top level: `version` (must be `1`), optional `default_model`, optional
`knowledge` (OAR-10; see [knowledge.md](knowledge.md)), optional
`skills` (#48; see [skills.md](skills.md)), optional
`repository` (#33 live Git mapping), optional `review` / `profiles`
(#37; see [profiles.md](profiles.md)), optional `publication`
(#43 native inline comments), and a non-empty `models` object.
Each model entry may set:

- `enabled` (boolean, default `true`)
- `model_id` (string or `null`; actual gateway ID, unknown until verified)
- `endpoint` (https URL or `null`; valid port if present; no
  whitespace/control characters, no userinfo — even empty — and no
  query or fragment, including bare `?`/`#` delimiters)
- `api_key_env` (environment variable **name** or `null`)
- `context_length` / `context_limit_tokens` (synonyms; positive integer or
  `null`; default `131072`, unverified base context)
- `max_context_length` (positive integer or `null`; defaults to
  `context_length` — expansion disabled until raised by the operator)
- `server_context_limit` (positive integer or `null`; reported ceiling only,
  never treated as verified usable capacity)
- `max_output_tokens` (positive integer or `null`; default `16000`,
  unverified; also the request `max_tokens` cap and part of the unified
  output+reasoning reserve with `knowledge.reasoning_reserve_tokens`)
- `safety_margin_ratio` (finite number in `[0, 1)`, default `0.15`; used by
  the adaptive per-request budget)
- `timeout_seconds` (finite, in `(0, 600]`, default 60)
- `capability_evidence` (path string or `null`, default `null`; #67).
  Optional trusted sanitized #30 probe report for that alias. Relative
  paths resolve against the `config.json` directory, not the process
  cwd. Absolute paths are used as given. There is no directory scan
  and no fallback to another alias. When a profile omits `tool_protocol`, this evidence's
  `selected_protocol` is the default protocol (`native_tools` ->
  `native`, `json_fallback` -> `json`, otherwise `none`); an
  explicit profile `tool_protocol` stays authoritative.

Adaptive budgeting (ADR-012 / OAR-29): before each planned LLM call the
engine chooses the smallest integer context `C >= context_length` such that
`P + O + ceil(C*r) <= C`, bounded by `max_context_length`. Ceiling and
margin use Decimal-derived integer arithmetic. `O` is the unified
`max_output_tokens + knowledge.reasoning_reserve_tokens` reserve (null
`max_output_tokens` uses the default 16000 for that check). Optional
content may be pruned; mandatory overflow is INCOMPLETE and no oversized
request is sent. Local context limits are never forwarded to the gateway.
Standalone knowledge selection sizes against the operator **cap** capacity;
effective `C` is computed after selection.

Optional top-level `tls` object with independent `onedev` / `llm`
objects (OAR-29):

- `verify` (boolean, default `true`)
- `ca_file` (path string or `null`; rejected when combined with
  `verify=false`)
- `security_level` (integer `0..5` or `null`; per-context OpenSSL cipher
  `@SECLEVEL` only — never a global policy change)

Doctor warns when verification is disabled or a security level is set.

The `onedev` object also governs Git HTTPS subprocesses (#74):
`ls-remote`, bare clone, controlled fetch and publish freshness checks
apply the same `verify` / `ca_file` / `security_level` to the exact
configured OneDev origin (from `OAR_ONEDEV_URL`) only, per subprocess,
via URL-scoped `git -c http.<origin>.*` plus exact-URL pins, identity
`insteadOf` rewrites and an effective-config preflight that fails
closed on conflicting path/user config or URL rewriting. There is no separate
`tls.git` object and PR content cannot set any of this. Verification
is on by default and overrides a host `http.sslVerify=false` for that
origin; `verify=false` applies only when explicitly configured here,
with warnings, and is never an automatic downgrade or insecure retry.
Redirects from the scoped origin are refused (`followRedirects=false`)
so the policy cannot leak to another origin — configure the final
origin in `OAR_ONEDEV_URL`. Global/system/repository Git config and OS
crypto policy are never mutated; `GIT_SSL_*` / `GIT_CONFIG*` / askpass
environment overrides are dropped, while the operator
`credential.helper` and SSH agent still apply. SSH remotes are
unaffected. Prefer an absolute `ca_file` path. The permanent fix for a
weak server certificate is a compliant certificate plus trusted CA;
treat `verify=false` as a temporary approved exception and remove it
afterwards.

Optional `repository` object (#33 live review):

- `root` (path string or `null`; trusted cache/clone root)
- `allow_fetch` (boolean, default `false`; enable automatic bare clone
  when the mapped path is missing, plus controlled `git fetch` of
  required objects/refs — never checkout)
- `remote` (remote name for the target project, default `origin`)
- `git_executable` (path string or `null`; default `git` on `PATH`)
- `projects` (object mapping OneDev project paths to root-relative
  directories; when omitted, BareCacheLayout derives the subdirectory)

CLI `--repo` overrides the resolved path for one run. `--fetch` forces
`allow_fetch` on for that invocation. Live review fails closed when
neither `repository.root` nor `--repo` is set. Tips always use
`git ls-remote` against trusted remotes (see [git-access.md](git-access.md)).

Optional `knowledge` object (when present):

- `root` (path string or `null`; required when path lists are non-empty)
- `mandatory` / `optional` (arrays of root-relative `.md` paths, ≤64)
- `max_file_bytes` / `max_total_bytes` (positive ints; file ≤ total ≤ 128 KiB)
- `output_reserve_tokens` / `safety_margin_tokens` (non-negative ints;
  when a model `max_output_tokens` is set, CLI/engine use the unified
  reserve `max_output_tokens + reasoning_reserve_tokens` instead)
- `reasoning_reserve_tokens` (non-negative int; default `2048`)

Optional `skills` object (#48; #37 profiles select the same
roots and IDs):

- `roots` (array of trusted skill root paths, ≤8; empty = unset)
- `mandatory` / `optional` (arrays of skill IDs matching
  `[a-z][a-z0-9_-]{0,63}`, ≤64)
- `match_optional` (boolean, default `true`)
- `max_file_bytes` / `max_total_bytes` (positive ints; file ≤ total ≤ 128 KiB)

`roots` is required when any skill ID list is non-empty. Unknown keys
are rejected. PR content cannot set skill roots.

Optional `review.recovery` object (#79, bounded review recovery):

```json
{"review":{"recovery":{"enabled":true,"max_retries":1}}}
```

- `enabled` defaults to `true`; `max_retries` defaults to `1` and
  must be an integer in `0..3` (hard bound; extra attempts, not total
  attempts). Unknown keys and out-of-bound values are hard errors.
- One shared allowance covers transport and validation failures;
  eligible failures, cumulative budget rules and publication guards
  are documented in [review-engine.md](review-engine.md). Disabled
  preserves single-attempt behaviour. No CLI flag or profile override;
  PR content and model output cannot change it.

Optional `review.source_tools` object (#88, trusted source
tools; enabled by default in V0.3):

```json
{"review":{"source_tools":{"enabled":true,"max_output_bytes":32768,
"default_list_limit":50,"max_list_limit":200,"default_search_limit":50,
"max_search_limit":200,"max_offset":10000,"max_query_chars":256,
"max_entries_scanned":5000,"max_bytes_scanned":16777216,
"max_excerpt_chars":200}}}
```

- `enabled` defaults to `true`; explicit `false` preserves V0.2 behaviour
  exactly. Limit fields mirror the #87 `SourceToolLimits` bounds and
  are hard-validated (unknown keys, wrong types and out-of-bound
  values are errors; default page limits must not exceed maxima).
- A trusted profile may override with `source_tools` as a boolean
  (overrides only `enabled`) or an object (field-by-field over the
  config policy); see [profiles.md](profiles.md).
- `tool_protocol` defaults to the selected model capability
  evidence `selected_protocol` when a profile omits it; explicit
  profile selection wins. Live use requires verified per-alias
  capability evidence. Default-on source tools with no capability
  protocol stay single-shot per attempt with a diagnostic;
  explicitly enabled source tools with protocol `none` fail
  closed, and there is no silent fallback when source evidence is
  unavailable. PR content and model output cannot change this
  policy. See [source-tools.md](source-tools.md).

### Review text language (#57)

There is **no** `review.language` setting and **no** `--language` flag.
Every human-facing review is fixed Traditional Chinese via one trusted
system instruction and one LLM request. Built-in Markdown headings,
verdict/severity labels, evidence labels, problem/recommendation text
and the advisory notice are Traditional Chinese. Finding messages ask
for the issue and, where supported, a concise correction. Reviewer-
authored evidence explanations are Traditional Chinese. Original code,
identifiers, literal source excerpts and model names stay as supplied.
Existing configs need no new keys. An omitted `review` object keeps
previous behaviour apart from the #79 recovery defaults above. `review.language` is rejected. Stderr discloses
`review_text: zh-TW Chinese only`. Bounds and safety guards are
unchanged. Canonical JSON enums, paths, SHAs, publication marker and
CLI machine-readable status stay English. Optional trusted
`review.instructions_file` and project profiles are implemented in
#37; custom `publication.template_file` remains deferred. This
supersedes the previous bilingual presentation from #36. See
[profiles.md](profiles.md).

Unknown keys at any level are rejected, as are duplicate JSON keys and
nonstandard JSON constants (`NaN`, `Infinity`). `version` must be the
integer `1` (`1.0`/`true` rejected). Aliases and env-var names must match
in full (a trailing newline fails). The file is read with a bounded
256 KiB limit. Invalid JSON, wrong types and out-of-bounds values are
hard errors with the offending field named; malformed URLs, oversized
numbers and excessively nested JSON are normalized to the same error
type rather than crashing.

## Secrets

Secrets live only in environment variables. The config names the
variable (`api_key_env`); literal credential fields (`api_key`, `token`,
`password`, `secret`, `authorization`, …) anywhere in the file are
rejected by name. Secret values are read on demand and never appear in
reprs, summaries (`<redacted>`), doctor output or error messages; a
missing variable is reported by name only. Redaction covers only those
credential values: other operator strings (config path, model ID,
endpoint, alias) are preserved verbatim for local diagnostics and are
not scanned or auto-redacted, so they must not contain secrets.

## Model selection precedence

Highest first:

1. explicit CLI selection (`oar doctor --model ALIAS` / `oar review --model ALIAS`)
2. `OAR_MODEL` environment variable
3. selected profile `default_model` (#37; review path)
4. `default_model` in the config file
5. built-in default (`qwen`)

An explicitly selected (CLI or env) alias that is unknown or disabled
is a **hard error — no silent fallback** to another model. A configured
default that is unknown or disabled fails the same way. `OAR_MODEL`
set but empty (or blank) is also a hard error, distinct from unset. `oar doctor`
prints a suite report including config source, selected alias and
selection source; invalid config or selection exits 2. `--llm live`
still fails closed as unverified: configuring an endpoint does not
verify the protocol. See [install.md](install.md) and
[troubleshooting.md](troubleshooting.md).

## Capability evidence (#67)

After the final model alias is resolved with the precedence above,
review selects evidence in this order:

1. explicit CLI `--capability-evidence PATH`
2. `models.<resolved-alias>.capability_evidence` from trusted config
3. absent

An invalid explicit CLI override fails closed and does **not** fall
back to the configured path. Missing, malformed, oversized,
non-regular, or alias-mismatched evidence fails closed. Live `json` /
`native` still require `verified_supported` for the requested
protocol before any LLM call or publication. Protocol `none` without
evidence remains single-shot. Explicit evidence keeps the existing
strict schema and alias checks. Mock review does not use the live
protocol gate. Reasoning continuation stays enabled only when the
loaded evidence says `required` for that protocol.

Operator workflow: run the opt-in #30 probe per alias, save the
sanitized JSON next to trusted config (or at an absolute path), set
`capability_evidence` on that alias, then refresh the file after
gateway or model changes. Do not copy matrix fields into `config.json`.
`oar doctor --check config` validates configured evidence offline and
prints sanitized matrix fields only. Doctor does not probe, switch
models, mutate config, or make network calls.

See [llm-gateway.md](llm-gateway.md).

## Review presentation and profiles
#57 (V0.1.0) requires fixed Traditional Chinese review output and supersedes the bilingual presentation from #36. No language setting or CLI language option is needed or supported. #37 implements optional `review.instructions_file` (null default) and project profiles. Custom `publication.template_file` stays deferred. See [profiles.md](profiles.md) and [review presentation design](review-presentation.md).

### Native inline comments (#43)

Optional trusted `publication.inline_comments`:

```json
{"publication":{"inline_comments":{"enabled":false,"max_comments":20,"verified_contract":null}}}
```

- `enabled` defaults to `false`. `max_comments` defaults to `20` and must be an integer in `1..100`.
- `verified_contract` defaults to `null`. When present it must record the operator-verified `server` origin (no path, query or fragment) and exact `version`. `enabled` alone is not evidence. A matching live version below 16.8.0 still stays summary-only.
- No CLI flag or profile override. Enabling inline comments alone never authorizes writes. Dry-run remains the default; `--publish` remains the write authorization.
- Disabled or omitted: existing summary-only publication.
- Enabled without a matching operator-verified contract, or when the live server/version does not match that contract: summary-only with an explicit diagnostic. Version `>=16.8` plus a GET list is not verification, and later versions are not assumed supported.
- Unanchorable or capped findings stay in the summary. The live 16.8 contract is unverified until a human probe records the contract.

### Authorized feedback collection (#81)

Optional trusted `feedback` section (enabled by default in V0.3):

```json
{"feedback":{"enabled":true,"store_path":"feedback.sqlite3","allowlist":{},"verified_contract":null,"max_store_bytes":67108864,"retention_days":0,"overlap_comments":50,"max_comments_per_sync":1000}}
```

- `enabled` defaults to `true`; set `false` to opt out. `store_path` (local SQLite file, never a `.json` per-PR memory path, never inside knowledge/skill roots) defaults to `feedback.sqlite3` beside the trusted config file (built-in defaults: `~/.local/share/oar/feedback.sqlite3`); a relative path resolves against the config file directory. Both forms are normalized to an absolute path at load time -- including `--config conf/config.json` (store in `conf/`, never `conf/conf/`) and a bare `--config config.json` in the cwd (store beside it in that cwd, not the home data directory) -- so the review path and `oar feedback` always open the same store. The store is created owner-only (`0600`), and only for published/ambiguous runs or explicit feedback commands: a dry-run does not open, create or migrate it.
- `allowlist` maps project paths to numeric OneDev user IDs authorized to give feedback there. Display names are never accepted. Live sync for a project without an allowlist fails closed; a configured allowlist is also enforced on local imports.
- `verified_contract` defaults to `null`. Record it only after human acceptance verifies the actual server's PR comment read/pagination, stable comment ID, author `userId` and edit/delete observability; it must name the exact server origin and exact version. Without a matching contract, `oar feedback sync` fails closed and only attested `oar feedback import` collects.
- Bounds: `max_store_bytes` (1 MiB..1 GiB), `retention_days` (0 = retain; prune is always explicit `--confirm`), `overlap_comments` (0..1000; bounds partial listings only -- live sync collects a complete listing and reconciles it in full, and a known feedback comment is never skipped), `max_comments_per_sync` (1..10000; overflow fails closed, never truncates).
- No CLI/profile override of authorization. Feedback failure never changes a review outcome; no LLM call or knowledge edit occurs in the feedback path.
