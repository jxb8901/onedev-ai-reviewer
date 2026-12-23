"""Basic knowledge loader and context budget (OAR-10).

Reads explicitly selected external Markdown under a trusted knowledge
root. Mandatory vs optional distinction, bounded paths/sizes, digest
manifest, output/safety reserve, and reject-oversized-mandatory (never
silent truncation). Optional files may be omitted when the remaining
budget is insufficient; omissions are recorded with reasons.

Implements the OAR-07 ``KnowledgeProvider`` seam. Path rules mirror the
Git adapter's fail-closed style (no rewrite of malicious inputs): reject
absolute paths, backslashes, traversal, empty/``.`` segments, and
symlinks. File reads use Linux ``openat`` + ``O_NOFOLLOW`` + ``fstat``
to close the TOCTOU window between check and open. Stdlib only;
synthetic fixtures in tests and samples.
"""


import errno
import hashlib
import os
import stat
from oar.compat import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional, Set, Tuple, Union

from oar.reviewer import (
    CONTEXT_OUTPUT_RESERVE_TOKENS,
    CONTEXT_SAFETY_MARGIN_TOKENS,
    MAX_KNOWLEDGE_BYTES,
    MAX_KNOWLEDGE_ITEMS,
    MAX_KNOWLEDGE_NAME_CHARS,
    KnowledgeItem,
    ReviewInput,
    digest_knowledge,
    measure_prompt_bytes,
    prompt_fits_context,
)

__all__ = [
    "ContextBudget",
    "DEFAULT_MAX_FILE_BYTES",
    "DEFAULT_SAFETY_MARGIN_TOKENS",
    "FileKnowledgeProvider",
    "KnowledgeError",
    "KnowledgeManifest",
    "KnowledgeSelection",
    "KnowledgeSkip",
    "KnowledgeSpec",
    "estimate_bytes",
    "manifest_to_summary",
    "open_trusted_root",
    "read_trusted_relative_file",
    "validate_knowledge_relative_path",
]

DEFAULT_MAX_FILE_BYTES = 64 * 1024
DEFAULT_SAFETY_MARGIN_TOKENS = CONTEXT_SAFETY_MARGIN_TOKENS


class KnowledgeError(ValueError):
    """Knowledge load failure.

    Callers map ``incomplete=True`` to execution INCOMPLETE (budget /
    missing mandatory / oversized mandatory). Other failures are FAILED.
    ``public_dict`` / ``trusted_dict`` feed OAR-06 diagnostics; never
    include file bodies.
    """

    def __init__(
        self,
        message: str,
        *,
        stage: str = "knowledge",
        incomplete: bool = False,
        path: str = "",
        root: str = "",
        estimated_input_tokens=None,  # type: Optional[int]
        estimated_mandatory_tokens=None,  # type: Optional[int]
    ) -> None:
        super().__init__(message)
        self.stage = stage
        self.incomplete = incomplete
        self.path = path if isinstance(path, str) else ""
        self.root = root if isinstance(root, str) else ""
        self.estimated_input_tokens = (
            estimated_input_tokens
            if (
                not isinstance(estimated_input_tokens, bool)
                and isinstance(estimated_input_tokens, int)
                and estimated_input_tokens >= 0
            )
            else None
        )
        self.estimated_mandatory_tokens = (
            estimated_mandatory_tokens
            if (
                not isinstance(estimated_mandatory_tokens, bool)
                and isinstance(estimated_mandatory_tokens, int)
                and estimated_mandatory_tokens >= 0
            )
            else None
        )

    def public_dict(self) -> Dict[str, object]:
        out: Dict[str, object] = {}
        if self.path:
            out["path"] = self.path
        if self.estimated_input_tokens is not None:
            out["estimated_input_tokens"] = self.estimated_input_tokens
        if self.estimated_mandatory_tokens is not None:
            out["estimated_mandatory_tokens"] = self.estimated_mandatory_tokens
        return out

    def trusted_dict(self) -> Dict[str, object]:
        out = dict(self.public_dict())
        if self.root:
            # Allowlisted trusted key (also used for git repo paths).
            out["repo_path"] = self.root
        out["cause_type"] = "KnowledgeError"
        out["message"] = str(self)
        return out


@dataclass(frozen=True)
class KnowledgeSpec:
    """Trusted selection of Markdown files under a knowledge root."""

    root: Path
    mandatory: Tuple[str, ...] = ()
    optional: Tuple[str, ...] = ()
    max_file_bytes: int = DEFAULT_MAX_FILE_BYTES
    max_total_bytes: int = MAX_KNOWLEDGE_BYTES

    def __post_init__(self) -> None:
        if not isinstance(self.root, Path):
            raise KnowledgeError("knowledge root must be a Path")
        if (
            isinstance(self.max_file_bytes, bool)
            or not isinstance(self.max_file_bytes, int)
            or not 1 <= self.max_file_bytes <= MAX_KNOWLEDGE_BYTES
        ):
            raise KnowledgeError(
                "max_file_bytes must be an integer in "
                f"1..{MAX_KNOWLEDGE_BYTES}"
            )
        if (
            isinstance(self.max_total_bytes, bool)
            or not isinstance(self.max_total_bytes, int)
            or not 1 <= self.max_total_bytes <= MAX_KNOWLEDGE_BYTES
        ):
            raise KnowledgeError(
                "max_total_bytes must be an integer in "
                f"1..{MAX_KNOWLEDGE_BYTES}"
            )
        if self.max_file_bytes > self.max_total_bytes:
            raise KnowledgeError(
                "max_file_bytes must not exceed max_total_bytes"
            )
        for name, paths in (
            ("mandatory", self.mandatory),
            ("optional", self.optional),
        ):
            if not isinstance(paths, tuple) or not all(
                isinstance(p, str) for p in paths
            ):
                raise KnowledgeError(f"{name} paths must be a tuple of strings")
        seen: Set[str] = set()
        for path in self.mandatory + self.optional:
            validate_knowledge_relative_path(path)
            if path in seen:
                raise KnowledgeError(
                    f"duplicate knowledge path {path!r}",
                    stage="validate_path",
                    path=path,
                )
            seen.add(path)
        if len(self.mandatory) + len(self.optional) > MAX_KNOWLEDGE_ITEMS:
            raise KnowledgeError(
                "knowledge selection exceeds the item bound",
                incomplete=True,
            )


@dataclass(frozen=True)
class ContextBudget:
    """Token budget for knowledge selection (conservative, no tokenizer).

    When a ``ReviewInput`` is supplied to the loader, selection uses the
    same serialized prompt measurement and reserves as the review engine.
    ``already_used_bytes`` applies only to standalone loads (no review).
    Adaptive fields (ratio / max / server) mirror ADR-012 when set.
    """

    context_limit_tokens: Optional[int] = None
    output_reserve_tokens: int = CONTEXT_OUTPUT_RESERVE_TOKENS
    safety_margin_tokens: int = DEFAULT_SAFETY_MARGIN_TOKENS
    already_used_bytes: int = 0
    max_context_length: Optional[int] = None
    server_context_limit: Optional[int] = None
    safety_margin_ratio: Optional[float] = None

    def __post_init__(self) -> None:
        if self.context_limit_tokens is not None and (
            isinstance(self.context_limit_tokens, bool)
            or not isinstance(self.context_limit_tokens, int)
            or self.context_limit_tokens <= 0
        ):
            raise KnowledgeError(
                "context_limit_tokens must be a positive integer or None"
            )
        for name in (
            "output_reserve_tokens",
            "safety_margin_tokens",
            "already_used_bytes",
        ):
            value = getattr(self, name)
            if (
                isinstance(value, bool)
                or not isinstance(value, int)
                or value < 0
            ):
                raise KnowledgeError(
                    "{0} must be a non-negative integer".format(name)
                )
        if self.safety_margin_ratio is not None:
            if (
                isinstance(self.safety_margin_ratio, bool)
                or not isinstance(self.safety_margin_ratio, (int, float))
                or not 0 <= float(self.safety_margin_ratio) < 1
            ):
                raise KnowledgeError(
                    "safety_margin_ratio must be a finite number in [0, 1)"
                )

    def fit_kwargs(self):
        # type: () -> dict
        return {
            "output_reserve_tokens": self.output_reserve_tokens,
            "safety_margin_tokens": self.safety_margin_tokens,
            "safety_margin_ratio": self.safety_margin_ratio,
            "max_context_length": self.max_context_length,
            "server_context_limit": self.server_context_limit,
        }

    def available_bytes(self) -> Optional[int]:
        """Bytes remaining for knowledge when no review framing is used.

        With an adaptive ratio, room is computed at the operator
        ``max_context_length`` cap so standalone selection is not
        prematurely limited to the floor base. Effective context is
        chosen after selection by the shared adaptive planner.
        """
        if self.context_limit_tokens is None:
            return None
        if self.safety_margin_ratio is not None:
            from oar.budget import BudgetConfigError, capacity_at_cap

            try:
                return capacity_at_cap(
                    self.context_limit_tokens,
                    max_context_length=self.max_context_length,
                    server_context_limit=self.server_context_limit,
                    safety_margin_ratio=self.safety_margin_ratio,
                    output_reserve_tokens=max(1, self.output_reserve_tokens),
                    already_used=self.already_used_bytes,
                )
            except BudgetConfigError:
                return 0
        remaining = (
            self.context_limit_tokens
            - self.output_reserve_tokens
            - self.safety_margin_tokens
            - self.already_used_bytes
        )
        return max(0, remaining)


@dataclass(frozen=True)
class KnowledgeSelection:
    path: str
    mandatory: bool
    byte_length: int
    sha256: str


@dataclass(frozen=True)
class KnowledgeSkip:
    path: str
    reason: str
    estimated_bytes: Optional[int] = None
    mandatory: bool = False


@dataclass(frozen=True)
class KnowledgeManifest:
    """Digest manifest of selected/skipped knowledge for one load."""

    root: str
    selected: Tuple[KnowledgeSelection, ...]
    skipped: Tuple[KnowledgeSkip, ...]
    content_digest: str
    estimated_tokens: int
    available_bytes: Optional[int]
    output_reserve_tokens: int
    safety_margin_tokens: int
    already_used_bytes: int
    max_file_bytes: int
    max_total_bytes: int
    prompt_bytes: Optional[int] = None

    def to_public_dict(self) -> Dict[str, Any]:
        return {
            "root": self.root,
            "selected": [
                {
                    "path": s.path,
                    "mandatory": s.mandatory,
                    "byte_length": s.byte_length,
                    "sha256": s.sha256,
                }
                for s in self.selected
            ],
            "skipped": [
                {
                    "path": k.path,
                    "reason": k.reason,
                    "estimated_bytes": k.estimated_bytes,
                    "mandatory": k.mandatory,
                }
                for k in self.skipped
            ],
            "content_digest": self.content_digest,
            "estimated_tokens": self.estimated_tokens,
            "available_bytes": self.available_bytes,
            "output_reserve_tokens": self.output_reserve_tokens,
            "safety_margin_tokens": self.safety_margin_tokens,
            "already_used_bytes": self.already_used_bytes,
            "max_file_bytes": self.max_file_bytes,
            "max_total_bytes": self.max_total_bytes,
            "prompt_bytes": self.prompt_bytes,
            "selected_count": len(self.selected),
            "skipped_count": len(self.skipped),
        }

    def skip_summaries(self) -> Tuple[str, ...]:
        """Compact ``path:reason`` entries for diagnostics (no bodies)."""
        return tuple(f"{s.path}:{s.reason}" for s in self.skipped)


def estimate_bytes(text: str) -> int:
    """UTF-8 byte length; fails closed on non-encodable text."""
    if not isinstance(text, str):
        raise KnowledgeError("text estimate requires a string")
    try:
        return len(text.encode("utf-8"))
    except UnicodeEncodeError as exc:
        raise KnowledgeError("text is not encodable UTF-8") from exc


def estimate_review_overhead_bytes(
    review: ReviewInput,
    *,
    framing_pad_bytes: Optional[int] = None,
    extra_system: str = "",
) -> int:
    """Non-knowledge prompt size via the same serializer as the engine.

    ``framing_pad_bytes`` is accepted for backwards compatibility but
    ignored: actual system prompt + JSON framing are measured.
    """
    del framing_pad_bytes
    try:
        return measure_prompt_bytes(review, (), extra_system)
    except ValueError as exc:
        raise KnowledgeError("cannot measure review prompt overhead") from exc


def validate_knowledge_relative_path(path: str) -> str:
    """Reject absolute / backslash / traversal / empty / non-Markdown paths.

    Preserves the string as supplied (no rewrite). Malformed inputs fail
    closed rather than being normalized. Backslashes are rejected so
    ``a/b.md`` and ``a\\b.md`` cannot collide as duplicates of one file.
    """
    if not isinstance(path, str) or path == "":
        raise KnowledgeError(
            "path must be a non-empty knowledge-root-relative path",
            stage="validate_path",
        )
    if "\0" in path:
        raise KnowledgeError(
            "path must not contain NUL", stage="validate_path", path=path
        )
    if "\\" in path:
        raise KnowledgeError(
            "path must not contain backslash separators",
            stage="validate_path",
            path=path,
        )
    if any(ord(c) < 0x20 or ord(c) == 0x7F for c in path):
        raise KnowledgeError(
            "path must not contain control characters",
            stage="validate_path",
            path=path,
        )
    if path.startswith("/") or path.startswith("~"):
        raise KnowledgeError(
            "absolute paths are not allowed", stage="validate_path", path=path
        )
    if len(path) >= 2 and path[1] == ":" and path[0].isalpha():
        raise KnowledgeError(
            "absolute paths are not allowed", stage="validate_path", path=path
        )
    if len(path) > MAX_KNOWLEDGE_NAME_CHARS:
        raise KnowledgeError(
            "path exceeds the knowledge name bound",
            stage="validate_path",
            path=path,
        )
    parts = path.split("/")
    if any(part == "" for part in parts):
        raise KnowledgeError(
            "path contains empty segments",
            stage="validate_path",
            path=path,
        )
    if any(part == ".." for part in parts):
        raise KnowledgeError(
            "path traversal is not allowed",
            stage="validate_path",
            path=path,
        )
    if any(part == "." for part in parts):
        raise KnowledgeError(
            "path contains '.' segments",
            stage="validate_path",
            path=path,
        )
    final = parts[-1]
    if not final.endswith(".md") or final == ".md":
        raise KnowledgeError(
            "knowledge path must end with a .md filename",
            stage="validate_path",
            path=path,
        )
    return path


def open_trusted_root(root: Path) -> Tuple[Path, int]:
    """Return (resolved root path, directory fd). Caller must close fd."""
    return _open_knowledge_root(root)


def _open_knowledge_root(root: Path) -> Tuple[Path, int]:
    """Return (resolved root path, directory fd). Caller must close fd."""
    if os.path.lexists(root) and os.path.islink(root):
        raise KnowledgeError(
            "knowledge root must not be a symbolic link",
            stage="open_root",
        )
    try:
        resolved = root.resolve(strict=True)
    except OSError as exc:
        raise KnowledgeError(
            f"cannot resolve knowledge root: {exc.strerror or exc}",
            stage="open_root",
        ) from exc
    if not resolved.is_dir():
        raise KnowledgeError(
            "knowledge root must be an existing directory",
            stage="open_root",
        )
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    try:
        root_fd = os.open(resolved, flags)
    except OSError as exc:
        raise KnowledgeError(
            f"cannot open knowledge root: {exc.strerror or exc}",
            stage="open_root",
        ) from exc
    return resolved, root_fd


def read_trusted_relative_file(
    root_fd: int,
    rel: str,
    *,
    max_file_bytes: int,
    mandatory: bool,
    root_display: str,
    validate_path=None,
) -> Tuple[str, int, str]:
    """Bounded trusted read of a root-relative file (no symlink follow)."""
    return _read_via_openat(
        root_fd,
        rel,
        max_file_bytes=max_file_bytes,
        mandatory=mandatory,
        root_display=root_display,
        validate_path=validate_path,
    )


def _read_via_openat(
    root_fd: int,
    rel: str,
    *,
    max_file_bytes: int,
    mandatory: bool,
    root_display: str,
    validate_path=None,
) -> Tuple[str, int, str]:
    """Read ``rel`` under ``root_fd`` without following symlinks.

    Uses ``openat`` + ``O_NOFOLLOW`` + ``O_NONBLOCK`` and ``fstat`` so a
    leaf/parent cannot be swapped to a symlink or FIFO between check and
    read. Never truncates; oversized files fail closed.
    """
    if validate_path is None:
        validate_knowledge_relative_path(rel)
    else:
        validate_path(rel)
    parts = rel.split("/")
    dir_flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    file_flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK

    dir_fd = root_fd
    opened_dirs: List[int] = []
    file_fd = -1
    try:
        for part in parts[:-1]:
            try:
                next_fd = os.open(part, dir_flags, dir_fd=dir_fd)
            except OSError as exc:
                if exc.errno in (errno.ENOENT, errno.ENOTDIR):
                    raise KnowledgeError(
                        "mandatory knowledge file is missing"
                        if mandatory
                        else "optional knowledge file is missing",
                        stage="read_file",
                        incomplete=mandatory,
                        path=rel,
                        root=root_display,
                    ) from exc
                if exc.errno in (errno.ELOOP, errno.EMLINK):
                    raise KnowledgeError(
                        "symlink paths are not readable as knowledge",
                        stage="read_file",
                        path=rel,
                        root=root_display,
                    ) from exc
                raise KnowledgeError(
                    f"cannot open knowledge directory: {exc.strerror or exc}",
                    stage="read_file",
                    incomplete=mandatory,
                    path=rel,
                    root=root_display,
                ) from exc
            opened_dirs.append(next_fd)
            dir_fd = next_fd

        leaf = parts[-1]
        try:
            file_fd = os.open(leaf, file_flags, dir_fd=dir_fd)
        except OSError as exc:
            if exc.errno == errno.ENOENT:
                raise KnowledgeError(
                    "mandatory knowledge file is missing"
                    if mandatory
                    else "optional knowledge file is missing",
                    stage="read_file",
                    incomplete=mandatory,
                    path=rel,
                    root=root_display,
                ) from exc
            if exc.errno in (errno.ELOOP, errno.EMLINK):
                raise KnowledgeError(
                    "symlink paths are not readable as knowledge",
                    stage="read_file",
                    path=rel,
                    root=root_display,
                ) from exc
            raise KnowledgeError(
                f"cannot open knowledge file: {exc.strerror or exc}",
                stage="read_file",
                incomplete=mandatory,
                path=rel,
                root=root_display,
            ) from exc

        try:
            st = os.fstat(file_fd)
        except OSError as exc:
            raise KnowledgeError(
                f"cannot stat knowledge file: {exc.strerror or exc}",
                stage="read_file",
                incomplete=mandatory,
                path=rel,
                root=root_display,
            ) from exc
        if not stat.S_ISREG(st.st_mode):
            raise KnowledgeError(
                "knowledge path is not a regular file",
                stage="read_file",
                incomplete=mandatory,
                path=rel,
                root=root_display,
            )

        chunks: List[bytes] = []
        total = 0
        limit = max_file_bytes + 1
        while total < limit:
            try:
                chunk = os.read(file_fd, min(65536, limit - total))
            except OSError as exc:
                raise KnowledgeError(
                    f"cannot read knowledge file: {exc.strerror or exc}",
                    stage="read_file",
                    incomplete=mandatory,
                    path=rel,
                    root=root_display,
                ) from exc
            if not chunk:
                break
            chunks.append(chunk)
            total += len(chunk)
        data = b"".join(chunks)
        if len(data) > max_file_bytes:
            raise KnowledgeError(
                "knowledge file exceeds max_file_bytes; not truncated",
                stage="read_file",
                incomplete=mandatory,
                path=rel,
                root=root_display,
            )
        try:
            text = data.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise KnowledgeError(
                "knowledge file is not valid UTF-8",
                stage="read_file",
                incomplete=mandatory,
                path=rel,
                root=root_display,
            ) from exc
        digest = hashlib.sha256(data).hexdigest()
        return text, len(data), digest
    finally:
        if file_fd >= 0:
            try:
                os.close(file_fd)
            except OSError:
                pass
        for fd in reversed(opened_dirs):
            try:
                os.close(fd)
            except OSError:
                pass


def manifest_to_summary(manifest: KnowledgeManifest) -> str:
    """Human-readable console summary (paths/digests, no file bodies)."""
    lines = [
        "oar knowledge-load",
        f"root={manifest.root}",
        f"selected_count={len(manifest.selected)}",
        f"skipped_count={len(manifest.skipped)}",
        f"content_digest={manifest.content_digest}",
        f"estimated_tokens={manifest.estimated_tokens}",
        f"available_bytes={manifest.available_bytes}",
        f"prompt_bytes={manifest.prompt_bytes}",
        f"output_reserve_tokens={manifest.output_reserve_tokens}",
        f"safety_margin_tokens={manifest.safety_margin_tokens}",
        f"already_used_bytes={manifest.already_used_bytes}",
        f"max_file_bytes={manifest.max_file_bytes}",
        f"max_total_bytes={manifest.max_total_bytes}",
    ]
    for sel in manifest.selected:
        kind = "mandatory" if sel.mandatory else "optional"
        lines.append(
            f"selected path={sel.path} kind={kind} "
            f"bytes={sel.byte_length} sha256={sel.sha256}"
        )
    for skip in manifest.skipped:
        kind = "mandatory" if skip.mandatory else "optional"
        est = (
            str(skip.estimated_bytes)
            if skip.estimated_bytes is not None
            else "-"
        )
        lines.append(
            f"skipped path={skip.path} kind={kind} "
            f"reason={skip.reason} estimated_bytes={est}"
        )
    return "\n".join(lines) + "\n"


@dataclass
class FileKnowledgeProvider:
    """Load explicitly selected Markdown; implements KnowledgeProvider."""

    spec: KnowledgeSpec
    budget: ContextBudget = field(default_factory=ContextBudget)
    extra_system: str = ""
    _last_manifest: Optional[KnowledgeManifest] = field(
        default=None, init=False, repr=False
    )

    @property
    def last_manifest(self) -> Optional[KnowledgeManifest]:
        return self._last_manifest

    def load(self, review: ReviewInput) -> Tuple[KnowledgeItem, ...]:
        result = self.load_with_manifest(review)
        return result[0]

    def load_with_manifest(
        self,
        review: Optional[ReviewInput] = None,
        prior_items: Tuple[KnowledgeItem, ...] = (),
        include_mandatory: bool = True,
        include_optional: bool = True,
    ) -> Tuple[Tuple[KnowledgeItem, ...], KnowledgeManifest]:
        """Load selection applying the aligned context budget.

        When ``review`` is provided, selection uses ``measure_prompt_bytes``
        and the same output/safety reserves as the review engine so optional
        items are omitted before an aggregate prompt rejection. Standalone
        loads (CLI) use ``already_used_bytes`` plus raw content bounds.
        ``prior_items`` are already-selected prompt items from another
        provider and count toward the shared prompt budget. Combined
        loaders use ``include_mandatory`` / ``include_optional`` so all
        mandatory content is chosen before any optional content.
        """
        self._last_manifest = None
        root_path, root_fd = _open_knowledge_root(self.spec.root)
        root_display = str(root_path)
        try:
            return self._load_into(
                root_fd=root_fd,
                root_display=root_display,
                review=review,
                prior_items=tuple(prior_items or ()),
                include_mandatory=include_mandatory,
                include_optional=include_optional,
            )
        finally:
            try:
                os.close(root_fd)
            except OSError:
                pass

    def _load_into(
        self,
        *,
        root_fd: int,
        root_display: str,
        review: Union[ReviewInput, None,],
        prior_items: Tuple[KnowledgeItem, ...] = (),
        include_mandatory: bool = True,
        include_optional: bool = True,
    ) -> Tuple[Tuple[KnowledgeItem, ...], KnowledgeManifest]:
        available = self.budget.available_bytes()
        selected_items: List[KnowledgeItem] = list(prior_items)
        own_items: List[KnowledgeItem] = []
        selections: List[KnowledgeSelection] = []
        skipped: List[KnowledgeSkip] = []
        used = 0

        def raw_room() -> int:
            return self.spec.max_total_bytes - used

        def would_fit(item: KnowledgeItem, nbytes: int) -> bool:
            if nbytes > raw_room():
                return False
            candidate = tuple(selected_items) + (item,)
            if review is not None:
                try:
                    prompt_bytes = measure_prompt_bytes(
                        review, candidate, self.extra_system
                    )
                except ValueError:
                    return False
                return prompt_fits_context(
                    prompt_bytes,
                    self.budget.context_limit_tokens,
                    **self.budget.fit_kwargs()
                )
            # Standalone: raw content vs already_used budget.
            if available is None:
                return True
            return used + nbytes <= available

        def try_select(rel: str, *, mandatory: bool) -> None:
            nonlocal used
            try:
                content, nbytes, file_digest = _read_via_openat(
                    root_fd,
                    rel,
                    max_file_bytes=self.spec.max_file_bytes,
                    mandatory=mandatory,
                    root_display=root_display,
                )
            except KnowledgeError as exc:
                if mandatory:
                    if not exc.root:
                        exc.root = root_display
                    raise
                reason = "missing"
                msg = str(exc)
                if "exceeds max_file_bytes" in msg:
                    reason = "oversized_file"
                elif "symlink" in msg:
                    reason = "symlink"
                elif "UTF-8" in msg:
                    reason = "invalid_encoding"
                elif "not a regular file" in msg:
                    reason = "not_a_file"
                skipped.append(
                    KnowledgeSkip(
                        path=rel,
                        reason=reason,
                        estimated_bytes=None,
                        mandatory=False,
                    )
                )
                return

            item = KnowledgeItem(name=rel, content=content, mandatory=mandatory)
            if not would_fit(item, nbytes):
                if mandatory:
                    estimated_input = None  # type: Optional[int]
                    estimated_mandatory = None  # type: Optional[int]
                    if review is not None:
                        try:
                            candidate = tuple(selected_items) + (item,)
                            estimated_input = measure_prompt_bytes(
                                review, candidate, self.extra_system
                            )
                            estimated_mandatory = measure_prompt_bytes(
                                review,
                                tuple(
                                    k for k in candidate if k.mandatory
                                ),
                                self.extra_system,
                            )
                        except ValueError:
                            estimated_input = None
                            estimated_mandatory = None
                    raise KnowledgeError(
                        "mandatory knowledge exceeds remaining context "
                        "budget; not truncated",
                        stage="budget",
                        incomplete=True,
                        path=rel,
                        root=root_display,
                        estimated_input_tokens=estimated_input,
                        estimated_mandatory_tokens=estimated_mandatory,
                    )
                skipped.append(
                    KnowledgeSkip(
                        path=rel,
                        reason="budget",
                        estimated_bytes=nbytes,
                        mandatory=False,
                    )
                )
                return

            selected_items.append(item)
            own_items.append(item)
            selections.append(
                KnowledgeSelection(
                    path=rel,
                    mandatory=mandatory,
                    byte_length=nbytes,
                    sha256=file_digest,
                )
            )
            used += nbytes

        if include_mandatory:
            for rel in self.spec.mandatory:
                try_select(rel, mandatory=True)
        if include_optional:
            for rel in self.spec.optional:
                try_select(rel, mandatory=False)

        items = tuple(own_items)
        prompt_items = tuple(selected_items)
        prompt_bytes: Optional[int] = None
        if review is not None:
            try:
                prompt_bytes = measure_prompt_bytes(
                    review, prompt_items, self.extra_system
                )
            except ValueError as exc:
                raise KnowledgeError(
                    "selected knowledge is not encodable in the prompt",
                    stage="budget",
                    incomplete=True,
                    root=root_display,
                ) from exc
            if not prompt_fits_context(
                prompt_bytes,
                self.budget.context_limit_tokens,
                **self.budget.fit_kwargs()
            ):
                # Should not happen after would_fit; fail closed.
                mandatory_bytes = None  # type: Optional[int]
                try:
                    mandatory_bytes = measure_prompt_bytes(
                        review,
                        tuple(k for k in prompt_items if k.mandatory),
                        self.extra_system,
                    )
                except ValueError:
                    mandatory_bytes = None
                raise KnowledgeError(
                    "mandatory knowledge exceeds remaining context "
                    "budget; not truncated",
                    stage="budget",
                    incomplete=True,
                    root=root_display,
                    estimated_input_tokens=prompt_bytes,
                    estimated_mandatory_tokens=mandatory_bytes,
                )

        available_reported = available if review is None else None
        if review is not None and self.budget.context_limit_tokens is not None:
            available_reported = max(
                0,
                self.budget.context_limit_tokens
                - self.budget.output_reserve_tokens
                - self.budget.safety_margin_tokens
                - (prompt_bytes or 0),
            )

        manifest = KnowledgeManifest(
            root=root_display,
            selected=tuple(selections),
            skipped=tuple(skipped),
            content_digest=digest_knowledge(items),
            estimated_tokens=used,
            available_bytes=available_reported,
            output_reserve_tokens=self.budget.output_reserve_tokens,
            safety_margin_tokens=self.budget.safety_margin_tokens,
            already_used_bytes=self.budget.already_used_bytes,
            max_file_bytes=self.spec.max_file_bytes,
            max_total_bytes=self.spec.max_total_bytes,
            prompt_bytes=prompt_bytes,
        )
        self._last_manifest = manifest
        return items, manifest
