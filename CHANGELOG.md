# Changelog

All notable changes to OneDev AI Reviewer (OAR) are documented here.
Public entries describe synthetic/mock capabilities only; live OneDev and
gateway contracts remain unverified until internal probes succeed.

## [0.1.0.dev0] — unreleased

Foundation work toward v0.1.0-rc1 (issues #12 / OAR-11, #29 runtime baseline).

### Added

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

### Notes

- Formal GitHub prerelease `v0.1.0-rc1` waits until packaging lands and a
  maintainer publishes the asset (OAR-09 publisher is on main). Mock
  evidence alone is not a production release.
- Live gateway protocol and OneDev REST contracts are **unverified**.
  Live Python completion / PR comment write remain #13 manual acceptance.
