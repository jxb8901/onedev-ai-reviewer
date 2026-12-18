#!/usr/bin/env bash
# Offline installer for OneDev AI Reviewer (OAR-11).
# No network downloads. Preserves existing external config/data/logs.
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PREFIX="${OAR_PREFIX:-/opt/oar}"
CONFIG_DIR="${OAR_CONFIG_DIR:-/etc/oar}"
DATA_DIR="${OAR_DATA_DIR:-/data/oar}"
LOG_DIR="${OAR_LOG_DIR:-/var/log/oar}"
BIN_DIR=""
BIN_EXPLICIT=0
MARKER_NAME=".oar-owned"
WRAPPER_MARKER="# OAR_OWNED_WRAPPER"

usage() {
  cat <<'EOF'
Usage: install.sh [--prefix DIR] [--config-dir DIR] [--data-dir DIR]
                  [--log-dir DIR] [--bin-dir DIR] [--help]

Install OAR from an extracted offline package (or packaging/ sibling of
source). Does not download anything. Existing files under config/data/log
directories are preserved; only missing example config is created.

PREFIX must be a dedicated directory (ownership marker required before
replacing an existing tree). PREFIX must not overlap config/data/log.
EOF
}

is_dangerous_path() {
  # Reject filesystem roots and other broad targets for rm -rf.
  local p="$1"
  case "$p" in
    /|/usr|/usr/local|/usr/bin|/usr/sbin|/bin|/sbin|/etc|/var|/var/log|/home|/root|/opt|/tmp|/boot|/dev|/proc|/sys|/run|"")
      return 0
      ;;
  esac
  return 1
}

paths_overlap() {
  # True when A equals B, A is under B, or B is under A.
  local a="$1" b="$2"
  [[ "$a" == "$b" || "$a" == "$b"/* || "$b" == "$a"/* ]]
}

canonicalize_dir() {
  # Resolve existing path; for a missing leaf, canonicalize the parent.
  local raw="$1"
  if [[ "$raw" != /* ]]; then
    echo "error: path must be absolute: ${raw}" >&2
    return 2
  fi
  if [[ -e "$raw" ]]; then
    readlink -f -- "$raw"
    return 0
  fi
  local parent leaf
  parent="$(dirname -- "$raw")"
  leaf="$(basename -- "$raw")"
  if [[ ! -d "$parent" ]]; then
    mkdir -p -- "$parent"
  fi
  parent="$(readlink -f -- "$parent")"
  printf '%s/%s\n' "$parent" "$leaf"
}

while [[ $# -gt 0 ]]; do
  case "$1" in
    --prefix) PREFIX="$2"; shift 2 ;;
    --config-dir) CONFIG_DIR="$2"; shift 2 ;;
    --data-dir) DATA_DIR="$2"; shift 2 ;;
    --log-dir) LOG_DIR="$2"; shift 2 ;;
    --bin-dir) BIN_DIR="$2"; BIN_EXPLICIT=1; shift 2 ;;
    -h|--help) usage; exit 0 ;;
    *) echo "unknown argument: $1" >&2; usage >&2; exit 2 ;;
  esac
done

# Derive default bin after prefix flags so --prefix alone relocates the wrapper.
if [[ "${BIN_EXPLICIT}" -eq 0 ]]; then
  if [[ -n "${OAR_BIN_DIR:-}" ]]; then
    BIN_DIR="${OAR_BIN_DIR}"
  else
    BIN_DIR="${PREFIX}/bin"
  fi
fi

if [[ ! -f "${SCRIPT_DIR}/pyproject.toml" || ! -d "${SCRIPT_DIR}/src/oar" ]]; then
  echo "error: package root incomplete (need pyproject.toml and src/oar)" >&2
  exit 2
fi

if ! command -v python3 >/dev/null 2>&1; then
  echo "error: python3 not found on PATH (need Python 3.6.8+)" >&2
  exit 2
fi

# Approved baseline: RHEL 8.10 / CPython 3.6.8 (OAR-29).
PYTHON_OK="$(python3 - <<'PY'
import sys
v = sys.version_info
print("ok" if v >= (3, 6, 8) else "bad")
PY
)"
if [[ "${PYTHON_OK}" != "ok" ]]; then
  echo "error: Python 3.6.8+ required" >&2
  python3 --version >&2 || true
  exit 2
fi

PREFIX="$(canonicalize_dir "${PREFIX}")"
CONFIG_DIR="$(canonicalize_dir "${CONFIG_DIR}")"
DATA_DIR="$(canonicalize_dir "${DATA_DIR}")"
LOG_DIR="$(canonicalize_dir "${LOG_DIR}")"
BIN_DIR="$(canonicalize_dir "${BIN_DIR}")"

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
if paths_overlap "${CONFIG_DIR}" "${DATA_DIR}" \
  || paths_overlap "${CONFIG_DIR}" "${LOG_DIR}" \
  || paths_overlap "${DATA_DIR}" "${LOG_DIR}"; then
  echo "error: config/data/log directories must not overlap" >&2
  exit 2
fi

dir_is_empty() {
  local d="$1"
  shopt -s nullglob dotglob
  local entries=("${d}"/*)
  shopt -u nullglob dotglob
  ((${#entries[@]} == 0))
}

# Classify external dirs before mkdir so nonempty unowned trees are never
# claimed via .oar-owned (which would authorize a later --purge).
# 1 = new, empty, or already OAR-owned → may write marker after install.
# 0 = existing nonempty without marker → preserve, do not grant purge ownership.
external_may_claim() {
  local d="$1"
  if [[ -f "${d}/${MARKER_NAME}" ]]; then
    return 0
  fi
  if [[ ! -e "${d}" ]]; then
    return 0
  fi
  if [[ -d "${d}" ]] && dir_is_empty "${d}"; then
    return 0
  fi
  return 1
}

MARKER_PATH="${PREFIX}/${MARKER_NAME}"
if [[ -e "${PREFIX}" ]]; then
  if [[ ! -d "${PREFIX}" ]]; then
    echo "error: PREFIX=${PREFIX} exists and is not a directory" >&2
    exit 2
  fi
  if [[ ! -f "${MARKER_PATH}" ]]; then
    # Allow empty new prefix; refuse foreign non-empty trees.
    if ! dir_is_empty "${PREFIX}"; then
      echo "error: PREFIX=${PREFIX} exists without ${MARKER_NAME}; refuse overwrite" >&2
      exit 2
    fi
  fi
fi

CLAIM_CONFIG=0
CLAIM_DATA=0
CLAIM_LOG=0
if external_may_claim "${CONFIG_DIR}"; then CLAIM_CONFIG=1; fi
if external_may_claim "${DATA_DIR}"; then CLAIM_DATA=1; fi
if external_may_claim "${LOG_DIR}"; then CLAIM_LOG=1; fi
for pair in \
  "${CLAIM_CONFIG}:${CONFIG_DIR}" \
  "${CLAIM_DATA}:${DATA_DIR}" \
  "${CLAIM_LOG}:${LOG_DIR}"; do
  claim="${pair%%:*}"
  path="${pair#*:}"
  if [[ "${claim}" -eq 0 ]]; then
    echo "preserving unowned nonempty ${path} (no ${MARKER_NAME} / no purge claim)"
  fi
done

write_owned_marker() {
  local path="$1" role="$2"
  {
    echo "oar_owned=1"
    echo "role=${role}"
    echo "installed_by=install.sh"
    if [[ -f "${PREFIX}/VERSION" ]]; then
      echo "package_version=$(tr -d '[:space:]' < "${PREFIX}/VERSION")"
    fi
  } > "${path}"
}

echo "Installing OAR into ${PREFIX}"
mkdir -p "${PREFIX}" "${BIN_DIR}" \
  "${CONFIG_DIR}" \
  "${DATA_DIR}/knowledge" "${DATA_DIR}/profiles" \
  "${DATA_DIR}/reviews" "${DATA_DIR}/cache" \
  "${LOG_DIR}"

# Replace only owned runtime subtrees (marker already validated).
if [[ -f "${MARKER_PATH}" ]]; then
  rm -rf "${PREFIX}/src" "${PREFIX}/samples" "${PREFIX}/docs"
fi

cp -a "${SCRIPT_DIR}/src" "${PREFIX}/"
cp -a "${SCRIPT_DIR}/samples" "${PREFIX}/"
cp -a "${SCRIPT_DIR}/docs" "${PREFIX}/"
cp -a "${SCRIPT_DIR}/pyproject.toml" "${PREFIX}/"
cp -a "${SCRIPT_DIR}/LICENSE" "${PREFIX}/"
cp -a "${SCRIPT_DIR}/README.md" "${PREFIX}/"
cp -a "${SCRIPT_DIR}/CHANGELOG.md" "${PREFIX}/" 2>/dev/null || true
cp -a "${SCRIPT_DIR}/VERSION" "${PREFIX}/"
cp -a "${SCRIPT_DIR}/config.example.json" "${PREFIX}/"
cp -a "${SCRIPT_DIR}/AGENTS.md" "${PREFIX}/" 2>/dev/null || true
cp -a "${SCRIPT_DIR}/PACKAGE_META.txt" "${PREFIX}/" 2>/dev/null || true
cp -a "${SCRIPT_DIR}/install.sh" "${PREFIX}/"
cp -a "${SCRIPT_DIR}/uninstall.sh" "${PREFIX}/"

# PREFIX is always claimed (validated above). External markers only when
# the directory was new, empty, or already OAR-owned before this install.
write_owned_marker "${MARKER_PATH}" "prefix"
if [[ "${CLAIM_CONFIG}" -eq 1 ]]; then
  write_owned_marker "${CONFIG_DIR}/${MARKER_NAME}" "config"
fi
if [[ "${CLAIM_DATA}" -eq 1 ]]; then
  write_owned_marker "${DATA_DIR}/${MARKER_NAME}" "data"
fi
if [[ "${CLAIM_LOG}" -eq 1 ]]; then
  write_owned_marker "${LOG_DIR}/${MARKER_NAME}" "log"
fi

# Example config only when absent — never overwrite operator config.
if [[ ! -e "${CONFIG_DIR}/config.json" ]]; then
  cp -a "${SCRIPT_DIR}/config.example.json" "${CONFIG_DIR}/config.example.json"
  echo "wrote ${CONFIG_DIR}/config.example.json (no config.json yet)"
else
  echo "preserved existing ${CONFIG_DIR}/config.json"
fi

WRAPPER="${BIN_DIR}/oar"
if [[ -e "${WRAPPER}" ]]; then
  if ! grep -qF "${WRAPPER_MARKER}" "${WRAPPER}" 2>/dev/null; then
    echo "error: refusing to overwrite unrelated wrapper at ${WRAPPER}" >&2
    exit 2
  fi
fi

# Safely quote PREFIX for the generated wrapper.
PREFIX_Q="$(printf '%q' "${PREFIX}")"
cat > "${WRAPPER}" <<EOF
#!/usr/bin/env bash
${WRAPPER_MARKER}
# Generated by OAR install.sh — offline wrapper.
set -euo pipefail
export PYTHONPATH=${PREFIX_Q}/src\${PYTHONPATH:+:\${PYTHONPATH}}
exec python3 -m oar "\$@"
EOF
chmod 755 "${WRAPPER}"

echo "Installed wrapper: ${WRAPPER}"
echo "Config dir: ${CONFIG_DIR} (preserved if present)"
echo "Data dir:   ${DATA_DIR}"
echo "Log dir:    ${LOG_DIR}"
echo
echo "Next:"
echo "  ${WRAPPER} --version"
echo "  ${WRAPPER} doctor"
echo "  # Point OAR_CONFIG at ${CONFIG_DIR}/config.json when ready"
echo
echo "Note: live OneDev/gateway contracts remain unverified until internal probes."
