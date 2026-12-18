"""Git repository access and merge-base PR diff (OAR-04).

Reads immutable commits by explicit source/target SHA from a local Git
repository (worktree or bare). Diff is always merge-base-to-source — never
checkout HEAD as a stand-in for source (ADR-005, ADR-016).

Safety (AGENTS.md / ADR-007 / ADR-010):
- Never executes reviewed code, hooks, or build specs.
- Invokes only a trusted ``git`` executable with argv lists (no shell).
- Disables external diff drivers and textconv for diff generation.
- Does not check out reviewed SHAs into a working tree for review.
- Disables replace-objects and lazy network fetch for partial clones.

Trusted repository root/project mapping uses :class:`BareCacheLayout`.
Controlled :meth:`GitRepository.fetch_refs` and bare clone helpers are
explicit; authoritative tip freshness uses :func:`ls_remote_ref` (not
stale local remote-tracking refs alone).
"""


import errno
import fcntl
import math
import os
import re
import selectors
import stat
import subprocess
import time
from oar.compat import dataclass
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Sequence, Set, Tuple

# Git object id (sha-1 or sha-256 hex). Matches OneDev client convention.
_SHA_RE = re.compile(r"^[0-9a-fA-F]{40}([0-9a-fA-F]{24})?$")
_SHORT_SHA_RE = re.compile(r"^[0-9a-fA-F]{7,39}$")

# Bound diff / blob / meta reads so huge histories cannot exhaust memory.
DEFAULT_MAX_DIFF_BYTES = 8 * 1024 * 1024
DEFAULT_MAX_BLOB_BYTES = 2 * 1024 * 1024
DEFAULT_MAX_META_BYTES = 2 * 1024 * 1024
DEFAULT_MAX_STDERR_BYTES = 64 * 1024
DEFAULT_TIMEOUT_S = 60.0
_READ_CHUNK = 65536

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
    max_meta_bytes: int = DEFAULT_MAX_META_BYTES
    max_stderr_bytes: int = DEFAULT_MAX_STDERR_BYTES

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
        for name in (
            "max_diff_bytes",
            "max_blob_bytes",
            "max_meta_bytes",
            "max_stderr_bytes",
        ):
            value = getattr(self, name)
            if (
                not isinstance(value, int)
                or isinstance(value, bool)
                or value <= 0
            ):
                raise ValueError(f"{name} must be a positive int")


@dataclass(frozen=True)
class BareCacheLayout:
    """Trusted local repository root / project mapping (ADR-016).

    Maps a OneDev project path to ``root/<sanitized-key>``. Prefer an
    already-available clone; when missing, callers may ``clone --bare``
    under lock. No checkout, hooks, working-tree modification, or cache
    eviction manager.
    """

    root: Path

    def __post_init__(self) -> None:
        if not str(self.root):
            raise ValueError("bare cache root must be non-empty")

    def project_dir(self, project_key: str) -> Path:
        """Return the intended repo path for a project key.

        ``project_key`` is a trusted configuration identifier (not raw PR
        text). Path segments are sanitized; traversal is rejected.
        """
        key = _sanitize_project_key(project_key)
        return (self.root / key).resolve()

    def is_bare_repo(self, project_key: str) -> bool:
        """True when the declared path exists and looks like a bare Git repo."""
        return path_looks_like_git_repo(self.project_dir(project_key), bare_only=True)

    def is_repo(self, project_key: str) -> bool:
        """True when the mapped path looks like a Git worktree or bare repo."""
        return path_looks_like_git_repo(self.project_dir(project_key), bare_only=False)


def path_looks_like_git_repo(path, bare_only=False):
    # type: (Path, bool) -> bool
    path = Path(path)
    if not path.is_dir():
        return False
    if bare_only:
        return (path / "HEAD").is_file() and (
            (path / "objects").is_dir() or (path / "packed-refs").is_file()
        )
    if (path / ".git").exists():
        return True
    return path_looks_like_git_repo(path, bare_only=True)


def normalize_remote_url(url):
    # type: (str) -> str
    """Normalize a Git remote URL for trusted identity comparison."""
    if not isinstance(url, str) or not url.strip():
        raise GitError("remote URL must be non-empty", stage="remote_url")
    text = url.strip()
    if any(ch.isspace() or ch == "\0" for ch in text) or text.startswith("-"):
        raise GitError("remote URL is invalid", stage="remote_url")
    # Strip credentials if somehow present (comparison / redaction safety).
    if "://" in text:
        scheme, rest = text.split("://", 1)
        if "@" in rest:
            host_part = rest.rsplit("@", 1)[-1]
            text = "{0}://{1}".format(scheme, host_part)
    while text.endswith("/"):
        text = text[:-1]
    if text.endswith(".git"):
        text = text[:-4]
    return text.lower()


def validate_trusted_remote_url(url, *, expected_normalized=None):
    # type: (str, Optional[str]) -> str
    """Validate a clone/fetch URL shape; optionally match an expected remote."""
    normalized = normalize_remote_url(url)
    if "://" not in normalized and not normalized.startswith("/"):
        # Allow bare path / file remotes used in synthetic fixtures.
        if not normalized.startswith("file:"):
            raise GitError(
                "remote URL must be an absolute URL or filesystem path",
                stage="remote_url",
            )
    if expected_normalized is not None:
        exp = normalize_remote_url(expected_normalized)
        if normalized != exp:
            raise GitError(
                "configured remote URL does not match the trusted "
                "OneDev project clone identity",
                stage="remote_identity",
            )
    return normalized


def build_onedev_clone_url(base_url, project_path):
    # type: (str, str) -> str
    """Build a trusted OneDev Git clone URL from base URL + project path.

    Provisional shape: ``{base}/{project_path}`` (no credentials in URL).
    Enterprise clone path remains subject to #13 confirmation.
    """
    if not isinstance(base_url, str) or not base_url.strip():
        raise GitError("OneDev base URL is required for clone", stage="clone_url")
    if not isinstance(project_path, str) or not project_path.strip():
        raise GitError("project path is required for clone URL", stage="clone_url")
    base = base_url.strip().rstrip("/")
    project = project_path.strip().strip("/")
    if (
        any(ch.isspace() or ch == "\0" for ch in base)
        or any(ch.isspace() or ch == "\0" for ch in project)
        or ".." in project.split("/")
        or project.startswith("/")
    ):
        raise GitError("clone URL components are invalid", stage="clone_url")
    if "://" not in base:
        raise GitError("OneDev base URL must include a scheme", stage="clone_url")
    return "{0}/{1}".format(base, project)


def ls_remote_ref(
    url_or_remote,  # type: str
    ref,  # type: str
    *,
    git_executable="git",  # type: str
    timeout_s=DEFAULT_TIMEOUT_S,  # type: float
    cwd=None,  # type: Optional[Path]
    network_env=None,  # type: Optional[Mapping[str, str]]
):
    # type: (...) -> str
    """Resolve the current tip of ``ref`` via ``git ls-remote`` (authoritative).

    Does not trust local remote-tracking refs. Fail closed when the ref is
    missing, ambiguous, or does not resolve to a full object id.
    """
    if (
        not isinstance(url_or_remote, str)
        or not url_or_remote.strip()
        or any(ch.isspace() or ch == "\0" for ch in url_or_remote)
        or url_or_remote.startswith("-")
    ):
        raise GitError("ls-remote URL/remote is invalid", stage="ls_remote")
    if (
        not isinstance(ref, str)
        or not ref.strip()
        or any(ch.isspace() or ch == "\0" for ch in ref)
        or ref.startswith("-")
    ):
        raise GitError("ls-remote ref is invalid", stage="ls_remote")
    ref = ref.strip()
    result = _run_git_process(
        git_executable,
        ["ls-remote", "--refs", url_or_remote.strip(), ref],
        stage="ls_remote",
        timeout_s=timeout_s,
        cwd=cwd,
        network_env=network_env,
    )
    lines = [ln for ln in result.stdout.splitlines() if ln.strip()]
    if not lines:
        raise GitError(
            "ls-remote found no matching ref {0!r}".format(ref),
            stage="ls_remote",
            repo_path=str(cwd) if cwd is not None else None,
        )
    matches = []  # type: List[str]
    for line in lines:
        parts = line.split()
        if len(parts) < 2:
            raise GitError(
                "malformed ls-remote output",
                stage="ls_remote",
                repo_path=str(cwd) if cwd is not None else None,
            )
        sha = parts[0].strip().lower()
        name = parts[1].strip()
        if name == ref:
            matches.append(sha)
    if not matches:
        raise GitError(
            "ls-remote did not return exact ref {0!r}".format(ref),
            stage="ls_remote",
            repo_path=str(cwd) if cwd is not None else None,
        )
    if len(matches) != 1:
        raise GitError(
            "ls-remote returned ambiguous tips for {0!r}".format(ref),
            stage="ls_remote",
            repo_path=str(cwd) if cwd is not None else None,
        )
    sha = matches[0]
    if not is_full_sha(sha):
        raise GitError(
            "ls-remote did not return a full object id",
            stage="ls_remote",
            repo_path=str(cwd) if cwd is not None else None,
        )
    return sha


def clone_bare(
    url,  # type: str
    dest,  # type: Path
    *,
    git_executable="git",  # type: str
    timeout_s=DEFAULT_TIMEOUT_S,  # type: float
    network_env=None,  # type: Optional[Mapping[str, str]]
):
    # type: (...) -> Path
    """Clone ``url`` as a bare repo into ``dest`` under an exclusive lock.

    Reuses ``dest`` when it already looks like a Git repository. Never
    checks out a working tree. Concurrent callers serialize on ``dest.lock``.
    """
    validate_trusted_remote_url(url)
    dest = Path(dest)
    if ".." in Path(dest).parts:
        raise GitError("clone destination must not contain traversal", stage="clone")
    parent = dest.parent
    try:
        parent.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        raise GitError(
            "could not create bare cache parent directory",
            stage="clone",
            cause=exc,
            repo_path=str(dest),
        ) from exc
    lock_path = Path(str(dest) + ".lock")
    with _exclusive_file_lock(lock_path, timeout_s=timeout_s):
        if path_looks_like_git_repo(dest, bare_only=False):
            return dest.resolve()
        if dest.exists():
            raise GitError(
                "clone destination exists but is not a Git repository",
                stage="clone",
                repo_path=str(dest),
            )
        partial = Path(
            "{0}.partial.{1}".format(dest, os.getpid())
        )
        if partial.exists():
            _rm_tree(partial)
        try:
            _run_git_process(
                git_executable,
                ["clone", "--bare", "--", url, str(partial)],
                stage="clone",
                timeout_s=timeout_s,
                cwd=parent,
                network_env=network_env,
            )
            os.rename(str(partial), str(dest))
        except Exception:
            if partial.exists():
                _rm_tree(partial)
            raise
        if not path_looks_like_git_repo(dest, bare_only=True):
            raise GitError(
                "bare clone did not produce a usable repository",
                stage="clone",
                repo_path=str(dest),
            )
        return dest.resolve()


def _rm_tree(path):
    # type: (Path) -> None
    if not path.exists():
        return
    for root, dirs, files in os.walk(str(path), topdown=False):
        for name in files:
            try:
                os.unlink(os.path.join(root, name))
            except OSError:
                pass
        for name in dirs:
            try:
                os.rmdir(os.path.join(root, name))
            except OSError:
                pass
    try:
        os.rmdir(str(path))
    except OSError:
        pass


def _exclusive_file_lock(lock_path, timeout_s):
    # type: (Path, float) -> Any
    """Context manager: exclusive flock with timeout (no blind retries)."""

    class _Lock(object):
        def __enter__(self):
            self._fh = open(str(lock_path), "a+b")
            deadline = time.monotonic() + float(timeout_s)
            while True:
                try:
                    fcntl.flock(self._fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                    return self
                except IOError as exc:
                    if getattr(exc, "errno", None) not in (errno.EACCES, errno.EAGAIN):
                        self._fh.close()
                        raise GitError(
                            "could not lock bare cache path",
                            stage="clone_lock",
                            cause=exc,
                            repo_path=str(lock_path),
                        ) from exc
                    if time.monotonic() >= deadline:
                        self._fh.close()
                        raise GitError(
                            "timed out waiting for bare cache lock",
                            stage="clone_lock",
                            repo_path=str(lock_path),
                        )
                    time.sleep(0.05)

        def __exit__(self, exc_type, exc, tb):
            try:
                fcntl.flock(self._fh.fileno(), fcntl.LOCK_UN)
            finally:
                self._fh.close()

    return _Lock()


def write_askpass_script(directory, *, username, password):
    # type: (Path, str, str) -> Tuple[Path, Dict[str, str]]
    """Write a noninteractive GIT_ASKPASS helper; return path + env overlay.

    Credentials stay in the child environment (never argv or remote URL).
    Caller must delete the script after use.
    """
    directory = Path(directory)
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / "oar-git-askpass.sh"
    script = (
        "#!/bin/sh\n"
        "case \"$1\" in\n"
        "  *[Uu]sername*) printf '%s\\n' \"$OAR_GIT_ASKPASS_USER\" ;;\n"
        "  *) printf '%s\\n' \"$OAR_GIT_ASKPASS_PASSWORD\" ;;\n"
        "esac\n"
    )
    path.write_text(script, encoding="utf-8")
    os.chmod(str(path), stat.S_IRWXU)
    env = {
        "GIT_ASKPASS": str(path),
        "SSH_ASKPASS": str(path),
        "GIT_TERMINAL_PROMPT": "0",
        "OAR_GIT_ASKPASS_USER": username,
        "OAR_GIT_ASKPASS_PASSWORD": password,
    }
    return path, env


def _run_git_process(
    git_executable,  # type: str
    args,  # type: Sequence[str]
    *,
    stage,  # type: str
    timeout_s=DEFAULT_TIMEOUT_S,  # type: float
    cwd=None,  # type: Optional[Path]
    network_env=None,  # type: Optional[Mapping[str, str]]
    check=True,  # type: bool
    max_stdout_bytes=DEFAULT_MAX_META_BYTES,  # type: int
    max_stderr_bytes=DEFAULT_MAX_STDERR_BYTES,  # type: int
):
    # type: (...) -> "_GitCommandResult"
    if not git_executable or not str(git_executable).strip():
        raise GitError("git_executable must be non-empty", stage=stage)
    argv = [str(git_executable), "-c", "core.hooksPath=/dev/null", *list(args)]
    env = _scrubbed_git_env()
    if network_env:
        for key, value in network_env.items():
            if value is not None:
                env[str(key)] = str(value)
    cwd_s = str(cwd) if cwd is not None else None
    try:
        proc = subprocess.Popen(
            argv,
            cwd=cwd_s,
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
            argv=argv,
            repo_path=cwd_s,
        ) from exc
    except OSError as exc:
        raise GitError(
            "failed to start git process",
            stage=stage,
            cause=exc,
            argv=argv,
            repo_path=cwd_s,
        ) from exc
    try:
        (
            stdout_data,
            stderr_data,
            returncode,
            hit_stdout_budget,
            hit_stderr_budget,
            terminated_for_budget,
        ) = _communicate_bounded(
            proc,
            timeout_s=float(timeout_s),
            max_stdout_bytes=max_stdout_bytes,
            max_stderr_bytes=max_stderr_bytes,
        )
    except _ProcessTimeout as exc:
        raise GitError(
            "git command timed out",
            stage=stage,
            cause=exc,
            argv=argv,
            repo_path=cwd_s,
            stderr=exc.stderr,
            partial_stdout=exc.stdout,
        ) from exc
    if hit_stderr_budget or hit_stdout_budget:
        raise GitError(
            "git output exceeded configured byte budget",
            stage="stdout_budget" if hit_stdout_budget else "stderr_budget",
            git_exit_code=returncode,
            argv=argv,
            repo_path=cwd_s,
            stderr=stderr_data,
            partial_stdout=stdout_data,
            terminated_for_budget=terminated_for_budget,
        )
    result = _GitCommandResult(
        returncode=returncode,
        stdout_bytes=stdout_data,
        stderr_bytes=stderr_data,
    )
    if check and returncode != 0:
        raise GitError(
            _classify_git_failure(stage, returncode, stderr_data),
            stage=stage,
            git_exit_code=returncode,
            argv=argv,
            repo_path=cwd_s,
            stderr=stderr_data,
        )
    return result


@dataclass(frozen=True)
class CommitIdentity:
    """Immutable review identity: explicit source/target plus merge base."""

    source_sha: str
    target_sha: str
    merge_base_sha: str

    def public_dict(self) -> Dict[str, Any]:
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
    old_path: Optional[str] = None
    score: Optional[int] = None
    binary: bool = False

    def public_dict(self) -> Dict[str, Any]:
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
    changes: Tuple[FileChange, ...]
    unified_diff: str
    truncated: bool
    empty: bool
    byte_length: int

    def public_dict(self) -> Dict[str, Any]:
        return {
            "identity": self.identity.public_dict(),
            "change_count": len(self.changes),
            "statuses": sorted({c.status for c in self.changes}),
            "binary_change_count": sum(1 for c in self.changes if c.binary),
            "truncated": self.truncated,
            "empty": self.empty,
            "byte_length": self.byte_length,
            "paths": [c.path for c in self.changes],
        }


class GitError(Exception):
    """Git adapter failure with diagnostics (ADR-008)."""

    def __init__(
        self,
        message: str,
        *,
        stage: str,
        git_exit_code: Optional[int] = None,
        cause: Optional[BaseException] = None,
        partial_stdout: Optional[bytes] = None,
        argv: Optional[Sequence[str]] = None,
        repo_path: Optional[str] = None,
        stderr: Optional[bytes] = None,
        terminated_for_budget: bool = False,
    ) -> None:
        super().__init__(message)
        self.stage = stage
        self.git_exit_code = git_exit_code
        self.partial_stdout = partial_stdout
        self.argv = list(argv) if argv is not None else None
        self.repo_path = repo_path
        self.stderr = stderr
        self.terminated_for_budget = terminated_for_budget
        self.__cause__ = cause

    def public_dict(self) -> Dict[str, Any]:
        """Allowlisted diagnostics only (no argv, paths, stderr, or secrets)."""
        return {
            "error": self.__class__.__name__,
            "stage": self.stage,
            "git_exit_code": self.git_exit_code,
            "cause_type": type(self.__cause__).__name__ if self.__cause__ else None,
            "partial_stdout_bytes": (
                len(self.partial_stdout) if self.partial_stdout is not None else None
            ),
            "terminated_for_budget": self.terminated_for_budget,
            "stderr_bytes": len(self.stderr) if self.stderr is not None else None,
        }

    def trusted_dict(self) -> Dict[str, Any]:
        """Full local diagnostics for trusted operators (not public fixtures)."""
        return {
            "error": self.__class__.__name__,
            "message": str(self),
            "stage": self.stage,
            "git_exit_code": self.git_exit_code,
            "cause_type": type(self.__cause__).__name__ if self.__cause__ else None,
            "cause": repr(self.__cause__) if self.__cause__ is not None else None,
            "argv": self.argv,
            "repo_path": self.repo_path,
            "stderr": (
                self.stderr.decode("utf-8", errors="replace")
                if self.stderr is not None
                else None
            ),
            "partial_stdout_bytes": (
                len(self.partial_stdout) if self.partial_stdout is not None else None
            ),
            "terminated_for_budget": self.terminated_for_budget,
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
    """Reject absolute / traversal / empty paths without rewriting the string.

    Preserves whitespace and backslashes exactly as supplied. Malformed
    inputs fail closed rather than being normalized.
    """
    if not isinstance(path, str) or path == "":
        raise GitError(
            "path must be a non-empty repository-relative path",
            stage="validate_path",
        )
    if "\0" in path:
        raise GitError("path must not contain NUL", stage="validate_path")
    if path.startswith("/") or path.startswith("~"):
        raise GitError("absolute paths are not allowed", stage="validate_path")
    # Windows drive paths (not rewritten).
    if len(path) >= 2 and path[1] == ":" and path[0].isalpha():
        raise GitError("absolute paths are not allowed", stage="validate_path")
    # Traversal / empty / '.' checks consider `/` and `\` without rewriting.
    for sep in ("/", "\\"):
        if sep == "\\" and sep not in path:
            continue
        parts = path.split(sep)
        if any(part == "" for part in parts):
            raise GitError("path contains empty segments", stage="validate_path")
        if any(part == ".." for part in parts):
            raise GitError("path traversal is not allowed", stage="validate_path")
        if any(part == "." for part in parts):
            raise GitError("path contains '.' segments", stage="validate_path")
    return path


def _sanitize_project_key(project_key: str) -> str:
    if not isinstance(project_key, str) or not project_key.strip():
        raise GitError("project_key must be non-empty", stage="bare_cache")
    text = project_key.strip().replace("\\", "/")
    parts = [p for p in text.split("/") if p]
    if not parts or any(p in (".", "..") for p in parts):
        raise GitError("project_key must not contain traversal segments", stage="bare_cache")
    safe: List[str] = []
    for part in parts:
        cleaned = re.sub(r"[^A-Za-z0-9._@+-]+", "_", part)
        if not cleaned or cleaned in (".", ".."):
            raise GitError("project_key segment is empty after sanitization", stage="bare_cache")
        safe.append(cleaned)
    return "/".join(safe)


def _rename_arg(rename_detection: bool) -> str:
    return "-M" if rename_detection else "--no-renames"


class GitRepository:
    """Read-only Git adapter over an existing local repository."""

    def __init__(self, config: GitRepoConfig) -> None:
        self._config = config
        self._path = Path(config.path).resolve()
        if not self._path.exists():
            raise GitError(
                f"repository path does not exist: {self._path}",
                stage="open_repo",
                repo_path=str(self._path),
            )
        top = self._run(
            ["rev-parse", "--absolute-git-dir"],
            stage="open_repo",
        ).stdout.strip()
        if not top:
            raise GitError(
                "git rev-parse returned empty git-dir",
                stage="open_repo",
                repo_path=str(self._path),
            )
        self._reject_unsupported_repo()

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
                argv=exc.argv,
                repo_path=exc.repo_path,
                stderr=exc.stderr,
            ) from exc
        full = out.stdout.strip().lower()
        if not is_full_sha(full):
            raise GitError(
                f"{what} did not resolve to a full object id",
                stage="resolve_commit",
                repo_path=str(self._path),
            )
        return full

    def commit_exists(self, commit_id: str) -> bool:
        try:
            self.resolve_commit(commit_id)
            return True
        except GitError:
            return False

    def resolve_ref(self, ref: str, *, what: str = "ref") -> str:
        """Resolve a local ref name to a full commit id; fail if missing.

        ``ref`` must be a non-empty Git ref-ish without whitespace or NUL.
        Used for current branch tips (e.g. ``refs/heads/main`` or
        ``refs/remotes/origin/main``), never for untrusted PR text as a
        shell argument beyond argv.
        """
        if (
            not isinstance(ref, str)
            or not ref.strip()
            or any(ch.isspace() or ch == "\0" for ch in ref)
            or ref.startswith("-")
        ):
            raise GitError(
                "{0} is not a valid ref name".format(what),
                stage="resolve_ref",
                repo_path=str(self._path),
            )
        try:
            out = self._run(
                ["rev-parse", "--verify", "--quiet", "{0}^{{commit}}".format(ref)],
                stage="resolve_ref",
            )
        except GitError as exc:
            raise GitError(
                "{0} not found: {1}".format(what, ref),
                stage="resolve_ref",
                git_exit_code=exc.git_exit_code,
                cause=exc,
                argv=exc.argv,
                repo_path=exc.repo_path,
                stderr=exc.stderr,
            ) from exc
        full = out.stdout.strip().lower()
        if not is_full_sha(full):
            raise GitError(
                "{0} did not resolve to a full object id".format(what),
                stage="resolve_ref",
                repo_path=str(self._path),
            )
        return full

    def resolve_branch_tip(
        self,
        branch: str,
        *,
        remote: str = "origin",
    ):
        # type: (str, str) -> str
        """Resolve the current tip of ``branch`` from local heads or remotes.

        Prefers ``refs/remotes/<remote>/<branch>``, then ``refs/heads/<branch>``.
        Fail closed when neither ref exists — callers must fetch explicitly
        when policy allows.
        """
        if (
            not isinstance(branch, str)
            or not branch.strip()
            or any(ch.isspace() or ch == "\0" for ch in branch)
            or ".." in branch
            or branch.startswith("-")
            or branch.startswith("/")
        ):
            raise GitError(
                "branch name is invalid",
                stage="resolve_branch_tip",
                repo_path=str(self._path),
            )
        if (
            not isinstance(remote, str)
            or not remote.strip()
            or any(ch.isspace() or ch == "\0" for ch in remote)
            or remote.startswith("-")
        ):
            raise GitError(
                "remote name is invalid",
                stage="resolve_branch_tip",
                repo_path=str(self._path),
            )
        candidates = (
            "refs/remotes/{0}/{1}".format(remote, branch),
            "refs/heads/{0}".format(branch),
        )
        last_exc = None  # type: Optional[GitError]
        for ref in candidates:
            try:
                return self.resolve_ref(ref, what="branch tip")
            except GitError as exc:
                last_exc = exc
                continue
        raise GitError(
            "current tip for branch {0!r} not found locally "
            "(tried remotes/{1} and heads); fetch or provide objects".format(
                branch, remote
            ),
            stage="resolve_branch_tip",
            cause=last_exc,
            repo_path=str(self._path),
        )

    def remote_url(self, remote="origin"):
        # type: (str) -> str
        """Return the configured URL for ``remote`` (fail if missing)."""
        if (
            not isinstance(remote, str)
            or not remote.strip()
            or any(ch.isspace() or ch == "\0" for ch in remote)
            or remote.startswith("-")
        ):
            raise GitError(
                "remote name is invalid",
                stage="remote_url",
                repo_path=str(self._path),
            )
        out = self._run(
            ["remote", "get-url", remote.strip()],
            stage="remote_url",
        )
        url = out.stdout.strip()
        if not url:
            raise GitError(
                "remote {0!r} has an empty URL".format(remote),
                stage="remote_url",
                repo_path=str(self._path),
            )
        return url

    def ensure_remote_url(
        self,
        remote,  # type: str
        expected_url,  # type: str
        *,
        create=True,  # type: bool
    ):
        # type: (...) -> str
        """Ensure ``remote`` exists and matches the trusted clone URL."""
        expected = validate_trusted_remote_url(expected_url)
        if (
            not isinstance(remote, str)
            or not remote.strip()
            or any(ch.isspace() or ch == "\0" for ch in remote)
            or remote.startswith("-")
        ):
            raise GitError(
                "remote name is invalid",
                stage="remote_identity",
                repo_path=str(self._path),
            )
        remote = remote.strip()
        listed = self._run(
            ["remote"],
            stage="remote_identity",
            check=False,
        )
        names = {
            line.strip()
            for line in listed.stdout.splitlines()
            if line.strip()
        }
        if remote not in names:
            if not create:
                raise GitError(
                    "remote {0!r} is not configured".format(remote),
                    stage="remote_identity",
                    repo_path=str(self._path),
                )
            self._run(
                ["remote", "add", remote, expected_url],
                stage="remote_identity",
            )
        else:
            current = self.remote_url(remote)
            validate_trusted_remote_url(current, expected_normalized=expected)
        return expected

    def ls_remote(
        self,
        ref,  # type: str
        *,
        remote="origin",  # type: str
        url=None,  # type: Optional[str]
        network_env=None,  # type: Optional[Mapping[str, str]]
    ):
        # type: (...) -> str
        """Authoritative tip for ``ref`` via ls-remote (not local tracking)."""
        target = url if url is not None else remote
        return ls_remote_ref(
            target,
            ref,
            git_executable=self._config.git_executable,
            timeout_s=float(self._config.timeout_s),
            cwd=self._path,
            network_env=network_env,
        )

    def fetch_refs(
        self,
        remote="origin",  # type: str
        refspecs=(),  # type: Sequence[str]
        network_env=None,  # type: Optional[Mapping[str, str]]
    ):
        # type: (...) -> None
        """Controlled fetch of explicit refspecs. Never checks out.

        ``git fetch --no-tags`` with argv-only remote/refspecs. Disabled
        hooks; no working-tree updates. Callers must set allow_fetch in
        trusted config (or CLI) before invoking.
        """
        if (
            not isinstance(remote, str)
            or not remote.strip()
            or any(ch.isspace() or ch == "\0" for ch in remote)
            or remote.startswith("-")
        ):
            raise GitError(
                "remote name is invalid",
                stage="fetch",
                repo_path=str(self._path),
            )
        specs = list(refspecs) if refspecs else []
        for spec in specs:
            if (
                not isinstance(spec, str)
                or not spec.strip()
                or any(ch.isspace() or ch == "\0" for ch in spec)
                or spec.startswith("-")
            ):
                raise GitError(
                    "fetch refspec is invalid",
                    stage="fetch",
                    repo_path=str(self._path),
                )
        argv = ["fetch", "--no-tags", remote]
        if specs:
            argv.extend(specs)
        else:
            # Default: update remote-tracking branches only (no PR checkout).
            argv.append("+refs/heads/*:refs/remotes/{0}/*".format(remote))
        self._run(argv, stage="fetch", network_env=network_env)

    def merge_base(self, target_sha: str, source_sha: str) -> str:
        """Return the unique merge-base of target and source.

        Multiple merge bases fail closed (ambiguous review identity).
        """
        target = self.resolve_commit(target_sha, what="target")
        source = self.resolve_commit(source_sha, what="source")
        try:
            out = self._run(
                ["merge-base", "--all", target, source],
                stage="merge_base",
            )
        except GitError as exc:
            raise GitError(
                "merge-base not found (unrelated histories, shallow clone "
                "missing common ancestor, or unsupported repository)",
                stage="merge_base",
                git_exit_code=exc.git_exit_code,
                cause=exc,
                argv=exc.argv,
                repo_path=exc.repo_path,
                stderr=exc.stderr,
            ) from exc
        bases = [line.strip().lower() for line in out.stdout.splitlines() if line.strip()]
        if not bases:
            raise GitError(
                "merge-base returned no commits",
                stage="merge_base",
                repo_path=str(self._path),
            )
        if len(bases) > 1:
            raise GitError(
                f"multiple merge bases ({len(bases)}); refusing ambiguous "
                "review identity",
                stage="merge_base",
                repo_path=str(self._path),
            )
        base = bases[0]
        if not is_full_sha(base):
            raise GitError(
                "merge-base did not return a full object id",
                stage="merge_base",
                repo_path=str(self._path),
            )
        return base

    def resolve_identity(self, *, source_sha: str, target_sha: str) -> CommitIdentity:
        """Resolve explicit source/target SHAs and their unique merge base."""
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
        """Compute merge-base-to-source unified diff (never uses HEAD)."""
        identity = self.resolve_identity(source_sha=source_sha, target_sha=target_sha)
        name_status = self._name_status(
            identity.merge_base_sha,
            identity.source_sha,
            rename_detection=rename_detection,
        )
        binary_paths = self._binary_paths(
            identity.merge_base_sha,
            identity.source_sha,
            rename_detection=rename_detection,
        )
        changes = tuple(
            FileChange(
                status=item["status"],
                path=item["path"],
                old_path=item.get("old_path"),
                score=item.get("score"),
                binary=item["path"] in binary_paths
                or (
                    item.get("old_path") in binary_paths
                    if item.get("old_path")
                    else False
                ),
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
        entry = self._ls_tree_entry(commit, rel)
        if entry is None:
            raise GitError(
                f"path not present at commit: {rel}",
                stage="read_blob",
                repo_path=str(self._path),
            )
        obj_type, mode, blob_sha = entry
        if obj_type == "commit":
            raise GitError(
                "submodule commits cannot be read as blobs",
                stage="read_blob",
                repo_path=str(self._path),
            )
        if obj_type != "blob":
            raise GitError(
                f"path is not a blob at commit (type={obj_type})",
                stage="read_blob",
                repo_path=str(self._path),
            )
        if mode == "120000":
            raise GitError(
                "symlink paths are not readable as file content",
                stage="read_blob",
                repo_path=str(self._path),
            )
        try:
            out = self._run(
                ["cat-file", "blob", blob_sha],
                stage="read_blob",
                max_stdout_bytes=self._config.max_blob_bytes,
            )
        except GitError as exc:
            if exc.stage == "stdout_budget" and exc.terminated_for_budget:
                raise GitError(
                    "blob exceeds configured max_blob_bytes",
                    stage="read_blob",
                    cause=exc,
                    argv=exc.argv,
                    repo_path=exc.repo_path,
                    stderr=exc.stderr,
                    terminated_for_budget=True,
                ) from exc
            raise
        return out.stdout_bytes

    def path_exists_at(self, commit_sha: str, path: str) -> bool:
        commit = self.resolve_commit(commit_sha, what="commit")
        rel = validate_repo_relative_path(path)
        return self._ls_tree_entry(commit, rel) is not None

    # --- internals ---------------------------------------------------------

    def _reject_unsupported_repo(self) -> None:
        """Fail closed on partial/promisor clones (lazy network fetch)."""
        promisor = self._run(
            ["config", "--get-regexp", r"^remote\..+\.promisor$"],
            stage="open_repo",
            check=False,
            max_stdout_bytes=self._config.max_meta_bytes,
        )
        if promisor.returncode == 0 and promisor.stdout.strip():
            raise GitError(
                "partial/promisor clones are not supported (lazy fetch disabled)",
                stage="open_repo",
                repo_path=str(self._path),
            )
        partial = self._run(
            ["config", "--get", "extensions.partialClone"],
            stage="open_repo",
            check=False,
            max_stdout_bytes=self._config.max_meta_bytes,
        )
        if partial.returncode == 0 and partial.stdout.strip():
            raise GitError(
                "partial clone extensions are not supported",
                stage="open_repo",
                repo_path=str(self._path),
            )

    def _ls_tree_entry(
        self, commit: str, rel_path: str
    ) -> Optional[Tuple[str, str, str]]:
        # Literal pathspec so glob/magic characters cannot widen the match.
        pathspec = f":(literal){rel_path}"
        out = self._run(
            ["ls-tree", "-z", commit, "--", pathspec],
            stage="ls_tree",
            check=False,
            max_stdout_bytes=self._config.max_meta_bytes,
        )
        if out.returncode != 0:
            raise GitError(
                "ls-tree failed",
                stage="ls_tree",
                git_exit_code=out.returncode,
                argv=None,
                repo_path=str(self._path),
                stderr=out.stderr_bytes,
            )
        if not out.stdout_bytes:
            return None
        raw = out.stdout_bytes.split(b"\0", 1)[0]
        if not raw:
            return None
        try:
            meta, name_b = raw.split(b"\t", 1)
            mode_b, type_b, sha_b = meta.split(b" ", 2)
        except ValueError as exc:
            raise GitError(
                "unexpected ls-tree format",
                stage="ls_tree",
                cause=exc,
                repo_path=str(self._path),
            ) from exc
        name = name_b.decode("utf-8", errors="surrogateescape")
        if name != rel_path:
            raise GitError(
                "ls-tree returned a path that does not exactly match the request",
                stage="ls_tree",
                repo_path=str(self._path),
            )
        return (
            type_b.decode("ascii"),
            mode_b.decode("ascii"),
            sha_b.decode("ascii"),
        )

    def _name_status(
        self,
        merge_base: str,
        source: str,
        *,
        rename_detection: bool,
    ) -> List[Dict[str, Any]]:
        args = self._diff_command(
            [
                "--name-status",
                "-z",
                _rename_arg(rename_detection),
                merge_base,
                source,
            ]
        )
        out = self._run(
            args,
            stage="name_status",
            max_stdout_bytes=self._config.max_meta_bytes,
        )
        return _parse_name_status_z(out.stdout_bytes)

    def _binary_paths(
        self,
        merge_base: str,
        source: str,
        *,
        rename_detection: bool,
    ) -> Set[str]:
        """Detect binary paths via ``git diff --numstat`` (``-`` placeholders)."""
        args = self._diff_command(
            [
                "--numstat",
                "-z",
                _rename_arg(rename_detection),
                merge_base,
                source,
            ]
        )
        out = self._run(
            args,
            stage="numstat",
            max_stdout_bytes=self._config.max_meta_bytes,
        )
        return _parse_binary_paths_numstat_z(out.stdout_bytes)

    def _unified_diff(
        self,
        merge_base: str,
        source: str,
        *,
        rename_detection: bool,
    ) -> Tuple[str, bool, int]:
        args = self._diff_command(
            [
                "--binary",
                _rename_arg(rename_detection),
                merge_base,
                source,
            ]
        )
        try:
            out = self._run(
                args,
                stage="unified_diff",
                max_stdout_bytes=self._config.max_diff_bytes,
            )
        except GitError as exc:
            # Truncation is incomplete coverage only when we intentionally
            # stopped a still-running producer, or the process exited 0 after
            # writing more than the budget. Already-exited nonzero failures
            # never become a "successful" truncated diff.
            if (
                exc.stage == "stdout_budget"
                and exc.partial_stdout is not None
                and (
                    exc.terminated_for_budget
                    or exc.git_exit_code == 0
                )
            ):
                data = exc.partial_stdout
                text = data.decode("utf-8", errors="replace")
                return text, True, len(data)
            raise
        data = out.stdout_bytes
        return data.decode("utf-8", errors="replace"), False, len(data)

    def _diff_command(self, tail: Sequence[str]) -> List[str]:
        return [
            "-c",
            "diff.external=",
            "-c",
            "diff.textconv=",
            "-c",
            "diff.ignoreSubmodules=none",
            "-c",
            "diff.submodule=diff",
            "-c",
            "core.quotepath=false",
            "diff",
            "--no-ext-diff",
            "--no-textconv",
            *tail,
        ]

    def _run(
        self,
        args: Sequence[str],
        *,
        stage: str,
        check: bool = True,
        max_stdout_bytes: Optional[int] = None,
        network_env: Optional[Mapping[str, str]] = None,
    ) -> "_GitCommandResult":
        git = self._config.git_executable
        argv = [git, "-c", "core.hooksPath=/dev/null", *args]
        env = _scrubbed_git_env()
        if network_env:
            for key, value in network_env.items():
                if value is not None:
                    env[str(key)] = str(value)
        repo_path = str(self._path)
        try:
            proc = subprocess.Popen(
                argv,
                cwd=repo_path,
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
                argv=argv,
                repo_path=repo_path,
            ) from exc
        except OSError as exc:
            raise GitError(
                "failed to start git process",
                stage=stage,
                cause=exc,
                argv=argv,
                repo_path=repo_path,
            ) from exc

        try:
            (
                stdout_data,
                stderr_data,
                returncode,
                hit_stdout_budget,
                hit_stderr_budget,
                terminated_for_budget,
            ) = _communicate_bounded(
                proc,
                timeout_s=float(self._config.timeout_s),
                max_stdout_bytes=max_stdout_bytes,
                max_stderr_bytes=self._config.max_stderr_bytes,
            )
        except _ProcessTimeout as exc:
            raise GitError(
                "git command timed out",
                stage=stage,
                cause=exc,
                argv=argv,
                repo_path=repo_path,
                stderr=exc.stderr,
                partial_stdout=exc.stdout,
            ) from exc

        if hit_stderr_budget:
            raise GitError(
                "git stderr exceeded configured byte budget",
                stage="stderr_budget",
                git_exit_code=returncode,
                argv=argv,
                repo_path=repo_path,
                stderr=stderr_data,
                partial_stdout=stdout_data,
                terminated_for_budget=terminated_for_budget,
            )

        if hit_stdout_budget:
            raise GitError(
                "git stdout exceeded configured byte budget",
                stage="stdout_budget",
                git_exit_code=returncode,
                argv=argv,
                repo_path=repo_path,
                stderr=stderr_data,
                partial_stdout=stdout_data,
                terminated_for_budget=terminated_for_budget,
            )

        result = _GitCommandResult(
            returncode=returncode,
            stdout_bytes=stdout_data,
            stderr_bytes=stderr_data,
        )
        if check and returncode != 0:
            raise GitError(
                _classify_git_failure(stage, returncode, result.stderr_bytes),
                stage=stage,
                git_exit_code=returncode,
                argv=argv,
                repo_path=repo_path,
                stderr=result.stderr_bytes,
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


class _ProcessTimeout(Exception):
    def __init__(self, stdout: bytes, stderr: bytes) -> None:
        super().__init__("process timed out")
        self.stdout = stdout
        self.stderr = stderr


def _close_pipes(proc: subprocess.Popen) -> None:
    for stream in (proc.stdout, proc.stderr, proc.stdin):
        if stream is not None:
            try:
                stream.close()
            except OSError:
                pass


def _terminate_and_reap(proc: subprocess.Popen) -> int:
    if proc.poll() is None:
        try:
            proc.terminate()
            proc.wait(timeout=1)
        except subprocess.TimeoutExpired:
            proc.kill()
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                pass
    _close_pipes(proc)
    code = proc.poll()
    return code if code is not None else -1


def _budget_stop(
    proc: subprocess.Popen,
) -> Tuple[int, bool]:
    """Stop reading on budget overflow.

    Returns ``(returncode, terminated_for_budget)``. Only True when we
    terminate a still-running process; an already-exited child is not
    treated as an intentional budget kill.
    """
    already = proc.poll()
    if already is not None:
        _close_pipes(proc)
        return already, False
    return _terminate_and_reap(proc), True


def _communicate_bounded(
    proc: subprocess.Popen,
    *,
    timeout_s: float,
    max_stdout_bytes: Optional[int],
    max_stderr_bytes: int,
) -> Tuple[bytes, bytes, int, bool, bool, bool]:
    """Read stdout/stderr concurrently under a whole-command deadline.

    Uses nonblocking ``os.read`` on the pipe FDs so a short prefix followed
    by a stall cannot block inside ``BufferedReader.read``. On budget
    overflow or timeout: terminate/reap only if still running (no indefinite
    drain). Returns prefixes plus budget flags and whether we intentionally
    terminated for budget.
    """
    assert proc.stdout is not None and proc.stderr is not None
    stdout_fd = proc.stdout.fileno()
    stderr_fd = proc.stderr.fileno()
    os.set_blocking(stdout_fd, False)
    os.set_blocking(stderr_fd, False)

    deadline = time.monotonic() + timeout_s
    stdout_chunks: List[bytes] = []
    stderr_chunks: List[bytes] = []
    stdout_size = 0
    stderr_size = 0
    hit_stdout_budget = False
    hit_stderr_budget = False
    terminated_for_budget = False
    stdout_open = True
    stderr_open = True

    selector = selectors.DefaultSelector()
    selector.register(stdout_fd, selectors.EVENT_READ, "stdout")
    selector.register(stderr_fd, selectors.EVENT_READ, "stderr")

    try:
        while stdout_open or stderr_open:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                stdout_data = b"".join(stdout_chunks)
                stderr_data = b"".join(stderr_chunks)
                _terminate_and_reap(proc)
                raise _ProcessTimeout(stdout_data, stderr_data)
            events = selector.select(timeout=remaining)
            if not events:
                continue
            for key, _mask in events:
                fd = key.fileobj
                label = key.data
                assert isinstance(fd, int)
                try:
                    chunk = os.read(fd, _READ_CHUNK)
                except BlockingIOError:
                    continue
                if chunk == b"":
                    selector.unregister(fd)
                    if label == "stdout":
                        stdout_open = False
                    else:
                        stderr_open = False
                    continue
                if label == "stdout":
                    if (
                        max_stdout_bytes is not None
                        and stdout_size + len(chunk) > max_stdout_bytes
                    ):
                        remain = max(0, max_stdout_bytes - stdout_size)
                        if remain:
                            stdout_chunks.append(chunk[:remain])
                            stdout_size += remain
                        hit_stdout_budget = True
                        code, terminated_for_budget = _budget_stop(proc)
                        return (
                            b"".join(stdout_chunks),
                            b"".join(stderr_chunks),
                            code,
                            True,
                            hit_stderr_budget,
                            terminated_for_budget,
                        )
                    stdout_chunks.append(chunk)
                    stdout_size += len(chunk)
                else:
                    if stderr_size + len(chunk) > max_stderr_bytes:
                        remain = max(0, max_stderr_bytes - stderr_size)
                        if remain:
                            stderr_chunks.append(chunk[:remain])
                            stderr_size += remain
                        hit_stderr_budget = True
                        code, terminated_for_budget = _budget_stop(proc)
                        return (
                            b"".join(stdout_chunks),
                            b"".join(stderr_chunks),
                            code,
                            hit_stdout_budget,
                            True,
                            terminated_for_budget,
                        )
                    stderr_chunks.append(chunk)
                    stderr_size += len(chunk)

        # Both pipes EOF — wait for exit under remaining deadline.
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            stdout_data = b"".join(stdout_chunks)
            stderr_data = b"".join(stderr_chunks)
            _terminate_and_reap(proc)
            raise _ProcessTimeout(stdout_data, stderr_data)
        try:
            returncode = proc.wait(timeout=remaining)
        except subprocess.TimeoutExpired as exc:
            stdout_data = b"".join(stdout_chunks)
            stderr_data = b"".join(stderr_chunks)
            _terminate_and_reap(proc)
            raise _ProcessTimeout(stdout_data, stderr_data) from exc
        _close_pipes(proc)
        return (
            b"".join(stdout_chunks),
            b"".join(stderr_chunks),
            returncode,
            False,
            False,
            False,
        )
    finally:
        try:
            selector.close()
        except Exception:
            pass
        if proc.poll() is None:
            _terminate_and_reap(proc)
        else:
            _close_pipes(proc)


def _scrubbed_git_env() -> Dict[str, str]:
    """Minimal env for git: keep PATH/lang, drop hook and external-diff vars."""
    keep = ("PATH", "LANG", "LC_ALL", "LC_CTYPE", "SYSTEMROOT", "WINDIR")
    env = {k: v for k, v in os.environ.items() if k in keep}
    env["GIT_PAGER"] = "cat"
    env["GIT_TERMINAL_PROMPT"] = "0"
    env["GIT_OPTIONAL_LOCKS"] = "0"
    # Immutable object identity: ignore replace refs.
    env["GIT_NO_REPLACE_OBJECTS"] = "1"
    # Never trigger network lazy-fetch for missing objects.
    env["GIT_NO_LAZY_FETCH"] = "1"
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
        "GIT_REPLACE_REF_BASE",
    ):
        env.pop(key, None)
    return env


def _classify_git_failure(stage: str, returncode: int, stderr: bytes) -> str:
    """Short public classification; raw stderr lives on GitError.stderr."""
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


def _require_terminal_nul(data: bytes, *, stage: str) -> None:
    if data and not data.endswith(b"\0"):
        raise GitError(
            f"malformed {stage} output: missing terminal NUL",
            stage=stage,
        )


def _valid_numstat_count(value: str) -> bool:
    return value == "-" or value.isdigit()


def _parse_name_status_z(data: bytes) -> List[Dict[str, Any]]:
    """Parse ``git diff --name-status -z``; fail closed on malformed records."""
    if not data:
        return []
    _require_terminal_nul(data, stage="name_status")
    parts = data.split(b"\0")
    if parts and parts[-1] == b"":
        parts.pop()
    results: List[Dict[str, Any]] = []
    i = 0
    while i < len(parts):
        status_raw = parts[i].decode("utf-8", errors="surrogateescape")
        i += 1
        if not status_raw:
            raise GitError(
                "malformed name-status record: empty status",
                stage="name_status",
            )
        status = status_raw[0]
        score: Optional[int] = None
        if len(status_raw) > 1:
            rest = status_raw[1:]
            if not rest.isdigit():
                raise GitError(
                    "malformed name-status record: invalid score",
                    stage="name_status",
                )
            score = int(rest)
        if status not in _CHANGE_STATUS:
            raise GitError(
                f"malformed name-status record: unknown status {status!r}",
                stage="name_status",
            )
        if status in {"R", "C"}:
            if i + 1 >= len(parts):
                raise GitError(
                    "malformed name-status rename/copy: missing paths",
                    stage="name_status",
                )
            old_path = parts[i].decode("utf-8", errors="surrogateescape")
            new_path = parts[i + 1].decode("utf-8", errors="surrogateescape")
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
                raise GitError(
                    "malformed name-status record: missing path",
                    stage="name_status",
                )
            path = parts[i].decode("utf-8", errors="surrogateescape")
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


def _parse_binary_paths_numstat_z(data: bytes) -> Set[str]:
    """Parse ``git diff --numstat -z`` with the exact Git NUL grammar.

    Non-rename: ``added TAB deleted TAB path NUL``
    Rename/copy: ``added TAB deleted TAB NUL old NUL new NUL``

    Binary files use ``-`` for both added and deleted. Malformed records
    fail closed.
    """
    if not data:
        return set()
    _require_terminal_nul(data, stage="numstat")
    parts = data.split(b"\0")
    if parts and parts[-1] == b"":
        parts.pop()
    binary: Set[str] = set()
    i = 0
    while i < len(parts):
        record = parts[i]
        i += 1
        if record == b"":
            raise GitError(
                "malformed numstat record: empty field",
                stage="numstat",
            )
        # Rename form starts as b"added\tdeleted\t" with no path before NUL.
        if record.endswith(b"\t") and record.count(b"\t") == 2:
            try:
                added_b, deleted_b, empty = record.split(b"\t")
            except ValueError as exc:
                raise GitError(
                    "malformed numstat rename header",
                    stage="numstat",
                    cause=exc,
                ) from exc
            if empty != b"":
                raise GitError(
                    "malformed numstat rename header",
                    stage="numstat",
                )
            if i + 1 >= len(parts):
                raise GitError(
                    "malformed numstat rename: missing paths",
                    stage="numstat",
                )
            old_path = parts[i].decode("utf-8", errors="surrogateescape")
            new_path = parts[i + 1].decode("utf-8", errors="surrogateescape")
            i += 2
            added = added_b.decode("ascii", errors="replace")
            deleted = deleted_b.decode("ascii", errors="replace")
            paths = [old_path, new_path]
        else:
            # Normal: added TAB deleted TAB path  (path may contain anything
            # except NUL; tabs in filenames require the rename/NUL form, so a
            # third+ tab inside path is accepted as part of the path field).
            first = record.find(b"\t")
            second = record.find(b"\t", first + 1) if first >= 0 else -1
            if first < 0 or second < 0:
                raise GitError(
                    "malformed numstat record: expected added TAB deleted TAB path",
                    stage="numstat",
                )
            added = record[:first].decode("ascii", errors="replace")
            deleted = record[first + 1 : second].decode("ascii", errors="replace")
            path = record[second + 1 :].decode("utf-8", errors="surrogateescape")
            if path == "":
                raise GitError(
                    "malformed numstat record: empty path",
                    stage="numstat",
                )
            paths = [path]
        if not _valid_numstat_count(added) or not _valid_numstat_count(deleted):
            raise GitError(
                "malformed numstat record: invalid added/deleted count",
                stage="numstat",
            )
        if added == "-" and deleted == "-":
            for p in paths:
                if p:
                    binary.add(p)
    return binary


def diff_result_to_summary(result: DiffResult) -> Mapping[str, Any]:
    """Sanitized summary suitable for console/JSON diagnostics."""
    return result.public_dict()
