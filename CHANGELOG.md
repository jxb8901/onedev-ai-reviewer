# Changelog

All notable changes to OneDev AI Reviewer (OAR) are documented here.
Public entries describe synthetic/mock capabilities only; live OneDev and
gateway contracts remain unverified until internal probes succeed.

## [0.1.0.dev0] — unreleased

Foundation work toward v0.1.0-rc1 (issue #12 / OAR-11).

### Added

- Offline Linux package build (`packaging/build_offline_tarball.py`),
  install/uninstall scripts, and host layout defaults
  (`/opt/oar`, `/etc/oar`, `/data/oar`, `/var/log/oar`).
- Expanded `oar doctor`: prerequisites (Python/Git), config validation,
  LLM mock probe, optional OneDev connectivity when credentials are set.
- Automated synthetic acceptance suite and package-exclusion checks.
- INSTALL, ACCEPTANCE and TROUBLESHOOTING guides; sample prompts/schemas.

### Notes

- Formal GitHub prerelease `v0.1.0-rc1` waits until development issues
  #2–#11 (including publisher OAR-09 / #10) are merged and a maintainer
  publishes the asset. Mock evidence alone is not a production release.
- Live gateway protocol and OneDev REST contracts are **unverified**.
