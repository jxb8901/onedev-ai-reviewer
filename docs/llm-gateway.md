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
  `content_filter`, `tool_calls` or any unknown reason is an error;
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
oar doctor                 # prereq + config + llm mock + onedev skip
oar doctor --check llm --model deepseek
oar doctor --llm live      # fails closed on main: mode=unverified, exit 2
oar doctor --debug         # trusted local traceback chains (redacted)
```

The LLM check sends **one** synthetic ping and uses a bounded model-aware
`max_tokens` budget: `min(2048, configured max_output_tokens)` (not a
hardcoded 16). Length/`finish_reason=length` fails closed with no
retry/fallback; review-engine budgets are unchanged. Doctor output reports
effective `request_max_tokens`, actual model, finish reason, and usage
when supplied. Transport/parse failures include trusted local diagnostics
(endpoint/method/status/TLS, redacted cause chain; optional `--debug`
traceback) and never Authorization, API keys, or raw payloads.

A mock/simulated result proves only the interface. A successful live
transport probe is **not** full gateway contract acceptance (#13). A blank
`--model` is a clean CLI error (exit 2). See [install.md](install.md) and
[troubleshooting.md](troubleshooting.md).

## CLI review vs live adapter (#13)

`oar review` remains **mock-only** by design for V0.1 synthetic flows: it
injects `MockLLMClient` so dry-run acceptance never depends on a gateway.
Trusted config already carries per-alias endpoint, `api_key_env`, TLS, and
budget fields. `build_openai_client(model, tls, environ=...)` is the
factory that turns that trusted configuration into
`OpenAICompatibleClient` (independent LLM SSL context, Bearer from env,
no `/models`). Wiring that factory into an explicit live review path —
and claiming enterprise completion / response fields / PR write — remains
**#13 manual acceptance**; this baseline only provides the adapter and
factory without asserting live success.
