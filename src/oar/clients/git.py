"""Git repository access and merge-base PR diff (OAR-04).

Reads immutable commits by explicit source/target SHA from a local Git
repository (worktree or bare). Diff is always merge-base-to-source — never
checkout HEAD as a stand-in for source (ADR-005, ADR-016).

Safety (AGENTS.md / ADR-007 / ADR-010):
- Never executes reviewed code, hooks, or build specs.
- Invokes only a trusted ``git`` executable with argv lists (no shell).
- Disables external diff drivers and textconv for diff generation.
- Does not check out reviewed SHAs into a working tree for review.

Bare-cache layout is declared for a later phase; this module does not
fetch, mirror, or populate a cache.
"""

from __future__ import annotations

import math
import os
import re
import subprocess
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Any

# Git object id (sha-1 or sha-256 hex). Matches OneDev client convention.
_SHA_RE = re.compile(r"^[0-9a-fA-F]{40}([0-9a-fA-F]{24})?$")
_SHORT_SHA_RE = re.compile(r"^[0-9a-fA-F]{7,39}$")

# Bound diff / blob reads so huge histories cannot exhaust memory.
DEFAULT_MAX_DIFF_BYTES = 8 * 1024 * 1024
DEFAULT_MAX_BLOB_BYTES = 2 * 1024 * 1024
DEFAULT_TIMEOUT_S = 60.0

# Status letters from ``git diff --name-status -z``.
_CHANGE_STATUS = frozenset({"A", "C", "D", "M", "R", "T", "U", "X", "B"})


@dataclass(frozen=True)
class GitRepoConfig:
    """Trusted local Git access settings (never taken from PR content)."""

    path: Path
    git_executable: str = "git"
    timeout_s: float = DEFAULT_TIMEOUT_S
    max_diff_bytes: int = DEFAULT_MAX_DIFF_BYTES
    max_blob_bytes: int = DEFAULT_MAX_BLOB_BYTES

    def __post_init__(self) -> None:
        if not str(self.path):
            raise ValueError("Git repository path must be non-empty")
        if not self.git_executable or not str(self.git_executable).strip():
            raise ValueError("git_executable must be non-empty")
        if (
            not isinstance(self.timeout_s, (int, float))
            or not math.isfinite(float(self.timeout_s))
            or float(self.timeout_s) <= 0
        ):
            raise ValueError("timeout_s must be a finite positive number")
        for name in ("max_diff_bytes", "max_blob_bytes"):
            value = getattr(self, name)
            if (
                not isinstance(value, int)
                or isinstance(value, bool)
                or value <= 0
            ):
                raise ValueError(f"{name} must be a positive int")


@dataclass(frozen=True)
class BareCacheLayout:
    """Declared local bare-cache directory layout (ADR-016).

    V0.1 prepares the interface only: no clone, fetch, mirror, or eviction.
    Review still requires an already-available repository path.
    """

    root: Path

    def __post_init__(self) -> None:
        if not str(self.root):
            raise ValueError("bare cache root must be non-empty")

    def project_dir(self, project_key: str) -> Path:
        """Return the intended bare repo path for a project key.

        ``project_key`` is a trusted configuration identifier (not raw PR
        text). Path segments are sanitized; traversal is rejected.
        """
        key = _sanitize_project_key(project_key)
        return (self.root / key).resolve()

    def is_bare_repo(self, project_key: str) -> bool:
        """True when the declared path exists and looks like a bare Git repo."""
        path = self.project_dir(project_key)
        return path.is_dir() and (path / "HEAD").is_file() and (
            (path / "objects").is_dir() or (path / "packed-refs").is_file()
        )


@dataclass(frozen=True)
class CommitIdentity:
    """Immutable review identity: explicit source/target plus merge base."""

    source_sha: str
    target_sha: str
    merge_base_sha: str

    def public_dict(self) -> dict[str, Any]:
        """Allowlisted identity diagnostics (SHA lengths only, not full SHAs)."""
        return {
            "source_sha_len": len(self.source_sha),
            "target_sha_len": len(self.target_sha),
            "merge_base_sha_len": len(self.merge_base_sha),
            "source_equals_target": self.source_sha == self.target_sha,
            "merge_base_equals_target": self.merge_base_sha == self.target_sha,
            "merge_base_equals_source": self.merge_base_sha == self.source_sha,
        }


@dataclass(frozen=True)
class FileChange:
    """One path change in a merge-base-to-source diff."""

    status: str
    path: str
    old_path: str | None = None
    score: int | None = None
    binary: bool = False

    def public_dict(self) -> dict[str, Any]:
        return {
            "status": self.status,
            "path": self.path,
            "old_path": self.old_path,
            "score": self.score,
            "binary": self.binary,
        }


@dataclass(frozen=True)
class DiffResult:
    """Merge-base-to-source diff with coverage / truncation diagnostics."""

    identity: CommitIdentity
    changes: tuple[FileChange, ...]
    unified_diff: str
    truncated: bool
    empty: bool
    byte_length: int

    def public_dict(self) -> dict[str, Any]:
        return {
            "identity": self.identity.public_dict(),
            "change_count": len(self.changes),
            "statuses": sorted({c.status for c in self.changes}),
            "binary_change_count": sum(1 for c in self.changes if c.binary),
            "truncated": self.truncated,
            "empty": self.empty,
            "byte_length": self.byte_length,
            # Paths are repo-relative synthetic fixture paths in tests; still
            # omit unified_diff body from public diagnostics by default.
            "paths": [c.path for c in self.changes],
        }


class GitError(Exception):
    """Git adapter failure with diagnostics (ADR-008)."""

    def __init__(
        self,
        message: str,
        *,
        stage: str,
        git_exit_code: int | None = None,
        cause: BaseException | None = None,
        partial_stdout: bytes | None = None,
    ) -> None:
        super().__init__(message)
        self.stage = stage
        self.git_exit_code = git_exit_code
        self.partial_stdout = partial_stdout
        self.__cause__ = cause

    def public_dict(self) -> dict[str, Any]:
        """Allowlisted diagnostics only (no command argv dump of secrets)."""
        return {
            "error": self.__class__.__name__,
            "stage": self.stage,
            "git_exit_code": self.git_exit_code,
            "cause_type": type(self.__cause__).__name__ if self.__cause__ else None,
            "partial_stdout_bytes": (
                len(self.partial_stdout) if self.partial_stdout is not None else None
            ),
        }


def is_full_sha(value: str) -> bool:
    return bool(_SHA_RE.fullmatch(value))


def validate_commit_id(value: str, *, what: str = "commit") -> str:
    """Accept a full or unambiguous short hex object id; reject empty/odd input."""
    if not isinstance(value, str) or not value.strip():
        raise GitError(f"{what} must be a non-empty hex object id", stage="validate_sha")
    text = value.strip()
    if is_full_sha(text) or _SHORT_SHA_RE.fullmatch(text):
        return text.lower()
    raise GitError(
        f"{what} must be a hex Git object id (got length {len(text)})",
        stage="validate_sha",
    )


def validate_repo_relative_path(path: str) -> str:
    """Reject absolute paths, empty segments, and ``..`` traversal."""
    if not isinstance(path, str) or not path.strip():
        raise GitError("path must be a non-empty repository-relative path", stage="validate_path")
    text = path.strip().replace("\\", "/")
    if text.startswith("/") or text.startswith("~"):
        raise GitError("absolute paths are not allowed", stage="validate_path")
    pure = PurePosixPath(text)
    if pure.is_absolute() or ".." in pure.parts or pure.parts == ():
        raise GitError("path traversal or empty path is not allowed", stage="validate_path")
    if any(part == "" or part == "." for part in pure.parts):
        raise GitError("path contains empty or '.' segments", stage="validate_path")
    return pure.as_posix()


def _sanitize_project_key(project_key: str) -> str:
    if not isinstance(project_key, str) or not project_key.strip():
        raise GitError("project_key must be non-empty", stage="bare_cache")
    text = project_key.strip().replace("\\", "/")
    parts = [p for p in text.split("/") if p]
    if not parts or any(p in (".", "..") for p in parts):
        raise GitError("project_key must not contain traversal segments", stage="bare_cache")
    safe: list[str] = []
    for part in parts:
        cleaned = re.sub(r"[^A-Za-z0-9._@+-]+", "_", part)
        if not cleaned or cleaned in (".", ".."):
            raise GitError("project_key segment is empty after sanitization", stage="bare_cache")
        safe.append(cleaned)
    return "/".join(safe)


class GitRepository:
    """Read-only Git adapter over an existing local repository."""

    def __init__(self, config: GitRepoConfig) -> None:
        self._config = config
        self._path = Path(config.path).resolve()
        if not self._path.exists():
            raise GitError(
                f"repository path does not exist: {self._path}",
                stage="open_repo",
            )
        # Confirm Git sees a repository without relying on cwd checkout state.
        try:
            top = self._run(
                ["rev-parse", "--absolute-git-dir"],
                stage="open_repo",
            ).stdout.strip()
        except GitError:
            raise
        if not top:
            raise GitError("git rev-parse returned empty git-dir", stage="open_repo")

    @property
    def path(self) -> Path:
        return self._path

    @property
    def config(self) -> GitRepoConfig:
        return self._config

    def resolve_commit(self, commit_id: str, *, what: str = "commit") -> str:
        """Resolve a commit-ish to a full object name; fail if missing."""
        raw = validate_commit_id(commit_id, what=what)
        try:
            out = self._run(
                ["rev-parse", "--verify", "--quiet", f"{raw}^{{commit}}"],
                stage="resolve_commit",
            )
        except GitError as exc:
            raise GitError(
                f"{what} not found or not a commit: missing object",
                stage="resolve_commit",
                git_exit_code=exc.git_exit_code,
                cause=exc,
            ) from exc
        full = out.stdout.strip().lower()
        if not is_full_sha(full):
            raise GitError(
                f"{what} did not resolve to a full object id",
                stage="resolve_commit",
            )
        return full

    def commit_exists(self, commit_id: str) -> bool:
        try:
            self.resolve_commit(commit_id)
            return True
        except GitError:
            return False

    def merge_base(self, target_sha: str, source_sha: str) -> str:
        """Return the merge-base of target and source (both must exist)."""
        target = self.resolve_commit(target_sha, what="target")
        source = self.resolve_commit(source_sha, what="source")
        try:
            out = self._run(
                ["merge-base", target, source],
                stage="merge_base",
            )
        except GitError as exc:
            raise GitError(
                "merge-base not found (unrelated histories or shallow clone "
                "missing common ancestor)",
                stage="merge_base",
                git_exit_code=exc.git_exit_code,
                cause=exc,
            ) from exc
        base = out.stdout.strip().lower()
        if not is_full_sha(base):
            raise GitError("merge-base did not return a full object id", stage="merge_base")
        return base

    def resolve_identity(self, *, source_sha: str, target_sha: str) -> CommitIdentity:
        """Resolve explicit source/target SHAs and their merge base."""
        source = self.resolve_commit(source_sha, what="source")
        target = self.resolve_commit(target_sha, what="target")
        base = self.merge_base(target, source)
        return CommitIdentity(
            source_sha=source,
            target_sha=target,
            merge_base_sha=base,
        )

    def diff_merge_base_to_source(
        self,
        *,
        source_sha: str,
        target_sha: str,
        rename_detection: bool = True,
    ) -> DiffResult:
        """Compute merge-base-to-source unified diff (never uses HEAD).

        Equivalent to ``git diff --no-ext-diff <merge-base> <source>`` with
        external diff/textconv disabled. Rename detection uses Git built-ins
        only (``-M``), not external tools.
        """
        identity = self.resolve_identity(source_sha=source_sha, target_sha=target_sha)
        name_status = self._name_status(
            identity.merge_base_sha,
            identity.source_sha,
            rename_detection=rename_detection,
        )
        binary_paths = self._binary_paths(
            identity.merge_base_sha,
            identity.source_sha,
        )
        changes = tuple(
            FileChange(
                status=item["status"],
                path=item["path"],
                old_path=item.get("old_path"),
                score=item.get("score"),
                binary=item["path"] in binary_paths
                or (item.get("old_path") in binary_paths if item.get("old_path") else False),
            )
            for item in name_status
        )
        unified, truncated, byte_length = self._unified_diff(
            identity.merge_base_sha,
            identity.source_sha,
            rename_detection=rename_detection,
        )
        return DiffResult(
            identity=identity,
            changes=changes,
            unified_diff=unified,
            truncated=truncated,
            empty=not changes and not unified.strip(),
            byte_length=byte_length,
        )

    def read_blob(self, commit_sha: str, path: str) -> bytes:
        """Read a blob at an exact commit without checking out the tree."""
        commit = self.resolve_commit(commit_sha, what="commit")
        rel = validate_repo_relative_path(path)
        # Reject symlink blobs: ``git cat-file -t`` for a tree entry via
        # ``ls-tree`` so we never follow link targets outside the commit.
        entry = self._ls_tree_entry(commit, rel)
        if entry is None:
            raise GitError(f"path not present at commit: {rel}", stage="read_blob")
        obj_type, _mode, blob_sha = entry
        if obj_type == "commit":
            raise GitError("submodule commits cannot be read as blobs", stage="read_blob")
        if obj_type != "blob":
            raise GitError(
                f"path is not a blob at commit (type={obj_type})",
                stage="read_blob",
            )
        # 120000 = symlink in Git; refuse to follow.
        if _mode == "120000":
            raise GitError("symlink paths are not readable as file content", stage="read_blob")
        try:
            out = self._run(
                ["cat-file", "blob", blob_sha],
                stage="read_blob",
                max_stdout_bytes=self._config.max_blob_bytes,
            )
        except GitError as exc:
            if exc.stage == "stdout_budget":
                raise GitError(
                    "blob exceeds configured max_blob_bytes",
                    stage="read_blob",
                    cause=exc,
                ) from exc
            raise
        return out.stdout_bytes

    def path_exists_at(self, commit_sha: str, path: str) -> bool:
        commit = self.resolve_commit(commit_sha, what="commit")
        rel = validate_repo_relative_path(path)
        return self._ls_tree_entry(commit, rel) is not None

    # --- internals ---------------------------------------------------------

    def _ls_tree_entry(
        self, commit: str, rel_path: str
    ) -> tuple[str, str, str] | None:
        out = self._run(
            ["ls-tree", "-z", commit, "--", rel_path],
            stage="ls_tree",
            check=False,
        )
        if out.returncode != 0 or not out.stdout_bytes:
            return None
        # Format: <mode> <type> <sha>\t<name>\0
        raw = out.stdout_bytes.split(b"\0", 1)[0]
        if not raw:
            return None
        try:
            meta, _name = raw.split(b"\t", 1)
            mode_b, type_b, sha_b = meta.split(b" ", 2)
        except ValueError as exc:
            raise GitError("unexpected ls-tree format", stage="ls_tree", cause=exc) from exc
        return type_b.decode("ascii"), mode_b.decode("ascii"), sha_b.decode("ascii")

    def _name_status(
        self,
        merge_base: str,
        source: str,
        *,
        rename_detection: bool,
    ) -> list[dict[str, Any]]:
        args = [
            "-c",
            "diff.external=",
            "-c",
            "diff.textconv=",
            "diff",
            "--no-ext-diff",
            "--no-textconv",
            "--name-status",
            "-z",
        ]
        if rename_detection:
            args.append("-M")
        else:
            args.append("--no-renames")
        args.extend([merge_base, source])
        out = self._run(args, stage="name_status")
        return _parse_name_status_z(out.stdout_bytes)

    def _binary_paths(self, merge_base: str, source: str) -> set[str]:
        """Detect binary paths via ``git diff --numstat`` (``-`` placeholders)."""
        args = [
            "-c",
            "diff.external=",
            "-c",
            "diff.textconv=",
            "diff",
            "--no-ext-diff",
            "--no-textconv",
            "--numstat",
            "-z",
            "-M",
            merge_base,
            source,
        ]
        out = self._run(args, stage="numstat")
        return _parse_binary_paths_numstat_z(out.stdout_bytes)

    def _unified_diff(
        self,
        merge_base: str,
        source: str,
        *,
        rename_detection: bool,
    ) -> tuple[str, bool, int]:
        args = [
            "-c",
            "diff.external=",
            "-c",
            "diff.textconv=",
            "diff",
            "--no-ext-diff",
            "--no-textconv",
            "--binary",
        ]
        if rename_detection:
            args.append("-M")
        else:
            args.append("--no-renames")
        args.extend([merge_base, source])
        try:
            out = self._run(
                args,
                stage="unified_diff",
                max_stdout_bytes=self._config.max_diff_bytes,
            )
            data = out.stdout_bytes
            truncated = False
        except GitError as exc:
            if exc.stage != "stdout_budget":
                raise
            # Byte budget exhausted: keep the capped prefix and mark truncated
            # so callers treat coverage as incomplete (architecture V0.1).
            data = exc.partial_stdout or b""
            truncated = True
        byte_length = len(data)
        text = data.decode("utf-8", errors="replace")
        return text, truncated, byte_length

    def _run(
        self,
        args: Sequence[str],
        *,
        stage: str,
        check: bool = True,
        max_stdout_bytes: int | None = None,
    ) -> "_GitCommandResult":
        git = self._config.git_executable
        argv = [git, "-c", "core.hooksPath=/dev/null", *args]
        env = _scrubbed_git_env()
        try:
            proc = subprocess.Popen(
                argv,
                cwd=str(self._path),
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                stdin=subprocess.DEVNULL,
                env=env,
            )
        except FileNotFoundError as exc:
            raise GitError(
                "git executable not found",
                stage=stage,
                cause=exc,
            ) from exc
        except OSError as exc:
            raise GitError(
                "failed to start git process",
                stage=stage,
                cause=exc,
            ) from exc

        budget = max_stdout_bytes
        try:
            stdout_chunks: list[bytes] = []
            stdout_size = 0
            truncated_budget = False
            assert proc.stdout is not None
            assert proc.stderr is not None
            while True:
                chunk = proc.stdout.read(65536)
                if not chunk:
                    break
                if budget is not None and stdout_size + len(chunk) > budget:
                    remain = max(0, budget - stdout_size)
                    if remain:
                        stdout_chunks.append(chunk[:remain])
                        stdout_size += remain
                    truncated_budget = True
                    # Drain leftover stdout without retaining it, then kill.
                    while proc.stdout.read(65536):
                        pass
                    break
                stdout_chunks.append(chunk)
                stdout_size += len(chunk)
            stderr_data = proc.stderr.read()
            try:
                returncode = proc.wait(timeout=self._config.timeout_s)
            except subprocess.TimeoutExpired as exc:
                proc.kill()
                proc.wait(timeout=5)
                raise GitError(
                    "git command timed out",
                    stage=stage,
                    cause=exc,
                ) from exc
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.wait(timeout=5)

        stdout_data = b"".join(stdout_chunks)
        if truncated_budget:
            raise GitError(
                "git stdout exceeded configured byte budget",
                stage="stdout_budget",
                git_exit_code=returncode,
                partial_stdout=stdout_data,
            )

        result = _GitCommandResult(
            returncode=returncode,
            stdout_bytes=stdout_data,
            stderr_bytes=stderr_data or b"",
        )
        if check and returncode != 0:
            raise GitError(
                _safe_git_failure_message(stage, returncode, result.stderr_bytes),
                stage=stage,
                git_exit_code=returncode,
            )
        return result


@dataclass(frozen=True)
class _GitCommandResult:
    returncode: int
    stdout_bytes: bytes
    stderr_bytes: bytes

    @property
    def stdout(self) -> str:
        return self.stdout_bytes.decode("utf-8", errors="replace")


def _scrubbed_git_env() -> dict[str, str]:
    """Minimal env for git: keep PATH/lang, drop hook and external-diff vars."""
    keep = ("PATH", "LANG", "LC_ALL", "LC_CTYPE", "SYSTEMROOT", "WINDIR")
    env = {k: v for k, v in os.environ.items() if k in keep}
    # Force no pager / no optional askpass interaction.
    env["GIT_PAGER"] = "cat"
    env["GIT_TERMINAL_PROMPT"] = "0"
    env["GIT_OPTIONAL_LOCKS"] = "0"
    # Explicitly clear variables that could invoke external programs.
    for key in (
        "GIT_EXTERNAL_DIFF",
        "GIT_DIFF_OPTS",
        "GIT_TRACE",
        "GIT_TRACE2",
        "GIT_TRACE2_EVENT",
        "GIT_TRACE2_PERF",
        "GIT_ASKPASS",
        "SSH_ASKPASS",
        "GIT_EDITOR",
        "EDITOR",
        "VISUAL",
        "PAGER",
    ):
        env.pop(key, None)
    return env


def _safe_git_failure_message(stage: str, returncode: int, stderr: bytes) -> str:
    # Do not echo raw stderr into public logs: may contain absolute paths.
    # Keep a short classification only.
    text = stderr.decode("utf-8", errors="replace").lower()
    if "does not exist" in text or "bad object" in text or "unknown revision" in text:
        detail = "missing or unknown object"
    elif "not a valid object name" in text:
        detail = "invalid object name"
    elif "no merge base" in text or "not a valid commit" in text:
        detail = "no merge base"
    elif "shallow" in text:
        detail = "shallow history limitation"
    else:
        detail = "git command failed"
    return f"{detail} (stage={stage}, exit={returncode})"


def _parse_name_status_z(data: bytes) -> list[dict[str, Any]]:
    """Parse ``git diff --name-status -z`` output."""
    if not data:
        return []
    parts = data.split(b"\0")
    # Trailing empty from final NUL.
    if parts and parts[-1] == b"":
        parts.pop()
    results: list[dict[str, Any]] = []
    i = 0
    while i < len(parts):
        status_raw = parts[i].decode("utf-8", errors="replace")
        i += 1
        if not status_raw:
            continue
        status = status_raw[0]
        score: int | None = None
        if len(status_raw) > 1 and status_raw[1:].isdigit():
            score = int(status_raw[1:])
        if status not in _CHANGE_STATUS:
            # Skip unexpected records rather than inventing structure.
            continue
        if status in {"R", "C"}:
            if i + 1 >= len(parts):
                break
            old_path = parts[i].decode("utf-8", errors="replace")
            new_path = parts[i + 1].decode("utf-8", errors="replace")
            i += 2
            results.append(
                {
                    "status": status,
                    "path": new_path,
                    "old_path": old_path,
                    "score": score,
                }
            )
        else:
            if i >= len(parts):
                break
            path = parts[i].decode("utf-8", errors="replace")
            i += 1
            results.append(
                {
                    "status": status,
                    "path": path,
                    "old_path": None,
                    "score": score,
                }
            )
    return results


def _parse_binary_paths_numstat_z(data: bytes) -> set[str]:
    """Parse ``git diff --numstat -z``; binary lines use ``-\\t-\\t``.

    With ``-z``, numstat records are: ``added\\tdeleted\\tpath\\0`` for normal
    files, and for renames Git may emit an extra path field. Binary files use
    ``-`` for added/deleted.
    """
    if not data:
        return set()
    parts = data.split(b"\0")
    if parts and parts[-1] == b"":
        parts.pop()
    binary: set[str] = set()
    i = 0
    while i < len(parts):
        record = parts[i].decode("utf-8", errors="replace")
        i += 1
        if not record:
            continue
        # record is "added\tdeleted\tpath" OR sometimes just "added\tdeleted"
        # with path in the next NUL field when rename is involved.
        fields = record.split("\t")
        if len(fields) >= 3:
            added, deleted, path = fields[0], fields[1], fields[2]
            paths = [path]
            if len(fields) > 3 and fields[3]:
                paths.append(fields[3])
        elif len(fields) == 2 and i < len(parts):
            added, deleted = fields[0], fields[1]
            paths = [parts[i].decode("utf-8", errors="replace")]
            i += 1
            # Rename may supply a second path.
            if i < len(parts) and b"\t" not in parts[i] and parts[i]:
                # Heuristic: next token without tabs is the other path.
                maybe = parts[i].decode("utf-8", errors="replace")
                if maybe and not maybe[0].isdigit() and maybe != "-":
                    # Could be new path for rename; consume carefully.
                    # Standard -z rename numstat: first record has no path,
                    # then old path, then new path — already handled by
                    # reading one path; if another bare path follows, take it.
                    paths.append(maybe)
                    i += 1
        else:
            continue
        if added == "-" and deleted == "-":
            for p in paths:
                if p:
                    binary.add(p)
    return binary


def diff_result_to_summary(result: DiffResult) -> Mapping[str, Any]:
    """Sanitized summary suitable for console/JSON diagnostics."""
    return result.public_dict()
