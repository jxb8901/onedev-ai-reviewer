# LLM gateway adapter (OAR-03)

Status: interface, mock, simulated parser, and a single OpenAI-compatible
non-streaming `chat/completions` adapter (OAR-29) are implemented. The
enterprise gateway protocol, model IDs and context limits remain
**unverified**; `mode=live` labels the transport path only and is **not**
verified contract evidence (ADR-004 / #13). Simulated evidence must never
be labelled live. All public examples are synthetic.

## Interface

`oar.llm` defines a model-independent interface:

- `ChatRequest`: requested model (alias or ID), messages, run ID, optional
  `max_tokens` (positive integer) / `temperature` (finite number).
  Prompt content is hidden from reprs.
- `ChatResponse`: content (hidden from reprs), requested model, **actual
  model**, optional **usage** (prompt/completion/total tokens), **finish
  reason**, **request ID**, latency, optional separated **reasoning**,
  and `mode` (`mock`, `simulated`, or `live` for the OpenAI-compatible
  transport path — not verified enterprise acceptance).
- `LLMClient` protocol: `complete(request) -> ChatResponse`.
- Errors preserve stage, run ID, requested/actual model, request ID,
  finish reason and HTTP status where available, with identifier values
  kept **exact** on the error object for trusted local diagnostics, and
  the original exception chained as `__cause__`. Public summaries
  (`diagnostic()`, doctor render) use fixed safe messages and
  display-escaped, length-bounded identifiers; that escaping only
  prevents log forging — it is **not secret redaction**. Public messages
  never include credentials, raw exception text, endpoint URLs or
  response bodies: `MalformedResponseError`,
  `EmptyResponseError`, `TruncatedResponseError`,
  `UnexpectedFinishReasonError`, `LLMTimeoutError`, `LLMHttpError`,
  `LLMTransportError`, `GatewayNotVerifiedError`.

## Success and metadata policy

A response is a success only when **all** of these hold:

- HTTP status is 2xx (redirects are errors, never followed);
- `finish_reason` is exactly `stop` — `length` is truncated, and
  `content_filter`, `tool_calls` or any unknown reason is an error
  on the single-shot path. The controller may opt in to
  `tool_calls` only for an explicit native tool request (#54/#55);
  default review does not opt in;
- content is non-empty;
- the actual model and request ID are present — they are never
  fabricated from the request;
- usage is optional; when present, fields that appear must be
  non-negative integers (never fabricated);
- the payload is within the size bound (oversized is rejected, never
  silently truncated).

Timeouts (including URL-error timeouts) and HTTP/transport failures are
normalized to staged errors with fixed public messages; the original
exception is chained as `__cause__` for trusted local diagnostics.
Deeply nested malformed JSON is likewise normalized to
`MalformedResponseError`.

Follow-up for the real gateway implementation (not this offline scope):
decide usage-total consistency (`total_tokens` vs prompt + completion;
some gateways may count cached/reasoning tokens separately) from the
verified contract before rejecting on it.

## Mock and simulated clients

`MockLLMClient` is deterministic and offline: synthetic content, actual
model `mock:<requested>`, word-count usage, `mock-<digest>` request ID.
It can inject empty/truncated/unexpected-finish/error outcomes for tests.

`SimulatedGatewayClient` exercises the assumed wire-shape parser through
an injected transport seam that receives only the request body and
timeout — no URL, headers or credentials. Its responses are labelled
`mode="simulated"`.

## Assumed wire shape (unverified)

The parser accepts an OpenAI-compatible-shaped chat completion
(`choices[0].message.content`, `choices[0].finish_reason`, `model`,
optional `usage`, `id`). Provider reasoning fields
(`reasoning_content` / `reasoning`) are separated from content. This
shape is an assumption to be confirmed or replaced by internal gateway
probes.

## OpenAI-compatible adapter (OAR-29)

`OpenAICompatibleClient` performs one non-streaming POST to
`chat/completions` via the shared `urllib` transport with an
**independent** LLM TLS context (verify on by default, custom CA,
explicit `verify=false` / security level only when approved, warnings in
doctor/logs, no auto-downgrade, redirects rejected so Bearer tokens never
cross origins). Configure a complete endpoint or an API base (no
duplicate `/v1`). Bearer token comes from the per-alias environment
variable; there is no `/models` dependency. Initial configurable targets
are context **131072** and max output **16000** (unverified). Optional
provider reasoning parameters are accepted only from trusted config after
operator verification. Usage on responses is optional. Live Python
completion against the enterprise gateway and PR comment write remain
#13 manual acceptance.

## Models and limits

- Aliases: `qwen`, `deepseek` (architecture: Models and profiles).
  Actual gateway model IDs behind the aliases are **unknown**.
- Initial configurable context/output targets above are **not** measured
  service limits. Knowledge and the review engine share one unified
  output+reasoning reserve (`max_output_tokens` +
  `reasoning_reserve_tokens`) and the adaptive ADR-012 budget
  (`context_length` / `max_context_length` / `safety_margin_ratio`).
  Local context caps are never sent to the gateway. Record sanitized
  actual limits after probes.
- Explicit unavailable model fails; any fallback must be disclosed and
  the actual model recorded (ADR-018).

## Doctor probe

OAR-11 expanded `oar doctor` into a host suite. The LLM check still uses
this adapter:

```sh
oar doctor --llm mock      # offline/CI: prereq + config + mock llm + onedev skip
oar doctor --llm mock --check llm --model deepseek
oar doctor                 # default --llm live (consumes tokens)
oar doctor --debug         # trusted local traceback chains (redacted)
```

The LLM check sends **one** synthetic ping and uses a bounded model-aware
`max_tokens` budget: `min(2048, configured max_output_tokens)` (not a
hardcoded 16). Length/`finish_reason=length` fails closed with no
retry/fallback in the doctor probe; the review engine's bounded #79
recovery (transient HTTP 429/5xx and eligible validation failures,
one shared allowance, cumulative budgets) is documented in
[review-engine.md](review-engine.md) and does not apply to probes. Doctor output reports
effective `request_max_tokens`, actual model, finish reason, and usage
when supplied. Transport/parse failures include trusted local diagnostics
(endpoint/method/status/TLS, redacted cause chain; optional `--debug`
traceback) and never Authorization, API keys, or raw payloads.

A mock/simulated result proves only the interface. A successful live
transport probe is **not** full gateway contract acceptance (#13). A blank
`--model` is a clean CLI error (exit 2). See [install.md](install.md) and
[troubleshooting.md](troubleshooting.md).

## Capability and limits probes (#30)

Opt-in only; never during review. Requires explicit `--model ALIAS` and
trusted live credentials. No `/models` call, no streaming, no config
mutation, no model switch.

```sh
oar doctor --model qwen --probe-capabilities --config "$OAR_CONFIG"
oar doctor --model deepseek --probe-capabilities --json --config "$OAR_CONFIG"
oar doctor --model qwen --probe-limits --config "$OAR_CONFIG" \
  --limits-max-requests 2 --limits-max-input-tokens 4096 \
  --limits-max-output-tokens 1024
```

Capability mode: synthetic short completion; harmless `echo_nonce` tool
with a strict schema; native `tool_calls` ID/name/arguments; assistant
message plus matching `tool` result that returns a fresh challenge; final
reply must equal that challenge. Native continuation keeps the tools
schema and assistant/tool sequence. Explicit JSON fallback is a separate
round trip with the same synthetic tool and a fresh challenge. Native
unsupported does not imply JSON supported. Reasoning field presence/type
is recorded without content. Missing usage stays unknown; zero only when
reported. Incomplete aggregates keep the complete total unknown. Auth,
TLS, timeout, 429, 5xx, generic 4xx, malformed or ambiguous responses are
`unknown`, not `verified_unsupported`. Only an identifiable
feature-specific rejection on the first-turn request and a suitable HTTP
status is unsupported. Native continuation keeps the tools schema with
`tool_choice=auto`. Native and JSON reasoning continuation results are
recorded separately; the top-level value matches `selected_protocol`.

Defaults (implementation review, not measured gateway capacity): 6
requests, 8192 estimated cumulative input tokens, 4096 reserved
cumulative output tokens, 60s/request, 180s total. Preflight reserve
before each request; stop on exhaustion; no hidden retries.

`--probe-limits` is a separate expensive mode and requires explicit
operator caps. Configured server ceiling, server-reported limit and
empirical usable input/output stay distinct. Long marker retrieval and
oversized `max_tokens` checks run only when the operator sets those
flags. Retrieval failure is not proof of truncation. Limits are never
increased automatically.

Human-readable summary on stdout by default; `--json` writes sanitized
JSON on stdout and the summary on stderr. Diagnostics stay on stderr.
Raw prompts, reasoning, tool payloads and credentials are not logged.
`--output` refuses the trusted config and any existing path, then creates
the report with exclusive open so a file or symlink created during the
probe cannot overwrite the config or an existing report. Capability-only
flags are rejected in limits mode, and limits-only flags are rejected in
capability mode, with exit 2 and no gateway call.

## CLI review vs live adapter (#33 / #13)

Synthetic `oar review` (explicit SHAs + `--diff-file`) stays **mock-only**
so dry-run acceptance never depends on a gateway. Live `oar review`
(`--project` + `--pr-number` + `--repo`, no manual SHAs) wires
`build_openai_client(model, tls, environ=...)` into
`OpenAICompatibleClient` (independent LLM SSL context, Bearer from env,
no `/models`) together with OneDev identity, Git diff, and publisher
(#33). Claiming enterprise completion / response fields / real PR write
success remains **#13 manual acceptance**; synthetic HTTP/Git E2E proves
CLI wiring only.

## Tool controller adapter support (#54)

The same non-streaming adapter can serialize optional `tools` /
`tool_choice` and assistant/`tool` continuation messages when the
controller requests them. Default `complete()` still omits tools and
still treats `finish_reason=tool_calls` as failure. Default review
does not send tools. Explicit json/native review may. See
[tools.md](tools.md).

## Non-streaming observability (#56)

The adapter remains non-streaming (`stream: false`). Usage is optional.
When present, prompt/completion/total fields must be valid; missing
fields stay unknown. Optional `reasoning_tokens` and `cached_tokens`
subsets are recorded separately and are not added to totals.

Review CLI:

```sh
oar review --mode mock ... --diff-complete
oar review --mode mock ... --diff-complete --debug
oar review --mode mock ... --diff-complete --debug --show-reasoning
oar review ... --capability-evidence /path/to/sanitized-capability.json
oar review --config /etc/oar/config.json ...
```

Default progress and usage go to stderr. `--show-reasoning` requires
`--debug` and a trusted interactive terminal. Capability evidence is
operator-supplied #30 output for the resolved model alias. After alias
resolution, review uses CLI `--capability-evidence` if given, otherwise
`models.<alias>.capability_evidence` from trusted config, otherwise
absent. Relative configured paths resolve against the config file
directory. An invalid CLI override does not fall back to config.
Review never probes the gateway and never mutates configuration. A
report whose alias does not match that resolved alias fails closed.
Live `json` / `native` still require verified evidence for that
protocol. Live alias usage, reasoning and continuation remain
unverified until a human records probe results. See
[configuration.md](configuration.md).
