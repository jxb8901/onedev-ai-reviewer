# OneDev REST API notes (OAR-02)

**Contract status: PROVISIONAL / UNVERIFIED against the internal 16.5.8
Community instance.** Public fixtures and this document use only synthetic
examples. Do not paste real hostnames, tokens, PR titles, comment bodies, or
other enterprise payloads into GitHub.

Sources used to draft the client (not a substitute for an internal probe):

- OneDev tag `v16.5.8` Java REST resources (`PullRequestResource`,
  `PullRequestCommentResource`, `ProjectResource`, `VersionResource`, …)
- Public API help on code.onedev.io (currently advertising a newer server
  version than 16.5.8 — treat field drift as expected until probed)

## Authentication

HTTP Basic Auth: username + password **or access token** (required when 2FA
is enabled). TLS verification is on by default. Base URL must be `https://`
unless `--allow-http` / `allow_http=True` is set explicitly (lab only; no
silent TLS downgrade). HTTP redirects are **rejected** so the Authorization
header is never forwarded to another origin.

Trusted configuration only (never from PR content):

| Variable | Purpose |
|---|---|
| `OAR_ONEDEV_URL` | Base URL, e.g. `https://onedev.example.internal` |
| `OAR_ONEDEV_USER` | Bot username |
| `OAR_ONEDEV_TOKEN` | Access token (or password) |

Probe reports are allowlisted: statuses, field-key shapes, SHA presence/lengths,
and coverage flags. They omit host, raw version strings, full SHAs, HTTP error
bodies, and enterprise text. Exception diagnostics keep concrete API/project
paths and resource IDs for troubleshooting, but still omit credentials,
Authorization headers, and sensitive payloads. Local probe output must not be
committed to the public repository.

Probe ``status`` uses architecture execution statuses (OAR-06):
``COMPLETED``, ``INCOMPLETE``, ``FAILED`` (``STALE`` is for review publish
races, not this probe). Incomplete coverage (version target mismatch,
merge-preview failure, linked-issue sample gaps) is ``INCOMPLETE``, never
a legacy ``PARTIAL``. The ``onedev-probe`` CLI still exits 0 only on
``COMPLETED`` and 1 otherwise until the orchestrator adopts the shared
0/1/2/3 mapping.

## API prefix

Since OneDev 7.8.0 the REST prefix is `/~api` (not `/api`).

## Endpoints exercised by OAR-02

| Concern | Method | Path (under `/~api`) | Notes |
|---|---|---|---|
| Server version (16.5.8) | GET | `/version/server` | May return bare text `16.5.8` or a JSON string; other APIs stay strict JSON |
| Server version (17.x help) | GET | `/server/version` | Probe also tries this; do not assume equivalence |
| Project id by path | GET | `/projects/ids/{path}` | Path may contain `/` |
| Project | GET | `/projects/{projectId}` | |
| Query PRs | GET | `/pulls?query=&offset=&count=` | Direct PR reference `group/project#N` resolves UI number → internal id |
| PR | GET | `/pulls/{requestId}` | Internal id ≠ UI number |
| PR updates (SHAs) | GET | `/pulls/{requestId}/updates` | `headCommitHash`, `targetHeadCommitHash` |
| Merge preview | GET | `/pulls/{requestId}/merge-preview` | May be null |
| PR comments | GET | `/pulls/{requestId}/comments` | Optional `offset`/`count` page parameters used by #81 feedback sync; pagination/author contract provisional until probed |
| Fixed issue ids | GET | `/pulls/{requestId}/fixed-issue-ids` | Linked/fixed issues entry point |
| Issue | GET | `/issues/{issueId}` | |
| Issue links | GET | `/issues/{issueId}/links` | |
| Issue pulls | GET | `/issues/{issueId}/pulls` | |
| Authenticated user | GET | `/users/me` | Positive integer `id` required for comment create |
| Create comment | POST | `/pull-request-comments` | Body: `requestId`, `userId`, `content` (16.5.8 requires `userId`) |
| Update comment | POST | `/pull-request-comments/{commentId}` | Body: JSON string content |
| Get comment | GET | `/pull-request-comments/{commentId}` | |

### Resolving project / PR numbers

Pull request **id** differs from pull request **number**. CLI input remains
the UI number; `/pulls/{id}` paths must use the resolved internal id.

On OneDev 16.5.8 Community, the working query grammar for resolve is the
direct PR reference (operator-verified):

```text
path/to/project#100
```

The older help form `"Number" is "path/to/project#100"` returned HTTP 406
(and later 503) in enterprise acceptance and is **not** used. OAR encodes
the direct reference once, requires a unique match, validates returned
`number` / optional `targetProjectId`, and does not fall back or retry.
Trusted local diagnostics may include the redacted query string and HTTP
status; a lone 503 does not prove grammar failure.

### Commit identity mapping (provisional historical candidates)

These fields are **historical OneDev candidates only**. They are not established
as the current target HEAD or the git merge-base. Downstream review must not
treat them as verified identity until a live 16.5.8 probe plus git verification.

| Candidate label | OneDev field | Source |
|---|---|---|
| `merge_base_candidate` | `baseCommitHash` | PR object |
| `source_tip_candidate` | latest update `headCommitHash` (highest update `id`) | `/pulls/{id}/updates` |
| `target_tip_at_update_candidate` | latest update `targetHeadCommitHash` | `/pulls/{id}/updates` |

Updates without unique integer `id` values, or with mismatched `requestId`,
fail closed. Architecture still requires immutable verified source/target SHAs
and merge base before review publish trusts identity.

## Comment update

16.5.8 `PullRequestCommentResource` exposes separate create and update
operations (create `POST /pull-request-comments`, update
`POST /pull-request-comments/{commentId}` with string body). Older public
mirrors documented a combined createOrUpdate — do not assume that shape on
16.5.8.

## Linked issues

Primary PR→issue linkage for “fixed” issues:
`GET /pulls/{requestId}/fixed-issue-ids`. Additional issue graph via
`/issues/{id}/links` and `/issues/{id}/pulls`. Exact permissions and empty
payloads are probe-dependent.

## Event trigger investigation (comment commands)

Architecture plans `/oar` comment commands later, subject to 16.5.8 event
feasibility, and forbids adding a new listener unless explicitly approved.

Observed REST/product surface (provisional):

- Project webhooks live in project settings (`webHooks` on
  `GET/POST /projects/{id}/setting`), not as a dedicated top-level resource
  in the 16.5.8 resource list used here.
- OneDev posts JSON event objects to configured webhook URLs (product
  behavior documented in upstream issues/docs).
- There is no REST “subscribe to PR comment commands” API suitable as an
  OAR trigger by itself.

**Implication:** CLI and trusted CI remain the V0.1 triggers. Comment-driven
runs need either an existing OneDev webhook/CI job into a trusted host, or an
explicitly approved new listener — out of scope for OAR-02 beyond this note.

## Live probe

```sh
export OAR_ONEDEV_URL='https://onedev.example.internal'
export OAR_ONEDEV_USER='oar-bot'
export OAR_ONEDEV_TOKEN='…'   # never commit

PYTHONPATH=src python3 -m oar onedev-probe \
  --project-path 'group/project' \
  --pr-number 1 \
  --output /tmp/oar-onedev-probe.json

# Optional write path (synthetic comment only):
PYTHONPATH=src python3 -m oar onedev-probe \
  --project-path 'group/project' \
  --pr-number 1 \
  --write-comment \
  --output /tmp/oar-onedev-probe-write.json
```

The report records HTTP outcomes, field-key shapes, and SHA presence — not
enterprise text. Keep reports local; sanitize before any public reference.
Until this succeeds on the internal 16.5.8 host, AGENTS.md still applies:
**no claims of a verified OneDev contract.**

## Mock vs real acceptance

| Evidence | Status in this PR |
|---|---|
| Mock HTTP success / 401 / 403 / 404 / timeout unit tests | Required; run in CI |
| Internal 16.5.8 live probe | Not run in public CI; operator runs `onedev-probe` |
| Verified production contract | Blocked on successful internal probe + human review |

## Code/diff navigation URLs (#42 Phase A)

Upstream OneDev tag `v16.5.8` (`87bb41e6bc619b14d6f20304980e1119e8fa8151`) source, not a live host probe:

| Surface | Mount / parameters | Source |
|---|---|---|
| Blob / code | `/{project}/~files` plus indexed revision and path segments; query `position` | `BaseUrlMapper`, `ProjectBlobPage` |
| Line position | `position=source-` + `PlanarRange.toString()` (`from.col-to.col-tabWidth`, 1-based) | `BlobRenderer`, commons `PlanarRange` used by 16.5.8 (`commons.version` 4.1.3) |
| PR file changes | `/{project}/~pulls/{number}/changes` with `old-commit`, `new-commit`, `path-filter`, `mark` | `PullRequestChangesPage`, `Mark.toString()` = `commit~path~range` |

Phase A builds the immutable blob URL from trusted `OAR_ONEDEV_URL` and encoded verified values. This is **not** a verified internal 16.5.8 contract. A human must open the generated links on the actual host. No private UI endpoints were used.

## Inline comment API (#43)

Tagged OneDev `v16.5.8` (`87bb41e6bc619b14d6f20304980e1119e8fa8151`) `CodeCommentResource` exposes only `GET`/`DELETE /code-comments/{id}`. Tagged `v16.8.0` (`ca53278254e7c6492ba05b6c3aa96d7d202346fb`) adds:

| Concern | Method | Path (under `/~api`) | Notes |
|---|---|---|---|
| List PR code comments | GET | `/pulls/{requestId}/code-comments` | Preflight read |
| Create code comment | POST | `/code-comments` | Body: `projectId`, `content`, `mark`, `compareContext`. Authenticated session is the user; no `userId` field |
| Read code comment | GET | `/code-comments/{commentId}` | Receipt lookup |

`mark` uses full `commitHash`, repository-relative `path`, and a zero-based `range`. `compareContext` uses full `oldCommitHash` / `newCommitHash` and optional `pullRequestId`. This is source-derived from the public 16.8.0 tag. The live host contract is **unverified**. Inline POST stays off until trusted config records an operator-verified contract for the actual server and exact version. Version `>=16.8` plus a GET list is not verification, and later versions are not assumed supported. Never use undocumented UI automation, database writes or automatic server upgrade.

## Feedback comment collection (#81)

`oar feedback sync` reads PR comments through
`GET /pulls/{requestId}/comments?offset=&count=` in bounded pages
and requires each row to carry a stable positive integer `id`, a
positive integer author `userId`, text `content`, and (when
present) a matching `requestId`; `date`/`createdAt` is optional
provenance. Display-name fields are never read. This
read/pagination/author contract, including edit/delete
observability, is **provisional and unverified** on the internal
16.5.8 host: sync fails closed until human acceptance probes it
(dev4 guide D4-06) and trusted config records
`feedback.verified_contract` for the exact server origin and
version. A duplicate/non-advancing page, an unverifiable author,
or exceeding the configured comment bound is treated as
incomplete and leaves the checkpoint unchanged; the attested
local import (`oar feedback import`) is the fallback route.
