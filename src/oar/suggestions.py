"""Structured advisory knowledge suggestions (#49).

After knowledge/skill selection, a review may emit human-only skill
improvement suggestions. Targets are trusted catalog skill IDs or
approved ``skill_id/reference_id`` pairs. Suggestions never write
knowledge, never execute, and never add an LLM call.

Stdlib only. Python 3.6.8 compatible.
"""

from __future__ import print_function

import re
from oar.compat import dataclass, replace
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence, Set, Tuple

KNOWLEDGE_ACTIONS = frozenset({"add", "update", "remove"})
MAX_KNOWLEDGE_SUGGESTIONS = 100
MAX_SUGGESTION_ID_CHARS = 128
MAX_TITLE_CHARS = 256
MAX_PROPOSED_CONTENT_CHARS = 8000
MAX_RATIONALE_CHARS = 2000
MAX_RELATED_FINDINGS = 32
MAX_SUGGESTION_RULE_IDS = 32
MAX_TARGET_CHARS = 129

_ID_RE = re.compile(r"^[a-z][a-z0-9_-]{0,63}$")
_RULE_ID_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_-]{0,63}$")  # #77
_SUGGESTION_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
_FINDING_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")

SUGGESTION_REQUIRED_KEYS = frozenset(
    {
        "id",
        "action",
        "target",
        "related_findings",
        "title",
        "proposed_content",
        "rationale",
    }
)
SUGGESTION_OPTIONAL_KEYS = frozenset({"rule_ids"})
SUGGESTION_KEYS = SUGGESTION_REQUIRED_KEYS | SUGGESTION_OPTIONAL_KEYS

# Executable skill assets are never valid suggestion targets or payloads.
_EXECUTABLE_SUFFIXES = (
    ".py",
    ".pyc",
    ".pyo",
    ".sh",
    ".bash",
    ".exe",
    ".bat",
    ".cmd",
    ".ps1",
    ".js",
    ".mjs",
    ".so",
    ".dll",
)

SUGGESTION_SYSTEM_INSTRUCTION = (
    "After knowledge selection you may include optional "
    "knowledge_suggestions on the same JSON object. Each suggestion is "
    "advisory for a human editor and must not request writes, scripts, "
    "execution or an extra model call. Each item requires id, action "
    "(add|update|remove), target, related_findings, title, "
    "proposed_content and rationale. target is a catalog skill ID or "
    "skill_id/reference_id using approved IDs from skills/catalog.json; "
    "never a filesystem path. For update/remove the skill or reference "
    "ID must already be approved in the catalog. related_findings lists "
    "finding ids from this result. Optional rule_ids may cite only "
    "supplied rule IDs so traceability is preserved; do not invent "
    "citations. Omit knowledge_suggestions or use [] when no skill "
    "change is warranted. Write suggestion title, proposed_content and "
    "rationale in Traditional Chinese. A human decides whether to edit "
    "skills; you must not modify knowledge."
)


class SuggestionError(ValueError):
    """Invalid knowledge suggestion. ``path`` is a legitimate field path."""

    def __init__(self, message, path="", trusted_detail=""):
        # type: (str, str, str) -> None
        self.message = message
        self.path = path
        self.trusted_detail = trusted_detail
        prefix = "{0}: ".format(path) if path else ""
        super(SuggestionError, self).__init__("{0}{1}".format(prefix, message))


@dataclass(frozen=True)
class KnowledgeSuggestion:
    """Structured knowledge change proposal (human maintenance only)."""

    id: str
    action: str
    target: str
    related_findings: Tuple[str, ...] = ()
    title: str = ""
    proposed_content: str = ""
    rationale: str = ""
    rule_ids: Tuple[str, ...] = ()

    def to_dict(self):
        # type: () -> Dict[str, Any]
        out = {
            "id": self.id,
            "action": self.action,
            "target": self.target,
            "related_findings": list(self.related_findings),
            "title": self.title,
            "proposed_content": self.proposed_content,
            "rationale": self.rationale,
        }  # type: Dict[str, Any]
        if self.rule_ids:
            out["rule_ids"] = list(self.rule_ids)
        return out


def approved_targets_from_catalog(catalog):
    # type: (Any) -> Dict[str, Set[str]]
    """Map skill ID to approved reference IDs from a run catalog."""
    approved = {}  # type: Dict[str, Set[str]]
    if catalog is None:
        return approved
    entries = getattr(catalog, "entries", ()) or ()
    for entry in entries:
        skill_id = getattr(entry, "id", "")
        if not isinstance(skill_id, str) or not skill_id:
            continue
        refs = set()  # type: Set[str]
        for ref in getattr(entry, "references", ()) or ():
            ref_id = getattr(ref, "id", "")
            if isinstance(ref_id, str) and ref_id:
                refs.add(ref_id)
        approved[skill_id] = refs
    return approved


def parse_suggestion_target(target, *, field_path="target"):
    # type: (object, str) -> Tuple[str, str]
    """Return ``(skill_id, reference_id)``. Reject paths and executables."""
    if not isinstance(target, str) or not target:
        raise SuggestionError("must be a skill or reference ID", path=field_path)
    if len(target) > MAX_TARGET_CHARS:
        raise SuggestionError(
            "exceeds {0} characters".format(MAX_TARGET_CHARS),
            path=field_path,
        )
    if any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in target):
        raise SuggestionError("must not contain control characters", path=field_path)
    lowered = target.lower()
    if (
        "/" in target
        and (
            target.startswith("/")
            or target.startswith("~")
            or "\\" in target
            or ".." in target.split("/")
            or "." in target.split("/")
            or "" in target.split("/")
        )
    ):
        raise SuggestionError("path targets are not allowed", path=field_path)
    if (
        target.startswith("/")
        or target.startswith("~")
        or "\\" in target
        or ".." in target
        or ":" in target
        or target.endswith(".md")
        or any(lowered.endswith(suffix) for suffix in _EXECUTABLE_SUFFIXES)
    ):
        raise SuggestionError("path or executable targets are not allowed", path=field_path)
    if "/" in target:
        parts = target.split("/")
        if len(parts) != 2:
            raise SuggestionError(
                "reference target must be skill_id/reference_id",
                path=field_path,
            )
        skill_id, reference_id = parts
        if _ID_RE.fullmatch(skill_id) is None or _ID_RE.fullmatch(reference_id) is None:
            raise SuggestionError("invalid skill or reference ID", path=field_path)
        return skill_id, reference_id
    if _ID_RE.fullmatch(target) is None:
        raise SuggestionError("invalid skill ID", path=field_path)
    return target, ""


def _require_str(value, *, field_path, max_chars, allow_empty=False):
    # type: (object, str, int, bool) -> str
    if not isinstance(value, str):
        raise SuggestionError("must be a string", path=field_path)
    if len(value) > max_chars:
        raise SuggestionError(
            "exceeds {0} characters".format(max_chars),
            path=field_path,
        )
    if not allow_empty and not value.strip():
        raise SuggestionError("must be non-empty", path=field_path)
    if "\0" in value:
        raise SuggestionError("must not contain NUL", path=field_path)
    return value


def _looks_executable(text):
    # type: (str) -> bool
    stripped = text.lstrip()
    if stripped.startswith("#!"):
        return True
    first = stripped.splitlines()[0].strip().lower() if stripped else ""
    if first.endswith((".sh", ".py", ".exe", ".bat", ".ps1")):
        return True
    return False


def parse_knowledge_suggestion(raw, *, index, path_prefix="knowledge_suggestions"):
    # type: (object, int, str) -> KnowledgeSuggestion
    """Validate one suggestion object. Catalog membership is separate."""
    prefix = "{0}[{1}]".format(path_prefix, index)
    if not isinstance(raw, dict):
        raise SuggestionError("must be an object", path=prefix)
    extra = set(raw) - SUGGESTION_KEYS
    missing = SUGGESTION_REQUIRED_KEYS - set(raw)
    if extra or missing:
        raise SuggestionError(
            "must contain id/action/target/related_findings/title/"
            "proposed_content/rationale",
            path=prefix,
            trusted_detail="extra={0} missing={1}".format(len(extra), len(missing)),
        )
    suggestion_id = _require_str(
        raw["id"],
        field_path="{0}.id".format(prefix),
        max_chars=MAX_SUGGESTION_ID_CHARS,
    ).strip()
    if _SUGGESTION_ID_RE.fullmatch(suggestion_id) is None:
        raise SuggestionError("invalid suggestion id", path="{0}.id".format(prefix))
    action = _require_str(
        raw["action"],
        field_path="{0}.action".format(prefix),
        max_chars=32,
    )
    if action not in KNOWLEDGE_ACTIONS:
        raise SuggestionError("invalid knowledge action", path="{0}.action".format(prefix))
    target = _require_str(
        raw["target"],
        field_path="{0}.target".format(prefix),
        max_chars=MAX_TARGET_CHARS,
    )
    parse_suggestion_target(target, field_path="{0}.target".format(prefix))
    related_raw = raw["related_findings"]
    if not isinstance(related_raw, list) or len(related_raw) > MAX_RELATED_FINDINGS:
        raise SuggestionError(
            "must be a bounded array",
            path="{0}.related_findings".format(prefix),
        )
    related = []  # type: List[str]
    seen_related = set()  # type: Set[str]
    for rel_index, item in enumerate(related_raw):
        rel_path = "{0}.related_findings[{1}]".format(prefix, rel_index)
        finding_id = _require_str(
            item, field_path=rel_path, max_chars=MAX_SUGGESTION_ID_CHARS
        ).strip()
        if _FINDING_ID_RE.fullmatch(finding_id) is None:
            raise SuggestionError("invalid related finding id", path=rel_path)
        if finding_id in seen_related:
            raise SuggestionError("duplicate related finding id", path=rel_path)
        seen_related.add(finding_id)
        related.append(finding_id)
    title = _require_str(
        raw["title"],
        field_path="{0}.title".format(prefix),
        max_chars=MAX_TITLE_CHARS,
    )
    proposed = _require_str(
        raw["proposed_content"],
        field_path="{0}.proposed_content".format(prefix),
        max_chars=MAX_PROPOSED_CONTENT_CHARS,
        allow_empty=True,
    )
    if action in {"add", "update"} and not proposed.strip():
        raise SuggestionError(
            "proposed_content required for add/update",
            path="{0}.proposed_content".format(prefix),
        )
    if action == "remove" and proposed.strip():
        raise SuggestionError(
            "proposed_content must be empty for remove",
            path="{0}.proposed_content".format(prefix),
        )
    if proposed and _looks_executable(proposed):
        raise SuggestionError(
            "executable skill assets are not allowed",
            path="{0}.proposed_content".format(prefix),
        )
    rationale = _require_str(
        raw["rationale"],
        field_path="{0}.rationale".format(prefix),
        max_chars=MAX_RATIONALE_CHARS,
    )
    rule_ids = ()  # type: Tuple[str, ...]
    if "rule_ids" in raw:
        rules_raw = raw["rule_ids"]
        if not isinstance(rules_raw, list) or len(rules_raw) > MAX_SUGGESTION_RULE_IDS:
            raise SuggestionError(
                "must be a bounded array",
                path="{0}.rule_ids".format(prefix),
            )
        parsed_rules = []  # type: List[str]
        seen_rules = set()  # type: Set[str]
        for rule_index, rule_id in enumerate(rules_raw):
            rule_path = "{0}.rule_ids[{1}]".format(prefix, rule_index)
            if not isinstance(rule_id, str) or _RULE_ID_RE.fullmatch(rule_id) is None:
                raise SuggestionError("invalid rule id", path=rule_path)
            if rule_id.lower() in seen_rules:
                raise SuggestionError("duplicate rule id", path=rule_path)
            seen_rules.add(rule_id.lower())
            parsed_rules.append(rule_id)
        rule_ids = tuple(parsed_rules)
    return KnowledgeSuggestion(
        id=suggestion_id,
        action=action,
        target=target,
        related_findings=tuple(related),
        title=title,
        proposed_content=proposed,
        rationale=rationale,
        rule_ids=rule_ids,
    )


def parse_knowledge_suggestions(raw, *, path="knowledge_suggestions"):
    # type: (object, str) -> Tuple[KnowledgeSuggestion, ...]
    if raw is None:
        return ()
    if not isinstance(raw, list):
        raise SuggestionError("must be an array", path=path)
    if len(raw) > MAX_KNOWLEDGE_SUGGESTIONS:
        raise SuggestionError(
            "exceeds {0} suggestions".format(MAX_KNOWLEDGE_SUGGESTIONS),
            path=path,
        )
    parsed = []  # type: List[KnowledgeSuggestion]
    seen_ids = set()  # type: Set[str]
    for index, item in enumerate(raw):
        suggestion = parse_knowledge_suggestion(item, index=index, path_prefix=path)
        if suggestion.id in seen_ids:
            raise SuggestionError(
                "duplicate suggestion id",
                path="{0}[{1}].id".format(path, index),
            )
        seen_ids.add(suggestion.id)
        parsed.append(suggestion)
    return tuple(parsed)


_SUGGESTION_INDEX_RE = re.compile(r"^knowledge_suggestions\[\d+\]")


def _remap_suggestion_path(path, index):
    # type: (str, int) -> str
    """Replace a singleton validator index with the original suggestion index."""
    actual = "knowledge_suggestions[{0}]".format(index)
    if not isinstance(path, str) or not path:
        return actual
    if path.startswith("knowledge_suggestions["):
        return _SUGGESTION_INDEX_RE.sub(actual, path, count=1)
    return path


def _rejection_record(path, index):
    # type: (str, int) -> str
    field = _remap_suggestion_path(path, index)
    if len(field) > 80:
        field = field[:80]
    return "{0}: rejected".format(field)


def isolate_knowledge_suggestions(
    raw,
    *,
    finding_ids=None,
    approved=None,
    citable_rule_ids=None,
    source_indices=None,
    path="knowledge_suggestions",
):
    # type: (object, Optional[Iterable[str]], Optional[Mapping[str, Set[str]]], Optional[Iterable[str]], Optional[Sequence[int]], str) -> Tuple[Tuple[KnowledgeSuggestion, ...], Tuple[str, ...], Tuple[int, ...]]
    """Keep valid suggestions and record bounded rejection paths.

    Invalid advisory suggestions are omitted. Findings are not discarded.
    Rejection records use the original suggestion index, including after a
    prior filtering pass. Untrusted values are not echoed.
    """
    if raw is None or raw == () or raw == []:
        return (), (), ()
    if isinstance(raw, tuple) and all(
        isinstance(item, KnowledgeSuggestion) for item in raw
    ):
        items = list(raw)
    else:
        items = raw
    if not isinstance(items, list):
        return (), ("{0}: rejected".format(path),), ()
    if len(items) > MAX_KNOWLEDGE_SUGGESTIONS:
        return (), ("{0}: rejected".format(path),), ()
    if source_indices is None:
        indices = tuple(range(len(items)))
    else:
        indices = tuple(source_indices)
        if len(indices) != len(items):
            return (), ("{0}: rejected".format(path),), ()
    accepted = []  # type: List[KnowledgeSuggestion]
    accepted_indices = []  # type: List[int]
    rejections = []  # type: List[str]
    seen_ids = set()  # type: Set[str]
    known_findings = None if finding_ids is None else set(finding_ids)
    known_rules = None if citable_rule_ids is None else set(citable_rule_ids)
    for offset, item in enumerate(items):
        index = indices[offset]
        if isinstance(index, bool) or not isinstance(index, int) or index < 0:
            rejections.append(_rejection_record(path, offset))
            continue
        try:
            if isinstance(item, KnowledgeSuggestion):
                suggestion = item
            else:
                suggestion = parse_knowledge_suggestion(
                    item, index=index, path_prefix=path
                )
            if suggestion.id in seen_ids:
                raise SuggestionError(
                    "duplicate suggestion id",
                    path="{0}[{1}].id".format(path, index),
                )
            if known_findings is not None:
                validate_related_findings((suggestion,), known_findings)
            if approved is not None:
                if suggestion and not approved:
                    raise SuggestionError(
                        "suggestions require an approved skill catalog",
                        path="{0}[{1}].target".format(path, index),
                    )
                validate_approved_targets((suggestion,), approved)
            if known_rules is not None:
                validate_supplied_rule_ids((suggestion,), known_rules)
            seen_ids.add(suggestion.id)
            accepted.append(suggestion)
            accepted_indices.append(index)
        except SuggestionError as exc:
            rejections.append(_rejection_record(exc.path, index))
    return tuple(accepted), tuple(rejections), tuple(accepted_indices)


def validate_related_findings(suggestions, finding_ids):
    # type: (Sequence[KnowledgeSuggestion], Iterable[str]) -> None
    known = set(finding_ids)
    for index, suggestion in enumerate(suggestions):
        for rel_index, finding_id in enumerate(suggestion.related_findings):
            if finding_id not in known:
                raise SuggestionError(
                    "related finding does not match any finding id",
                    path="knowledge_suggestions[{0}].related_findings[{1}]".format(
                        index, rel_index
                    ),
                )


def validate_approved_targets(suggestions, approved):
    # type: (Sequence[KnowledgeSuggestion], Mapping[str, Set[str]]) -> None
    """Fail closed unless update/remove targets are approved catalog IDs."""
    catalog_present = bool(approved)
    for index, suggestion in enumerate(suggestions):
        path = "knowledge_suggestions[{0}].target".format(index)
        skill_id, reference_id = parse_suggestion_target(
            suggestion.target, field_path=path
        )
        if suggestion.action in {"update", "remove"}:
            if not catalog_present or skill_id not in approved:
                raise SuggestionError(
                    "target is not an approved skill ID",
                    path=path,
                )
            if reference_id and reference_id not in approved[skill_id]:
                raise SuggestionError(
                    "target is not an approved reference ID",
                    path=path,
                )
            continue
        # add: new skill ID, or a new reference under an approved skill.
        if reference_id:
            if skill_id not in approved:
                raise SuggestionError(
                    "parent skill ID is not approved",
                    path=path,
                )
            if reference_id in approved[skill_id]:
                raise SuggestionError(
                    "reference ID already exists",
                    path=path,
                )
        elif skill_id in approved:
            raise SuggestionError(
                "skill ID already exists",
                path=path,
            )


def validate_supplied_rule_ids(suggestions, citable_rule_ids):
    # type: (Sequence[KnowledgeSuggestion], Iterable[str]) -> None
    known = set(citable_rule_ids)
    for index, suggestion in enumerate(suggestions):
        for rule_index, rule_id in enumerate(suggestion.rule_ids):
            if rule_id not in known:
                raise SuggestionError(
                    "rule id was not in supplied skill or reference content",
                    path="knowledge_suggestions[{0}].rule_ids[{1}]".format(
                        index, rule_index
                    ),
                )


def derived_rule_ids(suggestion, findings):
    # type: (KnowledgeSuggestion, Sequence[Any]) -> Tuple[str, ...]
    """Keep explicit rule IDs and related findings' citations."""
    ordered = []  # type: List[str]
    seen = set()  # type: Set[str]
    for rule_id in suggestion.rule_ids:
        if rule_id not in seen:
            seen.add(rule_id)
            ordered.append(rule_id)
    related = set(suggestion.related_findings)
    for finding in findings:
        finding_id = getattr(finding, "id", "") or ""
        if finding_id not in related:
            continue
        for rule_id in getattr(finding, "rule_ids", ()) or ():
            if isinstance(rule_id, str) and rule_id not in seen:
                seen.add(rule_id)
                ordered.append(rule_id)
    return tuple(ordered)


def assign_finding_ids(findings):
    # type: (Sequence[Any]) -> Tuple[Any, ...]
    """Fill missing engine finding ids with F1, F2, ... without collisions."""
    used = set()  # type: Set[str]
    for finding in findings:
        finding_id = getattr(finding, "id", "") or ""
        if finding_id:
            if finding_id in used:
                raise SuggestionError("duplicate finding id", path="findings")
            used.add(finding_id)
    assigned = []  # type: List[Any]
    for index, finding in enumerate(findings, start=1):
        finding_id = getattr(finding, "id", "") or ""
        if finding_id:
            assigned.append(finding)
            continue
        candidate = "F{0}".format(index)
        suffix = 1
        while candidate in used:
            candidate = "F{0}_{1}".format(index, suffix)
            suffix += 1
        used.add(candidate)
        assigned.append(_replace_finding_id(finding, candidate))
    return tuple(assigned)


def _replace_finding_id(finding, finding_id):
    # type: (Any, str) -> Any
    return replace(finding, id=finding_id)


__all__ = [
    "KNOWLEDGE_ACTIONS",
    "MAX_KNOWLEDGE_SUGGESTIONS",
    "MAX_PROPOSED_CONTENT_CHARS",
    "MAX_RATIONALE_CHARS",
    "MAX_TITLE_CHARS",
    "KnowledgeSuggestion",
    "SUGGESTION_SYSTEM_INSTRUCTION",
    "SuggestionError",
    "approved_targets_from_catalog",
    "assign_finding_ids",
    "derived_rule_ids",
    "isolate_knowledge_suggestions",
    "parse_knowledge_suggestion",
    "parse_knowledge_suggestions",
    "parse_suggestion_target",
    "validate_approved_targets",
    "validate_related_findings",
    "validate_supplied_rule_ids",
]
