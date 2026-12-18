#!/usr/bin/env python3
"""Build the offline Linux release tarball (OAR-11 / issue #12).

Stdlib only. Packs **git-tracked** files that match an allowlist of path
prefixes, rejects symlinks and non-regular files, writes VERSION /
PACKAGE_META / SHA256, and emits ``dist/oar-<version>-linux.tar.gz``.
Never downloads packages. Untracked working-tree files (including
accidental secrets) are never included.

Usage (from repository root)::

    python3 packaging/build_offline_tarball.py
    python3 packaging/build_offline_tarball.py --version 0.1.0-rc1
"""

from typing import FrozenSet, List, Optional, Set, Tuple

import argparse
import hashlib
import os
import re
import shutil
import stat
import subprocess
import sys
import tarfile
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]

# Relative path prefixes / exact files that may appear in the archive.
# Staging still flattens packaging/*.sh to the archive root.
INCLUDE_PREFIXES: Tuple[str, ...]= (
    "AGENTS.md",
    "CHANGELOG.md",
    "LICENSE",
    "README.md",
    "VERSION",
    "config.example.json",
    "pyproject.toml",
    "docs/",
    "packaging/install.sh",
    "packaging/uninstall.sh",
    "samples/",
    "src/",
)

EXCLUDE_NAME_FRAGMENTS: FrozenSet[str]= frozenset(
    {
        ".git",
        ".github",
        "__pycache__",
        ".env",
        ".envrc",
        "tests",
    }
)


# Operator acceptance versions (#40): .devN, -rcN, or final X.Y.Z.
# CI (`*-ci`) and packaging tests (`*test*`) are not acceptance packages.
_ACCEPTANCE_VERSION_RE = re.compile(
    r"^(?:"
    r"\d+\.\d+\.\d+\.dev\d+"
    r"|\d+\.\d+\.\d+-rc\d+"
    r"|\d+\.\d+\.\d+"
    r")$"
)


def is_designated_acceptance_version(version: str) -> bool:
    """Return True when *version* is an operator acceptance package id."""
    token = (version or "").strip()
    if not token or any(ch.isspace() for ch in token):
        return False
    lowered = token.lower()
    if "test" in lowered or lowered.endswith("-ci") or "-ci-" in lowered:
        return False
    return _ACCEPTANCE_VERSION_RE.match(token) is not None


def acceptance_document_relpath(version: str) -> str:
    """Relative path of the mandatory per-version acceptance document."""
    return "docs/acceptance/{0}.md".format(version)


def _read_file_version() -> str:
    version_path = REPO_ROOT / "VERSION"
    text = version_path.read_text(encoding="utf-8").strip()
    if not text:
        raise SystemExit("{0} is empty".format(version_path))
    if any(ch.isspace() for ch in text):
        raise SystemExit("VERSION must be a single token without spaces")
    return text


def _read_version(override: Optional[str]) -> str:
    if override:
        value = override.strip()
        if not value or any(ch.isspace() for ch in value):
            raise SystemExit("version must be a non-empty token without spaces")
        return value
    return _read_file_version()


def _read_runtime_version() -> str:
    init = REPO_ROOT / "src" / "oar" / "__init__.py"
    for line in init.read_text(encoding="utf-8").splitlines():
        if line.startswith("__version__"):
            # __version__ = "0.1.0.dev1"
            raw = line.split("=", 1)[1].strip().strip("\"'")
            if raw:
                return raw
    raise SystemExit("could not read __version__ from src/oar/__init__.py")


def _assert_acceptance_version_identity(version: str) -> None:
    """Enforce matching runtime / package / document identity (#40)."""
    if not is_designated_acceptance_version(version):
        return
    file_version = _read_file_version()
    runtime_version = _read_runtime_version()
    if version != file_version:
        raise SystemExit(
            "acceptance package version {0!r} must match VERSION file "
            "{1!r}; refuse archive/runtime mismatch".format(
                version, file_version
            )
        )
    if version != runtime_version:
        raise SystemExit(
            "acceptance package version {0!r} must match "
            "src/oar/__init__.__version__ {1!r}".format(
                version, runtime_version
            )
        )
    if not os.environ.get("SOURCE_COMMIT", "").strip():
        raise SystemExit(
            "acceptance package {0} requires SOURCE_COMMIT set to the "
            "clean approved commit SHA".format(version)
        )
    doc_rel = acceptance_document_relpath(version)
    doc_path = REPO_ROOT / doc_rel
    if not doc_path.is_file():
        raise SystemExit(
            "acceptance package {0} requires tracked document {1}".format(
                version, doc_rel
            )
        )
    # Document must name its own version (identity check; no SHA embed).
    doc_text = doc_path.read_text(encoding="utf-8")
    if version not in doc_text.splitlines()[0:40]:
        # Allow YAML/title within the opening section.
        head = "\n".join(doc_text.splitlines()[:80])
        if version not in head:
            raise SystemExit(
                "acceptance document {0} must declare version {1} near "
                "the top".format(doc_rel, version)
            )


def _git_tracked_files() -> List[str]:
    try:
        completed = subprocess.run(
            ["git", "-C", str(REPO_ROOT), "ls-files", "-z"],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            check=True,
            timeout=60,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise SystemExit(
            f"git ls-files failed (RC builds require a git checkout): {exc}"
        ) from exc
    files = [p for p in completed.stdout.decode("utf-8").split("\0") if p]
    if not files:
        raise SystemExit("git ls-files returned no tracked files")
    return files


def _dirty_override_requested() -> bool:
    return os.environ.get("OAR_PACKAGE_ALLOW_DIRTY", "").strip() == "1"


def _assert_dirty_override_allowed(version: str) -> None:
    """Dirty override is test-only; CI/RC must build verified commits.

    ``OAR_PACKAGE_ALLOW_DIRTY=1`` may skip the clean-tree check only when
    the archive version token clearly labels a test build (contains
    ``test``, case-insensitive) and ``SOURCE_COMMIT`` is unset. CI sets
    ``SOURCE_COMMIT`` and uses non-test versions (``*-ci``, ``*-rc*``).
    """
    if "test" not in version.lower():
        raise SystemExit(
            "OAR_PACKAGE_ALLOW_DIRTY=1 is test-only; version token must "
            f"contain 'test' (got {version!r})"
        )
    if os.environ.get("SOURCE_COMMIT", "").strip():
        raise SystemExit(
            "OAR_PACKAGE_ALLOW_DIRTY=1 refused when SOURCE_COMMIT is set; "
            "CI/RC builds must use a clean verified commit"
        )


def _assert_verified_tracked_commit(version: str) -> Tuple[str, bool]:
    """Require HEAD and a clean index/worktree for tracked files.

    Untracked files are ignored here (they are already excluded by
    ``git ls-files``); modified or staged tracked files would make the
    archive differ from the stamped commit, so refuse the build unless a
    clearly labeled test-only dirty override is active.

    Returns ``(head_sha, dirty_override)``.
    """
    try:
        head = subprocess.run(
            ["git", "-C", str(REPO_ROOT), "rev-parse", "HEAD"],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            check=True, universal_newlines=True,
            timeout=30,
        ).stdout.strip()
    except (OSError, subprocess.SubprocessError) as exc:
        raise SystemExit(f"git rev-parse HEAD failed: {exc}") from exc
    if not head:
        raise SystemExit("git rev-parse HEAD returned empty")

    env_commit = os.environ.get("SOURCE_COMMIT", "").strip()
    if env_commit and env_commit != head:
        raise SystemExit(
            f"SOURCE_COMMIT={env_commit} does not match HEAD={head}; "
            "refusing unverified packaging stamp"
        )

    dirty_override = _dirty_override_requested()
    if dirty_override:
        _assert_dirty_override_allowed(version)
        return head, True

    try:
        # -uno: do not list untracked (packaging tests plant untracked
        # secrets to prove exclusion; those must not block the build).
        porcelain = subprocess.run(
            [
                "git",
                "-C",
                str(REPO_ROOT),
                "status",
                "--porcelain",
                "-uno",
                "-z",
            ],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            check=True,
            timeout=60,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise SystemExit(f"git status failed: {exc}") from exc
    dirty = [p for p in porcelain.stdout.decode("utf-8").split("\0") if p]
    # Only fail when a dirty tracked path is allowlisted for the archive.
    offending: List[str]= []
    for entry in dirty:
        # porcelain -z entries look like " M path" or "M  path" (XY + space).
        path = entry[3:] if len(entry) > 3 else entry
        if _is_allowlisted(path) and not _reject_name(path):
            offending.append(entry)
    if offending:
        raise SystemExit(
            "refusing package build: tracked allowlisted files differ "
            "from HEAD (commit first):\n  " + "\n  ".join(offending[:20])
        )
    return head, False


def _is_allowlisted(rel: str) -> bool:
    for prefix in INCLUDE_PREFIXES:
        if prefix.endswith("/"):
            if rel == prefix[:-1] or rel.startswith(prefix):
                return True
        elif rel == prefix:
            return True
    return False


def _reject_name(rel: str) -> bool:
    parts = Path(rel).parts
    if any(part in EXCLUDE_NAME_FRAGMENTS for part in parts):
        return True
    name = Path(rel).name
    if name.endswith((".pyc", ".pyo", ".so", ".dylib", ".egg")):
        return True
    return False


def _assert_regular_file(path: Path, rel: str) -> None:
    if path.is_symlink() or not path.is_file():
        raise SystemExit(
            f"refusing non-regular or symlink path in package: {rel}"
        )
    mode = path.lstat().st_mode
    if not stat.S_ISREG(mode):
        raise SystemExit(f"refusing non-regular file mode for {rel}")


def _selected_tracked_files(version: Optional[str] = None) -> List[str]:
    selected: List[str]= []
    for rel in _git_tracked_files():
        if not _is_allowlisted(rel):
            continue
        if _reject_name(rel):
            continue
        path = REPO_ROOT / rel
        _assert_regular_file(path, rel)
        selected.append(rel)
    required = [
        "src/oar/__init__.py",
        "src/oar/cli.py",
        "src/oar/http.py",
        "src/oar/compat.py",
        "packaging/install.sh",
        "packaging/uninstall.sh",
        "VERSION",
        "LICENSE",
        "docs/install.md",
        "docs/acceptance.md",
        "docs/release-acceptance-policy.md",
    ]
    if version is not None and is_designated_acceptance_version(version):
        required.append(acceptance_document_relpath(version))
    missing = [r for r in required if r not in selected]
    if missing:
        raise SystemExit(
            "allowlisted tracked files missing required entries: "
            + ", ".join(missing)
        )
    return sorted(selected)


def _stage_destination(stage_root: Path, rel: str) -> Path:
    if rel.startswith("packaging/"):
        return stage_root / Path(rel).name
    return stage_root / rel


def _stage_package(
    stage_root: Path,
    version: str,
    source_commit: str,
    *,
    dirty_override: bool = False,
) -> None:
    if stage_root.exists():
        shutil.rmtree(stage_root)
    stage_root.mkdir(parents=True)

    runtime_version = _read_runtime_version()
    acceptance = is_designated_acceptance_version(version)
    for rel in _selected_tracked_files(version):
        source = REPO_ROOT / rel
        destination = _stage_destination(stage_root, rel)
        destination.parent.mkdir(parents=True, exist_ok=True)
        # copyfile does not follow a symlink source into a regular write
        # when we already rejected symlinks via lstat; still use copyfile.
        shutil.copyfile(source, destination, follow_symlinks=False)
        shutil.copymode(source, destination, follow_symlinks=False)

    for script in ("install.sh", "uninstall.sh"):
        path = stage_root / script
        mode = path.stat().st_mode
        path.chmod(mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)

    (stage_root / "VERSION").write_text(version + "\n", encoding="utf-8")
    if dirty_override:
        evidence = "dirty_worktree_test_only"
        dirty_line = "dirty_override=1\n"
    else:
        evidence = "git_tracked_allowlist"
        dirty_line = "dirty_override=0\n"
    if acceptance:
        package_kind = "operator_acceptance"
    elif "test" in version.lower():
        package_kind = "packaging_test"
    else:
        package_kind = "developer_ci"
    provenance = (
        "package_version={0}\n"
        "runtime_version={1}\n"
        "source_commit={2}\n"
        "{3}"
        "evidence={4}\n"
        "package_kind={5}\n"
        "note=live OneDev/gateway contracts unverified\n"
    ).format(
        version,
        runtime_version,
        source_commit,
        dirty_line,
        evidence,
        package_kind,
    )
    if acceptance:
        provenance += "acceptance_document={0}\n".format(
            acceptance_document_relpath(version)
        )
    (stage_root / "PACKAGE_META.txt").write_text(provenance, encoding="utf-8")

    if version != runtime_version:
        if acceptance:
            raise SystemExit(
                "acceptance package refuses VERSION_NOTE mismatch: "
                "archive={0!r} runtime={1!r}".format(version, runtime_version)
            )
        # Non-acceptance stamps (CI/test) may differ from __version__.
        (stage_root / "VERSION_NOTE.txt").write_text(
            "archive_version={0}\n"
            "runtime_oar.__version__={1}\n"
            "note=archive version override; runtime reports __version__\n".format(
                version, runtime_version
            ),
            encoding="utf-8",
        )


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        while True:
            chunk = handle.read(1024 * 1024)
            if not chunk:
                break
            digest.update(chunk)
    return digest.hexdigest()


def _add_to_tar(tar: tarfile.TarFile, path: Path, arcname: str) -> None:
    # Reject symlinks at archive time as a second guard.
    if path.is_symlink():
        raise SystemExit(f"refusing to archive symlink: {arcname}")
    tar.add(path, arcname=arcname, recursive=False, filter=_tar_filter)
    if path.is_dir():
        for child in sorted(path.iterdir(), key=lambda p: p.name):
            _add_to_tar(tar, child, f"{arcname}/{child.name}")


def _tar_filter(tarinfo: tarfile.TarInfo) -> Optional[tarfile.TarInfo]:
    if tarinfo.issym() or tarinfo.islnk():
        raise SystemExit(f"refusing to archive link: {tarinfo.name}")
    if not (tarinfo.isfile() or tarinfo.isdir()):
        raise SystemExit(f"refusing non-regular tar member: {tarinfo.name}")
    return tarinfo


def build(version: str, dist_dir: Path) -> Path:
    dist_dir.mkdir(parents=True, exist_ok=True)
    archive_stem = "oar-{0}-linux".format(version)
    stage_root = dist_dir / archive_stem
    archive_path = dist_dir / "{0}.tar.gz".format(archive_stem)
    _assert_acceptance_version_identity(version)
    source_commit, dirty_override = _assert_verified_tracked_commit(version)
    if dirty_override and is_designated_acceptance_version(version):
        raise SystemExit(
            "acceptance package {0} refuses dirty override".format(version)
        )

    _stage_package(
        stage_root,
        version,
        source_commit,
        dirty_override=dirty_override,
    )

    if archive_path.exists():
        archive_path.unlink()
    with tarfile.open(archive_path, "w:gz") as tar:
        _add_to_tar(tar, stage_root, archive_stem)

    checksum = _sha256_file(archive_path)
    sums_path = dist_dir / f"{archive_stem}.tar.gz.sha256"
    sums_path.write_text(
        f"{checksum}  {archive_path.name}\n", encoding="utf-8"
    )
    return archive_path


def main(argv: Optional[List[str]]= None) -> int:
    parser = argparse.ArgumentParser(
        description="Build the OAR offline Linux tar.gz (git-tracked only)."
    )
    parser.add_argument(
        "--version",
        default=None,
        help="archive version token (default: contents of VERSION)",
    )
    parser.add_argument(
        "--dist-dir",
        type=Path,
        default=REPO_ROOT / "dist",
        help="output directory (default: ./dist)",
    )
    args = parser.parse_args(argv)
    version = _read_version(args.version)
    if "/" in version or "\\" in version or version in (".", ".."):
        print("error: invalid version token", file=sys.stderr)
        return 2
    archive = build(version, args.dist_dir.resolve())
    sums = archive.with_name(archive.name + ".sha256")
    print(f"wrote {archive}")
    print(f"wrote {sums}")
    print(f"sha256 {sums.read_text(encoding='utf-8').split()[0]}")
    print(f"runtime_version {_read_runtime_version()}")
    meta = (args.dist_dir.resolve() / f"oar-{version}-linux" / "PACKAGE_META.txt")
    if meta.is_file():
        for line in meta.read_text(encoding="utf-8").splitlines():
            if line.startswith("source_commit="):
                print(line)
                break
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
