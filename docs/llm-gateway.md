# LLM gateway adapter (OAR-03)

Status: interface, mock and simulated parser implemented. The enterprise
gateway protocol, model IDs and context limits are **unverified**; no live
contract is claimed until internal probes run (ADR-004). There is
deliberately **no real network transport** yet: a caller-supplied flag must
not enable live calls, and simulated evidence must never be labelled live.
All examples here are synthetic.

## Interface

`oar.llm` defines a model-independent interface:

- `ChatRequest`: requested model (alias or ID), messages, run ID, optional
  `max_tokens` (positive integer) / `temperature` (finite number).
  Prompt content is hidden from reprs.
- `ChatResponse`: content (hidden from reprs), requested model, **actual
  model**, **usage** (prompt/completion/total tokens), **finish reason**,
  **request ID**, latency, and `mode` (`mock` or `simulated`; `live`
  cannot be claimed until a genuine verified adapter exists).
- `LLMClient` protocol: `complete(request) -> ChatResponse`.
- Errors preserve stage, run ID, model, request ID and HTTP status with
  sanitized identifiers, and never include credentials, raw exception
  text, endpoint URLs or response bodies: `MalformedResponseError`,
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
- usage is complete with non-negative integer prompt/completion/total
  tokens;
- the payload is within the size bound (oversized is rejected, never
  silently truncated).

Timeouts (including URL-error timeouts) and HTTP/transport failures are
normalized to staged errors without echoing raw exception text.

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
`usage`, `id`). This shape is an assumption to be confirmed or replaced
by internal gateway probes. A genuine live adapter is a follow-up change
that must first verify the contract, including trusted endpoint
destination, HTTPS and redirect rejection, before any real transport is
enabled. Endpoint and credentials will come from trusted configuration
(later issue), never from PR content.

## Models and limits

- Aliases: `qwen`, `deepseek` (architecture: Models and profiles).
  Actual gateway model IDs behind the aliases are **unknown**.
- Context limits, output reserves and rate limits are **unknown**; they
  must be recorded here, sanitized, after internal probes, and enforced
  through trusted configuration before production use.
- Explicit unavailable model fails; any fallback must be disclosed and
  the actual model recorded (ADR-018).

## Doctor probe

```sh
oar doctor                 # mock probe, labelled mode=mock
oar doctor --model deepseek
oar doctor --llm live      # fails closed: mode=unverified, exit 2
```

The probe sends one synthetic ping and reports actual model, usage,
finish reason and request ID. A mock/simulated result proves only the
interface; live acceptance requires the verified gateway. A blank
`--model` is a clean CLI error (exit 2).
