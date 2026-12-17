"""Basic knowledge loader and context budget (OAR-10).

Reads explicitly selected external Markdown under a trusted knowledge
root. Mandatory vs optional distinction, bounded paths/sizes, digest
manifest, output/safety reserve, and reject-oversized-mandatory (never
silent truncation). Optional files may be omitted when the remaining
budget is insufficient; omissions are recorded with reasons.

Implements the OAR-07 ``KnowledgeProvider`` seam. Path rules mirror the
Git adapter's fail-closed style (no rewrite/normalize of malicious
inputs): reject absolute paths, traversal, empty/``.`` segments, and
symlinks. Stdlib only; synthetic fixtures in tests and samples.
"""

from __future__ import annotations

import hashlib
import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from oar.reviewer import (
    CONTEXT_OUTPUT_RESERVE_TOKENS,
    MAX_KNOWLEDGE_BYTES,
    MAX_KNOWLEDGE_ITEMS,
    MAX_KNOWLEDGE_NAME_CHARS,
    KnowledgeItem,
    ReviewInput,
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
    "validate_knowledge_relative_path",
]

DEFAULT_MAX_FILE_BYTES = 64 * 1024
DEFAULT_SAFETY_MARGIN_TOKENS = 512
# Conservative framing pad when estimating non-knowledge prompt size
# without importing the system prompt text (keeps this module free of
# prompt content). Caller may override via ContextBudget.already_used_bytes.
DEFAULT_FRAMING_PAD_BYTES = 8 * 1024


class KnowledgeError(ValueError):
    """Knowledge load failure. ``status`` is COMPLETED-adjacent hint only.

    Callers map ``incomplete=True`` to execution INCOMPLETE (budget /
    missing mandatory / oversized mandatory). Other failures are FAILED.
    """

    def __init__(
        self,
        message: str,
        *,
        stage: str = "knowledge",
        incomplete: bool = False,
        path: str = "",
    ) -> None:
        super().__init__(message)
        self.stage = stage
        self.incomplete = incomplete
        self.path = path


@dataclass(frozen=True)
class KnowledgeSpec:
    """Trusted selection of Markdown files under a knowledge root."""

    root: Path
    mandatory: tuple[str, ...] = ()
    optional: tuple[str, ...] = ()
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
        seen: set[str] = set()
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

    When ``context_limit_tokens`` is None, only per-file and total byte
    bounds apply. Otherwise available knowledge bytes are:

        limit - output_reserve - safety_margin - already_used_bytes

    using the same 1-token-per-byte assumption as the review engine.
    """

    context_limit_tokens: int | None = None
    output_reserve_tokens: int = CONTEXT_OUTPUT_RESERVE_TOKENS
    safety_margin_tokens: int = DEFAULT_SAFETY_MARGIN_TOKENS
    already_used_bytes: int = 0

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
                raise KnowledgeError(f"{name} must be a non-negative integer")

    def available_bytes(self) -> int | None:
        """Bytes remaining for knowledge, or None if unlimited by context."""
        if self.context_limit_tokens is None:
            return None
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
    estimated_bytes: int | None = None
    mandatory: bool = False


@dataclass(frozen=True)
class KnowledgeManifest:
    """Digest manifest of selected/skipped knowledge for one load."""

    root: str
    selected: tuple[KnowledgeSelection, ...]
    skipped: tuple[KnowledgeSkip, ...]
    content_digest: str
    estimated_tokens: int
    available_bytes: int | None
    output_reserve_tokens: int
    safety_margin_tokens: int
    already_used_bytes: int
    max_file_bytes: int
    max_total_bytes: int

    def to_public_dict(self) -> dict[str, Any]:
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
            "selected_count": len(self.selected),
            "skipped_count": len(self.skipped),
        }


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
    framing_pad_bytes: int = DEFAULT_FRAMING_PAD_BYTES,
) -> int:
    """Conservative non-knowledge prompt size for budget planning."""
    if (
        isinstance(framing_pad_bytes, bool)
        or not isinstance(framing_pad_bytes, int)
        or framing_pad_bytes < 0
    ):
        raise KnowledgeError("framing_pad_bytes must be a non-negative integer")
    total = framing_pad_bytes
    for part in (
        review.title,
        review.description,
        review.diff,
        review.requirements,
        review.project,
        review.diff_evidence_source,
        *review.changed_paths,
    ):
        total += estimate_bytes(part)
    # Identity SHAs and PR number are small; include fixed pad already.
    return total


def validate_knowledge_relative_path(path: str) -> str:
    """Reject absolute / traversal / empty / non-Markdown paths.

    Preserves the string as supplied (no rewrite). Malformed inputs fail
    closed rather than being normalized.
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
    for sep in ("/", "\\"):
        if sep == "\\" and sep not in path:
            continue
        parts = path.split(sep)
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
    # Require .md suffix on the final segment (case-sensitive).
    final = path.replace("\\", "/").rsplit("/", 1)[-1]
    if not final.endswith(".md") or final == ".md":
        raise KnowledgeError(
            "knowledge path must end with a .md filename",
            stage="validate_path",
            path=path,
        )
    return path


def _open_knowledge_root(root: Path) -> Path:
    # Reject a root path that is itself a symlink (operator mistake /
    # escape via linked root) before following links.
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
    return resolved


def _resolve_under_root(root: Path, rel: str) -> Path:
    """Join and verify the candidate stays under root; reject symlinks."""
    validate_knowledge_relative_path(rel)
    # Join without resolving yet so we can lstat the leaf.
    candidate = root.joinpath(*rel.replace("\\", "/").split("/"))
    try:
        if candidate.is_symlink():
            raise KnowledgeError(
                "symlink paths are not readable as knowledge",
                stage="read_file",
                path=rel,
            )
        # Ensure no symlink appears in parents under root (escape via link).
        current = candidate.parent
        while current != root:
            try:
                current.relative_to(root)
            except ValueError:
                break
            if current.is_symlink():
                raise KnowledgeError(
                    "symlink paths are not readable as knowledge",
                    stage="read_file",
                    path=rel,
                )
            if current == current.parent:
                break
            current = current.parent
        resolved = candidate.resolve(strict=False)
        resolved.relative_to(root)
    except KnowledgeError:
        raise
    except ValueError as exc:
        raise KnowledgeError(
            "path escapes the knowledge root",
            stage="read_file",
            path=rel,
        ) from exc
    except OSError as exc:
        raise KnowledgeError(
            f"cannot resolve knowledge path: {exc.strerror or exc}",
            stage="read_file",
            path=rel,
        ) from exc
    return candidate


def _read_markdown_file(
    root: Path,
    rel: str,
    *,
    max_file_bytes: int,
    mandatory: bool,
) -> tuple[str, int, str]:
    """Return (content, byte_length, sha256). Never truncates."""
    path = _resolve_under_root(root, rel)
    if not path.exists():
        raise KnowledgeError(
            "mandatory knowledge file is missing"
            if mandatory
            else "optional knowledge file is missing",
            stage="read_file",
            incomplete=mandatory,
            path=rel,
        )
    if not path.is_file() or path.is_symlink():
        # is_file() is False for broken symlinks; double-check symlink.
        if path.is_symlink():
            raise KnowledgeError(
                "symlink paths are not readable as knowledge",
                stage="read_file",
                path=rel,
            )
        raise KnowledgeError(
            "knowledge path is not a regular file",
            stage="read_file",
            incomplete=mandatory,
            path=rel,
        )
    try:
        with path.open("rb") as handle:
            data = handle.read(max_file_bytes + 1)
    except OSError as exc:
        raise KnowledgeError(
            f"cannot read knowledge file: {exc.strerror or exc}",
            stage="read_file",
            incomplete=mandatory,
            path=rel,
        ) from exc
    if len(data) > max_file_bytes:
        raise KnowledgeError(
            "knowledge file exceeds max_file_bytes; not truncated",
            stage="read_file",
            incomplete=mandatory,
            path=rel,
        )
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise KnowledgeError(
            "knowledge file is not valid UTF-8",
            stage="read_file",
            incomplete=mandatory,
            path=rel,
        ) from exc
    digest = hashlib.sha256(data).hexdigest()
    return text, len(data), digest


def _content_digest(items: tuple[KnowledgeItem, ...]) -> str:
    h = hashlib.sha256()
    for item in items:
        h.update(item.name.encode("utf-8"))
        h.update(b"\0")
        h.update(item.content.encode("utf-8"))
        h.update(b"\0")
        h.update(b"1" if item.mandatory else b"0")
        h.update(b"\0")
    return h.hexdigest()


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
    _last_manifest: KnowledgeManifest | None = field(
        default=None, init=False, repr=False
    )

    @property
    def last_manifest(self) -> KnowledgeManifest | None:
        return self._last_manifest

    def load(self, review: ReviewInput) -> tuple[KnowledgeItem, ...]:
        result = self.load_with_manifest(review)
        return result[0]

    def load_with_manifest(
        self, review: ReviewInput | None = None
    ) -> tuple[tuple[KnowledgeItem, ...], KnowledgeManifest]:
        """Load selection applying budget. ``review`` is reserved for
        future per-PR scoping; budget ``already_used_bytes`` is authoritative.
        """
        del review  # explicit selection only in V0.1; no PR-driven pick
        root = _open_knowledge_root(self.spec.root)
        available = self.budget.available_bytes()
        # Cap by configured total as well.
        if available is None:
            remaining = self.spec.max_total_bytes
            available_reported: int | None = None
        else:
            remaining = min(available, self.spec.max_total_bytes)
            available_reported = available

        selected_items: list[KnowledgeItem] = []
        selections: list[KnowledgeSelection] = []
        skipped: list[KnowledgeSkip] = []
        used = 0

        def try_select(rel: str, *, mandatory: bool) -> None:
            nonlocal used, remaining
            # Peek size first for optional budget decisions without
            # consuming mandatory failure paths incorrectly.
            try:
                content, nbytes, digest = _read_markdown_file(
                    root,
                    rel,
                    max_file_bytes=self.spec.max_file_bytes,
                    mandatory=mandatory,
                )
            except KnowledgeError as exc:
                if mandatory:
                    raise
                # Optional missing / unreadable / oversized file → skip.
                reason = "missing"
                if "exceeds max_file_bytes" in str(exc):
                    reason = "oversized_file"
                elif "symlink" in str(exc):
                    reason = "symlink"
                elif "UTF-8" in str(exc):
                    reason = "invalid_encoding"
                elif "not a regular file" in str(exc):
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

            if nbytes > remaining:
                if mandatory:
                    raise KnowledgeError(
                        "mandatory knowledge exceeds remaining context "
                        "budget; not truncated",
                        stage="budget",
                        incomplete=True,
                        path=rel,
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

            selected_items.append(
                KnowledgeItem(name=rel, content=content, mandatory=mandatory)
            )
            selections.append(
                KnowledgeSelection(
                    path=rel,
                    mandatory=mandatory,
                    byte_length=nbytes,
                    sha256=digest,
                )
            )
            used += nbytes
            remaining -= nbytes

        for rel in self.spec.mandatory:
            try_select(rel, mandatory=True)
        for rel in self.spec.optional:
            try_select(rel, mandatory=False)

        items = tuple(selected_items)
        manifest = KnowledgeManifest(
            root=str(root),
            selected=tuple(selections),
            skipped=tuple(skipped),
            content_digest=_content_digest(items),
            estimated_tokens=used,  # 1 token ≈ 1 byte
            available_bytes=available_reported,
            output_reserve_tokens=self.budget.output_reserve_tokens,
            safety_margin_tokens=self.budget.safety_margin_tokens,
            already_used_bytes=self.budget.already_used_bytes,
            max_file_bytes=self.spec.max_file_bytes,
            max_total_bytes=self.spec.max_total_bytes,
        )
        self._last_manifest = manifest
        return items, manifest
