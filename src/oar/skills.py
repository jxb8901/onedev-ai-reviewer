"""Trusted read-only skill registry, catalog and manifest (#48).

Evolves OAR-10 Markdown knowledge into skill directories under operator
roots. Each skill is ``SKILL.md`` plus optional JSON metadata and bounded
Markdown references. Catalog metadata is stdlib JSON; this is not a claim
of full Agent Skills compatibility.

Mandatory skills and required references load deterministically. Optional
skills may be selected by explicit IDs and/or simple path/import matching.
Optional retrieval during review uses get_skill / get_reference (#55)
by authorized catalog IDs only. This module snapshots catalog content
for the run and records dynamic supplies on the same manifest.

No scripts, embeddings, vector DB, PR-controlled roots, or writes.
Stdlib only; Python 3.6.8 compatible.
"""

from __future__ import print_function

import copy
import errno
import fnmatch
import hashlib
import json
import os
import re
import stat
from oar.compat import dataclass, field
from pathlib import Path
from typing import Any, Dict, FrozenSet, List, Optional, Sequence, Set, Tuple

from oar.knowledge import (
    ContextBudget,
    DEFAULT_MAX_FILE_BYTES,
    KnowledgeError,
    KnowledgeManifest,
    KnowledgeSelection,
    KnowledgeSkip,
    estimate_bytes,
    open_trusted_root,
    read_trusted_relative_file,
)
from oar.reviewer import (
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
    "CATALOG_ITEM_NAME",
    "CombinedKnowledgeManifest",
    "CombinedKnowledgeProvider",
    "MAX_CATALOG_SKILLS",
    "MAX_SKILL_JSON_BYTES",
    "SkillCatalog",
    "SkillCatalogEntry",
    "SkillError",
    "SkillKnowledgeProvider",
    "SkillManifest",
    "SkillReference",
    "SkillSpec",
    "SkillToolResult",
    "SKILL_TOOL_SYSTEM_INSTRUCTION",
    "SUPPLIED_RULES_ITEM_NAME",
    "build_skill_catalog",
    "build_skill_tool_registry",
    "collect_supplied_rules",
    "manifest_to_summary",
    "skill_manifest_of",
    "skill_provider_from",
    "supplied_rules_item",
    "finalize_skill_supplies",
    "reconcile_fitted_knowledge",
    "restore_skill_attempt_state",
    "snapshot_skill_attempt_state",
    "validate_rule_id",
    "validate_skill_id",
]

CATALOG_ITEM_NAME = "skills/catalog.json"
SUPPLIED_RULES_ITEM_NAME = "rules/supplied.json"
MAX_CATALOG_SKILLS = 64
MAX_SKILL_JSON_BYTES = 16 * 1024
MAX_TAGS = 16
MAX_MATCH_PATTERNS = 32
MAX_REFERENCES = 16
MAX_RULE_IDS = 32
MAX_DESCRIPTION_CHARS = 512
SKILL_JSON_NAME = "skill.json"
SKILL_MD_NAME = "SKILL.md"
REFERENCES_DIR = "references"

SKILL_TOOL_SYSTEM_INSTRUCTION = (
    "A trusted tool protocol is enabled for this review. You may call "
    "only get_skill with skill_id and get_reference with skill_id and "
    "reference_id, using authorized catalog IDs from skills/catalog.json. "
    "Do not request filesystem paths, scripts, writes, execution or "
    "network access. Mandatory skills and required references are already "
    "supplied. Optional skills and optional references may be retrieved "
    "on demand. If no additional skill content is needed, return the "
    "final review JSON without calling a tool."
)

_ID_RE = re.compile(r"^[a-z][a-z0-9_-]{0,63}$")
# Rule IDs allow conventional uppercase (#77); skill/reference IDs do not.
_RULE_ID_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_-]{0,63}$")
_IMPORT_RE_TMPL = r"(^|[^A-Za-z0-9_]){0}([^A-Za-z0-9_]|$)"
_SKILL_JSON_KEYS = frozenset(
    {
        "id",
        "description",
        "tags",
        "match",
        "references",
        "rule_ids",
    }
)
_MATCH_KEYS = frozenset({"paths", "imports"})
_REF_KEYS = frozenset({"id", "path", "required", "description"})


class SkillError(KnowledgeError):
    """Skill registry/load failure. Same incomplete/FAILED mapping as knowledge."""

    def __init__(self, message, **kwargs):
        if "stage" not in kwargs:
            kwargs["stage"] = "skills"
        super(SkillError, self).__init__(message, **kwargs)


def validate_skill_id(value, *, what="skill id"):
    # type: (object, str) -> str
    if not isinstance(value, str) or not _ID_RE.fullmatch(value):
        raise SkillError(
            "{0} must match [a-z][a-z0-9_-]{{0,63}}".format(what),
            stage="validate_id",
        )
    return value


def _safe_id_display(value):
    # type: (object) -> str
    """Bounded sanitized display of a trusted-config ID for diagnostics."""
    if not isinstance(value, str):
        return "<{0}>".format(type(value).__name__)
    text = "".join(
        ch if ch >= " " and ch != "\x7f" else "?" for ch in value
    )
    if len(text) > 80:
        text = text[:77] + "..."
    return repr(text)


def validate_rule_id(value, *, skill_id=None):
    # type: (object, Optional[str]) -> str
    """Validate a rule ID (#77): uppercase allowed, case preserved.

    Identity is exact and case-sensitive; IDs are never normalized.
    Diagnostics name the declaring skill and the invalid ID (bounded
    and sanitized) so operators can fix trusted ``skill.json``.
    """
    if not isinstance(value, str) or not _RULE_ID_RE.fullmatch(value):
        where = (
            " in skill {0!r}".format(skill_id) if skill_id else ""
        )
        raise SkillError(
            "invalid rule id {0}{1}: must match "
            "[A-Za-z][A-Za-z0-9_-]{{0,63}}".format(
                _safe_id_display(value), where
            ),
            stage="validate_id",
        )
    return value


def _validate_rule_id(value):
    # type: (object) -> str
    return validate_rule_id(value)


def _bounded_text(value, *, what, limit, allow_empty=False):
    # type: (object, str, int, bool) -> str
    if not isinstance(value, str):
        raise SkillError("{0} must be a string".format(what), stage="catalog")
    if not allow_empty and not value.strip():
        raise SkillError("{0} must be non-empty".format(what), stage="catalog")
    if len(value) > limit:
        raise SkillError("{0} exceeds {1} characters".format(what, limit), stage="catalog")
    if any(ord(c) < 0x20 or ord(c) == 0x7F for c in value):
        raise SkillError("{0} must not contain control characters".format(what), stage="catalog")
    return value


def validate_skill_relative_path(path, *, json_ok=False):
    # type: (object, bool) -> str
    if not isinstance(path, str) or path == "":
        raise SkillError(
            "path must be a non-empty skill-relative path",
            stage="validate_path",
        )
    if "\0" in path or "\\" in path:
        raise SkillError(
            "path must not contain NUL or backslash separators",
            stage="validate_path",
            path=path if isinstance(path, str) else "",
        )
    if any(ord(c) < 0x20 or ord(c) == 0x7F for c in path):
        raise SkillError(
            "path must not contain control characters",
            stage="validate_path",
            path=path,
        )
    if path.startswith("/") or path.startswith("~"):
        raise SkillError("absolute paths are not allowed", stage="validate_path", path=path)
    if len(path) >= 2 and path[1] == ":" and path[0].isalpha():
        raise SkillError("absolute paths are not allowed", stage="validate_path", path=path)
    if len(path) > MAX_KNOWLEDGE_NAME_CHARS:
        raise SkillError(
            "path exceeds the skill name bound",
            stage="validate_path",
            path=path,
        )
    parts = path.split("/")
    if any(part == "" for part in parts):
        raise SkillError("path contains empty segments", stage="validate_path", path=path)
    if any(part in (".", "..") for part in parts):
        raise SkillError("path traversal is not allowed", stage="validate_path", path=path)
    final = parts[-1]
    if json_ok and final == SKILL_JSON_NAME and len(parts) == 1:
        return path
    if not final.endswith(".md") or final == ".md":
        raise SkillError(
            "skill path must end with a .md filename",
            stage="validate_path",
            path=path,
        )
    return path


@dataclass(frozen=True)
class SkillReference:
    id: str
    path: str
    required: bool
    description: str = ""

    def to_public_dict(self):
        # type: () -> Dict[str, Any]
        return {
            "id": self.id,
            "path": self.path,
            "required": self.required,
            "description": self.description,
        }


@dataclass(frozen=True)
class SkillCatalogEntry:
    id: str
    root: str
    directory: str
    description: str
    tags: Tuple[str, ...]
    path_patterns: Tuple[str, ...]
    import_patterns: Tuple[str, ...]
    references: Tuple[SkillReference, ...]
    rule_ids: Tuple[str, ...]
    skill_md_sha256: str
    skill_md_bytes: int

    def to_public_dict(self):
        # type: () -> Dict[str, Any]
        return {
            "id": self.id,
            "root": self.root,
            "directory": self.directory,
            "description": self.description,
            "tags": list(self.tags),
            "match": {
                "paths": list(self.path_patterns),
                "imports": list(self.import_patterns),
            },
            "references": [ref.to_public_dict() for ref in self.references],
            "rule_ids": list(self.rule_ids),
            "skill_md_sha256": self.skill_md_sha256,
            "skill_md_bytes": self.skill_md_bytes,
        }

    def to_prompt_dict(self):
        # type: () -> Dict[str, Any]
        """Model-facing catalog: IDs and match metadata only."""
        return {
            "id": self.id,
            "description": self.description,
            "tags": list(self.tags),
            "match": {
                "paths": list(self.path_patterns),
                "imports": list(self.import_patterns),
            },
            "references": [
                {
                    "id": ref.id,
                    "required": ref.required,
                    "description": ref.description,
                }
                for ref in self.references
            ],
            "rule_ids": list(self.rule_ids),
        }


@dataclass(frozen=True)
class SkillCatalog:
    roots: Tuple[str, ...]
    entries: Tuple[SkillCatalogEntry, ...]

    def by_id(self):
        # type: () -> Dict[str, SkillCatalogEntry]
        return {entry.id: entry for entry in self.entries}

    def to_public_dict(self):
        # type: () -> Dict[str, Any]
        return {
            "roots": list(self.roots),
            "skill_count": len(self.entries),
            "skills": [entry.to_public_dict() for entry in self.entries],
        }

    def to_prompt_dict(self):
        # type: () -> Dict[str, Any]
        return {
            "skill_count": len(self.entries),
            "skills": [entry.to_prompt_dict() for entry in self.entries],
        }


@dataclass(frozen=True)
class SkillSpec:
    """Trusted skill roots and ID selection. Compatible with later #37 profiles."""

    roots: Tuple[str, ...]
    mandatory: Tuple[str, ...] = ()
    optional: Tuple[str, ...] = ()
    match_optional: bool = True
    max_file_bytes: int = DEFAULT_MAX_FILE_BYTES
    max_total_bytes: int = MAX_KNOWLEDGE_BYTES

    def __post_init__(self):
        if not isinstance(self.roots, tuple) or not all(
            isinstance(root, str) and root.strip() for root in self.roots
        ):
            raise SkillError("skill roots must be a tuple of non-empty path strings")
        if type(self.match_optional) is not bool:
            raise SkillError("match_optional must be a boolean")
        if (
            isinstance(self.max_file_bytes, bool)
            or not isinstance(self.max_file_bytes, int)
            or not 1 <= self.max_file_bytes <= MAX_KNOWLEDGE_BYTES
        ):
            raise SkillError(
                "max_file_bytes must be an integer in 1..{0}".format(MAX_KNOWLEDGE_BYTES)
            )
        if (
            isinstance(self.max_total_bytes, bool)
            or not isinstance(self.max_total_bytes, int)
            or not 1 <= self.max_total_bytes <= MAX_KNOWLEDGE_BYTES
        ):
            raise SkillError(
                "max_total_bytes must be an integer in 1..{0}".format(MAX_KNOWLEDGE_BYTES)
            )
        if self.max_file_bytes > self.max_total_bytes:
            raise SkillError("max_file_bytes must not exceed max_total_bytes")
        for name, ids in (("mandatory", self.mandatory), ("optional", self.optional)):
            if not isinstance(ids, tuple) or not all(isinstance(item, str) for item in ids):
                raise SkillError("{0} skill IDs must be a tuple of strings".format(name))
        seen = set()  # type: Set[str]
        for skill_id in self.mandatory + self.optional:
            validate_skill_id(skill_id)
            if skill_id in seen:
                raise SkillError(
                    "duplicate skill id {0!r}".format(skill_id),
                    stage="validate_id",
                )
            seen.add(skill_id)
        if len(self.mandatory) + len(self.optional) > MAX_KNOWLEDGE_ITEMS:
            raise SkillError(
                "skill selection exceeds the item bound",
                incomplete=True,
            )


@dataclass(frozen=True)
class SkillSelection:
    skill_id: str
    reference_id: str
    path: str
    mandatory: bool
    reason: str
    byte_length: int
    sha256: str
    rule_ids: Tuple[str, ...] = ()

    def to_public_dict(self):
        # type: () -> Dict[str, Any]
        return {
            "skill_id": self.skill_id,
            "reference_id": self.reference_id,
            "path": self.path,
            "mandatory": self.mandatory,
            "reason": self.reason,
            "byte_length": self.byte_length,
            "sha256": self.sha256,
            "rule_ids": list(self.rule_ids),
        }

    def as_knowledge_selection(self):
        # type: () -> KnowledgeSelection
        return KnowledgeSelection(
            path=self.path,
            mandatory=self.mandatory,
            byte_length=self.byte_length,
            sha256=self.sha256,
        )


@dataclass(frozen=True)
class SkillSkip:
    skill_id: str
    reference_id: str
    path: str
    reason: str
    estimated_bytes: Optional[int] = None
    mandatory: bool = False

    def to_public_dict(self):
        # type: () -> Dict[str, Any]
        return {
            "skill_id": self.skill_id,
            "reference_id": self.reference_id,
            "path": self.path,
            "reason": self.reason,
            "estimated_bytes": self.estimated_bytes,
            "mandatory": self.mandatory,
        }

    def as_knowledge_skip(self):
        # type: () -> KnowledgeSkip
        return KnowledgeSkip(
            path=self.path,
            reason=self.reason,
            estimated_bytes=self.estimated_bytes,
            mandatory=self.mandatory,
        )


@dataclass(frozen=True)
class PendingSupply:
    """Retrieved content that is not supplied until the tool result is delivered."""

    skill_id: str
    reference_id: str
    path: str
    content: str
    reason: str
    sha256: str
    byte_length: int
    tool_name: str


@dataclass(frozen=True)
class SkillToolResult:
    """Public tool outcome. Never includes skill bodies."""

    name: str
    skill_id: str
    reference_id: str
    status: str
    reason: str
    sha256: str = ""
    byte_length: int = 0

    def to_public_dict(self):
        # type: () -> Dict[str, Any]
        return {
            "name": self.name,
            "skill_id": self.skill_id,
            "reference_id": self.reference_id,
            "status": self.status,
            "reason": self.reason,
            "sha256": self.sha256,
            "byte_length": self.byte_length,
        }


@dataclass
class SkillManifest:
    """SHA256 manifest of catalog, initially loaded and dynamically supplied content."""

    roots: Tuple[str, ...]
    catalog: Tuple[SkillCatalogEntry, ...]
    selected: Tuple[SkillSelection, ...]
    skipped: Tuple[SkillSkip, ...]
    content_digest: str
    estimated_tokens: int
    available_bytes: Optional[int]
    output_reserve_tokens: int
    safety_margin_tokens: int
    already_used_bytes: int
    max_file_bytes: int
    max_total_bytes: int
    prompt_bytes: Optional[int] = None
    match_optional: bool = True
    tool_results: Tuple[SkillToolResult, ...] = ()
    rule_digest: str = ""

    def to_public_dict(self):
        # type: () -> Dict[str, Any]
        return {
            "kind": "skills",
            "roots": list(self.roots),
            "catalog": [entry.to_public_dict() for entry in self.catalog],
            "selected": [item.to_public_dict() for item in self.selected],
            "skipped": [item.to_public_dict() for item in self.skipped],
            "content_digest": self.content_digest,
            "rule_digest": self.rule_digest,
            "estimated_tokens": self.estimated_tokens,
            "available_bytes": self.available_bytes,
            "output_reserve_tokens": self.output_reserve_tokens,
            "safety_margin_tokens": self.safety_margin_tokens,
            "already_used_bytes": self.already_used_bytes,
            "max_file_bytes": self.max_file_bytes,
            "max_total_bytes": self.max_total_bytes,
            "prompt_bytes": self.prompt_bytes,
            "match_optional": self.match_optional,
            "selected_count": len(self.selected),
            "skipped_count": len(self.skipped),
            "tool_results": [item.to_public_dict() for item in self.tool_results],
        }

    def skip_summaries(self):
        # type: () -> Tuple[str, ...]
        return tuple("{0}:{1}".format(item.path, item.reason) for item in self.skipped)


@dataclass
class CombinedKnowledgeManifest:
    """Combined OAR-10 knowledge plus skill manifest for mixed roots."""

    knowledge: Optional[KnowledgeManifest]
    skills: Optional[SkillManifest]
    selected: Tuple[Any, ...]
    skipped: Tuple[Any, ...]
    content_digest: str

    def to_public_dict(self):
        # type: () -> Dict[str, Any]
        payload = {
            "kind": "combined",
            "content_digest": self.content_digest,
            "selected_count": len(self.selected),
            "skipped_count": len(self.skipped),
        }
        if self.knowledge is not None:
            payload["knowledge"] = self.knowledge.to_public_dict()
        if self.skills is not None:
            payload["skills"] = self.skills.to_public_dict()
        return payload

    def skip_summaries(self):
        # type: () -> Tuple[str, ...]
        out = []  # type: List[str]
        if self.knowledge is not None:
            out.extend(self.knowledge.skip_summaries())
        if self.skills is not None:
            out.extend(self.skills.skip_summaries())
        return tuple(out)


def _json_no_duplicates(pairs):
    # type: (List[Tuple[str, object]]) -> Dict[str, object]
    out = {}  # type: Dict[str, object]
    for key, value in pairs:
        if key in out:
            raise SkillError("duplicate JSON key {0!r}".format(key), stage="catalog")
        out[key] = value
    return out


def _reject_json_constant(value):
    raise SkillError("nonstandard JSON constant {0}".format(value), stage="catalog")


def _listdir_nofollow(dir_fd):
    # type: (int) -> List[str]
    try:
        names = os.listdir(dir_fd)
    except OSError as exc:
        raise SkillError(
            "cannot list skill directory: {0}".format(exc.strerror or exc),
            stage="catalog",
        ) from exc
    cleaned = []  # type: List[str]
    for name in names:
        if name in (".", ".."):
            continue
        if not isinstance(name, str):
            raise SkillError("skill directory name is not text", stage="catalog")
        if name.startswith("."):
            continue
        cleaned.append(name)
    cleaned.sort()
    return cleaned


def _stat_at(dir_fd, name):
    # type: (int, str) -> os.stat_result
    try:
        return os.stat(name, dir_fd=dir_fd, follow_symlinks=False)
    except OSError as exc:
        raise SkillError(
            "cannot stat skill path: {0}".format(exc.strerror or exc),
            stage="catalog",
            path=name,
        ) from exc


def _open_dir_at(dir_fd, name, *, root_display):
    # type: (int, str, str) -> int
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    try:
        return os.open(name, flags, dir_fd=dir_fd)
    except OSError as exc:
        if exc.errno in (errno.ELOOP, errno.EMLINK):
            raise SkillError(
                "symlink paths are not readable as skills",
                stage="catalog",
                path=name,
                root=root_display,
            ) from exc
        raise SkillError(
            "cannot open skill directory: {0}".format(exc.strerror or exc),
            stage="catalog",
            path=name,
            root=root_display,
        ) from exc


def _parse_skill_json(raw_text, *, directory, root_display):
    # type: (str, str, str) -> Dict[str, Any]
    try:
        raw = json.loads(
            raw_text,
            object_pairs_hook=_json_no_duplicates,
            parse_constant=_reject_json_constant,
        )
    except SkillError:
        raise
    except (ValueError, RecursionError) as exc:
        raise SkillError(
            "skill.json is not valid JSON",
            stage="catalog",
            path=directory + "/" + SKILL_JSON_NAME,
            root=root_display,
        ) from exc
    if not isinstance(raw, dict):
        raise SkillError("skill.json must be an object", stage="catalog")
    unknown = sorted(set(raw) - _SKILL_JSON_KEYS)
    if unknown:
        raise SkillError(
            "skill.json unknown key(s): {0}".format(", ".join(unknown)),
            stage="catalog",
        )
    return raw


def _parse_string_list(raw, *, what, limit, validator):
    # type: (object, str, int, Any) -> Tuple[str, ...]
    if raw is None:
        return ()
    if not isinstance(raw, list):
        raise SkillError("{0} must be an array".format(what), stage="catalog")
    if len(raw) > limit:
        raise SkillError("{0} exceeds {1} entries".format(what, limit), stage="catalog")
    out = []  # type: List[str]
    seen = set()  # type: Set[str]
    for item in raw:
        value = validator(item)
        if value in seen:
            raise SkillError("duplicate {0} {1!r}".format(what, value), stage="catalog")
        seen.add(value)
        out.append(value)
    return tuple(out)


def _parse_match(raw):
    # type: (object) -> Tuple[Tuple[str, ...], Tuple[str, ...]]
    if raw is None:
        return (), ()
    if not isinstance(raw, dict):
        raise SkillError("match must be an object", stage="catalog")
    unknown = sorted(set(raw) - _MATCH_KEYS)
    if unknown:
        raise SkillError(
            "match unknown key(s): {0}".format(", ".join(unknown)),
            stage="catalog",
        )

    def pattern(value):
        text = _bounded_text(value, what="match pattern", limit=128)
        if "\\" in text or ".." in text.split("/"):
            raise SkillError("match pattern is not a simple path/import token", stage="catalog")
        return text

    paths = _parse_string_list(
        raw.get("paths"), what="match.paths", limit=MAX_MATCH_PATTERNS, validator=pattern
    )
    imports = _parse_string_list(
        raw.get("imports"), what="match.imports", limit=MAX_MATCH_PATTERNS, validator=pattern
    )
    return paths, imports


def _parse_references(raw):
    # type: (object) -> Tuple[SkillReference, ...]
    if raw is None:
        return ()
    if not isinstance(raw, list):
        raise SkillError("references must be an array", stage="catalog")
    if len(raw) > MAX_REFERENCES:
        raise SkillError("references exceed {0} entries".format(MAX_REFERENCES), stage="catalog")
    out = []  # type: List[SkillReference]
    seen_ids = set()  # type: Set[str]
    seen_paths = set()  # type: Set[str]
    for item in raw:
        if not isinstance(item, dict):
            raise SkillError("reference must be an object", stage="catalog")
        unknown = sorted(set(item) - _REF_KEYS)
        if unknown:
            raise SkillError(
                "reference unknown key(s): {0}".format(", ".join(unknown)),
                stage="catalog",
            )
        ref_id = validate_skill_id(item.get("id"), what="reference id")
        path = validate_skill_relative_path(item.get("path"))
        if not path.startswith(REFERENCES_DIR + "/"):
            raise SkillError(
                "reference path must be under references/",
                stage="validate_path",
                path=path,
            )
        required = item.get("required", False)
        if type(required) is not bool:
            raise SkillError("reference.required must be a boolean", stage="catalog")
        description = item.get("description", "")
        if description is None:
            description = ""
        description = _bounded_text(
            description, what="reference description", limit=MAX_DESCRIPTION_CHARS, allow_empty=True
        )
        if ref_id in seen_ids or path in seen_paths:
            raise SkillError("duplicate reference id or path", stage="catalog")
        seen_ids.add(ref_id)
        seen_paths.add(path)
        out.append(
            SkillReference(
                id=ref_id, path=path, required=required, description=description
            )
        )
    return tuple(out)


def _load_one_skill(root_fd, directory, *, root_display, max_file_bytes):
    # type: (int, str, str, int) -> SkillCatalogEntry
    st = _stat_at(root_fd, directory)
    if stat.S_ISLNK(st.st_mode):
        raise SkillError(
            "symlink paths are not readable as skills",
            stage="catalog",
            path=directory,
            root=root_display,
        )
    if not stat.S_ISDIR(st.st_mode):
        raise SkillError(
            "skill catalog ignores non-directories only when listing; unexpected file",
            stage="catalog",
            path=directory,
            root=root_display,
        )
    skill_fd = _open_dir_at(root_fd, directory, root_display=root_display)
    try:
        names = set(_listdir_nofollow(skill_fd))
        allowed = {SKILL_MD_NAME, SKILL_JSON_NAME, REFERENCES_DIR}
        extra = sorted(names - allowed)
        if extra:
            raise SkillError(
                "skill directory contains unapproved entries: {0}".format(", ".join(extra)),
                stage="catalog",
                path=directory,
                root=root_display,
            )
        if SKILL_MD_NAME not in names:
            raise SkillError(
                "skill directory is missing SKILL.md",
                stage="catalog",
                path=directory,
                root=root_display,
            )
        md_rel = directory + "/" + SKILL_MD_NAME
        try:
            content, nbytes, digest = read_trusted_relative_file(
                root_fd,
                md_rel,
                max_file_bytes=max_file_bytes,
                mandatory=True,
                root_display=root_display,
                validate_path=validate_skill_relative_path,
            )
        except KnowledgeError as exc:
            raise SkillError(
                str(exc),
                stage=getattr(exc, "stage", "skills") or "skills",
                incomplete=True,
                path=md_rel,
                root=root_display,
            ) from exc
        del content
        meta = {
            "id": directory,
            "description": "",
            "tags": [],
            "match": {},
            "references": [],
            "rule_ids": [],
        }  # type: Dict[str, Any]
        if SKILL_JSON_NAME in names:
            json_rel = directory + "/" + SKILL_JSON_NAME
            try:
                raw_text, json_bytes, _json_digest = read_trusted_relative_file(
                    root_fd,
                    json_rel,
                    max_file_bytes=MAX_SKILL_JSON_BYTES,
                    mandatory=True,
                    root_display=root_display,
                    validate_path=lambda p: _validate_skill_json_path(p),
                )
            except KnowledgeError as exc:
                raise SkillError(
                    str(exc),
                    stage=getattr(exc, "stage", "skills") or "skills",
                    incomplete=True,
                    path=json_rel,
                    root=root_display,
                ) from exc
            del json_bytes
            meta = _parse_skill_json(
                raw_text, directory=directory, root_display=root_display
            )
        skill_id = validate_skill_id(meta.get("id", directory))
        if skill_id != directory:
            raise SkillError(
                "skill.json id must match the directory name",
                stage="catalog",
                path=directory,
                root=root_display,
            )
        description = meta.get("description", "")
        if description is None:
            description = ""
        description = _bounded_text(
            description, what="description", limit=MAX_DESCRIPTION_CHARS, allow_empty=True
        )
        tags = _parse_string_list(
            meta.get("tags"),
            what="tags",
            limit=MAX_TAGS,
            validator=lambda v: _bounded_text(v, what="tag", limit=64),
        )
        path_patterns, import_patterns = _parse_match(meta.get("match"))
        references = _parse_references(meta.get("references"))
        rule_ids = _parse_string_list(
            meta.get("rule_ids"),
            what="rule_ids",
            limit=MAX_RULE_IDS,
            validator=lambda v: validate_rule_id(v, skill_id=skill_id),
        )
        _folded = {}
        for _rule_id in rule_ids:
            _key = _rule_id.lower()
            if _key in _folded and _folded[_key] != _rule_id:
                raise SkillError(
                    "rule ids {0!r} and {1!r} in skill {2!r} collide "
                    "when case is ignored; rule identity is "
                    "case-sensitive and case-only duplicates are "
                    "ambiguous".format(_folded[_key], _rule_id, skill_id),
                    stage="catalog",
                    path=directory,
                    root=root_display,
                )
            _folded[_key] = _rule_id
        if REFERENCES_DIR in names:
            ref_st = _stat_at(skill_fd, REFERENCES_DIR)
            if stat.S_ISLNK(ref_st.st_mode) or not stat.S_ISDIR(ref_st.st_mode):
                raise SkillError(
                    "references must be a real directory",
                    stage="catalog",
                    path=directory + "/" + REFERENCES_DIR,
                    root=root_display,
                )
            ref_fd = _open_dir_at(skill_fd, REFERENCES_DIR, root_display=root_display)
            try:
                ref_names = _listdir_nofollow(ref_fd)
                declared = {ref.path.split("/", 1)[1] for ref in references}
                for ref_name in ref_names:
                    ref_stat = _stat_at(ref_fd, ref_name)
                    if stat.S_ISLNK(ref_stat.st_mode):
                        raise SkillError(
                            "symlink paths are not readable as skills",
                            stage="catalog",
                            path=directory + "/references/" + ref_name,
                            root=root_display,
                        )
                    if not stat.S_ISREG(ref_stat.st_mode) or not ref_name.endswith(".md"):
                        raise SkillError(
                            "references may contain only regular .md files",
                            stage="catalog",
                            path=directory + "/references/" + ref_name,
                            root=root_display,
                        )
                    if references and ref_name not in declared:
                        raise SkillError(
                            "undeclared reference file",
                            stage="catalog",
                            path=directory + "/references/" + ref_name,
                            root=root_display,
                        )
                if not references:
                    auto = []  # type: List[SkillReference]
                    for ref_name in ref_names:
                        ref_id = ref_name[:-3]
                        validate_skill_id(ref_id, what="reference id")
                        auto.append(
                            SkillReference(
                                id=ref_id,
                                path=REFERENCES_DIR + "/" + ref_name,
                                required=False,
                                description="",
                            )
                        )
                    references = tuple(auto)
            finally:
                os.close(ref_fd)
        return SkillCatalogEntry(
            id=skill_id,
            root=root_display,
            directory=directory,
            description=description,
            tags=tags,
            path_patterns=path_patterns,
            import_patterns=import_patterns,
            references=references,
            rule_ids=rule_ids,
            skill_md_sha256=digest,
            skill_md_bytes=nbytes,
        )
    finally:
        os.close(skill_fd)


def _validate_skill_json_path(path):
    # type: (str) -> str
    parts = path.split("/")
    if len(parts) != 2 or parts[1] != SKILL_JSON_NAME:
        raise SkillError(
            "skill metadata path must be <skill-id>/skill.json",
            stage="validate_path",
            path=path,
        )
    validate_skill_id(parts[0])
    return path


def build_skill_catalog(roots, *, max_file_bytes=DEFAULT_MAX_FILE_BYTES):
    # type: (Sequence[str], int) -> SkillCatalog
    if not roots:
        return SkillCatalog(roots=(), entries=())
    entries = []  # type: List[SkillCatalogEntry]
    seen_ids = {}  # type: Dict[str, str]
    seen_rules = {}  # type: Dict[str, Tuple[str, str]]
    resolved_roots = []  # type: List[str]
    for root in roots:
        try:
            root_path, root_fd = open_trusted_root(Path(root))
        except KnowledgeError as exc:
            raise SkillError(
                str(exc),
                stage=getattr(exc, "stage", "skills") or "skills",
                incomplete=bool(getattr(exc, "incomplete", False)),
                path=getattr(exc, "path", "") or "",
                root=str(root),
            ) from exc
        root_display = str(root_path)
        resolved_roots.append(root_display)
        try:
            names = _listdir_nofollow(root_fd)
            skill_dirs = []  # type: List[str]
            for name in names:
                st = _stat_at(root_fd, name)
                if stat.S_ISLNK(st.st_mode):
                    raise SkillError(
                        "symlink paths are not readable as skills",
                        stage="catalog",
                        path=name,
                        root=root_display,
                    )
                if stat.S_ISDIR(st.st_mode):
                    skill_dirs.append(name)
                elif name == "README.md" and stat.S_ISREG(st.st_mode):
                    continue
                else:
                    raise SkillError(
                        "skill root contains unapproved entries",
                        stage="catalog",
                        path=name,
                        root=root_display,
                    )
            if len(entries) + len(skill_dirs) > MAX_CATALOG_SKILLS:
                raise SkillError(
                    "skill catalog exceeds {0} skills".format(MAX_CATALOG_SKILLS),
                    stage="catalog",
                    incomplete=True,
                )
            for directory in skill_dirs:
                validate_skill_id(directory)
                entry = _load_one_skill(
                    root_fd,
                    directory,
                    root_display=root_display,
                    max_file_bytes=max_file_bytes,
                )
                if entry.id in seen_ids:
                    raise SkillError(
                        "duplicate skill id {0!r}".format(entry.id),
                        stage="catalog",
                    )
                seen_ids[entry.id] = root_display
                for rule_id in entry.rule_ids:
                    folded = rule_id.lower()
                    if folded in seen_rules:
                        other_id, other_skill = seen_rules[folded]
                        if other_id == rule_id:
                            raise SkillError(
                                "duplicate rule id {0!r} declared by "
                                "skills {1!r} and {2!r}".format(
                                    rule_id, other_skill, entry.id
                                ),
                                stage="catalog",
                            )
                        raise SkillError(
                            "rule ids {0!r} (skill {1!r}) and {2!r} "
                            "(skill {3!r}) collide when case is "
                            "ignored; rule identity is case-sensitive "
                            "and case-only duplicates are ambiguous".format(
                                other_id, other_skill, rule_id, entry.id
                            ),
                            stage="catalog",
                        )
                    seen_rules[folded] = (rule_id, entry.id)
                entries.append(entry)
        finally:
            os.close(root_fd)
    return SkillCatalog(roots=tuple(resolved_roots), entries=tuple(entries))


def _changed_paths(review):
    # type: (Optional[ReviewInput]) -> Tuple[str, ...]
    if review is None:
        return ()
    return tuple(review.changed_paths or ())


def _added_diff_text(review):
    # type: (Optional[ReviewInput]) -> str
    if review is None or not review.diff:
        return ""
    lines = []  # type: List[str]
    for line in review.diff.splitlines():
        if line.startswith("+") and not line.startswith("+++"):
            lines.append(line[1:])
    return "\n".join(lines)


def _path_matches(changed, patterns):
    # type: (Sequence[str], Sequence[str]) -> bool
    if not patterns:
        return False
    for path in changed:
        base = path.rsplit("/", 1)[-1]
        for pattern in patterns:
            if (
                fnmatch.fnmatch(path, pattern)
                or fnmatch.fnmatch(base, pattern)
                or path == pattern
            ):
                return True
            if pattern.endswith("/") and path.startswith(pattern):
                return True
    return False


def _import_matches(diff_text, patterns):
    # type: (str, Sequence[str]) -> bool
    if not patterns or not diff_text:
        return False
    for pattern in patterns:
        try:
            regex = re.compile(_IMPORT_RE_TMPL.format(re.escape(pattern)))
        except re.error:
            continue
        if regex.search(diff_text):
            return True
    return False


def skill_matches_review(entry, review):
    # type: (SkillCatalogEntry, Optional[ReviewInput]) -> bool
    if not entry.path_patterns and not entry.import_patterns:
        return False
    if _path_matches(_changed_paths(review), entry.path_patterns):
        return True
    if _import_matches(_added_diff_text(review), entry.import_patterns):
        return True
    return False


def _item_name(skill_id, rel):
    # type: (str, str) -> str
    name = "skill/{0}/{1}".format(skill_id, rel)
    if len(name) > MAX_KNOWLEDGE_NAME_CHARS:
        raise SkillError("skill item name exceeds the bound", path=name)
    return name


def _catalog_item(catalog):
    # type: (SkillCatalog) -> KnowledgeItem
    payload = json.dumps(catalog.to_prompt_dict(), ensure_ascii=False, sort_keys=True)
    return KnowledgeItem(name=CATALOG_ITEM_NAME, content=payload, mandatory=True)


def manifest_to_summary(manifest):
    # type: (SkillManifest) -> str
    lines = [
        "oar skill-load",
        "roots={0}".format(",".join(manifest.roots)),
        "catalog_count={0}".format(len(manifest.catalog)),
        "selected_count={0}".format(len(manifest.selected)),
        "skipped_count={0}".format(len(manifest.skipped)),
        "content_digest={0}".format(manifest.content_digest),
        "rule_digest={0}".format(manifest.rule_digest),
        "estimated_tokens={0}".format(manifest.estimated_tokens),
        "available_bytes={0}".format(manifest.available_bytes),
        "prompt_bytes={0}".format(manifest.prompt_bytes),
        "match_optional={0}".format("true" if manifest.match_optional else "false"),
    ]
    for entry in manifest.catalog:
        lines.append(
            "catalog id={0} tags={1} refs={2}".format(
                entry.id, ",".join(entry.tags) or "-", len(entry.references)
            )
        )
    for sel in manifest.selected:
        kind = "mandatory" if sel.mandatory else "optional"
        lines.append(
            "selected skill={0} ref={1} path={2} kind={3} reason={4} "
            "bytes={5} sha256={6}".format(
                sel.skill_id,
                sel.reference_id or "-",
                sel.path,
                kind,
                sel.reason,
                sel.byte_length,
                sel.sha256,
            )
        )
    for skip in manifest.skipped:
        kind = "mandatory" if skip.mandatory else "optional"
        est = str(skip.estimated_bytes) if skip.estimated_bytes is not None else "-"
        lines.append(
            "skipped skill={0} ref={1} path={2} kind={3} reason={4} "
            "estimated_bytes={5}".format(
                skip.skill_id,
                skip.reference_id or "-",
                skip.path,
                kind,
                skip.reason,
                est,
            )
        )
    return "\n".join(lines) + "\n"


@dataclass
class SkillKnowledgeProvider:
    """Load mandatory skills and deterministically selected optional skills."""

    spec: SkillSpec
    budget: ContextBudget = field(default_factory=ContextBudget)
    extra_system: str = ""
    _last_manifest: Optional[SkillManifest] = field(default=None, init=False, repr=False)
    _catalog: Optional[SkillCatalog] = field(default=None, init=False, repr=False)
    _items: Tuple[KnowledgeItem, ...] = field(default=(), init=False, repr=False)
    _snapshot: Dict[Tuple[str, str], str] = field(default_factory=dict, init=False, repr=False)
    _tool_results: List[SkillToolResult] = field(default_factory=list, init=False, repr=False)
    _review: Optional[ReviewInput] = field(default=None, init=False, repr=False)
    _prior_items: Tuple[KnowledgeItem, ...] = field(default=(), init=False, repr=False)
    _pending: List["PendingSupply"] = field(default_factory=list, init=False, repr=False)
    _max_tool_result_bytes: Optional[int] = field(default=None, init=False, repr=False)

    @property
    def last_manifest(self):
        return self._last_manifest

    @property
    def catalog(self):
        return self._catalog

    def load(self, review):
        # type: (ReviewInput) -> Tuple[KnowledgeItem, ...]
        items, _manifest = self.load_with_manifest(review)
        return items

    def load_with_manifest(
        self,
        review=None,  # type: Optional[ReviewInput]
        prior_items=(),  # type: Tuple[KnowledgeItem, ...]
        include_mandatory=True,  # type: bool
        include_optional=True,  # type: bool
    ):
        # type: (...) -> Tuple[Tuple[KnowledgeItem, ...], SkillManifest]
        self._last_manifest = None
        if include_mandatory:
            self._tool_results = []
            self._snapshot = {}
            self._pending = []
        if review is not None:
            self._review = review
        catalog = self._catalog
        if catalog is None or include_mandatory:
            catalog = build_skill_catalog(
                self.spec.roots, max_file_bytes=self.spec.max_file_bytes
            )
            self._catalog = catalog
            self._snapshot = self._build_content_snapshot(catalog)
        by_id = catalog.by_id()
        self._prior_items = tuple(prior_items)
        selected_items = list(prior_items)  # type: List[KnowledgeItem]
        skill_items = []  # type: List[KnowledgeItem]
        selections = []  # type: List[SkillSelection]
        skipped = []  # type: List[SkillSkip]
        used = 0
        for prior in prior_items:
            if prior.name == CATALOG_ITEM_NAME or prior.name.startswith("skill/"):
                used += estimate_bytes(prior.content)

        catalog_item = _catalog_item(catalog)
        catalog_bytes = estimate_bytes(catalog_item.content)

        def would_fit(item, nbytes):
            if used + nbytes > self.spec.max_total_bytes:
                return False
            if len(selected_items) + 1 > MAX_KNOWLEDGE_ITEMS:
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
            available = self.budget.available_bytes()
            if available is None:
                return True
            return used + nbytes <= available

        def read_skill_file(entry, rel, *, mandatory):
            root_path, root_fd = open_trusted_root(Path(entry.root))
            try:
                full = entry.directory + "/" + rel
                return read_trusted_relative_file(
                    root_fd,
                    full,
                    max_file_bytes=self.spec.max_file_bytes,
                    mandatory=mandatory,
                    root_display=str(root_path),
                    validate_path=validate_skill_relative_path,
                )
            finally:
                os.close(root_fd)

        def select_file(
            entry,
            rel,
            reference_id,
            *,
            mandatory,
            reason,
        ):
            nonlocal used
            path_label = _item_name(entry.id, rel)
            try:
                content, nbytes, digest = read_skill_file(
                    entry, rel, mandatory=mandatory
                )
            except KnowledgeError as exc:
                if mandatory:
                    raise SkillError(
                        str(exc),
                        stage=getattr(exc, "stage", "skills") or "skills",
                        incomplete=True,
                        path=path_label,
                        root=entry.root,
                    ) from exc
                skipped.append(
                    SkillSkip(
                        skill_id=entry.id,
                        reference_id=reference_id,
                        path=path_label,
                        reason="missing"
                        if "missing" in str(exc)
                        else "unreadable",
                        mandatory=False,
                    )
                )
                return False
            item = KnowledgeItem(name=path_label, content=content, mandatory=mandatory)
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
                                tuple(k for k in candidate if k.mandatory),
                                self.extra_system,
                            )
                        except ValueError:
                            estimated_input = None
                            estimated_mandatory = None
                    raise SkillError(
                        "mandatory skill exceeds remaining context budget; not truncated",
                        stage="budget",
                        incomplete=True,
                        path=path_label,
                        root=entry.root,
                        estimated_input_tokens=estimated_input,
                        estimated_mandatory_tokens=estimated_mandatory,
                    )
                skipped.append(
                    SkillSkip(
                        skill_id=entry.id,
                        reference_id=reference_id,
                        path=path_label,
                        reason="budget",
                        estimated_bytes=nbytes,
                        mandatory=False,
                    )
                )
                return False
            selected_items.append(item)
            skill_items.append(item)
            selections.append(
                SkillSelection(
                    skill_id=entry.id,
                    reference_id=reference_id,
                    path=path_label,
                    mandatory=mandatory,
                    reason=reason,
                    byte_length=nbytes,
                    sha256=digest,
                    rule_ids=entry.rule_ids,
                )
            )
            used += nbytes
            return True

        def classify_read_error(exc):
            msg = str(exc)
            if "exceeds max_file_bytes" in msg:
                return "oversized_file"
            if "missing" in msg:
                return "missing"
            if "symlink" in msg:
                return "symlink"
            if "UTF-8" in msg:
                return "invalid_encoding"
            return "unreadable"

        def defer_optional_refs(entry):
            for ref in entry.references:
                if not ref.required:
                    skipped.append(
                        SkillSkip(
                            skill_id=entry.id,
                            reference_id=ref.id,
                            path=_item_name(entry.id, ref.path),
                            reason="deferred_retrieval",
                            mandatory=False,
                        )
                    )

        def select_mandatory_skill(entry, reason):
            ok = select_file(
                entry,
                SKILL_MD_NAME,
                "",
                mandatory=True,
                reason=reason,
            )
            if not ok:
                return
            for ref in entry.references:
                if ref.required:
                    select_file(
                        entry,
                        ref.path,
                        ref.id,
                        mandatory=True,
                        reason="required_reference",
                    )
                else:
                    skipped.append(
                        SkillSkip(
                            skill_id=entry.id,
                            reference_id=ref.id,
                            path=_item_name(entry.id, ref.path),
                            reason="deferred_retrieval",
                            mandatory=False,
                        )
                    )

        def select_optional_skill_group(entry, reason):
            nonlocal used
            group = [(SKILL_MD_NAME, "", reason)]
            for ref in entry.references:
                if ref.required:
                    group.append((ref.path, ref.id, "required_reference"))
            loaded = []
            fail_reason = None
            fail_bytes = None
            for rel, ref_id, file_reason in group:
                path_label = _item_name(entry.id, rel)
                try:
                    content, nbytes, digest = read_skill_file(
                        entry, rel, mandatory=False
                    )
                except KnowledgeError as exc:
                    kind = classify_read_error(exc)
                    if ref_id:
                        fail_reason = "required_reference_{0}".format(kind)
                    else:
                        fail_reason = kind
                    fail_bytes = None
                    break
                item = KnowledgeItem(
                    name=path_label, content=content, mandatory=False
                )
                loaded.append((item, nbytes, digest, ref_id, path_label, file_reason))
            if fail_reason is None:
                snapshot_selected = list(selected_items)
                snapshot_used = used
                for item, nbytes, digest, ref_id, path_label, file_reason in loaded:
                    if not would_fit(item, nbytes):
                        fail_reason = (
                            "required_reference_budget"
                            if ref_id
                            else "budget"
                        )
                        fail_bytes = nbytes
                        break
                    selected_items.append(item)
                    used += nbytes
                selected_items[:] = snapshot_selected
                used = snapshot_used
            if fail_reason is not None:
                skipped.append(
                    SkillSkip(
                        skill_id=entry.id,
                        reference_id="",
                        path=_item_name(entry.id, SKILL_MD_NAME),
                        reason=fail_reason,
                        estimated_bytes=fail_bytes,
                        mandatory=False,
                    )
                )
                return
            for item, nbytes, digest, ref_id, path_label, file_reason in loaded:
                selected_items.append(item)
                skill_items.append(item)
                selections.append(
                    SkillSelection(
                        skill_id=entry.id,
                        reference_id=ref_id,
                        path=path_label,
                        mandatory=False,
                        reason=file_reason,
                        byte_length=nbytes,
                        sha256=digest,
                        rule_ids=entry.rule_ids,
                    )
                )
                used += nbytes
            defer_optional_refs(entry)

        if include_mandatory:
            # Catalog metadata is mandatory supplied context when skills are configured.
            if not would_fit(catalog_item, catalog_bytes):
                raise SkillError(
                    "mandatory skill catalog exceeds remaining context budget; not truncated",
                    stage="budget",
                    incomplete=True,
                    path=CATALOG_ITEM_NAME,
                )
            selected_items.append(catalog_item)
            skill_items.append(catalog_item)
            selections.append(
                SkillSelection(
                    skill_id="",
                    reference_id="",
                    path=CATALOG_ITEM_NAME,
                    mandatory=True,
                    reason="catalog",
                    byte_length=catalog_bytes,
                    sha256=hashlib.sha256(catalog_item.content.encode("utf-8")).hexdigest(),
                )
            )
            used += catalog_bytes

            for skill_id in self.spec.mandatory:
                entry = by_id.get(skill_id)
                if entry is None:
                    raise SkillError(
                        "mandatory skill is missing from the catalog",
                        stage="catalog",
                        incomplete=True,
                        path=skill_id,
                    )
                select_mandatory_skill(entry, "mandatory")

        if include_optional:
            optional_ids = list(self.spec.optional)
            if not optional_ids and self.spec.match_optional:
                optional_ids = [
                    entry.id
                    for entry in catalog.entries
                    if entry.id not in self.spec.mandatory
                    and (entry.path_patterns or entry.import_patterns)
                ]
            seen_optional = set(self.spec.mandatory)
            for skill_id in optional_ids:
                if skill_id in seen_optional:
                    continue
                seen_optional.add(skill_id)
                entry = by_id.get(skill_id)
                if entry is None:
                    skipped.append(
                        SkillSkip(
                            skill_id=skill_id,
                            reference_id="",
                            path=skill_id,
                            reason="missing",
                            mandatory=False,
                        )
                    )
                    continue
                has_match_rules = bool(entry.path_patterns or entry.import_patterns)
                if (
                    self.spec.match_optional
                    and has_match_rules
                    and not skill_matches_review(entry, review)
                ):
                    skipped.append(
                        SkillSkip(
                            skill_id=entry.id,
                            reference_id="",
                            path=_item_name(entry.id, SKILL_MD_NAME),
                            reason="no_match",
                            mandatory=False,
                        )
                    )
                    continue
                reason = "optional"
                if has_match_rules and skill_matches_review(entry, review):
                    reason = "path_or_import_match"
                elif not self.spec.optional and has_match_rules:
                    reason = "path_or_import_match"
                select_optional_skill_group(entry, reason)

        # Unselected catalog skills remain available for later #55 retrieval.
        selected_ids = {item.skill_id for item in selections if item.skill_id}
        skipped_ids = {item.skill_id for item in skipped if item.skill_id}
        if include_optional:
            for entry in catalog.entries:
                if entry.id in selected_ids or entry.id in skipped_ids:
                    continue
                if entry.id in self.spec.mandatory:
                    continue
                skipped.append(
                    SkillSkip(
                        skill_id=entry.id,
                        reference_id="",
                        path=_item_name(entry.id, SKILL_MD_NAME),
                        reason="not_selected",
                        mandatory=False,
                    )
                )

        items = tuple(skill_items)
        prompt_bytes = None  # type: Optional[int]
        if review is not None:
            try:
                prompt_bytes = measure_prompt_bytes(
                    review, tuple(selected_items), self.extra_system
                )
            except ValueError as exc:
                raise SkillError(
                    "selected skills are not encodable in the prompt",
                    stage="budget",
                    incomplete=True,
                ) from exc
            if not prompt_fits_context(
                prompt_bytes,
                self.budget.context_limit_tokens,
                **self.budget.fit_kwargs()
            ):
                raise SkillError(
                    "mandatory skill exceeds remaining context budget; not truncated",
                    stage="budget",
                    incomplete=True,
                    estimated_input_tokens=prompt_bytes,
                )

        available_reported = self.budget.available_bytes() if review is None else None
        if review is not None and self.budget.context_limit_tokens is not None:
            available_reported = max(
                0,
                self.budget.context_limit_tokens
                - self.budget.output_reserve_tokens
                - self.budget.safety_margin_tokens
                - (prompt_bytes or 0),
            )

        digest_items = tuple(skill_items)
        manifest = SkillManifest(
            roots=catalog.roots,
            catalog=catalog.entries,
            selected=tuple(selections),
            skipped=tuple(skipped),
            content_digest=digest_knowledge(digest_items),
            estimated_tokens=used,
            available_bytes=available_reported,
            output_reserve_tokens=self.budget.output_reserve_tokens,
            safety_margin_tokens=self.budget.safety_margin_tokens,
            already_used_bytes=self.budget.already_used_bytes,
            max_file_bytes=self.spec.max_file_bytes,
            max_total_bytes=self.spec.max_total_bytes,
            prompt_bytes=prompt_bytes,
            match_optional=self.spec.match_optional,
            tool_results=tuple(self._tool_results),
        )
        _records, _citable, rule_digest = collect_supplied_rules(items, manifest)
        manifest.rule_digest = rule_digest
        self._items = items
        self._last_manifest = manifest
        return items, manifest

    def _build_content_snapshot(self, catalog):
        # type: (SkillCatalog) -> Dict[Tuple[str, str], str]
        snapshot = {}  # type: Dict[Tuple[str, str], str]
        for entry in catalog.entries:
            snapshot[(entry.id, SKILL_MD_NAME)] = entry.skill_md_sha256
            for ref in entry.references:
                try:
                    _content, _nbytes, digest = self._read_catalog_file(
                        entry, ref.path, mandatory=False
                    )
                except KnowledgeError:
                    snapshot[(entry.id, ref.path)] = ""
                    continue
                snapshot[(entry.id, ref.path)] = digest
        return snapshot

    def _read_catalog_file(self, entry, rel, *, mandatory):
        # type: (SkillCatalogEntry, str, bool) -> Tuple[str, int, str]
        root_path, root_fd = open_trusted_root(Path(entry.root))
        try:
            full = entry.directory + "/" + rel
            return read_trusted_relative_file(
                root_fd,
                full,
                max_file_bytes=self.spec.max_file_bytes,
                mandatory=mandatory,
                root_display=str(root_path),
                validate_path=validate_skill_relative_path,
            )
        finally:
            os.close(root_fd)

    def _record_tool_result(self, result):
        # type: (SkillToolResult) -> None
        self._tool_results.append(result)
        if self._last_manifest is not None:
            self._last_manifest.tool_results = tuple(self._tool_results)

    def _supplied_item(self, path_label):
        # type: (str) -> Optional[KnowledgeItem]
        for item in self._items:
            if item.name == path_label:
                return item
        return None

    def _pending_supply(self, path_label):
        # type: (str) -> Optional[PendingSupply]
        for item in self._pending:
            if item.path == path_label:
                return item
        return None

    def _known_content(self, path_label):
        # type: (str) -> Optional[str]
        item = self._supplied_item(path_label)
        if item is not None:
            return item.content
        pending = self._pending_supply(path_label)
        if pending is not None:
            return pending.content
        return None

    def reconcile_fitted_items(self, fitted_names):
        # type: (Sequence[str]) -> None
        """Drop optional items the engine pruned before the prompt was sent."""
        if self._last_manifest is None:
            return
        fitted = set(fitted_names)
        kept = []  # type: List[KnowledgeItem]
        removed = []  # type: List[KnowledgeItem]
        for item in self._items:
            if item.mandatory or item.name in fitted:
                kept.append(item)
            else:
                removed.append(item)
        if not removed:
            return
        removed_names = set(item.name for item in removed)
        selected = []  # type: List[SkillSelection]
        skipped = list(self._last_manifest.skipped)
        skipped_paths = set(skip.path for skip in skipped)
        for selection in self._last_manifest.selected:
            if selection.path in removed_names and not selection.mandatory:
                if selection.path not in skipped_paths:
                    skipped.append(
                        SkillSkip(
                            skill_id=selection.skill_id,
                            reference_id=selection.reference_id,
                            path=selection.path,
                            reason="budget",
                            estimated_bytes=selection.byte_length,
                            mandatory=False,
                        )
                    )
                    skipped_paths.add(selection.path)
                continue
            selected.append(selection)
        self._items = tuple(kept)
        self._last_manifest.selected = tuple(selected)
        self._last_manifest.skipped = tuple(skipped)
        self._last_manifest.content_digest = digest_knowledge(self._items)
        self._last_manifest.estimated_tokens = sum(
            estimate_bytes(item.content) for item in self._items
        )

    def _stage_supply(
        self,
        *,
        skill_id,
        reference_id,
        path,
        content,
        reason,
        sha256,
        byte_length,
        tool_name,
    ):
        # type: (...) -> None
        if self._supplied_item(path) is not None or self._pending_supply(path) is not None:
            return
        self._pending.append(
            PendingSupply(
                skill_id=skill_id,
                reference_id=reference_id,
                path=path,
                content=content,
                reason=reason,
                sha256=sha256,
                byte_length=byte_length,
                tool_name=tool_name,
            )
        )

    def _tool_result_fits(self, payload):
        # type: (str) -> bool
        if self._max_tool_result_bytes is None:
            return True
        return len(payload.encode("utf-8")) <= self._max_tool_result_bytes

    def commit_pending_supplies(self):
        # type: () -> None
        """Record staged retrievals after the controller delivered the result."""
        pending = list(self._pending)
        self._pending = []
        delivered = set()  # type: set
        for item in pending:
            if self._supplied_item(item.path) is None:
                self.record_supplied(
                    skill_id=item.skill_id,
                    content=item.content,
                    reference_id=item.reference_id,
                    reason=item.reason,
                    mandatory=False,
                )
            delivered.add((item.tool_name, item.skill_id, item.reference_id))
        updated = []  # type: List[SkillToolResult]
        for result in self._tool_results:
            key = (result.name, result.skill_id, result.reference_id)
            if result.status == "retrieved" and key in delivered:
                updated.append(
                    SkillToolResult(
                        name=result.name,
                        skill_id=result.skill_id,
                        reference_id=result.reference_id,
                        status="supplied",
                        reason=result.reason,
                        sha256=result.sha256,
                        byte_length=result.byte_length,
                    )
                )
            else:
                updated.append(result)
        self._tool_results = updated
        if self._last_manifest is not None:
            self._last_manifest.tool_results = tuple(self._tool_results)

    def abort_pending_supplies(self):
        # type: () -> None
        """Drop undelivered retrievals so failed tool turns are not supplies."""
        self._pending = []
        updated = []  # type: List[SkillToolResult]
        for result in self._tool_results:
            if result.status == "retrieved":
                updated.append(
                    SkillToolResult(
                        name=result.name,
                        skill_id=result.skill_id,
                        reference_id=result.reference_id,
                        status="undelivered",
                        reason="undelivered",
                        sha256=result.sha256,
                        byte_length=result.byte_length,
                    )
                )
            else:
                updated.append(result)
        self._tool_results = updated
        if self._last_manifest is not None:
            self._last_manifest.tool_results = tuple(self._tool_results)

    def snapshot_attempt_state(self):
        """Deep-copy attempt-local supply state for #79 recovery.

        The catalog/content snapshot and the initially supplied items
        are the immutable attempt baseline; dynamic retrievals, tool
        results and manifest mutations during one attempt must not
        leak citations or supplies into a restarted attempt.
        """
        return {
            "items": copy.deepcopy(self._items),
            "manifest": copy.deepcopy(self._last_manifest),
            "tool_results": copy.deepcopy(self._tool_results),
            "pending": copy.deepcopy(self._pending),
            "prior_items": copy.deepcopy(self._prior_items),
        }

    def restore_attempt_state(self, snapshot):
        """Restore the baseline captured by :meth:`snapshot_attempt_state`.

        The snapshot itself is deep-copied again so it stays pristine
        if a further retry needs the same baseline.
        """
        if not isinstance(snapshot, dict):
            return
        self._items = copy.deepcopy(snapshot.get("items") or ())
        self._last_manifest = copy.deepcopy(snapshot.get("manifest"))
        self._tool_results = copy.deepcopy(
            snapshot.get("tool_results") or []
        )
        self._pending = copy.deepcopy(snapshot.get("pending") or [])
        self._prior_items = copy.deepcopy(
            snapshot.get("prior_items") or ()
        )

    def _would_fit_optional(self, extra_items, nbytes):
        # type: (Sequence[KnowledgeItem], int) -> bool
        used = 0
        pending_items = tuple(
            KnowledgeItem(name=item.path, content=item.content, mandatory=False)
            for item in self._pending
        )
        current = self._prior_items + self._items + pending_items
        for existing in current:
            used += estimate_bytes(existing.content)
        extra = tuple(extra_items)
        if used + nbytes > self.spec.max_total_bytes:
            return False
        if len(current) + len(extra) > MAX_KNOWLEDGE_ITEMS:
            return False
        review = self._review
        if review is not None:
            candidate = current + extra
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
        available = self.budget.available_bytes()
        if available is None:
            return True
        return used + nbytes <= available

    def _deny_optional(self, *, name, skill_id, reference_id, path, reason, nbytes=None):
        # type: (...) -> str
        if self._last_manifest is not None:
            already = False
            for skip in self._last_manifest.skipped:
                if skip.path == path:
                    already = True
                    break
            if not already:
                self._last_manifest.skipped = self._last_manifest.skipped + (
                    SkillSkip(
                        skill_id=skill_id,
                        reference_id=reference_id,
                        path=path,
                        reason=reason,
                        estimated_bytes=nbytes,
                        mandatory=False,
                    ),
                )
        self._record_tool_result(
            SkillToolResult(
                name=name,
                skill_id=skill_id,
                reference_id=reference_id,
                status="denied",
                reason=reason,
                byte_length=nbytes or 0,
            )
        )
        payload = {
            "ok": False,
            "denied": True,
            "skill_id": skill_id,
            "reference_id": reference_id,
            "reason": reason,
        }
        return json.dumps(payload, ensure_ascii=False, sort_keys=True)

    def _require_snapshot_digest(self, skill_id, rel, digest):
        # type: (str, str, str) -> None
        expected = self._snapshot.get((skill_id, rel))
        if not expected:
            raise SkillError(
                "skill content is missing from the run snapshot",
                stage="retrieve",
                incomplete=True,
                path=_item_name(skill_id, rel),
            )
        if digest != expected:
            raise SkillError(
                "skill content changed after the run snapshot",
                stage="retrieve",
                incomplete=True,
                path=_item_name(skill_id, rel),
            )

    def _read_verified(self, entry, rel, *, mandatory):
        # type: (SkillCatalogEntry, str, bool) -> Tuple[str, int, str]
        path_label = _item_name(entry.id, rel)
        try:
            content, nbytes, digest = self._read_catalog_file(
                entry, rel, mandatory=mandatory
            )
        except KnowledgeError as exc:
            raise SkillError(
                str(exc),
                stage=getattr(exc, "stage", "retrieve") or "retrieve",
                incomplete=True,
                path=path_label,
                root=entry.root,
            ) from exc
        self._require_snapshot_digest(entry.id, rel, digest)
        known = self._known_content(path_label)
        if known is not None and known != content:
            raise SkillError(
                "skill content changed after the run snapshot",
                stage="retrieve",
                incomplete=True,
                path=path_label,
            )
        return content, nbytes, digest

    def retrieve_skill(self, skill_id):
        # type: (object) -> str
        if self._last_manifest is None or self._catalog is None:
            raise SkillError("cannot retrieve a skill before a catalog load")
        skill_id = validate_skill_id(skill_id)
        entry = self._catalog.by_id().get(skill_id)
        if entry is None:
            raise SkillError("unknown skill id", path=str(skill_id), stage="retrieve")
        optional = skill_id not in self.spec.mandatory
        group = [(SKILL_MD_NAME, "", "dynamic_retrieval")]
        for ref in entry.references:
            if ref.required:
                group.append((ref.path, ref.id, "required_reference"))
        loaded = []  # type: List[Tuple[str, str, str, int, str]]
        pending_bytes = 0
        pending_items = []  # type: List[KnowledgeItem]
        for rel, ref_id, reason in group:
            try:
                content, nbytes, digest = self._read_verified(
                    entry, rel, mandatory=not optional
                )
            except SkillError as exc:
                message = str(exc)
                missing = "missing" in message
                unreadable = "unreadable" in message or "symlink" in message
                if optional and (missing or unreadable):
                    return self._deny_optional(
                        name="get_skill",
                        skill_id=entry.id,
                        reference_id=ref_id,
                        path=_item_name(entry.id, rel),
                        reason="missing" if missing else "unreadable",
                    )
                raise
            path_label = _item_name(entry.id, rel)
            loaded.append((rel, ref_id, content, nbytes, digest, reason))
            if self._known_content(path_label) is None:
                pending_items.append(
                    KnowledgeItem(name=path_label, content=content, mandatory=False)
                )
                pending_bytes += nbytes
        if pending_items:
            if pending_bytes and not self._would_fit_optional(
                tuple(pending_items), pending_bytes
            ):
                if optional:
                    return self._deny_optional(
                        name="get_skill",
                        skill_id=entry.id,
                        reference_id="",
                        path=_item_name(entry.id, SKILL_MD_NAME),
                        reason="budget",
                        nbytes=pending_bytes,
                    )
                raise SkillError(
                    "mandatory skill exceeds remaining context budget; not truncated",
                    stage="budget",
                    incomplete=True,
                    path=_item_name(entry.id, SKILL_MD_NAME),
                    root=entry.root,
                )
        refs = []  # type: List[Dict[str, Any]]
        skill_payload = None  # type: Optional[Dict[str, Any]]
        staged = []  # type: List[Tuple[str, str, str, int, str, str]]
        for rel, ref_id, content, nbytes, digest, reason in loaded:
            path_label = _item_name(entry.id, rel)
            already = self._supplied_item(path_label) is not None
            if not already:
                staged.append((path_label, ref_id, content, nbytes, digest, reason))
            item = {
                "id": ref_id,
                "sha256": digest,
                "bytes": nbytes,
                "content": content,
                "rule_ids": list(entry.rule_ids),
            }
            if ref_id:
                refs.append(item)
            else:
                skill_payload = {
                    "sha256": digest,
                    "bytes": nbytes,
                    "content": content,
                }
        payload = {
            "ok": True,
            "skill_id": entry.id,
            "sha256": skill_payload["sha256"] if skill_payload else "",
            "bytes": skill_payload["bytes"] if skill_payload else 0,
            "content": skill_payload["content"] if skill_payload else "",
            "required_references": refs,
            "rule_ids": list(entry.rule_ids),
            "understood": False,
        }
        encoded = json.dumps(payload, ensure_ascii=False, sort_keys=True)
        if not self._tool_result_fits(encoded):
            if optional:
                return self._deny_optional(
                    name="get_skill",
                    skill_id=entry.id,
                    reference_id="",
                    path=_item_name(entry.id, SKILL_MD_NAME),
                    reason="result_overflow",
                    nbytes=len(encoded.encode("utf-8")),
                )
            raise SkillError(
                "tool result exceeds size limit",
                stage="retrieve",
                incomplete=True,
                path=_item_name(entry.id, SKILL_MD_NAME),
            )
        for path_label, ref_id, content, nbytes, digest, reason in staged:
            self._stage_supply(
                skill_id=entry.id,
                reference_id=ref_id,
                path=path_label,
                content=content,
                reason=reason,
                sha256=digest,
                byte_length=nbytes,
                tool_name="get_skill",
            )
            self._record_tool_result(
                SkillToolResult(
                    name="get_skill",
                    skill_id=entry.id,
                    reference_id=ref_id,
                    status="retrieved",
                    reason=reason,
                    sha256=digest,
                    byte_length=nbytes,
                )
            )
        for rel, ref_id, content, nbytes, digest, reason in loaded:
            path_label = _item_name(entry.id, rel)
            if self._supplied_item(path_label) is not None:
                self._record_tool_result(
                    SkillToolResult(
                        name="get_skill",
                        skill_id=entry.id,
                        reference_id=ref_id,
                        status="already_supplied",
                        reason="already_supplied",
                        sha256=digest,
                        byte_length=nbytes,
                    )
                )
        return encoded

    def retrieve_reference(self, skill_id, reference_id):
        # type: (object, object) -> str
        if self._last_manifest is None or self._catalog is None:
            raise SkillError("cannot retrieve a reference before a catalog load")
        skill_id = validate_skill_id(skill_id)
        reference_id = validate_skill_id(reference_id, what="reference id")
        entry = self._catalog.by_id().get(skill_id)
        if entry is None:
            raise SkillError("unknown skill id", path=str(skill_id), stage="retrieve")
        refs = {ref.id: ref for ref in entry.references}
        ref = refs.get(reference_id)
        if ref is None:
            raise SkillError(
                "unknown reference id", path=str(reference_id), stage="retrieve"
            )
        skill_mandatory = skill_id in self.spec.mandatory
        ref_mandatory = skill_mandatory and ref.required
        try:
            content, nbytes, digest = self._read_verified(
                entry, ref.path, mandatory=ref_mandatory
            )
        except SkillError as exc:
            message = str(exc)
            missing = "missing" in message
            unreadable = "unreadable" in message or "symlink" in message
            if not ref_mandatory and (missing or unreadable):
                return self._deny_optional(
                    name="get_reference",
                    skill_id=entry.id,
                    reference_id=ref.id,
                    path=_item_name(entry.id, ref.path),
                    reason="missing" if missing else "unreadable",
                )
            raise
        path_label = _item_name(entry.id, ref.path)
        already = self._supplied_item(path_label) is not None
        if not already and self._pending_supply(path_label) is None:
            item = KnowledgeItem(name=path_label, content=content, mandatory=False)
            if not self._would_fit_optional((item,), nbytes):
                if not ref_mandatory:
                    return self._deny_optional(
                        name="get_reference",
                        skill_id=entry.id,
                        reference_id=ref.id,
                        path=path_label,
                        reason="budget",
                        nbytes=nbytes,
                    )
                raise SkillError(
                    "mandatory skill exceeds remaining context budget; not truncated",
                    stage="budget",
                    incomplete=True,
                    path=path_label,
                    root=entry.root,
                )
        payload = {
            "ok": True,
            "skill_id": entry.id,
            "reference_id": ref.id,
            "sha256": digest,
            "bytes": nbytes,
            "content": content,
            "required": ref.required,
            "rule_ids": list(entry.rule_ids),
            "understood": False,
        }
        encoded = json.dumps(payload, ensure_ascii=False, sort_keys=True)
        if not self._tool_result_fits(encoded):
            if not ref_mandatory:
                return self._deny_optional(
                    name="get_reference",
                    skill_id=entry.id,
                    reference_id=ref.id,
                    path=path_label,
                    reason="result_overflow",
                    nbytes=len(encoded.encode("utf-8")),
                )
            raise SkillError(
                "tool result exceeds size limit",
                stage="retrieve",
                incomplete=True,
                path=path_label,
            )
        if already:
            status = "already_supplied"
            reason = "already_supplied"
        else:
            self._stage_supply(
                skill_id=entry.id,
                reference_id=ref.id,
                path=path_label,
                content=content,
                reason="dynamic_retrieval",
                sha256=digest,
                byte_length=nbytes,
                tool_name="get_reference",
            )
            status = "retrieved"
            reason = "dynamic_retrieval"
        self._record_tool_result(
            SkillToolResult(
                name="get_reference",
                skill_id=entry.id,
                reference_id=ref.id,
                status=status,
                reason=reason,
                sha256=digest,
                byte_length=nbytes,
            )
        )
        return encoded

    def record_supplied(
        self,
        *,
        skill_id,
        content,
        reference_id="",
        reason="dynamic_retrieval",
        mandatory=False,
    ):
        """Record later #55-supplied content on the current manifest.

        Does not retrieve files and does not call a model. Unknown IDs fail
        closed. Duplicate supplies of the same path are rejected.
        """
        if self._last_manifest is None or self._catalog is None:
            raise SkillError("cannot record supply before a catalog load")
        validate_skill_id(skill_id)
        entry = self._catalog.by_id().get(skill_id)
        if entry is None:
            raise SkillError("unknown skill id", path=skill_id)
        if reference_id:
            validate_skill_id(reference_id, what="reference id")
            refs = {ref.id: ref for ref in entry.references}
            if reference_id not in refs:
                raise SkillError("unknown reference id", path=reference_id)
            rel = refs[reference_id].path
        else:
            rel = SKILL_MD_NAME
        if not isinstance(content, str):
            raise SkillError("supplied content must be text")
        path_label = _item_name(skill_id, rel)
        for existing in self._last_manifest.selected:
            if existing.path == path_label:
                raise SkillError("duplicate supplied skill content", path=path_label)
        nbytes = estimate_bytes(content)
        digest = hashlib.sha256(content.encode("utf-8")).hexdigest()
        selection = SkillSelection(
            skill_id=skill_id,
            reference_id=reference_id,
            path=path_label,
            mandatory=bool(mandatory),
            reason=reason,
            byte_length=nbytes,
            sha256=digest,
            rule_ids=entry.rule_ids,
        )
        item = KnowledgeItem(name=path_label, content=content, mandatory=bool(mandatory))
        self._items = self._items + (item,)
        selected = self._last_manifest.selected + (selection,)
        skipped = tuple(
            skip
            for skip in self._last_manifest.skipped
            if skip.path != path_label
        )
        self._last_manifest.selected = selected
        self._last_manifest.skipped = skipped
        self._last_manifest.content_digest = digest_knowledge(self._items)
        self._last_manifest.estimated_tokens += nbytes
        self._last_manifest.tool_results = tuple(self._tool_results)
        _records, _citable, rule_digest = collect_supplied_rules(
            self._items, self._last_manifest
        )
        self._last_manifest.rule_digest = rule_digest
        return selection


def skill_provider_from(provider):
    # type: (Any) -> Optional[SkillKnowledgeProvider]
    if isinstance(provider, SkillKnowledgeProvider):
        return provider
    skills = getattr(provider, "skills", None)
    if isinstance(skills, SkillKnowledgeProvider):
        return skills
    return None


def reconcile_fitted_knowledge(provider, fitted_names):
    # type: (Any, Sequence[str]) -> None
    reconcile = getattr(provider, "reconcile_fitted_items", None)
    if callable(reconcile):
        reconcile(fitted_names)


def finalize_skill_supplies(provider, delivered):
    # type: (Any, bool) -> None
    if delivered:
        commit = getattr(provider, "commit_pending_supplies", None)
        if callable(commit):
            commit()
        return
    abort = getattr(provider, "abort_pending_supplies", None)
    if callable(abort):
        abort()


def snapshot_skill_attempt_state(provider):
    # type: (Any) -> Any
    """Capture attempt-local skill supply state, or None if unsupported."""
    snapshot = getattr(provider, "snapshot_attempt_state", None)
    if callable(snapshot):
        return snapshot()
    skill_provider = skill_provider_from(provider)
    if skill_provider is not None:
        return {"skills_only": skill_provider.snapshot_attempt_state()}
    return None


def restore_skill_attempt_state(provider, snapshot):
    # type: (Any, Any) -> None
    """Restore a snapshot from :func:`snapshot_skill_attempt_state`."""
    if snapshot is None:
        return
    restore = getattr(provider, "restore_attempt_state", None)
    if callable(restore):
        restore(snapshot)
        return
    if isinstance(snapshot, dict) and "skills_only" in snapshot:
        skill_provider = skill_provider_from(provider)
        if skill_provider is not None:
            skill_provider.restore_attempt_state(snapshot["skills_only"])


def build_skill_tool_registry(provider, max_result_bytes=None):
    # type: (SkillKnowledgeProvider, Optional[int]) -> Any
    from oar.diagnostics import ExecutionStatus
    from oar.tools import ToolControllerError, ToolRegistry, ToolSpec

    registry = ToolRegistry()
    provider._max_tool_result_bytes = max_result_bytes

    def _fail(exc):
        status = (
            ExecutionStatus.INCOMPLETE
            if getattr(exc, "incomplete", False)
            else ExecutionStatus.FAILED
        )
        raise ToolControllerError(
            str(exc),
            status=status,
            reason="skill_retrieval_failed",
        ) from exc

    def get_skill(arguments):
        try:
            return provider.retrieve_skill(arguments.get("skill_id"))
        except SkillError as exc:
            _fail(exc)
            return ""

    def get_reference(arguments):
        try:
            return provider.retrieve_reference(
                arguments.get("skill_id"), arguments.get("reference_id")
            )
        except SkillError as exc:
            _fail(exc)
            return ""

    registry.register(
        ToolSpec(
            name="get_skill",
            description=(
                "Return one authorized skill by catalog skill_id. "
                "Does not accept filesystem paths."
            ),
            parameters={
                "type": "object",
                "properties": {"skill_id": {"type": "string"}},
                "required": ["skill_id"],
                "additionalProperties": False,
            },
            required=("skill_id",),
            allowed=("skill_id",),
            arg_types={"skill_id": str},
        ),
        get_skill,
    )
    registry.register(
        ToolSpec(
            name="get_reference",
            description=(
                "Return one approved skill reference by catalog IDs. "
                "Does not accept filesystem paths."
            ),
            parameters={
                "type": "object",
                "properties": {
                    "skill_id": {"type": "string"},
                    "reference_id": {"type": "string"},
                },
                "required": ["skill_id", "reference_id"],
                "additionalProperties": False,
            },
            required=("skill_id", "reference_id"),
            allowed=("skill_id", "reference_id"),
            arg_types={"skill_id": str, "reference_id": str},
        ),
        get_reference,
    )
    return registry


def _merge_knowledge_manifests(first, second):
    # type: (Optional[KnowledgeManifest], Optional[KnowledgeManifest]) -> Optional[KnowledgeManifest]
    if first is None:
        return second
    if second is None:
        return first
    # Digest is recomputed by the combined provider from loaded items.
    return KnowledgeManifest(
        root=first.root,
        selected=tuple(first.selected) + tuple(second.selected),
        skipped=tuple(first.skipped) + tuple(second.skipped),
        content_digest=second.content_digest or first.content_digest,
        estimated_tokens=first.estimated_tokens + second.estimated_tokens,
        available_bytes=second.available_bytes,
        output_reserve_tokens=first.output_reserve_tokens,
        safety_margin_tokens=first.safety_margin_tokens,
        already_used_bytes=first.already_used_bytes,
        max_file_bytes=first.max_file_bytes,
        max_total_bytes=first.max_total_bytes,
        prompt_bytes=second.prompt_bytes,
    )


def _merge_skill_manifests(first, second):
    # type: (Optional[SkillManifest], Optional[SkillManifest]) -> Optional[SkillManifest]
    if first is None:
        return second
    if second is None:
        return first
    return SkillManifest(
        roots=first.roots,
        catalog=first.catalog,
        selected=tuple(first.selected) + tuple(second.selected),
        skipped=tuple(first.skipped) + tuple(second.skipped),
        content_digest=second.content_digest or first.content_digest,
        # Second-phase used already includes prior skill/catalog bytes.
        estimated_tokens=second.estimated_tokens,
        available_bytes=second.available_bytes,
        output_reserve_tokens=first.output_reserve_tokens,
        safety_margin_tokens=first.safety_margin_tokens,
        already_used_bytes=first.already_used_bytes,
        max_file_bytes=first.max_file_bytes,
        max_total_bytes=first.max_total_bytes,
        prompt_bytes=second.prompt_bytes,
        match_optional=first.match_optional,
        tool_results=tuple(first.tool_results) + tuple(second.tool_results),
        rule_digest=second.rule_digest or first.rule_digest,
    )


@dataclass
class CombinedKnowledgeProvider:
    """Load legacy knowledge files, then skills, sharing the prompt budget."""

    knowledge: Any = None
    skills: Optional[SkillKnowledgeProvider] = None
    _last_manifest: Optional[CombinedKnowledgeManifest] = field(
        default=None, init=False, repr=False
    )
    _knowledge_items: Tuple[KnowledgeItem, ...] = field(
        default=(), init=False, repr=False
    )

    @property
    def last_manifest(self):
        return self._last_manifest

    def load(self, review):
        # type: (ReviewInput) -> Tuple[KnowledgeItem, ...]
        items, _manifest = self.load_with_manifest(review)
        return items

    def load_with_manifest(self, review=None):
        # type: (Optional[ReviewInput]) -> Tuple[Tuple[KnowledgeItem, ...], CombinedKnowledgeManifest]
        knowledge_items = ()  # type: Tuple[KnowledgeItem, ...]
        knowledge_manifest = None  # type: Optional[KnowledgeManifest]
        skill_items = ()  # type: Tuple[KnowledgeItem, ...]
        skill_manifest = None  # type: Optional[SkillManifest]
        knowledge_loader = (
            self.knowledge is not None
            and hasattr(self.knowledge, "load_with_manifest")
        )
        if knowledge_loader and self.skills is not None:
            k_mand, k_mand_man = self.knowledge.load_with_manifest(
                review, include_optional=False
            )
            s_mand, s_mand_man = self.skills.load_with_manifest(
                review,
                prior_items=tuple(k_mand),
                include_optional=False,
            )
            prior = tuple(k_mand) + tuple(s_mand)
            k_opt, k_opt_man = self.knowledge.load_with_manifest(
                review,
                prior_items=prior,
                include_mandatory=False,
            )
            prior = prior + tuple(k_opt)
            s_opt, s_opt_man = self.skills.load_with_manifest(
                review,
                prior_items=prior,
                include_mandatory=False,
            )
            knowledge_items = tuple(k_mand) + tuple(k_opt)
            skill_items = tuple(s_mand) + tuple(s_opt)
            knowledge_manifest = _merge_knowledge_manifests(k_mand_man, k_opt_man)
            skill_manifest = _merge_skill_manifests(s_mand_man, s_opt_man)
            if skill_manifest is not None:
                skill_manifest.estimated_tokens = sum(
                    estimate_bytes(item.content) for item in skill_items
                )
        else:
            if self.knowledge is not None:
                if knowledge_loader:
                    knowledge_items, knowledge_manifest = (
                        self.knowledge.load_with_manifest(review)
                    )
                else:
                    knowledge_items = tuple(self.knowledge.load(review))
            if self.skills is not None:
                skill_items, skill_manifest = self.skills.load_with_manifest(
                    review, prior_items=tuple(knowledge_items)
                )
        items = tuple(knowledge_items) + tuple(skill_items)
        if len(items) > MAX_KNOWLEDGE_ITEMS:
            raise SkillError(
                "combined knowledge and skills exceed the item bound",
                incomplete=True,
            )
        selected = []  # type: List[Any]
        skipped = []  # type: List[Any]
        if knowledge_manifest is not None:
            selected.extend(knowledge_manifest.selected)
            skipped.extend(knowledge_manifest.skipped)
        if skill_manifest is not None:
            selected.extend(skill_manifest.selected)
            skipped.extend(skill_manifest.skipped)
        manifest = CombinedKnowledgeManifest(
            knowledge=knowledge_manifest,
            skills=skill_manifest,
            selected=tuple(selected),
            skipped=tuple(skipped),
            content_digest=digest_knowledge(items),
        )
        if skill_manifest is not None:
            _records, _citable, rule_digest = collect_supplied_rules(
                items, manifest
            )
            skill_manifest.rule_digest = rule_digest
        if self.skills is not None and skill_manifest is not None:
            # Align the skill provider with the merged run manifest so
            # later retrieval records supplies against every loaded path.
            self.skills._last_manifest = skill_manifest
            self.skills._items = tuple(skill_items)
            self.skills._prior_items = tuple(knowledge_items)
        self._knowledge_items = tuple(knowledge_items)
        self._last_manifest = manifest
        return items, manifest

    def record_supplied(
        self,
        *,
        skill_id,
        content,
        reference_id="",
        reason="dynamic_retrieval",
        mandatory=False,
    ):
        if self.skills is None:
            raise SkillError("cannot record supply without a skill provider")
        selection = self.skills.record_supplied(
            skill_id=skill_id,
            content=content,
            reference_id=reference_id,
            reason=reason,
            mandatory=mandatory,
        )
        if self._last_manifest is not None and self.skills.last_manifest is not None:
            skill_manifest = self.skills.last_manifest
            selected = []  # type: List[Any]
            skipped = []  # type: List[Any]
            if self._last_manifest.knowledge is not None:
                selected.extend(self._last_manifest.knowledge.selected)
                skipped.extend(self._last_manifest.knowledge.skipped)
            selected.extend(skill_manifest.selected)
            skipped.extend(skill_manifest.skipped)
            items = tuple(getattr(self, "_knowledge_items", ())) + tuple(
                self.skills._items
            )
            self._last_manifest = CombinedKnowledgeManifest(
                knowledge=self._last_manifest.knowledge,
                skills=skill_manifest,
                selected=tuple(selected),
                skipped=tuple(skipped),
                content_digest=digest_knowledge(items),
            )
        return selection

    def sync_from_skills(self):
        if self.skills is None or self._last_manifest is None:
            return
        skill_manifest = self.skills.last_manifest
        if skill_manifest is None:
            return
        selected = []  # type: List[Any]
        skipped = []  # type: List[Any]
        if self._last_manifest.knowledge is not None:
            selected.extend(self._last_manifest.knowledge.selected)
            skipped.extend(self._last_manifest.knowledge.skipped)
        selected.extend(skill_manifest.selected)
        skipped.extend(skill_manifest.skipped)
        items = tuple(self._knowledge_items) + tuple(self.skills._items)
        self._last_manifest = CombinedKnowledgeManifest(
            knowledge=self._last_manifest.knowledge,
            skills=skill_manifest,
            selected=tuple(selected),
            skipped=tuple(skipped),
            content_digest=digest_knowledge(items),
        )

    def reconcile_fitted_items(self, fitted_names):
        # type: (Sequence[str]) -> None
        fitted = set(fitted_names)
        self._knowledge_items = tuple(
            item
            for item in self._knowledge_items
            if item.mandatory or item.name in fitted
        )
        if self.skills is not None:
            self.skills.reconcile_fitted_items(fitted_names)
            self.skills._prior_items = tuple(self._knowledge_items)
        self.sync_from_skills()

    def commit_pending_supplies(self):
        # type: () -> None
        if self.skills is not None:
            self.skills.commit_pending_supplies()
            self.sync_from_skills()

    def abort_pending_supplies(self):
        # type: () -> None
        if self.skills is not None:
            self.skills.abort_pending_supplies()
            self.sync_from_skills()

    def snapshot_attempt_state(self):
        """Baseline for #79 recovery (see SkillKnowledgeProvider)."""
        return {
            "skills": (
                self.skills.snapshot_attempt_state()
                if self.skills is not None
                else None
            ),
            "manifest": copy.deepcopy(self._last_manifest),
            "knowledge_items": copy.deepcopy(self._knowledge_items),
        }

    def restore_attempt_state(self, snapshot):
        if not isinstance(snapshot, dict):
            return
        if self.skills is not None and snapshot.get("skills") is not None:
            self.skills.restore_attempt_state(snapshot["skills"])
        self._knowledge_items = copy.deepcopy(
            snapshot.get("knowledge_items") or ()
        )
        self._last_manifest = copy.deepcopy(snapshot.get("manifest"))
        # Re-align the combined manifest with the restored skill
        # manifest so digests/citations describe the baseline only.
        if self.skills is not None and self._last_manifest is not None:
            self.sync_from_skills()


def skill_manifest_of(manifest):
    # type: (object) -> Optional[SkillManifest]
    if manifest is None:
        return None
    if isinstance(manifest, SkillManifest):
        return manifest
    skills = getattr(manifest, "skills", None)
    if isinstance(skills, SkillManifest):
        return skills
    return None


def _skill_md_item_name(skill_id):
    # type: (str) -> str
    return _item_name(skill_id, SKILL_MD_NAME)


def collect_supplied_rules(knowledge, manifest):
    # type: (Sequence[KnowledgeItem], object) -> Tuple[Tuple[Dict[str, str], ...], FrozenSet[str], str]
    """Digest exact supplied skill/reference bodies that carry rule IDs.

    Catalog metadata is not supply. A rule is citable when a skill or
    reference body that carries that rule ID is among the supplied
    knowledge items, including content committed after a delivered
    retrieval.
    """
    skill_manifest = skill_manifest_of(manifest)
    empty_digest = hashlib.sha256(b"[]").hexdigest()
    if skill_manifest is None:
        return (), frozenset(), empty_digest
    items = {}  # type: Dict[str, KnowledgeItem]
    for item in knowledge:
        if isinstance(item, KnowledgeItem) and isinstance(item.name, str):
            items[item.name] = item
    records = []  # type: List[Dict[str, str]]
    citable = set()  # type: Set[str]
    for sel in skill_manifest.selected:
        if not sel.skill_id or not sel.rule_ids:
            continue
        item = items.get(sel.path)
        if item is None:
            continue
        digest = hashlib.sha256(item.content.encode("utf-8")).hexdigest()
        if sel.sha256 and digest != sel.sha256:
            raise SkillError(
                "supplied skill content digest does not match the manifest",
                stage="skills",
                path=sel.path,
            )
        for rule_id in sel.rule_ids:
            validate_rule_id(rule_id)
            records.append(
                {
                    "rule_id": rule_id,
                    "skill_id": sel.skill_id,
                    "reference_id": sel.reference_id or "",
                    "path": sel.path,
                    "sha256": digest,
                }
            )
            citable.add(rule_id)
    records.sort(
        key=lambda row: (
            row["rule_id"],
            row["skill_id"],
            row["reference_id"],
            row["path"],
        )
    )
    payload = json.dumps(
        records, ensure_ascii=False, sort_keys=True, separators=(",", ":")
    )
    digest = hashlib.sha256(payload.encode("utf-8")).hexdigest()
    return tuple(records), frozenset(citable), digest


def supplied_rules_item(knowledge, manifest):
    # type: (Sequence[KnowledgeItem], object) -> Optional[KnowledgeItem]
    """Mandatory model-facing list of actually supplied, citable rules."""
    if skill_manifest_of(manifest) is None:
        return None
    records, citable, digest = collect_supplied_rules(knowledge, manifest)
    payload = {
        "citable_rule_ids": sorted(citable),
        "rule_digest": digest,
        "supplied": list(records),
        "coverage_note": (
            "Supplied rule content is coverage evidence only. It is not "
            "proof of model reasoning or compliance. Cite a rule_id only "
            "when it is listed in citable_rule_ids. Catalog metadata is "
            "not supply. Omit rule_ids for generic findings."
        ),
        "supply_note": (
            "Only initially loaded or delivered skill and reference "
            "content is supply. Denied or undelivered retrieval is not "
            "citable."
        ),
    }
    content = json.dumps(payload, ensure_ascii=False, sort_keys=True)
    return KnowledgeItem(
        name=SUPPLIED_RULES_ITEM_NAME, content=content, mandatory=True
    )
