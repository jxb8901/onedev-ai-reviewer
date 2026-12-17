#!/usr/bin/env python3
"""Build the offline Linux release tarball (OAR-11 / issue #12).

Stdlib only. Copies a curated allowlist into a staging directory, writes
VERSION/SHA256SUMS metadata, and emits ``dist/oar-<version>-linux.tar.gz``.
Never downloads packages or includes ``.git``, tests, CI secrets, or
enterprise data.

Usage (from repository root)::

    python3 packaging/build_offline_tarball.py
    python3 packaging/build_offline_tarball.py --version 0.1.0-rc1
"""

from __future__ import annotations

import argparse
import hashlib
import os
import shutil
import stat
import sys
import tarfile
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]

# Paths included relative to the repository root. Directories are copied
# recursively with exclusions applied.
INCLUDE_PATHS: tuple[str, ...] = (
    "AGENTS.md",
    "CHANGELOG.md",
    "LICENSE",
    "README.md",
    "VERSION",
    "config.example.json",
    "pyproject.toml",
    "docs",
    "packaging/install.sh",
    "packaging/uninstall.sh",
    "samples",
    "src",
)

# Directory / file name fragments never shipped in the public archive.
EXCLUDE_DIR_NAMES: frozenset[str] = frozenset(
    {
        ".git",
        ".github",
        ".venv",
        "__pycache__",
        ".mypy_cache",
        ".pytest_cache",
        ".ruff_cache",
        ".tox",
        "dist",
        "build",
        "*.egg-info",
        "htmlcov",
        "node_modules",
    }
)
EXCLUDE_FILE_SUFFIXES: tuple[str, ...] = (
    ".pyc",
    ".pyo",
    ".so",
    ".dylib",
    ".egg",
)
EXCLUDE_FILE_NAMES: frozenset[str] = frozenset(
    {
        ".DS_Store",
        ".env",
        ".envrc",
        ".gitignore",
        ".gitattributes",
        "Thumbs.db",
    }
)


def _read_version(override: str | None) -> str:
    if override:
        value = override.strip()
        if not value or any(ch.isspace() for ch in value):
            raise SystemExit("version must be a non-empty token without spaces")
        return value
    version_path = REPO_ROOT / "VERSION"
    text = version_path.read_text(encoding="utf-8").strip()
    if not text:
        raise SystemExit(f"{version_path} is empty")
    return text


def _should_exclude(path: Path) -> bool:
    name = path.name
    if name in EXCLUDE_DIR_NAMES or name in EXCLUDE_FILE_NAMES:
        return True
    if name.endswith(".egg-info"):
        return True
    if any(name.endswith(suffix) for suffix in EXCLUDE_FILE_SUFFIXES):
        return True
    return False


def _copy_tree(src: Path, dst: Path) -> None:
    if src.is_file():
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(src, dst)
        return
    for root, dirnames, filenames in os.walk(src):
        root_path = Path(root)
        # Prune excluded directories in-place.
        dirnames[:] = [
            d for d in dirnames if not _should_exclude(root_path / d)
        ]
        rel = root_path.relative_to(src)
        target_dir = dst if rel == Path(".") else dst / rel
        target_dir.mkdir(parents=True, exist_ok=True)
        for filename in filenames:
            source_file = root_path / filename
            if _should_exclude(source_file):
                continue
            shutil.copy2(source_file, target_dir / filename)


def _stage_package(stage_root: Path, version: str) -> None:
    if stage_root.exists():
        shutil.rmtree(stage_root)
    stage_root.mkdir(parents=True)

    for rel in INCLUDE_PATHS:
        source = REPO_ROOT / rel
        if not source.exists():
            raise SystemExit(f"missing required package path: {rel}")
        # Flatten packaging scripts to the archive root for operators.
        if rel.startswith("packaging/"):
            destination = stage_root / Path(rel).name
        else:
            destination = stage_root / rel
        _copy_tree(source, destination)

    # Ensure install scripts are executable in the archive.
    for script in ("install.sh", "uninstall.sh"):
        path = stage_root / script
        mode = path.stat().st_mode
        path.chmod(mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)

    # Stamp the staged VERSION with the archive version (may differ from
    # source VERSION when --version overrides for an RC candidate).
    (stage_root / "VERSION").write_text(version + "\n", encoding="utf-8")

    # Package provenance (synthetic; no enterprise content).
    commit = os.environ.get("SOURCE_COMMIT", "").strip() or "unknown"
    provenance = (
        f"package_version={version}\n"
        f"source_commit={commit}\n"
        "evidence=mock_or_source_tree\n"
        "note=live OneDev/gateway contracts unverified\n"
    )
    (stage_root / "PACKAGE_META.txt").write_text(provenance, encoding="utf-8")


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
    tar.add(path, arcname=arcname, recursive=False)
    if path.is_dir():
        for child in sorted(path.iterdir(), key=lambda p: p.name):
            _add_to_tar(tar, child, f"{arcname}/{child.name}")


def build(version: str, dist_dir: Path) -> Path:
    dist_dir.mkdir(parents=True, exist_ok=True)
    archive_stem = f"oar-{version}-linux"
    stage_root = dist_dir / archive_stem
    archive_path = dist_dir / f"{archive_stem}.tar.gz"

    _stage_package(stage_root, version)

    if archive_path.exists():
        archive_path.unlink()
    with tarfile.open(archive_path, "w:gz") as tar:
        _add_to_tar(tar, stage_root, archive_stem)

    checksum = _sha256_file(archive_path)
    sums_path = dist_dir / f"{archive_stem}.tar.gz.sha256"
    sums_path.write_text(
        f"{checksum}  {archive_path.name}\n", encoding="utf-8"
    )

    # Keep the staged tree for local inspection; CI may delete dist/.
    return archive_path


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Build the OAR offline Linux tar.gz (no network)."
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
    # Refuse path separators in version so the archive stays under dist/.
    if "/" in version or "\\" in version or version in (".", ".."):
        print("error: invalid version token", file=sys.stderr)
        return 2
    archive = build(version, args.dist_dir.resolve())
    sums = archive.with_name(archive.name + ".sha256")
    print(f"wrote {archive}")
    print(f"wrote {sums}")
    print(f"sha256 {sums.read_text(encoding='utf-8').split()[0]}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
