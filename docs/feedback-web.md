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

Only after verifying the actual response shape, extend web settings with
server (canonical HTTPS base), version, cli_config (trusted #81 file) and
account_contract containing verified true, matching server, version, project
and a fixed lookup_path below /~api/. The configured read-only endpoint
receives name and project as encoded query fields. Suppress query logging.
The current adapter requires exactly one JSON array entry with exact name,
numeric id, active true, matching project and canRead true. These are
synthetic contract fields, **unverified on OneDev**. If the deployed API
differs or requires unavailable credentials, leave the contract unset.
No browser credentials, redirect, proxy identity, cache or session. Recheck
every submission. The service must be isolated even from local untrusted
users. A visitor who knows a permitted username can impersonate it.

## Manual feedback (#110)

To enable renderer links only after the service and network checks pass,
set feedback.web_links in the trusted CLI config to an object with verified
true, exact project, exact OneDev server and HTTPS service origin (no path).
Keep both settings aligned and disable links before disabling the service.
Absent or unverified settings leave the normal feedback address unchanged.

Only public run and finding IDs or the missed action appear in URLs. GET
shows a blank form. POST requires the exact Origin, explicit account check
and a published target in the configured project's local ledger. Source
reads use the private snapshot limits in memory.md. No cookie or session.
Review the generated comment, copy the text and post it yourself on the
linked OneDev PR. Treat all text as sensitive and avoid entering secrets.
No service-side post, actor assignment or canonical write. Confirm the
deployed PR route, actual author and #81 sync behavior before enabling.
