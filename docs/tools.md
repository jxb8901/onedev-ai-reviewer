# Bounded read-only tool controller (#54)

Status: shared controller implemented for synthetic native and JSON
round trips and for #55 skill retrieval. Default `oar review` stays
**single-shot per attempt** with protocol `none` (bounded #79
recovery may restart the whole attempt; see
[review-engine.md](review-engine.md)). A trusted profile may explicitly
select `json` or `native`; the controller never switches protocols.
Live json/native still requires verified per-alias #30 evidence.
Unknown or unsupported evidence leaves live multi-turn blocked. Source
tools (#87) are wired into live review in #88 behind trusted opt-in
policy through this same controller. Debug telemetry (#56) records
controller calls.

## Scope

`oar.tools.ToolController` is the single-process stdlib loop for later
read-only tools. It reuses the existing OpenAI-compatible adapter and
the adaptive context budget. It does not execute a shell, read
arbitrary paths, open extra network destinations, write files, or load
an agent framework.

Protocols:

| Protocol | Meaning |
|---|---|
| `none` | One completion. No `tools` field. Default and live review. |
| `json` | Explicit JSON tool request in assistant content. No silent native fallback. |
| `native` | OpenAI-compatible `tools` / `tool_calls` / `tool` messages. No silent JSON fallback. |

The controller never switches protocol after a mismatch. A native
`tool_calls` response on the JSON path, or a JSON tool object on the
native path, fails closed.

## Live review

`LIVE_REVIEW_PROTOCOL` remains the default `none`. ReviewEngine uses
protocol `none` unless a trusted profile explicitly selects `json` or
`native`. When the model returns a final answer without requesting a
tool, the controller stops after one completion. Live json/native
requires recorded #30 `verified_supported` evidence for that alias.
Evidence may come from CLI `--capability-evidence` or the configured
per-alias path; it does not select the protocol.

## Registry and arguments

Tools are allowlisted by stable name. Unknown names, extra argument
keys, missing required keys, and type mismatches fail closed. Duplicate
call IDs and repeated identical name+argument calls fail closed. Tool
handlers return bounded UTF-8 text. Oversized results are incomplete;
they are not silently truncated.

The production review registry offers `get_skill` and `get_reference`
when skills are configured and an explicit json/native protocol is
selected. Arguments are catalog IDs only. When trusted
`review.source_tools` / profile `source_tools` policy enables source
tools (#88, disabled by default), the same registry additionally
offers `get_file_content`, `list_files` and `search_code` over the
immutable old merge-base / new source context; there is no separate
agent or selector, and enabled source tools with protocol `none` or
unverified live capability fail closed with no silent fallback.
Delivered source evidence is staged per turn and committed to the
source manifest only after a subsequent successful LLM completion,
mirroring skill-supply delivery.

## Budgets

Each tool-enabled run enforces:

- per-request adaptive context budget when budget settings are supplied
- serialized native tool schemas and request framing in the input estimate
- an explicit request `max_tokens` clamped to
  `min(model max_output_tokens, caller cap, cumulative remaining, context cap)`
- tool protocols require a trusted model output cap from config or the
  controller constructor; they do not fall back to the cumulative budget
- cumulative LLM calls, tool calls, rounds, time, input tokens and
  output tokens, using the sent `max_tokens` cap when usage is missing
- a reserved final LLM call and output capacity **before** tools execute
- a maximum tool-result size

An over-budget response is rejected before tool execution or success.
Explicit `json` or `native` with an empty registry fails before any
gateway call.

Mandatory context is never dropped to make a later turn fit. Overflow,
timeout, cancellation, or an unresolved required continuation is
`INCOMPLETE` / `UNDETERMINED`. Nothing is published from that result.

When the model returns a final answer without requesting a tool, the
controller stops. It does not add a call.

Cancellation and the total deadline are checked after each completion,
before and after each tool handler, and before success. Remaining time
is passed to the adapter as `timeout_seconds` when the client supports
it. Tool handlers are synchronous and cannot be preempted; a handler
that ignores the deadline is detected only after it returns.

## Diagnostics

Public controller diagnostics may include protocol, call counters,
allowlisted tool names, finish reason and request ID. They must not
include prompts, tool arguments, tool results, reasoning text or
credentials. Reasoning continuation stays in transient memory only.
The controller enables required continuation when sanitized #30
capability evidence for that alias/protocol says `required`. Unknown
evidence leaves continuation off unless a synthetic caller opts in.
#56 telemetry records each controller call without extra LLM requests.

Optional response repair is not enabled. Semantic verification remains
deferred.

## Tests

Synthetic tests cover native and JSON modes for `qwen` and `deepseek`,
malformed/unknown/repeated calls, overflow, timeout, cancellation,
redaction, no extra call when no tool is needed, the preserved
single-shot review path, and #88 mixed skill+source round trips with
cumulative budgets/recovery. These tests are not live gateway
acceptance.
