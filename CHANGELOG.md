# Changelog

All notable changes to OneDev AI Reviewer (OAR) are documented here.
Public entries describe synthetic/mock capabilities only; live OneDev and
gateway contracts remain unverified until internal probes succeed.

## [0.1.0.dev1] — first integrated operator acceptance package

Uniquely versioned offline handoff from clean approved `main` after #35
and #39 (#40). Supersedes unreleased `0.1.0.dev0` tree identity and
ambiguous per-PR `0.1.0-ci` artifacts for operator acceptance.

### Added

- Designated operator acceptance packaging: matching `VERSION` /
  `__version__` / archive / `PACKAGE_META` / `docs/acceptance/<version>.md`
  identity; `SOURCE_COMMIT` required; refuse dirty override and
  archive/runtime mismatch for acceptance versions.
- Version-specific manual acceptance document
  [`docs/acceptance/0.1.0.dev1.md`](docs/acceptance/0.1.0.dev1.md)
  (shipped inside the offline archive).
- Packaging/CI tests enforcing acceptance identity rules.

### Included from prior merges (same tree)

- Fixed Traditional Chinese + English bilingual review text (#36/#39).
- OneDev version endpoints, doctor/LLM diagnostics, direct PR query,
  timeout/validation visibility, fixed vs adaptive bounds, secret
  redaction (#32/#35).
- Live CLI review wiring (#33), offline package, adaptive budget,
  runtime/HTTPS baseline (OAR-29), and synthetic acceptance suites.

### Notes

- Human acceptance remains #13. This development package does not
  authorize merge, tag, formal RC, or `v0.1.0` release.
- Live bilingual advisory publication is a mandatory operator checklist
  case; do not mark PASS from synthetic evidence alone.

## [0.1.0.dev0] — unreleased foundation (superseded by 0.1.0.dev1)

Foundation work toward v0.1.0-rc1 (issues #12 / OAR-11, #29 runtime baseline).
Not delivered as a uniquely versioned operator acceptance package.

### Added

- Fixed Traditional Chinese + English bilingual review text (#36):
  one trusted locale instruction and one bilingual Markdown catalog
  for every review (Chinese first, English next in the same
  summary/finding string fields; one finding per issue). Renderer
  preserves a controlled paragraph break between language parts
  (escape each part independently); coverage/omission/truncation
  explanatory labels are bilingual. No language config, `--language`,
  or locale selection. Canonical JSON enums/paths/SHAs/marker and CLI
  machine-readable status stay English. Prompt budget measures the
  exact serialized prompt including the instruction; stderr discloses
  higher output-token use. Live bilingual OneDev publication deferred
  to #13/#40.
- Offline Linux package build (`packaging/build_offline_tarball.py`),
  install/uninstall scripts, and host layout defaults
  (`/opt/oar`, `/etc/oar`, `/data/oar`, `/var/log/oar`).
- Expanded `oar doctor`: prerequisites (Python/Git), config validation,
  LLM mock probe, optional OneDev connectivity when credentials are set.
- Automated synthetic acceptance suite and package-exclusion checks.
- INSTALL, ACCEPTANCE and TROUBLESHOOTING guides; sample prompts/schemas.
- Shared `urllib` HTTP/TLS helpers, independent OneDev/LLM SSL contexts,
  OpenAI-compatible non-streaming `chat/completions` adapter, Python
  3.6.8 syntax/API floor, and CI synthetic gate on CPython 3.6 (OAR-29).
- Adaptive per-request context budget (ADR-012): `context_length` /
  `max_context_length` / `server_context_limit` / `safety_margin_ratio`,
  Decimal-exact ceiling/margin, unified `max_output_tokens` + reasoning
  reserve (cross-validated with knowledge), optional usage, and doctor
  wiring of trusted per-service TLS (OAR-29 review follow-up).
- Live PR review CLI integration (#33): live is the default review and
  doctor LLM mode; explicit `--mode mock` / `--llm mock` for offline;
  project + PR + `repository.root` mapping or `--repo`; authoritative
  tips via `git ls-remote` on source/target branches; automatic locked
  bare clone + controlled fetch when `allow_fetch`; verified merge-base
  diff, OpenAI client, adaptive budget, CommentPublisher + SHA recheck,
  dry-run default and explicit `--publish`; mock path never publishes
  to OneDev; synthetic HTTP/Git CLI E2E acceptance.
- Comment publish requires authenticated `userId` from `GET /users/me`
  (resolved only on explicit `--publish`, before the final freshness
  check, fail closed) then a single `POST /pull-request-comments`
  with `requestId`/`userId`/`content` and no intervening identity
  reads for OneDev 16.5.8 (#33 operator write-contract finding).

### Fixed

- OneDev 16.5.8 version endpoints: accept bare version text and JSON
  string; reject HTML/empty/malformed/unexpected JSON types; keep strict
  JSON for all other APIs (#32).
- Doctor/OneDev/LLM trusted diagnostics: method/path/URL, HTTP status,
  Content-Type, TLS settings, redacted cause chains; optional `--debug`
  traceback; no credential/body leakage (#32).
- Doctor LLM probe budget: `min(2048, configured max_output_tokens)`, one
  request, fail closed on length; report effective max_tokens / model /
  finish_reason / usage; live probe success ≠ contract acceptance (#32).
- PR resolve query uses direct `group/project#N` reference syntax with
  uniqueness and identity validation; UI number stays CLI input; internal
  id used for `/pulls/{id}` (#32).

### Notes

- Formal GitHub prerelease `v0.1.0-rc1` waits until blocking fixes
  land and a maintainer publishes the asset. Mock /
  synthetic evidence alone is not a production release.
- Live gateway protocol and OneDev REST contracts are **unverified**.
  Operator live acceptance remains #13.
