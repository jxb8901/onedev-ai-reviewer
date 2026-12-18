# Changelog

All notable changes to OneDev AI Reviewer (OAR) are documented here.
Public entries describe synthetic/mock capabilities only; live OneDev and
gateway contracts remain unverified until internal probes succeed.

## [0.1.0.dev0] — unreleased

Foundation work toward v0.1.0-rc1 (issues #12 / OAR-11, #29 runtime baseline).

### Added

- Review language selection (#36): trusted `review.language` and
  `oar review --language` with default bilingual `zh-TW-en`, plus
  `zh-CN-en`, and monolingual `en` / `zh-CN` / `zh-TW` (CLI > config >
  `zh-TW-en`). Bilingual modes write Chinese first then English in the
  same summary/finding string fields (one finding per issue; no
  translation call) and disclose higher output-token use on stderr.
  Built-in Markdown headings/labels/notice are bilingual for `*-en`.
  Explicit `en` keeps English-only text and a byte-identical system
  prompt. Canonical JSON enums/paths/SHAs/marker and CLI machine-
  readable status stay English. Invalid locale rejected before network
  calls; prompt budget measures the exact serialized prompt including
  the locale instruction. Live bilingual OneDev publication deferred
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

### Notes

- Formal GitHub prerelease `v0.1.0-rc1` waits until blocking fixes
  (including #32) land and a maintainer publishes the asset. Mock /
  synthetic evidence alone is not a production release.
- Live gateway protocol and OneDev REST contracts are **unverified**.
  Operator live acceptance remains #13.
