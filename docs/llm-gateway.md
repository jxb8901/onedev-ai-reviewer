# LLM gateway adapter (OAR-03)

Status: interface and mock implemented. The enterprise gateway protocol,
model IDs and context limits are **unverified**; no live contract is claimed
until internal probes run (ADR-004). All examples here are synthetic.

## Interface

`oar.llm` defines a model-independent interface:

- `ChatRequest`: requested model (alias or ID), messages, run ID, optional
  `max_tokens` / `temperature`.
- `ChatResponse`: content, requested model, **actual model**, **usage**
  (prompt/completion/total tokens), **finish reason**, **request ID**,
  latency, and `mode` (`mock` or `live`) so mock evidence can never pass
  as live evidence.
- `LLMClient` protocol: `complete(request) -> ChatResponse`.
- Errors preserve stage, run ID, model, request ID and HTTP status, and
  never include credentials or raw response bodies:
  `MalformedResponseError`, `EmptyResponseError`,
  `TruncatedResponseError` (finish reason `length` is never a success),
  `LLMTimeoutError`, `LLMHttpError`, `LLMTransportError`,
  `GatewayNotVerifiedError`.

## Mock client

`MockLLMClient` is deterministic and offline: synthetic content, actual
model `mock:<requested>`, word-count usage, `mock-<digest>` request ID.
It can inject empty/truncated/error outcomes for tests.

## Assumed wire shape (unverified)

The live adapter parses an OpenAI-compatible-shaped chat completion
(`choices[0].message.content`, `choices[0].finish_reason`, `model`,
`usage`, `id`) behind an injected transport seam. This shape is an
assumption to be confirmed or replaced by internal gateway probes; the
adapter fails closed with `GatewayNotVerifiedError` and makes no network
call until a caller explicitly asserts verification. Endpoint and
credentials come from trusted configuration (later issue), never from PR
content.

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
finish reason and request ID. A mock result proves only the interface;
live acceptance requires the verified gateway.
