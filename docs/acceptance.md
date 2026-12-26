# Acceptance guide (OAR-11 / #33)

Distinguishes **mock / synthetic** automated evidence from **real
internal** acceptance (#13). Mock results never claim verified OneDev or
gateway contracts.

## Automated (this repository / CI)

Synthetic only. Commands and expected shape:

```sh
# Full offline unit + integration suite (maintained Python)
PYTHONPATH=src python3 -m unittest discover -s tests -v
# Expect: Ran N tests … OK  (N grows with the suite)

# Approved baseline: full suite on actual CPython 3.6.8 (OAR-29)
# PYTHONPATH=src python3.6 -m unittest discover -s tests -v
# CI also runs the suite in an isolated Python 3.6 container; do not
# substitute a syntax-only check if that gate is missing.

# Host doctor (offline/CI: explicit mock; live is the default and fails closed)
PYTHONPATH=src python3 -m oar doctor --llm mock
# Expect: overall: ok; llm mode=mock; onedev skipped without credentials

# Both model aliases (mock)
PYTHONPATH=src python3 -m oar doctor --llm mock --model qwen
PYTHONPATH=src python3 -m oar doctor --llm mock \
  --check config --check llm --model deepseek

# Synthetic dry-run review (explicit --mode mock; never publishes)
PYTHONPATH=src python3 -m oar review --mode mock \
  --project group/name --pr-number 7 \
  --source-sha aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa \
  --target-sha bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb \
  --merge-base-sha cccccccccccccccccccccccccccccccccccccccc \
  --diff-file samples/acceptance/synthetic.patch \
  --changed-path app.py --diff-complete
# Expect: status COMPLETED (or documented incomplete), published: false
#         review_mode: synthetic

# Synthetic --publish is refused (never write mock results to OneDev)
PYTHONPATH=src python3 -m oar review --mode mock ... --diff-complete --publish
# Expect: non-zero; refusing to publish synthetic/mock review results

# Live CLI shape (default mode; enterprise host / #13 only — no real data):
# oar review --project group/name --pr-number 128 \
#   --repo /path/to/trusted/clone --config /etc/oar/config.json \
#   --model deepseek
# oar review ... --model deepseek --publish

# Offline package build + exclusion checks (see tests/test_packaging.py)
SOURCE_COMMIT=$(git rev-parse HEAD) python3 packaging/build_offline_tarball.py --ci-version --dist-dir /tmp/oar-dist-test
```

Covered by `tests/test_acceptance.py`, `tests/test_live_review_e2e.py`,
`tests/test_packaging.py`:

| Case | Evidence type |
|---|---|
| Dry-run end-to-end (qwen + deepseek) | mock / synthetic HTTP+Git |
| Live CLI dry-run zero OneDev comment writes | synthetic HTTP+Git via CLI |
| Live CLI `--publish` exactly one attributed comment (`requestId`/`userId`/`content`) | synthetic HTTP+Git via CLI |
| Dry-run never calls `/users/me` or comment POST | synthetic HTTP+Git via CLI |
| Missing/malformed `/users/me` refuses publish with zero writes | synthetic HTTP+Git via CLI |
| Verified merge-base diff / identity mismatch fail-closed | synthetic HTTP+Git |
| Stale source/target block publish | mock + synthetic HTTP+Git |
| Invalid / timeout / truncated LLM output | mock + synthetic HTTP |
| Mandatory overflow → INCOMPLETE, no LLM call | synthetic HTTP+Git |
| Missing credentials fail closed | synthetic CLI |
| Mock publish refused on OneDevCommentTransport | mock |
| Ambiguous write: single attempt, no blind retry | synthetic HTTP |
| Secret redaction in diagnostics | mock + synthetic |
| Package allowlist / exclusions | offline filesystem |
| Install/uninstall preserve external config | offline filesystem |

## RC preparation checklist (maintainer)

1. Issues #2–#12 and #33 reviewed and merged; coordinate #32
   (version/diagnostics) — do not duplicate its fix.
2. Local + CI synthetic suites green on Python 3.6.8 and maintained
   Python (including `tests/test_live_review_e2e.py`).
3. Build `oar-0.1.0-rc1-linux.tar.gz` + SHA256 from a **clean** verified
   commit (`SOURCE_COMMIT` set; never `OAR_PACKAGE_ALLOW_DIRTY`); no
   production data in archive. Align archive version with runtime and the
   canonical OAR-08 prompt contract before tagging RC.
4. Publish GitHub **prerelease** `v0.1.0-rc1` with archive, checksum, source
   commit and this guide. Disclose live blockers (#13, open #32 if any).
5. Hand #13 to a human for internal acceptance — not a Codex coding task.

`OAR_PACKAGE_ALLOW_DIRTY=1` is **test-only**: version token must contain
`test`, `SOURCE_COMMIT` must be unset, and `PACKAGE_META` stamps
`evidence=dirty_worktree_test_only`. CI (`<runtime>-ci.<sha>`) and RC builds must
not use it.

OAR-09 / PR #27 is merged: `tests/test_acceptance.py` includes an
installed-archive end-to-end dry-run/publish using the real
`CommentPublisher` + `MockTransport` (mock evidence only).

Successful CI uploads a synthetic offline Linux tar.gz + SHA256 as a
GitHub Actions artifact (`oar-offline-linux-<commit>`, retention 3
days). That artifact is **not** a formal `v0.1.0-rc1` prerelease —
formal RC still waits on packaging merge and authorized maintainer
publication.

## Real internal acceptance (#13 only)

Human maintainer on the enterprise host:

1. Install from the RC tar.gz; run `oar doctor` and `oar doctor --connect`
   with real OneDev credentials (after #32 if version parsing still fails).
2. Verify actual OneDev and gateway contracts; record gaps back to #3/#4.
3. Exercise both model aliases with live CLI dry-run and `--publish`,
   diagnostics, and at least five representative PRs.
4. Verify fixed Traditional Chinese publication (#57) with existing configuration and no language option; numbered separated findings, compact model/token/elapsed line, no duplicate findings or comments.
5. Never publish enterprise payloads to public GitHub.

Example live flags (operator fills trusted paths/config):

```sh
oar review --project group/name --pr-number 128 \
  --repo /data/oar/cache/group-name --config /etc/oar/config.json \
  --model deepseek
oar review --project group/name --pr-number 128 \
  --repo /data/oar/cache/group-name --config /etc/oar/config.json \
  --model deepseek --publish
```

## Failure handling

| Symptom | Action |
|---|---|
| Doctor config exit 2 | Fix `OAR_CONFIG` / JSON; see [troubleshooting.md](troubleshooting.md) |
| `--llm live` exit 2 | Doctor live probe still fail-closed until
  verified gateway acceptance (#13); transport adapter exists (OAR-29) |
| Python 3.6.8 full suite | Required synthetic gate (OAR-29); not syntax-only |
| Python 3.6.15 (or other 3.6.x) local runs | Compatible for development; **RC/CI gate remains actual 3.6.8** |
| Synthetic `--publish` refused | Expected (#33); use live mode for OneDev writes |
| Live missing credentials | Set `OAR_ONEDEV_*` and model `api_key_env` |
| Package contains `.git` / `.env` | Fail the release; fix builder exclusions |

No formal v0.1.0 until explicit human approval after #13.

## Mandatory version-specific acceptance (#40)
This guide is the reusable baseline, not a substitute for `docs/acceptance/<version>.md` shipped with every operator package. See [release acceptance policy](release-acceptance-policy.md). Each delivered fix or improvement receives a fresh immutable version, full combined automated regression, updated delta steps/checklist (new package verification, essential smoke, changed and affected cases), actual results and human confirmation. Previously accepted unaffected evidence may be reused only after documented impact assessment and human approval. Keep outstanding cases and the full cumulative release gate in #13, not duplicated in each version guide; CI and delta acceptance do not constitute formal release approval.

For 0.1.0.dev2 see [the seven-case delta checklist](acceptance/0.1.0.dev2.md). The previous 0.1.0.dev1 guide remains historical. For 0.2.0.dev1 (#30 capability probe) see [the delta checklist](acceptance/0.2.0.dev1.md). For 0.2.0.dev2 (#54 tool controller) see [the delta checklist](acceptance/0.2.0.dev2.md). For 0.2.0.dev3 (#48 skill registry) see [the delta checklist](acceptance/0.2.0.dev3.md). For 0.2.0.dev4 (#37 profiles and trusted instructions) see [the delta checklist](acceptance/0.2.0.dev4.md). For 0.2.0.dev5 (#56 LLM observability, covering the merged #54, #48 and #37 conditions) see [the combined checklist](acceptance/0.2.0.dev5.md). For 0.2.0.dev6 (#55 skill retrieval) see [the delta checklist](acceptance/0.2.0.dev6.md). For 0.2.0.dev7 (#52 rule IDs and finding references) see [the delta checklist](acceptance/0.2.0.dev7.md). For 0.2.0.dev8 (#67 configured per-alias capability evidence) see [the delta checklist](acceptance/0.2.0.dev8.md). For 0.2.0.dev9 (#42 Phase A verified anchors and navigation) see [the delta checklist](acceptance/0.2.0.dev9.md). For 0.2.0.dev10 (#49 knowledge suggestions) see [the delta checklist](acceptance/0.2.0.dev10.md). For 0.2.0.dev11 (#43 optional native inline publication) see [the delta checklist](acceptance/0.2.0.dev11.md). For 0.2.0.dev12 (#50 integrated regression and versioned offline delivery) see [the integrated checklist](acceptance/0.2.0.dev12.md). For 0.2.0-rc1 (#51 human acceptance) see [the RC1 cumulative checklist](acceptance/0.2.0-rc1.md). For 0.2.0-rc2 (#74 Git TLS/diagnostics/doctor delta) see [the RC2 delta checklist](acceptance/0.2.0-rc2.md); RC1 cases remain open under #51 and are not reset by the delta. The strict builder option is `--acceptance` with SOURCE_COMMIT and matching tracked VERSION/runtime/changelog/checklist. The main CI version-change job verifies the install and uploads the retained package/checksum/guide after all regression jobs pass. Do not substitute an ordinary PR artifact for this handoff. For 0.3.0.dev2 (#80 stable finding identity and human feedback protocol, after #86/0.3.0.dev1 on `v0.3.0`) see [the delta checklist](acceptance/0.3.0.dev2.md); authorized collection/storage is #81 and no live ingestion is claimed. For 0.3.0.dev3 (#87 bounded source tools, after #86/0.3.0.dev1 and #80/0.3.0.dev2 on `v0.3.0`) see [the dev3 delta checklist](acceptance/0.3.0.dev3.md); it is library-level with no live-review behaviour change; live wiring is #88. For 0.3.0.dev4 (#81 authorized feedback collection and durable SQLite store, on `v0.3.0` after dev1 #86, dev2 #80, dev3 #87) see [the delta checklist](acceptance/0.3.0.dev4.md); live sync stays fail-closed until the 16.5.8 comment contract probe passes and is recorded in trusted config. For 0.3.0.dev5 (#88 source-aware review integration, on `v0.3.0` after dev1 #86, dev2 #80, dev3 #87 and dev4 #81) see [the delta checklist](acceptance/0.3.0.dev5.md); source tools are enabled by default with tool protocol defaulting to model capability evidence, feedback/SQLite is enabled by default, and no live OneDev/gateway claim is made from synthetic evidence. For 0.3.0.dev6 (#89 integrated regression and versioned offline delivery preparation, stacked on #88/0.3.0.dev5) see [the integrated delta checklist and cumulative matrix](acceptance/0.3.0.dev6.md); it is not RC1, which is allocated only after this delta merges and all development gates pass, and #90 human acceptance remains separate. For 0.3.0-rc1 (#90 human acceptance, integrated dev1–dev6) see [the RC1 cumulative checklist](acceptance/0.3.0-rc1.md); dev6 cases remain open under #90 and are not reset by the RC, and RC preparation does not authorize GA.
