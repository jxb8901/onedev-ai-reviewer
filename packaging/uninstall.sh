#!/usr/bin/env bash
# Offline uninstaller for OneDev AI Reviewer (OAR-11).
# Removes runtime under PREFIX by default; preserves config/data/logs
# unless --purge is passed.
set -euo pipefail

PREFIX="${OAR_PREFIX:-/opt/oar}"
CONFIG_DIR="${OAR_CONFIG_DIR:-/etc/oar}"
DATA_DIR="${OAR_DATA_DIR:-/data/oar}"
LOG_DIR="${OAR_LOG_DIR:-/var/log/oar}"
BIN_DIR="${OAR_BIN_DIR:-${PREFIX}/bin}"
PURGE=0

usage() {
  cat <<'EOF'
Usage: uninstall.sh [--prefix DIR] [--bin-dir DIR] [--config-dir DIR]
                    [--data-dir DIR] [--log-dir DIR] [--purge] [--help]

Removes the OAR runtime and wrapper. External config, knowledge, review
state and logs are preserved unless --purge is supplied.
EOF
}

while [[ $# -gt 0 ]]; do
  case "$1" in
    --prefix) PREFIX="$2"; shift 2 ;;
    --bin-dir) BIN_DIR="$2"; shift 2 ;;
    --config-dir) CONFIG_DIR="$2"; shift 2 ;;
    --data-dir) DATA_DIR="$2"; shift 2 ;;
    --log-dir) LOG_DIR="$2"; shift 2 ;;
    --purge) PURGE=1; shift ;;
    -h|--help) usage; exit 0 ;;
    *) echo "unknown argument: $1" >&2; usage >&2; exit 2 ;;
  esac
done

WRAPPER="${BIN_DIR}/oar"
if [[ -e "${WRAPPER}" ]]; then
  rm -f "${WRAPPER}"
  echo "removed ${WRAPPER}"
fi

if [[ -d "${PREFIX}" ]]; then
  rm -rf "${PREFIX}"
  echo "removed ${PREFIX}"
fi

if [[ "${PURGE}" -eq 1 ]]; then
  for dir in "${CONFIG_DIR}" "${DATA_DIR}" "${LOG_DIR}"; do
    if [[ -e "${dir}" ]]; then
      rm -rf "${dir}"
      echo "purged ${dir}"
    fi
  done
else
  echo "preserved ${CONFIG_DIR}, ${DATA_DIR}, ${LOG_DIR} (pass --purge to delete)"
fi
