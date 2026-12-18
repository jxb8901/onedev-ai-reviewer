# Acceptance guide (OAR-11)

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

# Host doctor (offline)
PYTHONPATH=src python3 -m oar doctor
# Expect: overall: ok; llm mode=mock; onedev skipped without credentials

# Both model aliases (mock)
PYTHONPATH=src python3 -m oar doctor --model qwen
PYTHONPATH=src python3 -m oar doctor --check config --check llm --model deepseek

# Synthetic dry-run review
PYTHONPATH=src python3 -m oar review \
  --project group/name --pr-number 7 \
  --source-sha aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa \
  --target-sha bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb \
  --merge-base-sha cccccccccccccccccccccccccccccccccccccccc \
  --diff-file samples/acceptance/synthetic.patch \
  --changed-path app.py --diff-complete
# Expect: status COMPLETED (or documented incomplete), published: false

# Explicit publish without OAR-09 publisher → fail closed
PYTHONPATH=src python3 -m oar review ... --diff-complete --publish
# Expect: non-zero; published: false (publisher not configured)

# Offline package build + exclusion checks (see tests/test_packaging.py)
python3 packaging/build_offline_tarball.py --dist-dir /tmp/oar-dist-test
```

Covered by `tests/test_acceptance.py` / `tests/test_packaging.py`:

| Case | Evidence type |
|---|---|
| Dry-run end-to-end (qwen + deepseek) | mock |
| Publish with injected mock publisher + fresh SHAs | mock |
| Stale SHAs block publish | mock |
| Invalid / timeout / truncated LLM output | mock |
| Incomplete coverage → not success | mock |
| Secret redaction in diagnostics | mock |
| Package allowlist / exclusions | offline filesystem |
| Install/uninstall preserve external config | offline filesystem |

## RC preparation checklist (maintainer)

1. Issues #2–#11 reviewed and merged (including publisher #10 / OAR-09).
2. Local + CI synthetic suites green.
3. Build `oar-0.1.0-rc1-linux.tar.gz` + SHA256 from a **clean** verified
   commit (`SOURCE_COMMIT` set; never `OAR_PACKAGE_ALLOW_DIRTY`); no
   production data in archive. Align archive version with runtime and the
   canonical OAR-08 prompt contract before tagging RC.
4. Publish GitHub **prerelease** `v0.1.0-rc1` with archive, checksum, source
   commit and this guide. Disclose live blockers.
5. Hand #13 to a human for internal acceptance — not a Codex coding task.

`OAR_PACKAGE_ALLOW_DIRTY=1` is **test-only**: version token must contain
`test`, `SOURCE_COMMIT` must be unset, and `PACKAGE_META` stamps
`evidence=dirty_worktree_test_only`. CI (`0.1.0-ci`) and RC builds must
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
   with real OneDev credentials.
2. Verify actual OneDev and gateway contracts; record gaps back to #3/#4.
3. Exercise both model aliases, dry-run and publish, diagnostics.
4. Review at least five representative PRs; never publish enterprise
   payloads to public GitHub.

## Failure handling

| Symptom | Action |
|---|---|
| Doctor config exit 2 | Fix `OAR_CONFIG` / JSON; see [troubleshooting.md](troubleshooting.md) |
| `--llm live` exit 2 | Doctor live probe still fail-closed until
  verified gateway acceptance (#13); transport adapter exists (OAR-29) |
| Python 3.6.8 full suite | Required synthetic gate (OAR-29); not syntax-only |
| `--publish` fails closed | Expected until OAR-09 publisher is configured |
| Package contains `.git` / `.env` | Fail the release; fix builder exclusions |

No formal v0.1.0 until explicit human approval after #13.
