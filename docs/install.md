# Offline installation (OAR-11)

Status: packaging scripts and host layout implemented for Linux.
Live OneDev and gateway contracts remain **unverified**. Public archives
contain synthetic samples only — never production knowledge or credentials.

## Prerequisites (host)

Documented; **not** downloaded by the installer:

| Requirement | Notes |
|---|---|
| Linux | Initial target for the offline tar.gz |
| Python 3.6.8+ | Approved baseline RHEL 8.10 / CPython 3.6.8 (`AGENTS.md`, #29). Other 3.6.x (e.g. 3.6.15) may run locally; ship/CI gate is still actual 3.6.8. |
| Git on `PATH` | Used for merge-base diffs (OAR-04); never checks out reviewed commits |
| TLS trust store | HTTPS to OneDev/gateway when those are configured |

No Docker, database, or mandatory external network service.

## Suggested layout

| Path | Role |
|---|---|
| `/opt/oar` | Runtime (`src`, samples, docs, wrapper) |
| `/etc/oar` | Trusted config (operator-owned; preserved on upgrade/uninstall) |
| `/data/oar` | Knowledge, profiles, reviews, cache (external; preserved) |
| `/var/log/oar` | Logs (preserved unless `--purge`) |

Override with `OAR_PREFIX`, `OAR_CONFIG_DIR`, `OAR_DATA_DIR`, `OAR_LOG_DIR`,
`OAR_BIN_DIR`, or matching `install.sh` flags.

## Build the offline archive (maintainer)

From a clean checkout (no network required by the builder):

```sh
SOURCE_COMMIT="$(git rev-parse HEAD)" \
  SOURCE_COMMIT=$(git rev-parse HEAD) python3 packaging/build_offline_tarball.py --ci-version
# designated operator version: VERSION/runtime/changelog/guide must match
SOURCE_COMMIT="$(git rev-parse HEAD)" \
  python3 packaging/build_offline_tarball.py --acceptance
```

Outputs under `dist/`:

- `oar-<version>-linux.tar.gz`
- `oar-<version>-linux.tar.gz.sha256`

CI also uploads the same pair as a downloadable Actions artifact named
`oar-offline-linux-<commit>` (retention 3 days) after the Python 3.10
job. Treat CI artifacts as synthetic review evidence only — not the
formal GitHub prerelease asset.

Verify:

```sh
cd dist
sha256sum -c oar-*-linux.tar.gz.sha256
```

Archive exclusions (enforced by the builder): `.git`, `.github`, tests,
`__pycache__`, `.env`, build/venv caches. Only allowlisted paths are packed.

## Install from the archive

```sh
tar -xzf oar-<version>-linux.tar.gz
cd oar-<version>-linux
sudo ./install.sh
# or non-root:
./install.sh --prefix "$HOME/oar" --bin-dir "$HOME/bin" \
  --config-dir "$HOME/.config/oar" --data-dir "$HOME/oar-data" \
  --log-dir "$HOME/oar-logs"
```

`install.sh` never downloads packages. It copies runtime files, creates
data directories, writes a `oar` wrapper, and copies `config.example.json`
into the config dir **only when** `config.json` is absent.

Safety: PREFIX must be absolute, must not overlap config/data/log, and
must not be a filesystem root. An existing PREFIX is replaced only when
it contains the `.oar-owned` marker (written on first install). Install
writes `.oar-owned` under config/data/log only when the directory is
new, empty, or already OAR-owned — never claiming an unrelated nonempty
tree for later `--purge`. The wrapper is written only when absent or
already marked `# OAR_OWNED_WRAPPER`. Default `--bin-dir` is derived
from `--prefix` after flags are parsed. `uninstall.sh` preflights every
path and ownership check before any `rm`; `--purge` refuses dangerous
roots and any existing external directory that lacks `.oar-owned`.

Smoke:

```sh
oar --version
oar doctor
```

Point trusted config explicitly (no implicit discovery):

```sh
export OAR_CONFIG=/etc/oar/config.json   # after you create it
oar doctor --llm mock --config "$OAR_CONFIG"
```

Live advisory review (default `--mode live`; after OneDev/gateway
credentials and a trusted clone or `repository.root` mapping; dry-run
default; contracts unverified until #13):

```sh
export OAR_ONEDEV_URL=… OAR_ONEDEV_USER=… OAR_ONEDEV_TOKEN=…
# plus the selected model's api_key_env from config.json
oar review --project group/name --pr-number 128 \
  --repo /data/oar/cache/group-name --config "$OAR_CONFIG" --model deepseek
# explicit publish:
oar review --project group/name --pr-number 128 \
  --repo /data/oar/cache/group-name --config "$OAR_CONFIG" \
  --model deepseek --publish
```

## Uninstall

```sh
./uninstall.sh                 # removes runtime; keeps config/data/logs
./uninstall.sh --purge         # also deletes config/data/logs
```

## Development checkout (no install)

```sh
PYTHONPATH=src python3 -m oar --help
PYTHONPATH=src python3 -m pip install --no-build-isolation --no-deps --no-index .
```

See also [configuration.md](configuration.md), [acceptance.md](acceptance.md)
and [troubleshooting.md](troubleshooting.md).

## Operator acceptance packages (#40)
Use the uniquely versioned acceptance archive, not an ambiguous per-PR CI package. Verify SHA256 and installed `oar --version` against `PACKAGE_META.txt`, archive version and the supplied `docs/acceptance/<version>.md`. Follow its upgrade/rollback steps and preserve external config/data/logs. See [release acceptance policy](release-acceptance-policy.md).

A versioned acceptance build refuses a missing/mismatched guide, dirty tracked checkout, missing source commit or existing output. The CI acceptance job validates the package and installed version after the regression jobs pass; only a version-changing push to main uploads an operator artifact. Ordinary PR CI artifacts are not an operator handoff. Retain the exact downloaded archive and checksum locally through acceptance; the designated GitHub artifact is retained for 90 days, subject to repository settings.
