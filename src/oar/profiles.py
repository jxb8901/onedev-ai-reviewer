"""Trusted review profiles and operator instructions (#37).

P0: project profiles and bounded UTF-8 review instructions. Custom
Markdown templates are deferred. Profiles select trusted skill roots
and IDs through the #48 registry, and may still select the legacy
knowledge layout. ``tool_protocol`` is an optional explicit trusted
selection of ``none``, ``json`` or ``native``; when omitted/null it
defaults to the selected model capability evidence
``selected_protocol`` (``native_tools`` -> ``native``,
``json_fallback`` -> ``json``, otherwise ``none``), resolved by the
CLI after loading that evidence. ``source_tools`` (#88) is a trusted
override (boolean or object) over ``review.source_tools`` in config
and is enabled by default in V0.3; enabled with an explicit ``none``
protocol, or with no verified capability protocol, fails closed.
Protocols never switch silently beyond that documented default.
Live json/native still requires verified per-alias #30 evidence. Immutable safety, schema,
locale and publication rules cannot be overridden. PR content never
selects a profile, instruction file or model.
"""

import errno
import json
import os
import stat
from oar.compat import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Tuple, Union

from oar.config import (
    Config,
    ConfigError,
    KnowledgeConfig,
    ProfilesConfig,
    ReviewConfig,
    SelectedModel,
    SkillsConfig,
    SourceToolsConfig,
    parse_source_tools_config,
    resolve_model,
)

MAX_INSTRUCTIONS_BYTES = 16 * 1024
MAX_PROFILE_BYTES = 64 * 1024
MAX_FOCUS_CHARS = 2048
MAX_PROFILE_PROJECTS = 256

_PROFILE_ID_RE_SRC = r"^[a-z][a-z0-9_-]{0,63}$"
_PROFILE_KEYS = frozenset(
    {
        "version",
        "id",
        "default_model",
        "instructions_file",
        "focus",
        "knowledge",
        "skills",
        "tool_protocol",
        "source_tools",
        "max_file_bytes",
        "max_total_bytes",
    }
)
_SKILL_KEYS = frozenset(
    {
        "roots",
        "mandatory",
        "optional",
        "match_optional",
        "max_file_bytes",
        "max_total_bytes",
    }
)
_KNOWLEDGE_PROFILE_KEYS = frozenset(
    {
        "root",
        "mandatory",
        "optional",
        "max_file_bytes",
        "max_total_bytes",
    }
)
_SUPPORTED_TOOL_PROTOCOLS = frozenset({"none", "json", "native"})
_UNAVAILABLE_TOOL_PROTOCOLS = frozenset()


class ProfileError(ConfigError):
    """Invalid or unavailable trusted profile / instruction file."""


@dataclass(frozen=True)
class ProfileKnowledge:
    root: Optional[str] = None
    mandatory: Tuple[str, ...] = ()
    optional: Tuple[str, ...] = ()
    max_file_bytes: Optional[int] = None
    max_total_bytes: Optional[int] = None
    specified: bool = False


@dataclass(frozen=True)
class ProfileSkills:
    roots: Tuple[str, ...] = ()
    mandatory: Tuple[str, ...] = ()
    optional: Tuple[str, ...] = ()
    match_optional: Optional[bool] = None
    max_file_bytes: Optional[int] = None
    max_total_bytes: Optional[int] = None
    specified: bool = False


@dataclass(frozen=True)
class ReviewProfile:
    profile_id: str
    source_path: str
    default_model: Optional[str] = None
    instructions_file: Optional[str] = None
    focus: str = ""
    knowledge: ProfileKnowledge = field(default_factory=ProfileKnowledge)
    skills: ProfileSkills = field(default_factory=ProfileSkills)
    tool_protocol: Optional[str] = None
    # #88 raw trusted override: None = inherit config, bool = enabled
    # override only, dict = field-by-field override. Validated at
    # parse time against defaults and again over the config base.
    source_tools: object = None


@dataclass(frozen=True)
class ResolvedReviewSettings:
    """Effective trusted review settings for one CLI invocation."""

    profile_id: Optional[str]
    profile_source: str
    instructions_text: str
    instructions_source: str
    knowledge: KnowledgeConfig
    skills: SkillsConfig
    selected: SelectedModel
    extra_system: str
    tool_protocol: Optional[str] = None
    source_tools: SourceToolsConfig = field(
        default_factory=SourceToolsConfig
    )


def _alias_ok(value):
    # type: (object) -> bool
    import re

    return isinstance(value, str) and re.fullmatch(_PROFILE_ID_RE_SRC, value) is not None


def _reject_control(value, where):
    # type: (str, str) -> None
    if any(ord(c) < 0x20 or ord(c) == 0x7F for c in value):
        raise ProfileError("{0}: must not contain control characters".format(where))


def _config_base_dir(config):
    # type: (Config) -> Optional[Path]
    source = config.source
    if not source or source == "built-in defaults":
        return None
    path = Path(source)
    if path.is_file() or path.parent.exists():
        return path.parent
    return None


def resolve_trusted_path(raw, *, base_dir, where, require_absolute_without_base=True):
    # type: (str, Optional[Path], str, bool) -> Path
    if not isinstance(raw, str) or not raw.strip():
        raise ProfileError("{0}: must be a non-empty path string".format(where))
    if len(raw) > 4096:
        raise ProfileError("{0}: path exceeds 4096 characters".format(where))
    _reject_control(raw, where)
    path = Path(raw)
    if path.is_absolute():
        return path
    if ".." in path.parts or any(part in (".", "") for part in path.parts):
        raise ProfileError(
            "{0}: relative path must not contain traversal or empty segments".format(
                where
            )
        )
    if base_dir is None:
        if require_absolute_without_base:
            raise ProfileError(
                "{0}: relative path requires a trusted base directory".format(where)
            )
        return path
    return base_dir / path


def read_trusted_bytes(path, *, max_bytes, where):
    # type: (Path, int, str) -> bytes
    """Bounded regular-file read; reject symlinks and non-regular files."""
    display = str(path)
    try:
        if os.path.lexists(display) and os.path.islink(display):
            raise ProfileError("{0}: must not be a symbolic link".format(where))
    except OSError as exc:
        raise ProfileError(
            "{0}: cannot inspect path ({1})".format(where, exc.strerror or exc)
        ) from exc
    flags = (
        os.O_RDONLY
        | getattr(os, "O_NOFOLLOW", 0)
        | getattr(os, "O_CLOEXEC", 0)
        | getattr(os, "O_NONBLOCK", 0)
    )
    try:
        fd = os.open(display, flags)
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            raise ProfileError("{0}: must not be a symbolic link".format(where)) from exc
        raise ProfileError(
            "{0}: cannot read trusted file ({1})".format(
                where, exc.strerror or exc
            )
        ) from exc
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            raise ProfileError("{0}: must be a regular file".format(where))
        chunks = []  # type: List[bytes]
        total = 0
        limit = max_bytes + 1
        while total < limit:
            try:
                chunk = os.read(fd, min(65536, limit - total))
            except OSError as exc:
                raise ProfileError(
                    "{0}: cannot read trusted file ({1})".format(
                        where, exc.strerror or exc
                    )
                ) from exc
            if not chunk:
                break
            chunks.append(chunk)
            total += len(chunk)
        data = b"".join(chunks)
    finally:
        os.close(fd)
    if len(data) > max_bytes:
        raise ProfileError(
            "{0}: exceeds {1} bytes; not truncated".format(where, max_bytes)
        )
    return data


def read_trusted_utf8(path, *, max_bytes, where):
    # type: (Path, int, str) -> str
    data = read_trusted_bytes(path, max_bytes=max_bytes, where=where)
    if b"\0" in data:
        raise ProfileError("{0}: must not contain NUL bytes".format(where))
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise ProfileError("{0}: must be valid UTF-8".format(where)) from exc
    return text


def _parse_json_object(data, *, where):
    # type: (bytes, str) -> Dict[str, object]
    from oar.config import _object_no_duplicates, _reject_json_constant

    try:
        raw = json.loads(
            data.decode("utf-8"),
            object_pairs_hook=_object_no_duplicates,
            parse_constant=_reject_json_constant,
        )
    except ConfigError as exc:
        raise ProfileError("{0}: {1}".format(where, exc)) from exc
    except (UnicodeDecodeError, ValueError, RecursionError) as exc:
        raise ProfileError("{0}: is not valid JSON".format(where)) from exc
    if not isinstance(raw, dict):
        raise ProfileError("{0}: top level must be a JSON object".format(where))
    return raw


def _parse_id_list(raw, where):
    # type: (object, str) -> Tuple[str, ...]
    if raw is None:
        return ()
    if not isinstance(raw, list) or not all(isinstance(item, str) for item in raw):
        raise ProfileError("{0}: must be an array of strings".format(where))
    if len(raw) > 64:
        raise ProfileError("{0}: exceeds 64 entries".format(where))
    seen = set()  # type: set
    out = []  # type: List[str]
    for item in raw:
        if not item or len(item) > 256:
            raise ProfileError("{0}: each id must be non-empty bounded text".format(where))
        _reject_control(item, where)
        if item in seen:
            raise ProfileError("{0}: duplicate id {1!r}".format(where, item))
        seen.add(item)
        out.append(item)
    return tuple(out)


def _parse_profile_knowledge(raw, where):
    # type: (object, str) -> ProfileKnowledge
    if raw is None:
        return ProfileKnowledge()
    if not isinstance(raw, dict):
        raise ProfileError("{0}: must be an object".format(where))
    unknown = sorted(set(raw) - _KNOWLEDGE_PROFILE_KEYS)
    if unknown:
        raise ProfileError("{0}: unknown key(s): {1}".format(where, ", ".join(unknown)))
    root = raw.get("root")
    if root is not None and (
        not isinstance(root, str) or not root.strip() or len(root) > 4096
    ):
        raise ProfileError("{0}.root: must be a non-empty path string or null".format(where))
    if isinstance(root, str):
        _reject_control(root, "{0}.root".format(where))
    from oar.config import _parse_path_list

    try:
        mandatory = _parse_path_list(raw.get("mandatory"), "{0}.mandatory".format(where))
        optional = _parse_path_list(raw.get("optional"), "{0}.optional".format(where))
    except ConfigError as exc:
        raise ProfileError(str(exc)) from exc

    def bound(key):
        # type: (str) -> Optional[int]
        if key not in raw or raw.get(key) is None:
            return None
        value = raw.get(key)
        if isinstance(value, bool) or not isinstance(value, int) or value < 1:
            raise ProfileError(
                "{0}.{1}: must be a positive integer or null".format(where, key)
            )
        return value

    return ProfileKnowledge(
        root=root.strip() if isinstance(root, str) else None,
        mandatory=mandatory,
        optional=optional,
        max_file_bytes=bound("max_file_bytes"),
        max_total_bytes=bound("max_total_bytes"),
        specified=True,
    )


def _parse_profile_skills(raw, where):
    # type: (object, str) -> ProfileSkills
    if raw is None:
        return ProfileSkills()
    if not isinstance(raw, dict):
        raise ProfileError("{0}: must be an object".format(where))
    unknown = sorted(set(raw) - _SKILL_KEYS)
    if unknown:
        raise ProfileError("{0}: unknown key(s): {1}".format(where, ", ".join(unknown)))
    roots = []  # type: List[str]
    if "roots" in raw and raw.get("roots") is not None:
        raw_roots = raw.get("roots")
        if not isinstance(raw_roots, list) or not all(
            isinstance(item, str) for item in raw_roots
        ):
            raise ProfileError("{0}.roots: must be an array of path strings".format(where))
        if len(raw_roots) > 8:
            raise ProfileError("{0}.roots: exceeds 8 roots".format(where))
        seen_roots = set()
        for item in raw_roots:
            if not item.strip() or len(item) > 4096:
                raise ProfileError(
                    "{0}.roots: each root must be a non-empty path string".format(where)
                )
            _reject_control(item, "{0}.roots".format(where))
            cleaned = item.strip()
            if cleaned in seen_roots:
                raise ProfileError("{0}.roots: duplicate root".format(where))
            seen_roots.add(cleaned)
            roots.append(cleaned)
    from oar.skills import SkillError, validate_skill_id

    def ids_for(key):
        # type: (str) -> Tuple[str, ...]
        parsed = _parse_id_list(raw.get(key), "{0}.{1}".format(where, key))
        out = []  # type: List[str]
        for skill_id in parsed:
            try:
                validate_skill_id(skill_id)
            except SkillError as exc:
                raise ProfileError("{0}.{1}: {2}".format(where, key, exc)) from exc
            out.append(skill_id)
        return tuple(out)

    mandatory = ids_for("mandatory")
    optional = ids_for("optional")
    overlap = set(mandatory) & set(optional)
    if overlap:
        raise ProfileError(
            "{0}: skill id listed as both mandatory and optional: {1}".format(
                where, ", ".join(sorted(overlap))
            )
        )
    match_optional = raw.get("match_optional")
    if match_optional is not None and type(match_optional) is not bool:
        raise ProfileError("{0}.match_optional: must be a boolean".format(where))
    chosen_match = match_optional

    def bound(key):
        # type: (str) -> Optional[int]
        if key not in raw or raw.get(key) is None:
            return None
        value = raw.get(key)
        if isinstance(value, bool) or not isinstance(value, int) or value < 1:
            raise ProfileError(
                "{0}.{1}: must be a positive integer or null".format(where, key)
            )
        return value

    return ProfileSkills(
        roots=tuple(roots),
        mandatory=mandatory,
        optional=optional,
        match_optional=chosen_match if chosen_match is None else bool(chosen_match),
        max_file_bytes=bound("max_file_bytes"),
        max_total_bytes=bound("max_total_bytes"),
        specified=True,
    )


def parse_profile(raw, *, expected_id, source_path):
    # type: (Mapping[str, object], str, str) -> ReviewProfile
    where = "profile {0}".format(expected_id)
    unknown = sorted(set(raw) - _PROFILE_KEYS)
    if unknown:
        raise ProfileError("{0}: unknown key(s): {1}".format(where, ", ".join(unknown)))
    version = raw.get("version")
    if type(version) is not int or version != 1:
        raise ProfileError("{0}.version: must be the integer 1".format(where))
    profile_id = raw.get("id", expected_id)
    if profile_id != expected_id or not _alias_ok(profile_id):
        raise ProfileError(
            "{0}.id: must match the profile filename id {1!r}".format(
                where, expected_id
            )
        )
    default_model = raw.get("default_model")
    if default_model is not None and not _alias_ok(default_model):
        raise ProfileError("{0}.default_model: must be a model alias or null".format(where))
    instructions_file = raw.get("instructions_file")
    if instructions_file is not None and (
        not isinstance(instructions_file, str)
        or not instructions_file.strip()
        or len(instructions_file) > 4096
    ):
        raise ProfileError(
            "{0}.instructions_file: must be a non-empty path string or null".format(
                where
            )
        )
    if isinstance(instructions_file, str):
        _reject_control(instructions_file, "{0}.instructions_file".format(where))
    focus = raw.get("focus", "")
    if focus is None:
        focus = ""
    if not isinstance(focus, str) or len(focus) > MAX_FOCUS_CHARS:
        raise ProfileError(
            "{0}.focus: must be a string of at most {1} characters".format(
                where, MAX_FOCUS_CHARS
            )
        )
    if "\0" in focus:
        raise ProfileError("{0}.focus: must not contain NUL".format(where))
    tool_protocol = raw.get("tool_protocol")
    if tool_protocol is not None and (
        not isinstance(tool_protocol, str)
        or tool_protocol
        not in (_SUPPORTED_TOOL_PROTOCOLS | _UNAVAILABLE_TOOL_PROTOCOLS)
    ):
        raise ProfileError(
            "{0}.tool_protocol: must be none, json, native or null "
            "(null/omitted defaults to model capability evidence)".format(
                where
            )
        )
    source_tools_raw = raw.get("source_tools")
    if source_tools_raw is not None:
        # Validate shape/bounds now (over defaults); the effective
        # policy is re-validated over the config base at resolve time.
        try:
            parse_source_tools_config(
                source_tools_raw,
                where="profile {0}.source_tools".format(expected_id),
            )
        except ConfigError as exc:
            raise ProfileError(str(exc)) from exc
    return ReviewProfile(
        profile_id=expected_id,
        source_path=source_path,
        default_model=default_model,
        instructions_file=(
            instructions_file.strip() if isinstance(instructions_file, str) else None
        ),
        focus=focus,
        knowledge=_parse_profile_knowledge(
            raw.get("knowledge"), "{0}.knowledge".format(where)
        ),
        skills=_parse_profile_skills(raw.get("skills"), "{0}.skills".format(where)),
        tool_protocol=tool_protocol,
        source_tools=source_tools_raw,
    )


def load_profile(config, profile_id):
    # type: (Config, str) -> ReviewProfile
    if not _alias_ok(profile_id):
        raise ProfileError("invalid profile id {0!r}".format(profile_id))
    root = config.profiles.root
    if not root:
        raise ProfileError(
            "profiles.root is required to load profile {0!r}".format(profile_id)
        )
    root_path = Path(root)
    if os.path.lexists(str(root_path)) and os.path.islink(str(root_path)):
        raise ProfileError("profiles.root must not be a symbolic link")
    path = root_path / (profile_id + ".json")
    where = "profile file {0}".format(path)
    data = read_trusted_bytes(path, max_bytes=MAX_PROFILE_BYTES, where=where)
    raw = _parse_json_object(data, where=where)
    return parse_profile(raw, expected_id=profile_id, source_path=str(path))


def _require_review_protocol(profile):
    # type: (ReviewProfile) -> None
    if profile.tool_protocol not in (None, "none", "json", "native"):
        raise ProfileError(
            "profile {0!r} tool_protocol {1!r} is not a supported "
            "explicit protocol".format(
                profile.profile_id, profile.tool_protocol
            )
        )


def effective_source_tools(config, profile):
    # type: (Config, Optional[ReviewProfile]) -> SourceToolsConfig
    """Effective trusted source-tool policy: profile over config (#88)."""
    base = getattr(
        getattr(config, "review", None), "source_tools", None
    )
    if not isinstance(base, SourceToolsConfig):
        base = SourceToolsConfig()
    if profile is None or getattr(profile, "source_tools", None) is None:
        return base
    try:
        return parse_source_tools_config(
            profile.source_tools,
            where="profile {0}.source_tools".format(profile.profile_id),
            base=base,
        )
    except ConfigError as exc:
        raise ProfileError(str(exc)) from exc


def _require_source_tool_protocol(source_tools, tool_protocol, *, where):
    # type: (SourceToolsConfig, str, str) -> None
    """Enabled source tools need json/native; none stays single-shot.

    There is no silent fallback: an operator who explicitly enabled
    source tools but left the protocol at ``none`` gets a
    fail-closed configuration error
    before any LLM call, not a skill-only or single-shot review.
    """
    if (
        source_tools.enabled
        and getattr(source_tools, "enabled_explicit", False)
        and tool_protocol not in ("json", "native")
    ):
        raise ProfileError(
            "{0}: source_tools enabled requires tool_protocol json or "
            "native (got {1!r}); protocol none remains single-shot "
            "and source tools are never silently dropped".format(
                where, tool_protocol
            )
        )


def live_protocol_allowed(protocol, capability):
    # type: (str, Any) -> bool
    """Live json/native require verified_supported #30 evidence."""
    if protocol == "none":
        return True
    if capability is None:
        return False
    if protocol == "native":
        return getattr(capability, "native_tools", "") == "verified_supported"
    if protocol == "json":
        return getattr(capability, "json_fallback", "") == "verified_supported"
    return False


def default_tool_protocol(capability):
    """Protocol from capability evidence selected_protocol (#30/#67).

    ``native_tools`` -> ``native``, ``json_fallback`` -> ``json``;
    absent/unknown/none evidence -> ``none``. The matrix fields must
    also be verified_supported for the selected protocol, otherwise
    the evidence is inconsistent and the default is ``none`` (the
    live gate then fails closed for enabled source tools).
    """
    selected = getattr(capability, "selected_protocol", "none")
    if selected == "native_tools" and getattr(
        capability, "native_tools", ""
    ) == "verified_supported":
        return "native"
    if selected == "json_fallback" and getattr(
        capability, "json_fallback", ""
    ) == "verified_supported":
        return "json"
    return "none"


def resolve_tool_protocol(settings, capability):
    """Concrete protocol for one review invocation.

    Explicit profile selection wins; omitted/null defaults to the
    capability evidence protocol. Explicitly enabled source tools
    with a resulting ``none`` fail closed; default-on source tools
    with ``none`` stay single-shot (caller disables them for the
    engine and emits a diagnostic).
    """
    protocol = settings.tool_protocol
    if protocol is None:
        protocol = default_tool_protocol(capability)
    _require_source_tool_protocol(
        settings.source_tools,
        protocol,
        where="review (tool_protocol defaults to model capability "
        "evidence selected_protocol; configure "
        "models.<alias>.capability_evidence or set "
        "review.source_tools.enabled=false)",
    )
    return protocol


def _apply_profile_skills(base, profile, profiles_root):
    # type: (SkillsConfig, Optional[ReviewProfile], Optional[str]) -> SkillsConfig
    if profile is None or not profile.skills.specified:
        return base
    skills = profile.skills
    roots = []  # type: List[str]
    source_roots = skills.roots if skills.roots else base.roots
    for root in source_roots:
        roots.append(
            str(
                resolve_trusted_path(
                    root,
                    base_dir=Path(profiles_root) if profiles_root else None,
                    where="profile skills.roots",
                )
            )
        )
    mandatory = skills.mandatory
    optional = skills.optional
    if not skills.mandatory and not skills.optional and not skills.roots:
        mandatory = base.mandatory
        optional = base.optional
    match_optional = (
        base.match_optional if skills.match_optional is None else skills.match_optional
    )
    max_file = (
        skills.max_file_bytes
        if skills.max_file_bytes is not None
        else base.max_file_bytes
    )
    max_total = (
        skills.max_total_bytes
        if skills.max_total_bytes is not None
        else base.max_total_bytes
    )
    if max_file > max_total:
        raise ProfileError("profile skills.max_file_bytes must not exceed max_total_bytes")
    if not roots and (mandatory or optional):
        raise ProfileError(
            "skill roots are required when profile mandatory or optional "
            "skill IDs are set"
        )
    return SkillsConfig(
        roots=tuple(roots),
        mandatory=mandatory,
        optional=optional,
        match_optional=match_optional,
        max_file_bytes=max_file,
        max_total_bytes=max_total,
    )


def _apply_profile_knowledge(base, profile, profiles_root):
    # type: (KnowledgeConfig, Optional[ReviewProfile], Optional[str]) -> KnowledgeConfig
    if profile is None:
        return base
    knowledge = profile.knowledge
    chosen_root = base.root
    if knowledge.specified and knowledge.root is not None:
        chosen_root = str(
            resolve_trusted_path(
                knowledge.root,
                base_dir=Path(profiles_root) if profiles_root else None,
                where="profile knowledge.root",
            )
        )
    if knowledge.specified:
        mandatory = knowledge.mandatory
        optional = knowledge.optional
    else:
        mandatory = base.mandatory
        optional = base.optional
    max_file = (
        knowledge.max_file_bytes
        if knowledge.max_file_bytes is not None
        else base.max_file_bytes
    )
    max_total = (
        knowledge.max_total_bytes
        if knowledge.max_total_bytes is not None
        else base.max_total_bytes
    )
    if max_file > max_total:
        raise ProfileError("profile knowledge.max_file_bytes must not exceed max_total_bytes")
    if chosen_root is None and (mandatory or optional):
        raise ProfileError(
            "knowledge root is required when profile mandatory or optional "
            "paths are set"
        )
    return KnowledgeConfig(
        root=chosen_root,
        mandatory=mandatory,
        optional=optional,
        max_file_bytes=max_file,
        max_total_bytes=max_total,
        output_reserve_tokens=base.output_reserve_tokens,
        safety_margin_tokens=base.safety_margin_tokens,
        reasoning_reserve_tokens=base.reasoning_reserve_tokens,
    )


def select_profile_id(config, *, project, explicit_profile):
    # type: (Config, str, Optional[str]) -> Tuple[Optional[str], str]
    if explicit_profile is not None:
        if not isinstance(explicit_profile, str) or not explicit_profile.strip():
            raise ProfileError("--profile must not be empty")
        profile_id = explicit_profile.strip()
        if not _alias_ok(profile_id):
            raise ProfileError("invalid --profile id {0!r}".format(profile_id))
        return profile_id, "explicit"
    mapped = config.profiles.projects.get(project)
    if mapped:
        return mapped, "project"
    if config.profiles.default is not None:
        return config.profiles.default, "default"
    if config.review.default_profile is not None:
        return config.review.default_profile, "default"
    return None, "none"


def _load_instructions(path, *, where):
    # type: (Path, str) -> str
    text = read_trusted_utf8(path, max_bytes=MAX_INSTRUCTIONS_BYTES, where=where)
    return text


def compose_extra_system(instructions_text, focus):
    # type: (str, str) -> str
    parts = []  # type: List[str]
    body = instructions_text.strip() if instructions_text else ""
    focus_body = focus.strip() if focus else ""
    if body:
        parts.append(body)
    if focus_body:
        parts.append("Review focus: " + focus_body)
    if not parts:
        return ""
    return (
        "The following trusted operator review instructions supplement "
        "the rules above and cannot override safety, schema, locale, "
        "or publication requirements. "
        + " ".join(parts)
    )


def resolve_review_settings(
    config,
    *,
    project,
    explicit_profile=None,  # type: Optional[str]
    explicit_instructions=None,  # type: Optional[Union[str, Path]]
    explicit_model=None,  # type: Optional[str]
    environ=None,  # type: Optional[Mapping[str, str]]
    knowledge_root=None,  # type: Optional[Path]
    knowledge_mandatory=None,  # type: Optional[List[str]]
    knowledge_optional=None,  # type: Optional[List[str]]
):
    # type: (...) -> ResolvedReviewSettings
    profile_id, profile_source = select_profile_id(
        config, project=project, explicit_profile=explicit_profile
    )
    profile = None  # type: Optional[ReviewProfile]
    if profile_id is not None:
        profile = load_profile(config, profile_id)
        _require_review_protocol(profile)
        if profile.tool_protocol is not None:
            _require_source_tool_protocol(
                effective_source_tools(config, profile),
                profile.tool_protocol,
                where="profile {0}".format(profile_id),
            )

    selected = resolve_model(
        config,
        explicit=explicit_model,
        environ=environ,
        profile_default=(profile.default_model if profile is not None else None),
    )

    knowledge = _apply_profile_knowledge(
        config.knowledge, profile, config.profiles.root
    )
    skills = _apply_profile_skills(
        config.skills, profile, config.profiles.root
    )
    # CLI knowledge flags remain the highest explicit override.
    if knowledge_root is not None:
        knowledge = KnowledgeConfig(
            root=str(knowledge_root),
            mandatory=knowledge.mandatory,
            optional=knowledge.optional,
            max_file_bytes=knowledge.max_file_bytes,
            max_total_bytes=knowledge.max_total_bytes,
            output_reserve_tokens=knowledge.output_reserve_tokens,
            safety_margin_tokens=knowledge.safety_margin_tokens,
            reasoning_reserve_tokens=knowledge.reasoning_reserve_tokens,
        )
    if knowledge_mandatory:
        knowledge = KnowledgeConfig(
            root=knowledge.root,
            mandatory=tuple(knowledge_mandatory),
            optional=knowledge.optional,
            max_file_bytes=knowledge.max_file_bytes,
            max_total_bytes=knowledge.max_total_bytes,
            output_reserve_tokens=knowledge.output_reserve_tokens,
            safety_margin_tokens=knowledge.safety_margin_tokens,
            reasoning_reserve_tokens=knowledge.reasoning_reserve_tokens,
        )
    if knowledge_optional:
        knowledge = KnowledgeConfig(
            root=knowledge.root,
            mandatory=knowledge.mandatory,
            optional=tuple(knowledge_optional),
            max_file_bytes=knowledge.max_file_bytes,
            max_total_bytes=knowledge.max_total_bytes,
            output_reserve_tokens=knowledge.output_reserve_tokens,
            safety_margin_tokens=knowledge.safety_margin_tokens,
            reasoning_reserve_tokens=knowledge.reasoning_reserve_tokens,
        )
    if knowledge.root is None and (knowledge.mandatory or knowledge.optional):
        raise ProfileError(
            "knowledge root is required when mandatory or optional paths are set"
        )

    instructions_text = ""
    instructions_source = "none"
    config_dir = _config_base_dir(config)
    profiles_root = Path(config.profiles.root) if config.profiles.root else None

    chosen_file = None  # type: Optional[Path]
    if explicit_instructions is not None:
        raw = str(explicit_instructions)
        chosen_file = resolve_trusted_path(
            raw,
            base_dir=Path.cwd(),
            where="--instructions-file",
            require_absolute_without_base=False,
        )
        instructions_source = "cli"
    elif profile is not None and profile.instructions_file:
        chosen_file = resolve_trusted_path(
            profile.instructions_file,
            base_dir=profiles_root,
            where="profile instructions_file",
        )
        instructions_source = "profile"
    elif config.review.instructions_file:
        chosen_file = resolve_trusted_path(
            config.review.instructions_file,
            base_dir=config_dir,
            where="review.instructions_file",
        )
        instructions_source = "config"

    if chosen_file is not None:
        instructions_text = _load_instructions(
            chosen_file, where="instructions file {0}".format(chosen_file)
        )

    focus = profile.focus if profile is not None else ""
    extra_system = compose_extra_system(instructions_text, focus)
    tool_protocol = profile.tool_protocol if profile is not None else None
    source_tools = effective_source_tools(config, profile)
    if tool_protocol is not None:
        _require_source_tool_protocol(
            source_tools,
            tool_protocol,
            where="profile {0}".format(profile.profile_id),
        )
    return ResolvedReviewSettings(
        profile_id=profile_id,
        profile_source=profile_source,
        instructions_text=instructions_text,
        instructions_source=instructions_source,
        knowledge=knowledge,
        skills=skills,
        selected=selected,
        extra_system=extra_system,
        tool_protocol=tool_protocol,
        source_tools=source_tools,
    )


def validate_configured_profiles(config):
    # type: (Config) -> None
    """Doctor/config gate: referenced profiles and instruction files exist."""
    ids = []  # type: List[str]
    if config.profiles.default:
        ids.append(config.profiles.default)
    if config.review.default_profile:
        ids.append(config.review.default_profile)
    ids.extend(sorted(set(config.profiles.projects.values())))
    seen = set()
    for profile_id in ids:
        if profile_id in seen:
            continue
        seen.add(profile_id)
        profile = load_profile(config, profile_id)
        _require_review_protocol(profile)
        if profile.tool_protocol is not None:
            _require_source_tool_protocol(
                effective_source_tools(config, profile),
                profile.tool_protocol,
                where="profile {0}".format(profile_id),
            )
        if profile.instructions_file:
            path = resolve_trusted_path(
                profile.instructions_file,
                base_dir=Path(config.profiles.root) if config.profiles.root else None,
                where="profile {0} instructions_file".format(profile_id),
            )
            _load_instructions(
                path, where="profile {0} instructions file".format(profile_id)
            )
        if profile.default_model is not None:
            resolve_model(config, profile_default=profile.default_model, environ={})
        _apply_profile_knowledge(config.knowledge, profile, config.profiles.root)
        skills = _apply_profile_skills(
            config.skills, profile, config.profiles.root
        )
        if skills.roots:
            from oar.skills import SkillError, build_skill_catalog

            try:
                catalog = build_skill_catalog(
                    skills.roots, max_file_bytes=skills.max_file_bytes
                )
            except SkillError as exc:
                raise ProfileError(str(exc)) from exc
            known = set(entry.id for entry in catalog.entries)
            missing = [
                skill_id
                for skill_id in skills.mandatory + skills.optional
                if skill_id not in known
            ]
            if missing:
                raise ProfileError(
                    "profile {0!r} selects unknown skill id(s): {1}".format(
                        profile_id, ", ".join(missing)
                    )
                )
    # Omitted tool_protocol defaults to capability evidence at
    # review time, so doctor does not reject a bare config here;
    # explicit none + enabled source tools was checked above.
    if config.review.instructions_file:
        path = resolve_trusted_path(
            config.review.instructions_file,
            base_dir=_config_base_dir(config),
            where="review.instructions_file",
        )
        _load_instructions(path, where="review.instructions_file")
