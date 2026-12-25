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
  Chinese (#57). Canonical severity/verdict enums, paths,
  SHAs and the publication marker stay unchanged.
- The advisory verdict and coverage as concise Traditional Chinese
  review content, not a metadata table.
- One compact line for actual model, prompt/completion/total tokens
  and elapsed review time in seconds. Missing usage or time is
  marked unavailable. Attribution is never fabricated and must be
  OAR-07-consistent: requested alias, actual model, run/request ID,
  mock/simulated mode and `finish_reason=stop` are required; a
  malformed SHA refuses. The public feedback run ID (#80) is
  mandatory chrome and every finding block (and inline comment)
  carries its public finding ID; the raw internal run nonce,
  request ID and other machine identity stay in diagnostics and
  the idempotency marker. See
  [feedback-evolution.md](feedback-evolution.md). Severities/coverage use canonical OAR-08
  (`oar.result`) values; legacy engine severity names map onto them.
- Optional Traditional Chinese knowledge suggestions (#49) after
  findings. Headings, labels and action display labels are Traditional
  Chinese. A human-edit notice states that OAR never writes skills.
  Suggestion Markdown is escaped.
  Findings remain the review content; suggestions never change the
  verdict or publication guards.
- Summary and numbered findings. Each finding is an independent
  Markdown block with blank lines before/after, separating severity,
  file/line, evidence and a neutral **問題及建議** section that
  preserves the issue description and any suggested correction.
  When a finding maps onto verified diff hunks and a trusted OneDev
  base URL is available, the location is a renderer-owned same-origin
  blob link built from encoded verified values (#42), labelled as a
  source-derived unverified link until a human host probe. Otherwise
  the finding remains with a plain path/line and a reason.
  Model-supplied URLs are never used.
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
  a report only with a 非目前結果 banner and the verdict labelled as
  the verdict at review time, for local inspection — publishing still
  refuses.
- **Injection escaping.** Every report-derived field (model output,
  aliases, paths, SHAs, summary, findings) is untrusted: known secrets
  passed via `known_secrets` are redacted (plus OAR-06
  credential-pattern redaction), control characters and newlines are
  collapsed for single-line fields, and Markdown/HTML structure
  characters (`\` `` ` `` `* _` `[ ] ( ) # | < > @ ~ : . &` etc.) are
  backslash-escaped, neutralising headings, tables, links, images,
  code fences, mentions, and autolinks. Summary and finding
  recommendations use `escape_review_prose`: multiline paragraphs are
  normalized, then each paragraph is escaped independently. Evidence
  uses `render_evidence_markdown` so original code stays inside a
  renderer-owned fence whose length exceeds any backtick run in the
  evidence.
- **Bounded size.** Default bound 12,000 chars and 50 findings
  (configurable). Complete mandatory attribution and the marker are
  reserved first; summary/findings are added whole or dropped whole —
  never hard-cut. If the minimum cannot fit, rendering refuses.
  Truncation carries an explicit Traditional Chinese note listing
  shown/total findings and any omitted Summary; note budget is
  reserved while packing so those omissions cannot be silent.
  Canonical status tokens, identifiers and the marker stay English.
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
- Publish ordering on the live path: authenticated identity →
  stale/freshness check → identity and SHA recheck immediately before
  the summary POST. When inline publication is enabled and the
  operator-verified contract matches, each inline write is preceded by
  another identity and SHA recheck. Missing freshness fails closed for
  inline publication. The publisher itself refuses non-completed reports.

## Localization and custom templates
#57 uses one fixed Traditional Chinese Markdown format with numbered separated findings. No language selection or other languages. Trusted custom summary templates (#80, library-level `summary_template`) use finite placeholders (`{heading}` `{advisory}` `{verdict}` `{coverage}` `{metrics}` `{summary}` `{findings}` `{suggestions}` `{identity}` `{marker}`); unknown placeholders/format specs fail closed, section values are pre-escaped renderer output, and the advisory notice, the non-current banner (for an `allow_noncurrent` preview), the identity block and the idempotency marker are renderer-owned chrome restored whenever a template omits them or hides them in an HTML comment. Canonical results, escaping, bounds and publication guards remain unchanged; an over-bound template rendering refuses rather than truncating mandatory chrome. No template-file configuration is wired yet. See [review presentation design](review-presentation.md).

## V0.2.0 inline comments (#42/#43)
Phase A (`0.2.0.dev9`) adds verified code navigation in the existing Chinese summary while preserving one summary POST. The URL shape is derived from upstream OneDev 16.5.8 source; the live host contract remains unverified until a human probe. Phase B (`0.2.0.dev11`) adds optional native inline writes behind `publication.inline_comments`. Writes stay off until trusted config records an operator-verified contract for the actual server and version. Version family plus a GET list is not that verification. Unsupported or unverified API stays summary-only. Bounded plan, per-write identity/freshness and receipt tracking, stop-on-failure/stale/ambiguity, and manual reconciliation. Publication failures keep the review verdict and report publication outcome separately. The existing summary remains authoritative and retains unanchorable findings. No automatic resolve/reopen or blind retries. The live 16.8 contract is unverified. See [inline review design](inline-review.md).

Finding locations (#76) use the verified anchor only: a resolved line
link, a verified file-only link with the fallback reason, or a plain
path. Unverified model lines are not re-displayed. Incomplete
results and their partial findings/limitations (#75) are never
published.
