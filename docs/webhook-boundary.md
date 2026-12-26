# Signed webhook gate (#99)

Disabled. No supported deployment adapter exists yet. Even verified=true
cannot select the synthetic test profile. Use scheduled #81 CLI sync.

The v16.5.8 [WebHookManager](https://github.com/theonedev/onedev/blob/v16.5.8/server-core/src/main/java/io/onedev/server/notification/WebHookManager.java)
serializes the event to UTF-8 JSON and sends the configured secret directly
in X-OneDev-Signature. This does not bind the request body to a signature.
Do not accept that header as a body HMAC or translate it into one.
Never log or publish that header. Do not weaken the independent auth gate.

Before adding a version-specific adapter, obtain operator evidence of the
exact deployed version, raw-body signing algorithm and authenticated
freshness, header uniqueness, event discriminator, server/project/PR IDs,
actor and bot mapping, create/edit/delete semantics and delivery retries.
Verify redacted synthetic examples in isolation. Reject unsigned, ambiguous
or unsupported deliveries. An implementation requires independent review.
Test UI plus webhook on a single host with one global rate budget. Confirm
no browser identity fallback or anonymous data exposure. Verify actual
#81 REST authorization, pagination, transaction rollback and restart sync.

The following response and retry behavior applies to synthetic tests only.
204 means processed, ignored or duplicate, never evidence of feedback acceptance.
403 rejects invalid requests. Retry 503 with bounded backoff, then reconcile
through the CLI. One sync at a time, one start per second. Successful body
digests are coalesced for five minutes (256 maximum). Restart loses this
cache. It does not supply durable replay protection. Require independent
freshness controls where needed. Retain scheduled full #81 CLI reconciliation
for lost, duplicate, deleted or reordered events and failed deliveries.
