# PR summary publisher and model attribution (OAR-09)

`src/oar/publisher.py` renders one completed advisory review
(`oar.reviewer.ReviewReport`, OAR-07) as a bounded Markdown comment and
publishes it through an injected transport. It is a library only: no
CLI subcommand yet (see Limitations), and no built-in live transport.

## What the comment contains

- An advisory banner: the comment is **not a formal approval**, does
  not approve or merge anything, and does not replace human review. A
  human decides whether to merge. Built-in headings, the advisory
  notice, and verdict/severity **labels** are fixed Traditional
  Chinese + English (#36). Canonical severity/verdict enums, paths,
  SHAs and the publication marker stay unchanged.
- The advisory verdict (bilingual labels; enums stay English).
- Attribution table: actual model, requested model alias, mode, run
  ID, request ID, finish reason, coverage, project/PR, source /
  target / merge-base SHAs, diff-evidence source, findings count by
  severity, token usage, and knowledge names/digest when present.
  Attribution is never fabricated and must be OAR-07-consistent:
  requested alias, actual model, run/request ID, mock/simulated mode
  and `finish_reason=stop` are required; a malformed SHA refuses.
  Severities/coverage use canonical OAR-08 (`oar.result`) values;
  legacy engine severity names map onto them.
- Summary and findings (severity, path:line, message, evidence).
- An idempotency marker (visible line plus an HTML comment):
  `oar-review:v1 source=<sha> target=<sha> digest=<…>` — the run ID
  itself is never embedded (only its digest), so a secret-bearing run
  ID cannot leak via the HTML comment or exception markers; the
  marker contains no `--`, so it is always valid HTML-comment syntax.

## Safety rules

- **Completed only.** `STALE`, `INCOMPLETE`, and `FAILED` reports, and
  reports without complete coverage or a determined verdict, are
  refused before any write; they are never published as a current
  verdict. `render_markdown(..., allow_noncurrent=True)` renders such
  a report only with a NOT CURRENT banner and the verdict labelled as
  the verdict at review time, for local inspection — publishing still
  refuses.
- **Injection escaping.** Every report-derived field (model output,
  aliases, paths, SHAs, summary, findings) is untrusted: known secrets
  passed via `known_secrets` are redacted (plus OAR-06
  credential-pattern redaction), control characters and newlines are
  collapsed for single-line fields, and Markdown/HTML structure
  characters (`\` `` ` `` `* _` `[ ] ( ) # | < > @ ~ : . &` etc.) are
  backslash-escaped, neutralising headings, tables, links, images,
  code fences, mentions, and autolinks.   Summary / finding message /
  evidence use `escape_bilingual_markdown`: each language part is
  escaped independently, then rejoined with one renderer-owned
  paragraph break (`\\n\\n`) so Chinese and English render on distinct
  visual lines without reopening Markdown injection. Finding
  message/evidence emit that blank line as separate paragraphs (not a
  soft break). The full escaped pair is kept when it fits the field
  bound; only then is budget split/truncated with an explicit marker.
- **Bounded size.** Default bound 12,000 chars and 50 findings
  (configurable). Complete mandatory attribution and the marker are
  reserved first; optional rows/sections/findings are added whole or
  dropped whole — never hard-cut, so the table and escapes cannot be
  split. If the minimum cannot fit, rendering refuses.   Truncation
  carries an explicit bilingual note listing shown/total findings and
  any omitted optional rows/Summary (Usage, Knowledge, …); note budget
  is reserved while packing so those omissions cannot be silent.
  Coverage/omission/truncation explanatory labels are bilingual;
  canonical status tokens, identifiers and the marker stay English.
- **Dry-run default.** `CommentPublisher(transport)` defaults to
  `dry_run=True`: it renders `last_preview` and returns a receipt
  with explicit `published=False` status without touching the
  transport; the review engine reports `published=False` for it.
  `preview(report)` renders exactly what would be posted. Live publication
  requires `dry_run=False` and an explicit transport; constructing
  one without a transport fails.

## Retry ambiguity (no silent retry)

Publishing makes **exactly one** transport attempt. There is no
automatic retry, because a comment-create request that times out or
fails with 5xx may already have created the comment; retrying could
post duplicates, and the provisional OneDev API offers no verified
idempotency key.

Outcomes are classified:

- `PublishRefusedError` — refused before any write (stale/incomplete/
  failed/invalid). Nothing was sent.
- `DefinitePublishError` — the comment was definitely not created:
  only known definite HTTP rejections (400/401/403/404/405/410/413/
  422/429 etc.) or request-id resolution failure before the write.
- `AmbiguousPublishError` — outcome unknown: timeout, HTTP 5xx/408,
  409, 3xx, any unknown/out-of-range status,
  connection failure, unknown transport error, or a malformed receipt
  after sending. The comment may already exist. **Do not re-publish
  blindly**: first search the PR's existing comments for the
  idempotency marker carried on the exception (`exc.marker`) and in
  the comment body; only re-publish manually if no comment with that
  marker exists.

Transports must not retry internally; they raise `TransportError`
(with `ambiguous` / `http_status`) or let client errors propagate for
classification by HTTP status / timeout type.

## Transports

- `CommentTransport` protocol: `post_comment(project, pr_number,
  body) -> receipt id`.
- `MockTransport`: offline, records calls, optional injected error.
  All tests use this; there is no live evidence in this change.
- `OneDevCommentTransport`: adapts the OAR-02 client write path.
  The review engine resolves authenticated `userId` via `GET /users/me`
  **before** the final PR metadata / `ls-remote` freshness check, then
  the transport issues a single
  `create_pull_request_comment(request_id, content, user_id=...)`
  (`POST /pull-request-comments` with `requestId`/`userId`/`content`,
  per [onedev-api.md](onedev-api.md)) with no intervening identity
  reads. Dry-run never calls `/users/me` or POST. No manual `userId`
  config, persistent cache, or blind retry. OneDev's internal request
  id differs from the PR number, so the caller injects
  `resolve_request_id(project, pr_number)`.

## Limitations

- Live CLI (#33) wires `OneDevCommentTransport` + `CommentPublisher`
  for explicit `--publish`. Mock/simulated mode reports are refused
  when the transport is `OneDevCommentTransport` (synthetic CLI never
  publishes to OneDev). Enterprise comment create remains unverified
  until #13.
- No duplicate suppression beyond the marker: the publisher does not
  list existing comments (that read path is also unverified), so
  duplicate detection after an ambiguous failure is a manual,
  marker-based check.
- Escaping is conservative (e.g. `-`, `.`, `:` are escaped and render
  literally); OneDev's exact Markdown flavour is unverified, so
  rendering should be eyeballed on the internal instance.
- Publish ordering on the live path: authenticated identity → final
  stale/freshness check → single POST. The publisher itself refuses
  non-completed reports but does not perform identity or SHA reads.

## Planned localization and custom templates
#36 uses one fixed Traditional Chinese + English Markdown format, paired per finding without duplicating findings or locations. No language selection or other languages. #37 adds trusted external Markdown templates using finite placeholders. Canonical results, mandatory attribution, marker, escaping, bounds and publication guards remain unchanged. See [review presentation design](review-presentation.md). These options are planned, not implemented by this documentation change.

## Planned V0.2.0 inline comments (#42/#43)
Phase A adds verified code navigation while preserving one summary POST. Phase B adds native inline writes only after the target API is verified, with explicit opt-in, bounded plan, per-write freshness and receipt tracking, stop-on-failure/stale/ambiguity, and manual reconciliation. The existing summary remains authoritative and retains unanchorable findings. No automatic resolve/reopen or blind retries. See [inline review design](inline-review.md). This is planned, not current implementation.
