#!/usr/bin/env bash
# Offline uninstaller for OneDev AI Reviewer (OAR-11).
# Removes runtime under PREFIX by default; preserves config/data/logs
# unless --purge is passed.
set -euo pipefail

PREFIX="${OAR_PREFIX:-/opt/oar}"
CONFIG_DIR="${OAR_CONFIG_DIR:-/etc/oar}"
DATA_DIR="${OAR_DATA_DIR:-/data/oar}"
LOG_DIR="${OAR_LOG_DIR:-/var/log/oar}"
BIN_DIR=""
BIN_EXPLICIT=0
PURGE=0
MARKER_NAME=".oar-owned"
WRAPPER_MARKER="# OAR_OWNED_WRAPPER"

usage() {
  cat <<'EOF'
Usage: uninstall.sh [--prefix DIR] [--bin-dir DIR] [--config-dir DIR]
                    [--data-dir DIR] [--log-dir DIR] [--purge] [--help]

Removes the OAR runtime and owned wrapper. External config, knowledge,
review state and logs are preserved unless --purge is supplied.

Destructive removal requires the ownership marker under PREFIX. Purge
refuses dangerous roots (/, /etc, /var, /home, …).
EOF
}

is_dangerous_path() {
  local p="$1"
  case "$p" in
    /|/usr|/usr/local|/usr/bin|/usr/sbin|/bin|/sbin|/etc|/var|/var/log|/home|/root|/opt|/tmp|/boot|/dev|/proc|/sys|/run|"")
      return 0
      ;;
  esac
  return 1
}

paths_overlap() {
  local a="$1" b="$2"
  [[ "$a" == "$b" || "$a" == "$b"/* || "$b" == "$a"/* ]]
}

canonicalize_existing() {
  local raw="$1"
  if [[ "$raw" != /* ]]; then
    echo "error: path must be absolute: ${raw}" >&2
    return 2
  fi
  if [[ -e "$raw" ]]; then
    readlink -f -- "$raw"
  else
    # Missing path: canonicalize parent + leaf for comparisons.
    local parent leaf
    parent="$(dirname -- "$raw")"
    leaf="$(basename -- "$raw")"
    if [[ -d "$parent" ]]; then
      parent="$(readlink -f -- "$parent")"
      printf '%s/%s\n' "$parent" "$leaf"
    else
      printf '%s\n' "$raw"
    fi
  fi
}

while [[ $# -gt 0 ]]; do
  case "$1" in
    --prefix) PREFIX="$2"; shift 2 ;;
    --bin-dir) BIN_DIR="$2"; BIN_EXPLICIT=1; shift 2 ;;
    --config-dir) CONFIG_DIR="$2"; shift 2 ;;
    --data-dir) DATA_DIR="$2"; shift 2 ;;
    --log-dir) LOG_DIR="$2"; shift 2 ;;
    --purge) PURGE=1; shift ;;
    -h|--help) usage; exit 0 ;;
    *) echo "unknown argument: $1" >&2; usage >&2; exit 2 ;;
  esac
done

if [[ "${BIN_EXPLICIT}" -eq 0 ]]; then
  if [[ -n "${OAR_BIN_DIR:-}" ]]; then
    BIN_DIR="${OAR_BIN_DIR}"
  else
    BIN_DIR="${PREFIX}/bin"
  fi
fi

PREFIX="$(canonicalize_existing "${PREFIX}")"
CONFIG_DIR="$(canonicalize_existing "${CONFIG_DIR}")"
DATA_DIR="$(canonicalize_existing "${DATA_DIR}")"
LOG_DIR="$(canonicalize_existing "${LOG_DIR}")"
BIN_DIR="$(canonicalize_existing "${BIN_DIR}")"

if is_dangerous_path "${PREFIX}"; then
  echo "error: refusing dangerous PREFIX=${PREFIX}" >&2
  exit 2
fi
for other in "${CONFIG_DIR}" "${DATA_DIR}" "${LOG_DIR}"; do
  if paths_overlap "${PREFIX}" "${other}"; then
    echo "error: PREFIX=${PREFIX} overlaps ${other}" >&2
    exit 2
  fi
done

MARKER_PATH="${PREFIX}/${MARKER_NAME}"
WRAPPER="${BIN_DIR}/oar"

if [[ -e "${WRAPPER}" ]]; then
  if grep -qF "${WRAPPER_MARKER}" "${WRAPPER}" 2>/dev/null; then
    rm -f -- "${WRAPPER}"
    echo "removed ${WRAPPER}"
  else
    echo "error: refusing to remove unrelated wrapper at ${WRAPPER}" >&2
    exit 2
  fi
fi

if [[ -e "${PREFIX}" ]]; then
  if [[ ! -f "${MARKER_PATH}" ]]; then
    echo "error: PREFIX=${PREFIX} missing ${MARKER_NAME}; refuse rm -rf" >&2
    exit 2
  fi
  rm -rf -- "${PREFIX}"
  echo "removed ${PREFIX}"
fi

if [[ "${PURGE}" -eq 1 ]]; then
  for dir in "${CONFIG_DIR}" "${DATA_DIR}" "${LOG_DIR}"; do
    if is_dangerous_path "${dir}"; then
      echo "error: refusing dangerous purge target ${dir}" >&2
      exit 2
    fi
    if paths_overlap "${dir}" "${PREFIX}"; then
      echo "error: purge target ${dir} overlaps PREFIX" >&2
      exit 2
    fi
    # Require a dedicated leaf name containing 'oar' to reduce accidents.
    base="$(basename -- "${dir}")"
    if [[ "${base}" != *oar* && "${base}" != *OAR* ]]; then
      echo "error: refuse purge of ${dir} (basename must contain 'oar')" >&2
      exit 2
    fi
    if [[ -e "${dir}" ]]; then
      rm -rf -- "${dir}"
      echo "purged ${dir}"
    fi
  done
else
  echo "preserved ${CONFIG_DIR}, ${DATA_DIR}, ${LOG_DIR} (pass --purge to delete)"
fi
