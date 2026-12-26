# Signed hints and #81 reconciliation

Disabled by default. No dependency on browser identity, OIDC or an upgrade.
The operator must first verify the exact deployed OneDev version, project,
delivery and permission contracts. This adapter supports **one synthetic
wire profile only**, with no claim that OneDev implements it. If the
deployed format, replay requirements or payload differ, keep it disabled.
Do not translate unsigned payloads into trusted hints.

Under the approved restricted host settings, the optional webhook object
requires enabled and verified true, format flat-hmac-sha256-hex-v1, exact
HTTPS server, version, project, trusted cli_config, 1–64 positive prs and
1–64 ignored_actors including bots and self. Require a separate protected
OAR_WEBHOOK_SECRET of 32–512 bytes and the usual #81 service environment.
Use independent least-privilege read credentials. Never pass secrets in URLs.

POST /webhook requires application/json and X-OAR-Signature containing
lowercase hex HMAC-SHA256 of the exact raw bytes, compared in constant time.
The JSON object has exactly server, project, pr, kind and actor. Only created
and edited are hints. A hint never assigns authorship. For a configured
target #81 rechecks exact server/version, resolves project and PR, fetches
complete REST pages, and commits authorized actual authors and checkpoint
in one transaction. No review, publication or knowledge writes.
Only enable behind a proxy enforcing verified source, header uniqueness,
total deadlines, request size and rate. Keep request and credential logging off.

204 means processed, ignored or duplicate, never evidence of feedback acceptance.
403 rejects invalid requests. Retry 503 with bounded backoff, then reconcile
through the CLI. One sync at a time, one start per second. Successful body
digests are coalesced for five minutes (256 maximum). Restart loses this
cache. It does not supply durable replay protection. Require independent
freshness controls where needed. Retain scheduled full #81 CLI reconciliation
for lost, duplicate, deleted or reordered events and failed deliveries.
