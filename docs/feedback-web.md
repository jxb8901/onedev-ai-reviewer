# Optional OAR Web Service and Feedback Center (V0.4+)

Status: approved product direction, not implemented. #98 (P0) and #99 (P1), coordinated with #82 (memory/analytics), #83 (assisted evolution) and #84 (controlled evolution). Start from accepted V0.3 (#80/#81/#90); no change to V0.3/RC2 acceptance or release scope.

## Deployment boundary

- Keep the single-process CLI review path, Python 3.6.8 compatibility, offline installation and existing config/knowledge/data. The optional lightweight Web Service is **the only approved persistent service exception**, independent of review, off by default. No Docker, external database, frontend build stack, agent framework or worker pool. A stopped, unavailable or disabled service never blocks normal review, publication, CLI feedback sync/import/stats or recovery.
- A small synchronous WSGI-style application with server-rendered HTML, CSS and minimal native JavaScript; no JS build toolchain. A supported enterprise-approved Python runtime and production WSGI host behind existing HTTPS reverse proxy; systemd or approved service manager. Do not deploy the stdlib development server for production or expose an unsupported Python runtime. Additional dependencies require separate approval, offline artifacts and tests; no change to CLI's stdlib baseline.
- Example proposed (not yet shipped) configuration: `web.enabled=false`, `web.bind_host=127.0.0.1`, `web.port=8088`, `web.base_url=https://oar.example.invalid` and explicit trusted authentication/proxy policy. CLI service entrypoint may be `oar web start`, exact lifecycle/config schema to be finalized by #98. Public base URL must be browser-reachable and trusted; no user-controlled Host or PR metadata determines a link destination. Bind backend loopback/approved private socket; HTTPS is handled at the trusted proxy boundary; no client-supplied identity headers are trusted.
- Shared OAR core (#80/#81 domain/validators/ledger; #82 read model), owner-only internal SQLite store and scoped least-privilege processes. Concurrent web submissions, CLI sync/import/prune and stats use atomic transactions and bounded lock/retry policy. Add source schema/migration only with tests, backup/rollback and versioned delivery. No LLM, source retrieval or active skill edits in Feedback UI.

## Browser workflow

1. If enabled and trusted, renderer adds fixed Traditional Chinese feedback link to each displayed finding in summary/custom template and supported inline comments and a run-level missed-finding link. Link uses the public run/finding IDs only (e.g. `/feedback/R.../F...`); ID is an address, not authorization. Preserve #80 identity, existing marker, advisory, non-current warning, truncation, publication guard and Markdown escape/size rules. No credentials, user claims or source in URLs. Disabled or unverified config retains the existing text command.
2. GET opens a read-only form after authentication and scope check, via OneDev OIDC. GET, preview crawlers and prefetch never create feedback. Confirmed, false-positive, partial, severity P0–P3, accepted-risk, revoked and missed reuse #80 validation (required reason/path/evidence). Deliberate POST with CSRF protection and idempotency token; bind run/finding, server/project/PR, actor and operation to trusted server-side data. Render escaped text; no raw HTML injection or credentials.
3. Authentication: use the approved OneDev OIDC flow below; verify identity mapping and project authorization before reading or writing. No local password accounts or assumed OneDev cookie sharing; unverified identities fail closed.
4. Web submission creates a new trusted `web-ui` provenance namespace in the shared #81 ledger; Web event has canonical binding, immutable original, verified actor, idempotency/revision identity, timestamp and audit. Web directly submitted feedback is authoritative for that event; optional acknowledgement must not emit a duplicate /oar-feedback command. OneDev comments remain authoritative for OneDev comment observations. Same author mapping across channels; define chronological ordering, dedup/revision/revocation/conflict semantics once, not separate UI status. Cross-author conflicts remain conflicting; severity and disposition independent; rejected body not retained. No automatic active knowledge update.
5. Authorized scoped Findings/Feedback lists and Overview consume #82 canonical read model with bounded pagination and filters. Distinguish confirmed/false-positive/partial/accepted-risk/conflicting/revoked/unreviewed, model/profile/knowledge revision and sample size, coverage, token/time metrics; no unreviewed as true positive or unlabeled recall. No unrestricted export or raw sensitive prompts/source/logs. UI labels Traditional Chinese.

## Authentication: OneDev OIDC (approved P0)

OneDev is the identity provider; OAR is a confidential OIDC client. Upstream [OD-3204](https://code.onedev.io/onedev/server/~issues/3204) records OAuth/OIDC Provider delivery in 17.1.0; see [OneDev OIDC provider documentation](https://docs.onedev.io/tutorials/security/openid-connect-provider). The planned deployment is OneDev 17.1+; validate the exact deployed version/edition and API contract before enabling. 16.5.8 does not provide this OIDC feature. Existing CLI/feedback sync/import remain independent and compatible with 16.5.8; regression-test on the upgraded environment as well.

| Mode | Priority | Scope |
|---|---|---|
| `onedev_oidc` | P0 | Sole required V0.4 browser authentication method |
| `onedev_token` | P4 | Deferred until an actual compatibility requirement |
| `trusted_proxy` (identity auth) | P4 | Deferred until enterprise SSO requirement |
| Local username/password, shared OneDev session cookie | Not supported | Never collect, relay or store OneDev passwords |

No speculative alternative auth implementations, stubs or automatic fallback. Reverse proxy remains an approved HTTPS boundary, not a source of browser identity for P0. Unsupported/discovery failure/unverified deployment leaves Web UI and new links disabled (trusted operator capability evidence, not a new OIDC health check in each review). Existing comment feedback and CLI/scheduled sync are the fallback.

### Proposed trusted configuration (not shipped)

```json
{
  "web": {
    "enabled": false,
    "bind_host": "127.0.0.1",
    "port": 8088,
    "base_url": "https://oar.example.invalid",
    "auth": {
      "mode": "onedev_oidc",
      "issuer": "https://onedev.example.invalid",
      "client_id": "oar-client-id",
      "client_secret_env": "OAR_OIDC_SECRET",
      "redirect_uri": "https://oar.example.invalid/auth/callback",
      "scopes": ["openid", "profile"],
      "session_timeout_seconds": 28800
    }
  }
}
```

Exact schema/session limits to be finalized by #98. Separate operator-verified capability evidence from enabled configuration. Register a confidential OAuth application in OneDev with exact HTTPS callback; configure fixed issuer/discovery, client ID and environment secret. No secret in config/sample, links, browser JS or logs. Minimum identity scopes only; request additional delegated API roles only when required and verified for current project. Do not request offline access or retain refresh tokens by default.

### Login and authorization flow

1. Browser opens fixed Feedback Link. OAR checks session and stores only a validated same-origin return path. If unauthenticated, redirect to trusted OneDev authorization endpoint discovered from configured issuer.
2. OneDev authenticates the existing local account; it can reuse its own existing login session and may ask for app consent. OAR never sees OneDev credentials/cookie. Use authorization code flow with S256 PKCE for confidential client, fresh state/nonce/code verifier, exact callback and bounded one-use login transaction.
3. OAR backend exchanges code over HTTPS via approved maintained OIDC client library; validate exact issuer/discovery and trusted endpoints, signature/JWKS, audience, expiration and nonce; reject wrong state, code replay, untrusted redirects or invalid tokens. Never implement JWT/OAuth cryptography from scratch or dynamically trust event/user-supplied issuer/endpoints. Redact code/callback query, token and secret from logs; bearer tokens never in browser links.
4. Use stable (issuer, sub) as federated identity, map to actual server-scoped numeric OneDev User ID via verified UserInfo/REST contract or trusted administrator mapping. Do not infer from username/email or assume sub equals numeric ID. Derive authorization separately: current OneDev project access and #81 trusted reviewer allowlist, read/write roles, default-deny, bounded revalidation; loss of access/revocation or unavailable evidence denies protected actions. Same canonical author identity across OneDev comment and Web feedback; never impersonate using bot.
5. Establish independent secure server-side OAR session: rotate on login, Secure/HttpOnly/SameSite cookie, idle and absolute expiration, logout invalidates local session, CSRF-protected deliberate POST and idempotency. Local logout is distinct from OneDev logout; supported delegated token revocation is explicit. Do not persist tokens in feedback SQLite or browser storage; server-side token handling only when necessary, minimized lifetime and scope. Session revocation/permission loss policy and rechecks must be tested.

### Acceptance

Verify real 17.1+ confidential app registration, discovery, S256 PKCE/consent, existing OneDev login, mapped actor ID, scoped authorization, local session/logout/expiry and revocation/permission removal, real Feedback Link round trip, HTTPS/proxy and offline runtime deployment. Synthetic tests include invalid issuer/audience/signature/nonce/state, expired/replayed code/token, discovery/redirect failures, session fixation and CSRF, disabled/unsupported legacy server, no password handling or automatic fallback, unauthorized project/role and original review unaffected. Human verification of upgraded OneDev CLI/Git/summary/optional inline/feedback collection contracts is separate from OIDC acceptance. No changes to V0.3/RC2 gate.

## Webhook (optional #99)

OneDev v16.5.8 upstream source evidence: [WebHook.java](https://github.com/theonedev/onedev/blob/v16.5.8/server-core/src/main/java/io/onedev/server/model/support/WebHook.java) includes PR events and signature header; [PullRequestCommentCreated.java](https://github.com/theonedev/onedev/blob/v16.5.8/server-core/src/main/java/io/onedev/server/event/project/pullrequest/PullRequestCommentCreated.java) and [PullRequestCommentEdited.java](https://github.com/theonedev/onedev/blob/v16.5.8/server-core/src/main/java/io/onedev/server/event/project/pullrequest/PullRequestCommentEdited.java) are PR events. Actual deployed payload, signature algorithm/header, deletion/change events and delivery semantics are **not verified**; do not assume a dedicated deletion event or code-comment API. Operator verifies exact server/version/contract before enablement.

Separate webhook route/auth from browser OIDC, in the same optional service. Verify the actual upgraded OneDev version, not just 16.5.8 source evidence; webhook auth is independent of browser OIDC. Bound raw body/rate/time, verify configured secret/signature over documented bytes with constant-time comparison and replay-safe handling, validate server/project/PR context against trusted mapping. Payload is a sync hint, not feedback or proof of author. Never fetch arbitrary URLs or log raw body/secret. Reuse #81 REST complete authorized listing + reconciliation; coalesce duplicate PR hints with bounded concurrency; crash/retry policy documented, no external queue. Ignore unrelated/bot/self events without loops; no review trigger or publication. If unsupported/failed, operator uses original CLI sync and optionally existing Cron/Control-M periodic full reconciliation for lost/duplicate/out-of-order events, edits and deletions. No knowledge or LLM calls.

## Phased scope and acceptance

| Phase | UI / collection | Owner |
|---|---|---|
| V0.3 | CLI protocol and authorized SQLite collection | #80/#81; acceptance #90 |
| V0.4 | Feedback links/form, opt-in service, OneDev 17.1+ OIDC, authorized Findings/Feedback/Overview | #98 + #82 |
| V0.4 | Optional webhook hint and periodic reconciliation | #99 |
| V0.5 | Candidate list/diff, evidence/evaluation, human approval/rejection and proposal status; CLI remains independent | #83 |
| V0.6 | Policy/approval audit, revision history, rollback/kill-switch visibility and separately authorized actions | #84 |

V0.5/0.6 UI calls the same governed domain operations; cannot bypass approval, stale-base, independent evaluation, risk restrictions or immutable revision/rollback policy. No runtime auto-fix, PR merge, general-purpose admin console, automatic review trigger or public service.

Evidence required: synthetic regression on 3.6.8 CLI and maintained runtime, authenticated links/forms, wrong scope/actor, CSRF/GET prefetch, duplicate submissions, cross-channel conflicts, malicious input, concurrent writes/prune/restart/migration, disabled/service failure isolation, offline install/upgrade/downgrade, webhook signature/replay and missing event reconciliation. Human acceptance on exact deployed OneDev 17.1+ with verified OIDC mapping, links and trusted HTTPS/proxy/runtime, plus legacy CLI 16.5.8 compatibility and upgraded CLI regression, separate from CI; no production claim before successful verification. Every operator package follows #40 unique immutable version, checksums and delta guides. No dates promised.

## V0.4 implementation and acceptance tracking (Epic #103)
#98 remains the parent scope: B1 #105 (dev1 optional service foundation), B2 #107 (dev2 OneDev 17.1+ OIDC and scope authorization, after B1), B3 #110 (dev3 feedback link/form, after B2 and A1 #104), B4 #111 (dev4 authorized read-only Findings/Overview, after B2/B3 and A3 #108). #99 is C1 (dev4, P1) reusing #81 with the verified signed webhook boundary; browser OIDC is not webhook authentication. CLI remains independent even during service failures. Real runtime/dependency/OneDev contracts require explicit operator verification before enablement; no alternative auth implementation in this release. D1 #112 dev5/RC1 integrated regression and immutable offline handoff; D2 #113 human-only acceptance and explicit GA decision. See [roadmap](roadmap.md) for dual-track sequence; no dates committed.
