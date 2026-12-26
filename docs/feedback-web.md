# Optional feedback service (#98, #99)

Maintainer revision 2026-12-27 HKT supersedes the original #100 browser
plan for V0.4 only. See [offline lifecycle and limits](web-foundation.md).
Use the existing Python 3.6.8 standard library only. Disabled by default.

## Trust and feedback

An operator must verify a restricted HTTPS intranet and a single project
whose limited display is safe for every reachable visitor. Anyone can claim
another username. Exact configured OneDev account, active status, permission
and project allowlist checks are advisory gates only. No login, session,
browser tokens or credentials. No sensitive evidence, source or prompt.
Verify the real REST contract on the exact deployment before enabling.

Renderer links contain public IDs only. GET is read-only. A deliberate
same-origin POST prepares canonical text for the person to copy and post
in authenticated OneDev. The form never posts, writes feedback or assigns
an author. #81 REST reconciliation alone verifies actual comment authors,
allowlist, edits, deletion and revocation. #111 uses the #108 read model.

## Webhook

Separate disabled #99 signed hints require exact verified event, server,
signature and replay contracts. Reconcile through #81 only. Retain periodic
CLI fallback. No review trigger or active knowledge writes.

## Acceptance

Test on actual 3.6.8 offline hosts, including stop/restart, isolation,
forged usernames, denied scopes, malformed input, redaction, CSRF and manual
posting with a different real author. Confirm current REST permissions,
CLI parity, lost and duplicate event recovery and no added model calls.
#90, #112, #113 and #40 remain required. No acceptance is inferred here.
Verified OIDC moves to V0.5 #122 before any privileged #83/#84 governance UI.

## Advisory lookup contract (#107)

Browser mode remains disabled. No account_contract setting can activate
an unverified adapter. Leave it absent for health-only operation.
The former anonymous composite lookup was synthetic and has been removed.

Operator probe on the exact deployment, using a dedicated low-privilege
service account, trusted TLS and no redirects:

1. Verify OAR_ONEDEV_URL, deployed version and project ID against the
   approved scope with the existing OneDev client. Stop on drift.
2. Verify authenticated GET /~api/users/ids/{name} returns one positive
   integer for a known login and rejects unknown names. Test renames,
   disabled accounts, case differences and non-human accounts. Compare
   against current project allowlist. An ID does not establish active status.
3. Identify a supported low-privilege read of exact login, active human
   status and effective project code-read permission, including revoked,
   inherited, group, default and conflicting role cases. Verify denial,
   stale version and outages. Record only redacted status/schema evidence.
   Require reviewed adapter code and synthetic regression before enabling.
   Do not grant administrator or project management to make this work.

[UserResource](https://github.com/theonedev/onedev/blob/v16.5.8/server-core/src/main/java/io/onedev/server/rest/resource/UserResource.java)
limits other-user details, searches and authorizations. The project's
[user-authorizations](https://github.com/theonedev/onedev/blob/v16.5.8/server-core/src/main/java/io/onedev/server/rest/resource/ProjectResource.java)
requires project management and
[role details](https://github.com/theonedev/onedev/blob/v16.5.8/server-core/src/main/java/io/onedev/server/rest/resource/RoleResource.java)
require administration. No least-privilege effective permission contract
is established. Never substitute the service account's own permissions.
