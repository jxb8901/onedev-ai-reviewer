# Troubleshooting (OAR-11)

Synthetic/public guidance. Do not paste enterprise URLs, tokens, diffs or
prompt bodies into public issues.

## Doctor

| Observation | Likely cause | What to do |
|---|---|---|
| `check prereq: fail` Python version | Host &lt; 3.6.8 | Install/use Python 3.6.8+ (approved baseline) |
| `check prereq: fail` git not found | Git missing or wrong `--git` | Install Git or pass `--git /path/to/git` |
| `check config: fail` | Invalid JSON, empty `OAR_CONFIG`/`OAR_MODEL`, unknown alias, missing profile/instruction file, or invalid configured `capability_evidence` | Fix trusted config, profile files and per-alias evidence; no silent fallback |
| `check llm: fail` with `mode=unverified` | `--llm live` | Expected; use mock until gateway verified |
| `check onedev: skip` | Credentials unset or no `--connect` | Set `OAR_ONEDEV_URL`/`USER`/`TOKEN` and pass `--connect`, or run `oar onedev-probe` |
| `check onedev: fail` with version parse | Bare/HTML/empty version body | Doctor shows path/status/content-type/TLS/cause; `#32` accepts bare `16.5.8` / JSON string only |
| `check onedev: fail` TLS | Certificate/CA/verify | Cause chain names SSL errors; `--debug` for traceback; never paste tokens |
| `check llm: fail` `finish_reason=length` | Doctor probe budget too small for reasoning models | Doctor uses `min(2048, max_output_tokens)`; length still fails closed (no retry) |
| `check onedev: fail` | Auth/TLS/network/API | Inspect stage/http_status/path/content-type/TLS; full probe via `onedev-probe` |
| `check git: fail` / live review `stage=ls_remote classification=tls` | Weak/expired/self-signed certificate, wrong CA or hostname mismatch on Git HTTPS | REST `tls.onedev` and Git now share one policy (#74); check the sanitized stderr, CA bundle and exact `OAR_ONEDEV_URL` origin. Permanent fix is a compliant server certificate + trusted CA. Do **not** set global `http.sslVerify=false`; a temporary approved exception is `tls.onedev.verify=false` in trusted config only, removed after the certificate is replaced |
| `check git: fail` classification=authentication/authorization | Credential helper has no/expired credentials, or the account lacks project access | Verify noninteractive `credential.helper` (e.g. `store`) outside OAR; REST token validity does not prove Git credential validity |
| `check git: fail` classification=dns/connectivity/timeout/missing_ref | DNS, firewall/proxy, slow remote, or wrong `--git-ref`/branch | Check name resolution and reachability to the exact origin, then the ref name; rerun the opt-in probe before a live review |

Exit codes: `0` all non-skipped checks ok; `1` failed check; `2` config
error or live-LLM unverified. Live probe success ≠ contract acceptance.

### Capability / limits probes (#30)

| Observation | Likely cause | What to do |
|---|---|---|
| `error: probe requires explicit --model ALIAS` | Missing `--model` | Pass the alias; no silent default probe |
| `limits mode requires explicit operator caps` | `--probe-limits` without caps | Set `--limits-max-requests`, `--limits-max-input-tokens`, `--limits-max-output-tokens` |
| `native_tools=unknown` after 401/429/timeout/5xx/TLS | Transport failure | Not proof the protocol is unsupported; fix auth/network and rerun |
| `native_tools=verified_unsupported` and JSON also unsupported | Neither protocol verified | Block live multi-turn for that alias; do not enable native mode |
| Probe budget exhausted | Default 6 requests / token / time caps | Raise caps only with operator approval; no hidden retries |
| `--output path already exists` or exclusive create fails | Report path exists or appeared during the probe | Choose a new path; never point `--output` at the trusted config |
| limits flags require `--probe-limits` / probe flags require `--probe-capabilities` | Cross-mode flags | Use only the flags for the selected probe mode |

Capability/limits probes never run during `oar review`.

### Tool controller (#54)

| Observation | Likely cause | What to do |
|---|---|---|
| Default live/mock review still one LLM call | Expected | Protocol stays `none` unless a profile explicitly selects json/native |
| Synthetic native/JSON tests pass | Controller fixtures only | Not live alias evidence; run #30 probes separately |
| Live json/native exits 2 | Missing or unverified #30 evidence | Record per-alias probes and set `capability_evidence` or `--capability-evidence`; do not switch protocol |
| Capability evidence alias mismatch | Probe report alias differs from the resolved model | Use the sanitized report for the alias actually selected; no silent fallback |
| Invalid `--capability-evidence` | Explicit override is missing or malformed | Fix that path; the configured alias path is not used as a fallback |

## Review engine

| Observation | Likely cause | What to do |
|---|---|---|
| `INCOMPLETE` before LLM | Truncated/empty/unlabelled diff, oversized input, knowledge budget | Read stderr `bound_kind=` (`fixed_input` vs `adaptive_budget` vs `evidence`) and `reason=`. Fixed input bounds report `actual_bytes`/`limit_bytes` (engine caps such as diff 256KiB are independent of Git’s larger fetch budget). Adaptive overflow reports estimated prompt/mandatory tokens plus `context_length` / `effective_context` / `max_context_length` / `server_context_limit`, reserves, and `fits`. Do not assume adaptive overflow from a large PR alone. See [review-engine.md](review-engine.md) |
| `FAILED` `LLMTimeoutError` / `llm.transport` | Model HTTP request hit configured timeout (default 60s) | Stderr shows `timeout_seconds=` (effective), `elapsed_ms=`, and `timeout_kind=` (`connect` / `read` / `unknown`; urllib often cannot distinguish). `retries=0` at the adapter (timeouts are not recovery-eligible; see #79 in [review-engine.md](review-engine.md)). Raise per-model `timeout_seconds` in trusted config (≤600) and retest; not evidence of a gateway contract defect by itself |
| `INCOMPLETE`/`FAILED` at `stage=validate` | Model JSON failed schema, coverage, or finding-evidence checks | Stderr shows `validation_kind=` (`schema` / `coverage` / `finding_evidence`), `rule=` (error code), `field_path=`, `expected=`, and safe `actual_type` / `actual_count` / `actual_shape` (plus key counts when relevant). Cause chain is redacted; raw model response and diffs are never dumped. Fail-closed — no repair; only malformed/empty JSON and model-declared incomplete coverage are eligible for bounded #79 recovery (default one shared retry), schema/finding-evidence failures are not. Compare another model on the same PR if needed |
| `FAILED` + `UNDETERMINED` | Invalid model JSON, timeout, publisher error | Do not treat as no findings; check diagnostics |
| `STALE` on publish | Source/target SHA moved | Re-run against current SHAs |
| Synthetic `--publish` refused | Mock path must not write to OneDev (#33) | Use `--mode live` with `review --repo … --publish` |
| Profile or instruction file rejected | Missing file, symlink, FIFO/non-regular file, invalid UTF-8, oversized file, unknown skill ID, or invalid `tool_protocol` | Fix the trusted profile/instruction file; see [profiles.md](profiles.md) |
| Doctor `mode=unverified` offline | LLM probe defaults to live | Pass `--llm mock` for offline/CI |
| Missing target tip / objects | Tips use `git ls-remote` on branch refs | Enable `--fetch` / `repository.allow_fetch`; check remotes |
| Stale local refs but remote moved | Local tracking is not authoritative | Expected — ls-remote sees remote; publish refuses drift |
| Auto clone refused | Mapped path missing and fetch disabled | Set `repository.allow_fetch: true` or pass `--fetch` / `--repo` |
| Git auth prompts / 401 on clone | REST token is not used for Git | Configure `credential.helper` / SSH agent under the operator HOME |
| Publish fails after PR retarget | Metadata re-read before write | Re-run review against the new target/source identity |
| Live review missing credentials | `OAR_ONEDEV_*` or model `api_key_env` unset | Set trusted env vars; never put secrets in JSON |
| Ambiguous publish failure | Timeout/5xx after comment may exist | Search PR for idempotency marker; do not blind-retry |
| Publish fails resolving `/users/me` | Token lacks identity or endpoint unavailable | Fix OneDev credentials/permissions; dry-run does not call `/users/me` |
| Comment create HTTP 500 without `userId` | 16.5.8 requires authenticated `userId` | Use a build that resolves `/users/me` on `--publish` only |
| Secret appears in logs | Bug | Stop; file issue; never commit the log |
| Need endpoint/TLS/cause on real review failure | Public stderr is `console_summary` only | Pass `review --debug` for per-call telemetry and redacted traceback chains; trusted failure lines (endpoint/method/TLS/cause) emit on engine failures without dumping prompts/responses. Doctor uses `--debug` the same way |
| Need gateway-returned reasoning locally | Default and CI/non-TTY runs hide it | Use `review --debug --show-reasoning` only on a trusted interactive terminal; never paste reasoning into issues or comments |
| Review usage shows `unknown` | Gateway omitted usage or a call failed | Treat unknown as unknown, not zero; conservative accounted totals are separate from reported usage |
| Capability evidence alias mismatch | Probe report alias differs from the resolved model | Supply a sanitized #30 report for the alias actually selected; no silent fallback |
| Configured capability evidence rejected by doctor | Missing, oversized, non-regular, malformed or mismatched file | Fix `models.<alias>.capability_evidence`; relative paths are resolved from the config directory |
| `Authorization: Basic …` in cause text | Encoded credential must be redacted | Known secrets include `base64(user:token)`; heuristics redact full Basic/Bearer values |

## Installation

| Observation | Likely cause | What to do |
|---|---|---|
| `install.sh` refuses | Missing `src/oar` or Python &lt; 3.10 | Use a complete offline archive |
| Config overwritten | Should not happen | Installer only writes example when `config.json` absent; restore from backup |
| Uninstall deleted knowledge | `--purge` used | Restore from backup; default uninstall preserves `/data/oar` |
| `oar: command not found` | Wrapper not on `PATH` | Use `$PREFIX/bin/oar` or adjust `OAR_BIN_DIR` |

## Connectivity

- Gateway: protocol unverified — never invent request shapes; return gaps to #4.
- OneDev: provisional paths only; use `oar onedev-probe` for structured
  sanitized reports; return gaps to #3.
- No silent TLS downgrade for REST or Git; `http://` requires explicit lab flags on probes and is refused for Git under a trusted OneDev TLS policy.

## Getting a clean local signal

```sh
PYTHONPATH=src python3 -m oar doctor --llm mock --check prereq
PYTHONPATH=src python3 -m oar doctor --llm mock --check config \
  --config config.example.json
PYTHONPATH=src python3 -m unittest discover -s tests -v
```
