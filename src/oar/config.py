"""Trusted configuration and model-alias selection (OAR-05).

Configuration is trusted operator input: only it (and the operator's
environment / explicit CLI flags) may control endpoints, credentials and
model selection. PR content is data and never reaches this module.

Secrets are never stored in the JSON file. A model entry names an
environment variable (``api_key_env``); the value is read on demand and
never included in reprs, summaries or error messages. Literal credential
fields in the config file are rejected.

There is no implicit config discovery: a file is loaded only from an
explicit ``--config`` path or the ``OAR_CONFIG`` environment variable, so
running inside an untrusted checkout cannot silently pick up its config.
Without either, built-in defaults apply (mock-oriented, no endpoint, no
credentials, actual gateway model IDs unknown).

Model selection precedence, highest first:

1. explicit CLI selection (``--model``)
2. ``OAR_MODEL`` environment variable
3. selected profile ``default_model`` (#37)
4. ``default_model`` in the config file
5. built-in default (``qwen``)

An explicitly selected (CLI or env) alias that is unknown or disabled is a
hard error: there is no silent fallback to another model. The same holds
for a configured default that is unknown or disabled. ``OAR_MODEL`` /
``OAR_CONFIG`` set but empty are likewise hard errors, distinct from unset.

Redaction covers only credential values read via ``api_key_env``. Other
operator-supplied strings (config path, model ID, endpoint, alias) are
preserved verbatim for trusted local diagnostics and are not scanned or
auto-redacted; they must not themselves contain secrets.
"""


import json
import math
import os
import re
from oar.compat import dataclass, field
from pathlib import Path
from types import MappingProxyType
from typing import Dict, FrozenSet, List, Mapping, Optional, Set, Tuple, Union
from urllib.parse import urlsplit

ENV_CONFIG = "OAR_CONFIG"
ENV_MODEL = "OAR_MODEL"

BUILTIN_DEFAULT_MODEL = "qwen"
MAX_CONFIG_BYTES = 256 * 1024
_MAX_CONFIG_BYTES = MAX_CONFIG_BYTES  # backwards-compatible alias
_ALIAS_RE = re.compile(r"^[a-z][a-z0-9_-]{0,63}$")
_ENV_NAME_RE = re.compile(r"^[A-Z][A-Z0-9_]{0,127}$")
# Keys that would carry a literal secret; rejected anywhere in the file.
_SECRET_KEYS = frozenset(
    {
        "api_key",
        "apikey",
        "access_token",
        "auth_token",
        "authorization",
        "bearer",
        "credential",
        "credentials",
        "password",
        "passwd",
        "private_key",
        "secret",
        "token",
    }
)
_TOP_KEYS = frozenset(
    {
        "version",
        "default_model",
        "models",
        "knowledge",
        "skills",
        "tls",
        "repository",
        "review",
        "profiles",
        "publication",
        "feedback",
    }
)
_PUBLICATION_KEYS = frozenset({"inline_comments"})
_INLINE_COMMENT_KEYS = frozenset(
    {"enabled", "max_comments", "verified_contract"}
)
_VERIFIED_CONTRACT_KEYS = frozenset({"server", "version"})
DEFAULT_INLINE_MAX_COMMENTS = 20
MAX_INLINE_MAX_COMMENTS = 100
_INLINE_SERVER_MAX_CHARS = 512
_INLINE_VERSION_RE = re.compile(
    r"^[0-9]+(\.[0-9]+){1,3}([.-][A-Za-z0-9._+-]+)?$"
)
_REVIEW_KEYS = frozenset(
    {"instructions_file", "default_profile", "recovery", "source_tools"}
)
_SOURCE_TOOLS_KEYS = frozenset(
    {
        "enabled",
        "max_output_bytes",
        "default_list_limit",
        "max_list_limit",
        "default_search_limit",
        "max_search_limit",
        "max_offset",
        "max_query_chars",
        "max_entries_scanned",
        "max_bytes_scanned",
        "max_excerpt_chars",
    }
)
# #88 source-tool bounds mirror oar.source_tools.SourceToolLimits
# defaults/hard ceilings; config stays import-light and the limits
# object re-validates on conversion, so drift fails closed.
SOURCE_TOOLS_BOUNDS = {
    "max_output_bytes": (32 * 1024, 512, 256 * 1024),
    "default_list_limit": (50, 1, 500),
    "max_list_limit": (200, 1, 500),
    "default_search_limit": (50, 1, 500),
    "max_search_limit": (200, 1, 500),
    "max_offset": (10000, 0, 100000),
    "max_query_chars": (256, 1, 1024),
    "max_entries_scanned": (5000, 1, 20000),
    "max_bytes_scanned": (16 * 1024 * 1024, 1, 64 * 1024 * 1024),
    "max_excerpt_chars": (200, 16, 1000),
}
_FEEDBACK_KEYS = frozenset(
    {
        "enabled",
        "store_path",
        "allowlist",
        "verified_contract",
        "max_store_bytes",
        "retention_days",
        "overlap_comments",
        "max_comments_per_sync",
        "memory_prs",
        "web_links",
    }
)
# #81 bounds: trusted config may lower these, never raise past ceilings.
DEFAULT_FEEDBACK_STORE_FILENAME = "feedback.sqlite3"
DEFAULT_FEEDBACK_MAX_STORE_BYTES = 64 * 1024 * 1024
MAX_FEEDBACK_STORE_BYTES = 1024 * 1024 * 1024
DEFAULT_FEEDBACK_OVERLAP_COMMENTS = 50
MAX_FEEDBACK_OVERLAP_COMMENTS = 1000
DEFAULT_FEEDBACK_MAX_COMMENTS_PER_SYNC = 1000
MAX_FEEDBACK_COMMENTS_PER_SYNC = 10000
_MAX_FEEDBACK_ALLOWLIST_PROJECTS = 256
_MAX_FEEDBACK_ALLOWLIST_USERS = 512
_RECOVERY_KEYS = frozenset({"enabled", "max_retries"})
# #79 hard bound: trusted config may lower the allowance, never raise it
# past this ceiling. One allowance is shared across transport and
# validation failures; there is no per-layer multiplication.
MAX_RECOVERY_RETRIES = 3
DEFAULT_RECOVERY_MAX_RETRIES = 1
_PROFILES_KEYS = frozenset({"root", "default", "projects"})
_PROFILE_ID_RE = re.compile(r"^[a-z][a-z0-9_-]{0,63}$")
_MAX_PROFILE_PROJECTS = 256
_REPOSITORY_KEYS = frozenset(
    {"root", "allow_fetch", "remote", "git_executable", "projects"}
)
_MODEL_KEYS = frozenset(
    {
        "enabled",
        "model_id",
        "endpoint",
        "api_key_env",
        "context_limit_tokens",
        "context_length",
        "max_context_length",
        "server_context_limit",
        "max_output_tokens",
        "safety_margin_ratio",
        "timeout_seconds",
        "capability_evidence",
    }
)
_KNOWLEDGE_KEYS = frozenset(
    {
        "root",
        "mandatory",
        "optional",
        "max_file_bytes",
        "max_total_bytes",
        "output_reserve_tokens",
        "safety_margin_tokens",
        "reasoning_reserve_tokens",
    }
)
_SKILLS_KEYS = frozenset(
    {
        "roots",
        "mandatory",
        "optional",
        "match_optional",
        "max_file_bytes",
        "max_total_bytes",
    }
)
_SKILL_ID_RE = re.compile(r"^[a-z][a-z0-9_-]{0,63}$")
_TLS_KEYS = frozenset({"onedev", "llm"})
# Defaults aligned with oar.knowledge / oar.reviewer bounds.
_DEFAULT_MAX_FILE_BYTES = 64 * 1024
_DEFAULT_MAX_TOTAL_BYTES = 128 * 1024
_DEFAULT_OUTPUT_RESERVE_TOKENS = 4096
_DEFAULT_SAFETY_MARGIN_TOKENS = 512
# Initial configurable targets (unverified); see OAR-29 / llm defaults.
_DEFAULT_CONTEXT_LIMIT_TOKENS = 131072
_DEFAULT_MAX_OUTPUT_TOKENS = 16000
_DEFAULT_REASONING_RESERVE_TOKENS = 2048
_DEFAULT_SAFETY_MARGIN_RATIO = 0.15


class ConfigError(ValueError):
    """Invalid configuration or model selection. Messages never carry secrets."""


@dataclass(frozen=True)
class ModelConfig:
    alias: str
    enabled: bool = True
    model_id: Optional[str] = None
    endpoint: Optional[str] = None
    api_key_env: Optional[str] = None
    # context_limit_tokens kept as synonym of context_length (base).
    context_limit_tokens: Optional[int] = _DEFAULT_CONTEXT_LIMIT_TOKENS
    max_context_length: Optional[int] = None
    server_context_limit: Optional[int] = None
    max_output_tokens: Optional[int] = _DEFAULT_MAX_OUTPUT_TOKENS
    safety_margin_ratio: float = _DEFAULT_SAFETY_MARGIN_RATIO
    timeout_seconds: float = 60.0
    capability_evidence: Optional[str] = None

    @property
    def context_length(self):
        # type: () -> Optional[int]
        return self.context_limit_tokens

    def secret_from_env(self, environ: Optional[Mapping[str, str]] = None) -> Optional[str]:
        """Read the credential from the named env var, or None if unnamed.

        Raises ConfigError naming the variable (never any value) when the
        variable is named but unset or empty.
        """
        if self.api_key_env is None:
            return None
        env = os.environ if environ is None else environ
        value = env.get(self.api_key_env)
        if value is None or value == "":
            raise ConfigError(
                "environment variable {0} for model {1!r} is not set".format(
                    self.api_key_env, self.alias
                )
            )
        return value

    def redacted_summary(self) -> Dict[str, object]:
        return {
            "alias": self.alias,
            "enabled": self.enabled,
            "model_id": self.model_id,
            "endpoint": self.endpoint,
            "api_key_env": self.api_key_env,
            "api_key": "<redacted>" if self.api_key_env else None,
            "context_limit_tokens": self.context_limit_tokens,
            "context_length": self.context_limit_tokens,
            "max_context_length": self.max_context_length,
            "server_context_limit": self.server_context_limit,
            "max_output_tokens": self.max_output_tokens,
            "safety_margin_ratio": self.safety_margin_ratio,
            "timeout_seconds": self.timeout_seconds,
            "capability_evidence": self.capability_evidence,
        }


@dataclass(frozen=True)
class ServiceTlsConfig:
    """Independent TLS settings for OneDev and LLM (OAR-29)."""

    onedev_verify: bool = True
    onedev_ca_file: Optional[str] = None
    onedev_security_level: Optional[int] = None
    llm_verify: bool = True
    llm_ca_file: Optional[str] = None
    llm_security_level: Optional[int] = None

    def onedev_settings(self):
        from oar.http import validate_tls_settings

        return validate_tls_settings(
            verify=self.onedev_verify,
            ca_file=self.onedev_ca_file,
            security_level=self.onedev_security_level,
        )

    def llm_settings(self):
        from oar.http import validate_tls_settings

        return validate_tls_settings(
            verify=self.llm_verify,
            ca_file=self.llm_ca_file,
            security_level=self.llm_security_level,
        )

    def warning_messages(self):
        # type: () -> Tuple[str, ...]
        messages = []
        messages.extend(self.onedev_settings().warning_messages("onedev"))
        messages.extend(self.llm_settings().warning_messages("llm"))
        return tuple(messages)

    def redacted_summary(self) -> Dict[str, object]:
        return {
            "onedev": {
                "verify": self.onedev_verify,
                "ca_file": self.onedev_ca_file,
                "security_level": self.onedev_security_level,
            },
            "llm": {
                "verify": self.llm_verify,
                "ca_file": self.llm_ca_file,
                "security_level": self.llm_security_level,
            },
        }


@dataclass(frozen=True)
class KnowledgeConfig:
    """Trusted external knowledge selection (OAR-10). Paths are data only."""

    root: Optional[str] = None
    mandatory: Tuple[str, ...] = ()
    optional: Tuple[str, ...] = ()
    max_file_bytes: int = _DEFAULT_MAX_FILE_BYTES
    max_total_bytes: int = _DEFAULT_MAX_TOTAL_BYTES
    output_reserve_tokens: int = _DEFAULT_OUTPUT_RESERVE_TOKENS
    safety_margin_tokens: int = _DEFAULT_SAFETY_MARGIN_TOKENS
    reasoning_reserve_tokens: int = _DEFAULT_REASONING_RESERVE_TOKENS

    def redacted_summary(self) -> Dict[str, object]:
        return {
            "root": self.root,
            "mandatory": list(self.mandatory),
            "optional": list(self.optional),
            "max_file_bytes": self.max_file_bytes,
            "max_total_bytes": self.max_total_bytes,
            "output_reserve_tokens": self.output_reserve_tokens,
            "safety_margin_tokens": self.safety_margin_tokens,
            "reasoning_reserve_tokens": self.reasoning_reserve_tokens,
        }

    @property
    def configured(self) -> bool:
        """True when a root is set (selection may still be empty)."""
        return self.root is not None


@dataclass(frozen=True)
class SkillsConfig:
    """Trusted skill roots and IDs (#48). Later #37 profiles select these."""

    roots: Tuple[str, ...] = ()
    mandatory: Tuple[str, ...] = ()
    optional: Tuple[str, ...] = ()
    match_optional: bool = True
    max_file_bytes: int = _DEFAULT_MAX_FILE_BYTES
    max_total_bytes: int = _DEFAULT_MAX_TOTAL_BYTES

    def redacted_summary(self) -> Dict[str, object]:
        return {
            "roots": list(self.roots),
            "mandatory": list(self.mandatory),
            "optional": list(self.optional),
            "match_optional": self.match_optional,
            "max_file_bytes": self.max_file_bytes,
            "max_total_bytes": self.max_total_bytes,
        }

    @property
    def configured(self) -> bool:
        return bool(self.roots)


@dataclass(frozen=True)
class RepositoryConfig:
    """Trusted Git repository root / fetch policy (#33).

    ``root`` maps OneDev project paths to local clones via BareCacheLayout
    (or ``projects`` overrides). ``allow_fetch`` enables explicit controlled
    fetch when objects/refs are missing; default is False (fail closed with
    a clear missing-commit error). ``--repo`` on the CLI overrides the
    resolved path for one run.
    """

    root: Optional[str] = None
    allow_fetch: bool = False
    remote: str = "origin"
    git_executable: str = "git"
    projects: Mapping[str, str] = field(default_factory=dict)

    def __post_init__(self) -> None:
        object.__setattr__(
            self, "projects", MappingProxyType(dict(self.projects))
        )

    def redacted_summary(self) -> Dict[str, object]:
        return {
            "root": self.root,
            "allow_fetch": self.allow_fetch,
            "remote": self.remote,
            "git_executable": self.git_executable,
            "project_mappings": len(self.projects),
        }


@dataclass(frozen=True)
class RecoveryConfig:
    """Trusted bounded review recovery settings (#79).

    Enabled by default with one extra attempt. ``max_retries`` counts
    extra attempts (not total attempts) and is hard-bounded by
    :data:`MAX_RECOVERY_RETRIES` however it is constructed, so PR
    content, profiles and model output can never widen it. Disabled
    (or ``max_retries=0``) preserves the single-attempt behaviour.
    """

    enabled: bool = True
    max_retries: int = DEFAULT_RECOVERY_MAX_RETRIES

    def __post_init__(self) -> None:
        if not isinstance(self.enabled, bool):
            raise ConfigError("review.recovery.enabled: must be a boolean")
        if (
            isinstance(self.max_retries, bool)
            or not isinstance(self.max_retries, int)
            or not 0 <= self.max_retries <= MAX_RECOVERY_RETRIES
        ):
            raise ConfigError(
                "review.recovery.max_retries: must be an integer in "
                "0..{0}".format(MAX_RECOVERY_RETRIES)
            )

    @property
    def allowance(self) -> int:
        """Extra attempts actually permitted (0 when disabled)."""
        return self.max_retries if self.enabled else 0

    def redacted_summary(self) -> Dict[str, object]:
        return {"enabled": self.enabled, "max_retries": self.max_retries}


@dataclass(frozen=True)
class SourceToolsConfig:
    """Trusted source-tool policy (#88).

    Enabled by default in V0.3. The tool protocol defaults to the
    selected model capability evidence ``selected_protocol`` (see
    ``oar.profiles``); a trusted profile may explicitly select
    ``none``/``json``/``native`` instead. Live json/native requires
    verified per-alias capability evidence; there is no silent
    fallback for an explicitly enabled policy. When ``enabled`` is
    omitted (default-on) and capability evidence selects no tool
    protocol, review stays single-shot with a diagnostic instead of
    failing; explicit ``enabled: true`` with no protocol fails
    closed. Set ``enabled: false`` to preserve V0.2 exactly.
    A trusted profile may override individual fields (see
    ``oar.profiles``); PR content and model output never can. Bounds
    mirror :class:`oar.source_tools.SourceToolLimits` hard ceilings.
    """

    enabled: bool = True
    # Provenance: True only when trusted config/profile explicitly
    # set ``enabled``. Default-on + no capability protocol degrades
    # to single-shot; explicit-on + no protocol fails closed.
    enabled_explicit: bool = False
    max_output_bytes: int = 32 * 1024
    default_list_limit: int = 50
    max_list_limit: int = 200
    default_search_limit: int = 50
    max_search_limit: int = 200
    max_offset: int = 10000
    max_query_chars: int = 256
    max_entries_scanned: int = 5000
    max_bytes_scanned: int = 16 * 1024 * 1024
    max_excerpt_chars: int = 200

    def __post_init__(self) -> None:
        if not isinstance(self.enabled, bool):
            raise ConfigError("review.source_tools.enabled: must be a boolean")
        for name, (_default, minimum, maximum) in SOURCE_TOOLS_BOUNDS.items():
            value = getattr(self, name)
            if (
                isinstance(value, bool)
                or not isinstance(value, int)
                or not minimum <= value <= maximum
            ):
                raise ConfigError(
                    "review.source_tools.{0}: must be an integer in "
                    "{1}..{2}".format(name, minimum, maximum)
                )
        if self.default_list_limit > self.max_list_limit:
            raise ConfigError(
                "review.source_tools.default_list_limit must be "
                "<= max_list_limit"
            )
        if self.default_search_limit > self.max_search_limit:
            raise ConfigError(
                "review.source_tools.default_search_limit must be "
                "<= max_search_limit"
            )

    def to_limits(self):
        """Convert to trusted SourceToolLimits (re-validated there)."""
        from oar.source_tools import SourceToolLimits

        return SourceToolLimits(
            max_output_bytes=self.max_output_bytes,
            default_list_limit=self.default_list_limit,
            max_list_limit=self.max_list_limit,
            default_search_limit=self.default_search_limit,
            max_search_limit=self.max_search_limit,
            max_offset=self.max_offset,
            max_query_chars=self.max_query_chars,
            max_entries_scanned=self.max_entries_scanned,
            max_bytes_scanned=self.max_bytes_scanned,
            max_excerpt_chars=self.max_excerpt_chars,
        )

    def redacted_summary(self) -> Dict[str, object]:
        out = {"enabled": self.enabled}  # type: Dict[str, object]
        for name in SOURCE_TOOLS_BOUNDS:
            out[name] = getattr(self, name)
        return out


@dataclass(frozen=True)
class ReviewConfig:
    """Trusted review instruction settings (#37). No language selector."""

    instructions_file: Optional[str] = None
    default_profile: Optional[str] = None
    recovery: RecoveryConfig = field(default_factory=RecoveryConfig)
    source_tools: SourceToolsConfig = field(
        default_factory=SourceToolsConfig
    )

    def redacted_summary(self) -> Dict[str, object]:
        return {
            "instructions_file": self.instructions_file,
            "default_profile": self.default_profile,
            "recovery": self.recovery.redacted_summary(),
            "source_tools": self.source_tools.redacted_summary(),
        }


@dataclass(frozen=True)
class ProfilesConfig:
    """Trusted profile root and project mapping (#37)."""

    root: Optional[str] = None
    default: Optional[str] = None
    projects: Mapping[str, str] = field(default_factory=dict)

    def __post_init__(self) -> None:
        object.__setattr__(
            self, "projects", MappingProxyType(dict(self.projects))
        )

    def redacted_summary(self) -> Dict[str, object]:
        return {
            "root": self.root,
            "default": self.default,
            "project_mappings": len(self.projects),
        }


def normalize_inline_server(value: object, *, recorded: bool = False) -> str:
    """Return a comparable origin for a trusted OneDev base URL.

    ``recorded=True`` rejects path, query and fragment instead of stripping
    them. Malformed URLs, including invalid ports and IPv6, return empty.
    """
    if not isinstance(value, str):
        return ""
    text = value.strip()
    if not text or len(text) > _INLINE_SERVER_MAX_CHARS:
        return ""
    try:
        parsed = urlsplit(text)
        port = parsed.port
    except ValueError:
        return ""
    if parsed.scheme not in ("https", "http") or not parsed.netloc:
        return ""
    if parsed.username or parsed.password:
        return ""
    if recorded and (
        parsed.path not in ("", "/") or parsed.query or parsed.fragment
    ):
        return ""
    host = parsed.hostname or ""
    if not host:
        return ""
    default_port = 443 if parsed.scheme == "https" else 80
    if port is None or port == default_port:
        netloc = host.lower()
    else:
        netloc = "{0}:{1}".format(host.lower(), port)
    return "{0}://{1}".format(parsed.scheme.lower(), netloc)


@dataclass(frozen=True)
class VerifiedInlineContract:
    """Operator-recorded live Code Comment contract for one server/version."""

    server: str
    version: str

    def redacted_summary(self) -> Dict[str, object]:
        return {"server": self.server, "version": self.version}


@dataclass(frozen=True)
class InlineCommentsConfig:
    """Trusted native inline-comment publication settings (#43)."""

    enabled: bool = False
    max_comments: int = DEFAULT_INLINE_MAX_COMMENTS
    verified_contract: Optional[VerifiedInlineContract] = None

    def redacted_summary(self) -> Dict[str, object]:
        contract = None
        if self.verified_contract is not None:
            contract = self.verified_contract.redacted_summary()
        return {
            "enabled": self.enabled,
            "max_comments": self.max_comments,
            "verified_contract": contract,
        }


@dataclass(frozen=True)
class PublicationConfig:
    inline_comments: InlineCommentsConfig = field(
        default_factory=InlineCommentsConfig
    )

    def redacted_summary(self) -> Dict[str, object]:
        return {"inline_comments": self.inline_comments.redacted_summary()}


@dataclass(frozen=True)
class FeedbackConfig:
    """Trusted authorized-feedback collection settings (#81).

    Enabled by default in V0.3, with the SQLite store defaulting to
    ``feedback.sqlite3`` beside the trusted config file -- including
    a config in the cwd, normalized to an absolute path at parse
    time (or under ``~/.local/share/oar/`` for built-in defaults);
    set ``enabled: false`` to opt out. ``allowlist`` maps a project path to the
    numeric OneDev user IDs authorized to give feedback there; it is
    the only authorization source for live sync (never display names
    or comment claims). ``verified_contract`` records the operator-
    verified OneDev comment read/pagination/author contract for one
    exact server/version; without it live sync fails closed and only
    the attested local import route is available.
    """

    enabled: bool = True
    store_path: Optional[str] = None
    allowlist: Mapping[str, Tuple[int, ...]] = field(default_factory=dict)
    verified_contract: Optional[VerifiedInlineContract] = None
    max_store_bytes: int = DEFAULT_FEEDBACK_MAX_STORE_BYTES
    retention_days: int = 0
    overlap_comments: int = DEFAULT_FEEDBACK_OVERLAP_COMMENTS
    max_comments_per_sync: int = DEFAULT_FEEDBACK_MAX_COMMENTS_PER_SYNC
    web_links: Mapping[str, str] = field(default_factory=dict)
    memory_prs: Mapping[str, Tuple[int, ...]] = field(default_factory=dict)

    def __post_init__(self) -> None:
        object.__setattr__(self, "web_links", MappingProxyType(dict(self.web_links)))
        object.__setattr__(self, "memory_prs", MappingProxyType(
            {key: tuple(values) for key, values in self.memory_prs.items()}
        ))
        object.__setattr__(
            self,
            "allowlist",
            MappingProxyType(
                {
                    project: tuple(users)
                    for project, users in dict(self.allowlist).items()
                }
            ),
        )

    def allowlist_for(self, project):
        """Authorized author IDs as strings, or None if unconfigured."""
        users = self.allowlist.get(project)
        if users is None:
            return None
        return tuple(str(user) for user in users)

    def redacted_summary(self) -> Dict[str, object]:
        contract = None
        if self.verified_contract is not None:
            contract = self.verified_contract.redacted_summary()
        return {
            "enabled": self.enabled,
            "store_path": self.store_path,
            "allowlist_projects": len(self.allowlist),
            "allowlist_users": sum(
                len(users) for users in self.allowlist.values()
            ),
            "verified_contract": contract,
            "max_store_bytes": self.max_store_bytes,
            "retention_days": self.retention_days,
            "overlap_comments": self.overlap_comments,
            "max_comments_per_sync": self.max_comments_per_sync,
        }


@dataclass(frozen=True)
class Config:
    models: Mapping[str, ModelConfig]
    default_model: Optional[str] = None
    knowledge: KnowledgeConfig = KnowledgeConfig()
    skills: SkillsConfig = SkillsConfig()
    tls: ServiceTlsConfig = ServiceTlsConfig()
    repository: RepositoryConfig = RepositoryConfig()
    review: ReviewConfig = ReviewConfig()
    profiles: ProfilesConfig = ProfilesConfig()
    publication: PublicationConfig = field(default_factory=PublicationConfig)
    feedback: FeedbackConfig = field(default_factory=FeedbackConfig)
    source: str = "built-in defaults"

    def __post_init__(self) -> None:
        object.__setattr__(self, "models", MappingProxyType(dict(self.models)))

    def redacted_summary(self) -> Dict[str, object]:
        return {
            "source": self.source,
            "default_model": self.default_model,
            "knowledge": self.knowledge.redacted_summary(),
            "skills": self.skills.redacted_summary(),
            "tls": self.tls.redacted_summary(),
            "repository": self.repository.redacted_summary(),
            "review": self.review.redacted_summary(),
            "profiles": self.profiles.redacted_summary(),
            "publication": self.publication.redacted_summary(),
            "feedback": self.feedback.redacted_summary(),
            "models": {
                alias: model.redacted_summary()
                for alias, model in sorted(self.models.items())
            },
        }


@dataclass(frozen=True)
class SelectedModel:
    alias: str
    model: ModelConfig
    source: str  # "explicit", "environment", "config-default" or "built-in-default"


def builtin_config() -> Config:
    """Mock-oriented defaults: qwen/deepseek enabled, IDs/endpoints unknown."""
    models = {
        "qwen": ModelConfig(
            alias="qwen",
            max_context_length=_DEFAULT_CONTEXT_LIMIT_TOKENS,
        ),
        "deepseek": ModelConfig(
            alias="deepseek",
            max_context_length=_DEFAULT_CONTEXT_LIMIT_TOKENS,
        ),
    }
    knowledge = KnowledgeConfig()
    _cross_validate_unified_budgets(models, knowledge)
    return Config(models=models, knowledge=knowledge, skills=SkillsConfig())


def unified_reserve_for(model, knowledge):
    # type: (ModelConfig, KnowledgeConfig) -> int
    """Single output+reasoning reserve for knowledge and the review engine."""
    from oar.budget import unified_output_reserve

    max_out = model.max_output_tokens
    if max_out is None:
        max_out = _DEFAULT_MAX_OUTPUT_TOKENS
    return unified_output_reserve(max_out, knowledge.reasoning_reserve_tokens)


def _reject_secret_keys(node: object, where: str) -> None:
    # Iterative: deeply nested input must not exhaust the call stack.
    stack = [node]
    while stack:
        current = stack.pop()
        if isinstance(current, dict):
            for key, value in current.items():
                if isinstance(key, str) and key.lower() in _SECRET_KEYS:
                    raise ConfigError(
                        f"{where}: literal credential field {key!r} is not "
                        "allowed; name an environment variable via api_key_env"
                    )
                stack.append(value)
        elif isinstance(current, list):
            stack.extend(current)


def _validate_endpoint(where: str, endpoint: str) -> None:
    """https URL only; no whitespace/control chars, userinfo (even empty),
    query or fragment (even empty delimiters), and a valid port."""
    if any(ord(c) <= 0x20 or ord(c) == 0x7F for c in endpoint):
        raise ConfigError(
            f"{where}.endpoint: must not contain whitespace or control characters"
        )
    if "?" in endpoint or "#" in endpoint:
        raise ConfigError(
            f"{where}.endpoint: must not contain credentials, query or fragment"
        )
    try:
        parts = urlsplit(endpoint)
        hostname = parts.hostname
        port = parts.port  # raises ValueError for bad/out-of-range port
        username, password = parts.username, parts.password
    except ValueError as exc:
        raise ConfigError(f"{where}.endpoint: invalid https URL") from exc
    if parts.scheme != "https" or not hostname:
        raise ConfigError(f"{where}.endpoint: must be an https URL")
    if "@" in parts.netloc or username is not None or password is not None:
        raise ConfigError(
            f"{where}.endpoint: must not contain credentials, query or fragment"
        )
    if parts.netloc.endswith(":"):
        raise ConfigError(f"{where}.endpoint: invalid https URL (empty port)")
    if port is not None and not 1 <= port <= 65535:
        raise ConfigError(f"{where}.endpoint: port must be in 1..65535")


def _check_unknown(keys: Set[str], allowed: FrozenSet[str], where: str) -> None:
    unknown = sorted(keys - allowed)
    if unknown:
        raise ConfigError(f"{where}: unknown key(s): {', '.join(unknown)}")


def _parse_model(alias: str, raw: object) -> ModelConfig:
    where = f"models.{alias}"
    if not isinstance(alias, str) or not _ALIAS_RE.fullmatch(alias):
        raise ConfigError(f"invalid model alias {alias!r}")
    if not isinstance(raw, dict):
        raise ConfigError(f"{where}: must be an object")
    _check_unknown(set(raw), _MODEL_KEYS, where)

    enabled = raw.get("enabled", True)
    if not isinstance(enabled, bool):
        raise ConfigError(f"{where}.enabled: must be a boolean")

    model_id = raw.get("model_id")
    if model_id is not None and (
        not isinstance(model_id, str)
        or not model_id.strip()
        or len(model_id) > 256
        or any(ord(c) < 0x20 for c in model_id)
    ):
        raise ConfigError(f"{where}.model_id: must be a non-empty string or null")

    endpoint = raw.get("endpoint")
    if endpoint is not None:
        if not isinstance(endpoint, str) or len(endpoint) > 2048:
            raise ConfigError(f"{where}.endpoint: must be a string or null")
        _validate_endpoint(where, endpoint)

    api_key_env = raw.get("api_key_env")
    if api_key_env is not None and (
        not isinstance(api_key_env, str) or not _ENV_NAME_RE.fullmatch(api_key_env)
    ):
        raise ConfigError(
            f"{where}.api_key_env: must be an environment variable name or null"
        )

    # context_length preferred; context_limit_tokens kept as synonym.
    if "context_length" in raw and "context_limit_tokens" in raw:
        if raw.get("context_length") != raw.get("context_limit_tokens"):
            raise ConfigError(
                "{0}: context_length and context_limit_tokens conflict".format(
                    where
                )
            )
    if "context_length" in raw:
        context = raw.get("context_length")
    else:
        context = raw.get("context_limit_tokens", _DEFAULT_CONTEXT_LIMIT_TOKENS)
    if context is not None and (
        isinstance(context, bool)
        or not isinstance(context, int)
        or not 1 <= context <= 10000000
    ):
        raise ConfigError(
            "{0}.context_length: must be a positive integer or null".format(
                where
            )
        )

    max_context = raw.get("max_context_length")
    if max_context is None and context is not None:
        max_context = context
    if max_context is not None and (
        isinstance(max_context, bool)
        or not isinstance(max_context, int)
        or not 1 <= max_context <= 10000000
    ):
        raise ConfigError(
            "{0}.max_context_length: must be a positive integer or null".format(
                where
            )
        )

    server_limit = raw.get("server_context_limit")
    if server_limit is not None and (
        isinstance(server_limit, bool)
        or not isinstance(server_limit, int)
        or not 1 <= server_limit <= 10000000
    ):
        raise ConfigError(
            "{0}.server_context_limit: must be a positive integer or null".format(
                where
            )
        )

    max_output = raw.get("max_output_tokens", _DEFAULT_MAX_OUTPUT_TOKENS)
    if max_output is not None and (
        isinstance(max_output, bool)
        or not isinstance(max_output, int)
        or not 1 <= max_output <= 10000000
    ):
        raise ConfigError(
            "{0}.max_output_tokens: must be a positive integer or null".format(
                where
            )
        )

    ratio = raw.get("safety_margin_ratio", _DEFAULT_SAFETY_MARGIN_RATIO)
    if (
        isinstance(ratio, bool)
        or not isinstance(ratio, (int, float))
        or (isinstance(ratio, float) and not math.isfinite(ratio))
        or not 0 <= float(ratio) < 1
    ):
        raise ConfigError(
            "{0}.safety_margin_ratio: must be a finite number in [0, 1)".format(
                where
            )
        )

    timeout = raw.get("timeout_seconds", 60.0)
    if (
        isinstance(timeout, bool)
        or not isinstance(timeout, (int, float))
        # Range-check ints directly: math.isfinite(huge_int) overflows.
        or (isinstance(timeout, float) and not math.isfinite(timeout))
        or not 0 < timeout <= 600
    ):
        raise ConfigError(
            "{0}.timeout_seconds: must be a finite number in (0, 600]".format(
                where
            )
        )

    capability_evidence = _parse_optional_path(
        raw.get("capability_evidence"),
        "{0}.capability_evidence".format(where),
    )

    if context is not None and max_context is not None and max_context < context:
        raise ConfigError(
            "{0}.max_context_length: must be >= context_length".format(where)
        )
    if (
        max_context is not None
        and server_limit is not None
        and max_context > server_limit
    ):
        raise ConfigError(
            "{0}.max_context_length: must be <= server_context_limit".format(
                where
            )
        )

    # Structural limit checks only here. Floor budget is cross-validated
    # in parse_config against the unified output+reasoning reserve once
    # knowledge is known.
    return ModelConfig(
        alias=alias,
        enabled=enabled,
        model_id=model_id,
        endpoint=endpoint,
        api_key_env=api_key_env,
        context_limit_tokens=context,
        max_context_length=max_context,
        server_context_limit=server_limit,
        max_output_tokens=max_output,
        safety_margin_ratio=float(ratio),
        timeout_seconds=float(timeout),
        capability_evidence=capability_evidence,
    )


def _parse_path_list(raw: object, where: str) -> Tuple[str, ...]:
    if raw is None:
        return ()
    if not isinstance(raw, list) or not all(isinstance(p, str) for p in raw):
        raise ConfigError(f"{where}: must be an array of strings")
    if len(raw) > 64:
        raise ConfigError(f"{where}: exceeds 64 entries")
    for path in raw:
        if not path or len(path) > 256 or any(ord(c) < 0x20 for c in path):
            raise ConfigError(
                f"{where}: each path must be non-empty bounded text"
            )
    return tuple(raw)


def _parse_knowledge(raw: object) -> KnowledgeConfig:
    where = "knowledge"
    if raw is None:
        return KnowledgeConfig()
    if not isinstance(raw, dict):
        raise ConfigError(f"{where}: must be an object")
    _check_unknown(set(raw), _KNOWLEDGE_KEYS, where)

    root = raw.get("root")
    if root is not None and (
        not isinstance(root, str)
        or not root.strip()
        or len(root) > 4096
        or any(ord(c) < 0x20 for c in root)
    ):
        raise ConfigError(f"{where}.root: must be a non-empty path string or null")

    mandatory = _parse_path_list(raw.get("mandatory"), f"{where}.mandatory")
    optional = _parse_path_list(raw.get("optional"), f"{where}.optional")

    def bound_int(
        key: str, default: int, *, lo: int, hi: int
    ) -> int:
        value = raw.get(key, default)
        if (
            isinstance(value, bool)
            or not isinstance(value, int)
            or not lo <= value <= hi
        ):
            raise ConfigError(
                f"{where}.{key}: must be an integer in {lo}..{hi}"
            )
        return value

    max_file = bound_int(
        "max_file_bytes", _DEFAULT_MAX_FILE_BYTES, lo=1, hi=_DEFAULT_MAX_TOTAL_BYTES
    )
    max_total = bound_int(
        "max_total_bytes", _DEFAULT_MAX_TOTAL_BYTES, lo=1, hi=_DEFAULT_MAX_TOTAL_BYTES
    )
    if max_file > max_total:
        raise ConfigError(
            f"{where}.max_file_bytes: must not exceed max_total_bytes"
        )
    output_reserve = bound_int(
        "output_reserve_tokens",
        _DEFAULT_OUTPUT_RESERVE_TOKENS,
        lo=0,
        hi=10_000_000,
    )
    safety = bound_int(
        "safety_margin_tokens",
        _DEFAULT_SAFETY_MARGIN_TOKENS,
        lo=0,
        hi=10000000,
    )
    reasoning_reserve = bound_int(
        "reasoning_reserve_tokens",
        _DEFAULT_REASONING_RESERVE_TOKENS,
        lo=0,
        hi=10000000,
    )

    if root is None and (mandatory or optional):
        raise ConfigError(
            "{0}.root: required when mandatory or optional paths are set".format(
                where
            )
        )

    return KnowledgeConfig(
        root=root,
        mandatory=mandatory,
        optional=optional,
        max_file_bytes=max_file,
        max_total_bytes=max_total,
        output_reserve_tokens=output_reserve,
        safety_margin_tokens=safety,
        reasoning_reserve_tokens=reasoning_reserve,
    )


def _parse_skill_id_list(raw: object, where: str) -> Tuple[str, ...]:
    if raw is None:
        return ()
    if not isinstance(raw, list) or not all(isinstance(p, str) for p in raw):
        raise ConfigError(f"{where}: must be an array of strings")
    if len(raw) > 64:
        raise ConfigError(f"{where}: exceeds 64 entries")
    seen = set()  # type: Set[str]
    out = []  # type: List[str]
    for skill_id in raw:
        if not _SKILL_ID_RE.fullmatch(skill_id):
            raise ConfigError(
                f"{where}: each id must match [a-z][a-z0-9_-]{{0,63}}"
            )
        if skill_id in seen:
            raise ConfigError(f"{where}: duplicate id {skill_id!r}")
        seen.add(skill_id)
        out.append(skill_id)
    return tuple(out)


def _parse_skill_roots(raw: object, where: str) -> Tuple[str, ...]:
    if raw is None:
        return ()
    if not isinstance(raw, list) or not all(isinstance(p, str) for p in raw):
        raise ConfigError(f"{where}: must be an array of path strings")
    if len(raw) > 8:
        raise ConfigError(f"{where}: exceeds 8 roots")
    out = []  # type: List[str]
    seen = set()  # type: Set[str]
    for root in raw:
        if (
            not root.strip()
            or len(root) > 4096
            or any(ord(c) < 0x20 for c in root)
        ):
            raise ConfigError(f"{where}: each root must be a non-empty path string")
        if root in seen:
            raise ConfigError(f"{where}: duplicate root")
        seen.add(root)
        out.append(root)
    return tuple(out)


def _parse_skills(raw: object) -> SkillsConfig:
    where = "skills"
    if raw is None:
        return SkillsConfig()
    if not isinstance(raw, dict):
        raise ConfigError(f"{where}: must be an object")
    _check_unknown(set(raw), _SKILLS_KEYS, where)
    roots = _parse_skill_roots(raw.get("roots"), f"{where}.roots")
    mandatory = _parse_skill_id_list(raw.get("mandatory"), f"{where}.mandatory")
    optional = _parse_skill_id_list(raw.get("optional"), f"{where}.optional")
    overlap = set(mandatory) & set(optional)
    if overlap:
        raise ConfigError(
            "{0}: skill id listed as both mandatory and optional: {1}".format(
                where, ", ".join(sorted(overlap))
            )
        )
    match_optional = raw.get("match_optional", True)
    if type(match_optional) is not bool:
        raise ConfigError(f"{where}.match_optional: must be a boolean")

    def bound_int(key: str, default: int, *, lo: int, hi: int) -> int:
        value = raw.get(key, default)
        if (
            isinstance(value, bool)
            or not isinstance(value, int)
            or not lo <= value <= hi
        ):
            raise ConfigError(
                f"{where}.{key}: must be an integer in {lo}..{hi}"
            )
        return value

    max_file = bound_int(
        "max_file_bytes", _DEFAULT_MAX_FILE_BYTES, lo=1, hi=_DEFAULT_MAX_TOTAL_BYTES
    )
    max_total = bound_int(
        "max_total_bytes", _DEFAULT_MAX_TOTAL_BYTES, lo=1, hi=_DEFAULT_MAX_TOTAL_BYTES
    )
    if max_file > max_total:
        raise ConfigError(
            f"{where}.max_file_bytes: must not exceed max_total_bytes"
        )
    if not roots and (mandatory or optional):
        raise ConfigError(
            "{0}.roots: required when mandatory or optional skill IDs are set".format(
                where
            )
        )
    return SkillsConfig(
        roots=roots,
        mandatory=mandatory,
        optional=optional,
        match_optional=match_optional,
        max_file_bytes=max_file,
        max_total_bytes=max_total,
    )


def _parse_repository(raw: object) -> RepositoryConfig:
    if raw is None:
        return RepositoryConfig()
    if not isinstance(raw, dict):
        raise ConfigError("repository: must be an object or null")
    _check_unknown(set(raw), _REPOSITORY_KEYS, "repository")
    root = raw.get("root")
    if root is not None and (not isinstance(root, str) or not root.strip()):
        raise ConfigError("repository.root: must be a non-empty path string or null")
    allow_fetch = raw.get("allow_fetch", False)
    if type(allow_fetch) is not bool:
        raise ConfigError("repository.allow_fetch: must be a boolean")
    remote = raw.get("remote", "origin")
    if not isinstance(remote, str) or not remote.strip() or any(
        ch.isspace() for ch in remote
    ):
        raise ConfigError("repository.remote: must be a non-empty remote name")
    git_executable = raw.get("git_executable", "git")
    if git_executable is None:
        git_executable = "git"
    if not isinstance(git_executable, str) or not git_executable.strip():
        raise ConfigError(
            "repository.git_executable: must be a non-empty executable path "
            "or null (default git)"
        )
    projects_raw = raw.get("projects", {})
    if projects_raw is None:
        projects_raw = {}
    if not isinstance(projects_raw, dict):
        raise ConfigError("repository.projects: must be an object")
    projects = {}  # type: Dict[str, str]
    for key, value in projects_raw.items():
        if not isinstance(key, str) or not key.strip():
            raise ConfigError("repository.projects: keys must be project paths")
        if not isinstance(value, str) or not value.strip():
            raise ConfigError(
                "repository.projects[{0!r}]: must be a relative path string".format(
                    key
                )
            )
        if value.startswith("/") or ".." in Path(value).parts:
            raise ConfigError(
                "repository.projects[{0!r}]: must be a relative path without "
                "traversal".format(key)
            )
        projects[key] = value
    return RepositoryConfig(
        root=root.strip() if isinstance(root, str) else None,
        allow_fetch=allow_fetch,
        remote=remote.strip(),
        git_executable=git_executable.strip(),
        projects=projects,
    )


def _parse_optional_path(raw: object, where: str) -> Optional[str]:
    if raw is None:
        return None
    if (
        not isinstance(raw, str)
        or not raw.strip()
        or len(raw) > 4096
        or any(ord(c) < 0x20 or ord(c) == 0x7F for c in raw)
    ):
        raise ConfigError(
            "{0}: must be a non-empty path string or null".format(where)
        )
    return raw.strip()


def _parse_profile_id(raw: object, where: str) -> Optional[str]:
    if raw is None:
        return None
    if not isinstance(raw, str) or not _PROFILE_ID_RE.fullmatch(raw):
        raise ConfigError("{0}: must be a profile id or null".format(where))
    return raw


def _parse_publication(raw: object) -> PublicationConfig:
    where = "publication"
    if raw is None:
        return PublicationConfig()
    if not isinstance(raw, dict):
        raise ConfigError("{0}: must be an object or null".format(where))
    _check_unknown(set(raw), _PUBLICATION_KEYS, where)
    inline_raw = raw.get("inline_comments")
    if inline_raw is None:
        return PublicationConfig()
    inline_where = "publication.inline_comments"
    if not isinstance(inline_raw, dict):
        raise ConfigError("{0}: must be an object or null".format(inline_where))
    _check_unknown(set(inline_raw), _INLINE_COMMENT_KEYS, inline_where)
    enabled = inline_raw.get("enabled", False)
    if not isinstance(enabled, bool):
        raise ConfigError("{0}.enabled: must be a boolean".format(inline_where))
    max_comments = inline_raw.get("max_comments", DEFAULT_INLINE_MAX_COMMENTS)
    if (
        isinstance(max_comments, bool)
        or not isinstance(max_comments, int)
        or max_comments < 1
        or max_comments > MAX_INLINE_MAX_COMMENTS
    ):
        raise ConfigError(
            "{0}.max_comments: must be an integer in 1..{1}".format(
                inline_where, MAX_INLINE_MAX_COMMENTS
            )
        )
    contract = _parse_verified_inline_contract(
        inline_raw.get("verified_contract"),
        "{0}.verified_contract".format(inline_where),
    )
    return PublicationConfig(
        inline_comments=InlineCommentsConfig(
            enabled=enabled,
            max_comments=max_comments,
            verified_contract=contract,
        )
    )


def _parse_verified_inline_contract(
    raw: object, where: str
) -> Optional[VerifiedInlineContract]:
    if raw is None:
        return None
    if not isinstance(raw, dict):
        raise ConfigError("{0}: must be an object or null".format(where))
    _check_unknown(set(raw), _VERIFIED_CONTRACT_KEYS, where)
    server = raw.get("server")
    version = raw.get("version")
    origin = normalize_inline_server(server, recorded=True)
    if not origin:
        raise ConfigError(
            "{0}.server: must be an http(s) origin without credentials, "
            "path, query or fragment".format(where)
        )
    if not isinstance(version, str) or not _INLINE_VERSION_RE.fullmatch(
        version.strip()
    ):
        raise ConfigError(
            "{0}.version: must be a parseable server version".format(where)
        )
    return VerifiedInlineContract(server=origin, version=version.strip())


def _feedback_int(raw, key, default, low, high):
    value = raw.get(key, default)
    if isinstance(value, bool) or not isinstance(value, int) or not low <= value <= high:
        raise ConfigError(
            "feedback.{0}: must be an integer in {1}..{2}".format(key, low, high)
        )
    return value


def _config_directory_absolute(source):
    """Absolute directory of a trusted config source, or None.

    A config named by a bare filename (``--config config.json``)
    lives in the cwd at load time, so its directory is that cwd --
    not the user data directory.  Normalizing to an absolute path
    here, once, keeps the review and feedback CLIs on the same
    store and prevents a relative default from being joined onto
    the config directory a second time by the resolver.
    """
    if not source or source == "built-in defaults":
        return None
    config_path = Path(os.path.abspath(str(Path(str(source)).expanduser())))
    return config_path.parent


def default_feedback_store_path(source=None):
    """Default SQLite store: beside trusted config, else user data dir.

    Always absolute: beside the config file (including a config in
    the cwd), or under ``~/.local/share/oar/`` for built-in defaults.
    """
    directory = _config_directory_absolute(source)
    if directory is not None:
        return str(directory / DEFAULT_FEEDBACK_STORE_FILENAME)
    return str(
        Path.home() / ".local" / "share" / "oar"
        / DEFAULT_FEEDBACK_STORE_FILENAME
    )


def _normalize_feedback_store_path(store_path, source):
    """Absolute form of an explicit ``store_path`` for a config source.

    Absolute paths are returned unchanged (after ``~`` expansion);
    relative paths resolve against the trusted config file
    directory.  With no config file (built-in defaults, reachable
    only programmatically) a relative path resolves against cwd,
    preserving its previous effective location.
    """
    path = Path(str(store_path)).expanduser()
    if path.is_absolute():
        return str(path)
    directory = _config_directory_absolute(source)
    if directory is not None:
        return str(Path(os.path.abspath(str(directory / path))))
    return os.path.abspath(str(path))


def resolve_feedback_store_path(config):
    """Absolute feedback store path for a loaded config.

    This is the unique resolver used by both the review path and
    the ``oar feedback`` CLI, so both always open the same store.
    An omitted path uses the default beside the config file (or
    the user data directory for built-in defaults); a relative
    ``store_path`` resolves against the trusted config file
    directory, including when that directory is the cwd.  Paths
    already normalized at parse time pass through unchanged, so
    resolution is idempotent and never double-joins.
    """
    feedback_cfg = getattr(config, "feedback", None)
    raw = getattr(feedback_cfg, "store_path", None)
    source = getattr(config, "source", None)
    if not raw:
        return default_feedback_store_path(source)
    return _normalize_feedback_store_path(raw, source)


def _parse_feedback(raw: object, source=None) -> FeedbackConfig:
    where = "feedback"
    if raw is None:
        return FeedbackConfig(store_path=default_feedback_store_path(source))
    if not isinstance(raw, dict):
        raise ConfigError("{0}: must be an object or null".format(where))
    _check_unknown(set(raw), _FEEDBACK_KEYS, where)
    enabled = raw.get("enabled", True)
    if not isinstance(enabled, bool):
        raise ConfigError("{0}.enabled: must be a boolean".format(where))
    store_path = _parse_optional_path(
        raw.get("store_path"), "{0}.store_path".format(where)
    )
    if enabled and store_path is None:
        store_path = default_feedback_store_path(source)
    elif store_path is not None:
        # Normalize once at parse time (absolute, beside the config
        # file for relative paths) so a later cwd change cannot move
        # the store and the resolver never joins it a second time.
        store_path = _normalize_feedback_store_path(store_path, source)
    if store_path is not None and store_path.lower().endswith(".json"):
        raise ConfigError(
            "{0}.store_path: must be a SQLite file separate from the "
            "per-PR JSON memory".format(where)
        )
    allowlist_raw = raw.get("allowlist", {})
    if allowlist_raw is None:
        allowlist_raw = {}
    if not isinstance(allowlist_raw, dict):
        raise ConfigError("{0}.allowlist: must be an object".format(where))
    if len(allowlist_raw) > _MAX_FEEDBACK_ALLOWLIST_PROJECTS:
        raise ConfigError("{0}.allowlist: too many projects".format(where))
    allowlist = {}
    for project, users in allowlist_raw.items():
        if (
            not isinstance(project, str)
            or not project.strip()
            or len(project) > 512
            or any(ord(c) < 0x20 or ord(c) == 0x7F for c in project)
        ):
            raise ConfigError(
                "{0}.allowlist: keys must be project paths".format(where)
            )
        if not isinstance(users, list) or len(users) > _MAX_FEEDBACK_ALLOWLIST_USERS:
            raise ConfigError(
                "{0}.allowlist[{1!r}]: must be a bounded list of user IDs".format(
                    where, project
                )
            )
        parsed_users = []
        for user in users:
            if isinstance(user, bool) or not isinstance(user, int) or user <= 0:
                raise ConfigError(
                    "{0}.allowlist[{1!r}]: user IDs must be positive "
                    "integers (numeric OneDev IDs, never display names)".format(
                        where, project
                    )
                )
            if user not in parsed_users:
                parsed_users.append(user)
        allowlist[project] = tuple(parsed_users)
    contract = _parse_verified_inline_contract(
        raw.get("verified_contract"), "{0}.verified_contract".format(where)
    )
    if contract is not None and not enabled:
        raise ConfigError(
            "{0}.enabled: must be true when a verified contract is "
            "recorded".format(where)
        )
    memory = raw.get("memory_prs", {})
    if not isinstance(memory, dict) or (memory and not enabled):
        raise ConfigError("feedback.memory_prs requires enabled feedback and a project map")
    for project, numbers in memory.items():
        if (not allowlist.get(project) or not isinstance(numbers, list)
                or len(numbers) > 64
                or any(type(n) is not int or not 0 < n < 2**63 for n in numbers)):
            raise ConfigError("feedback.memory_prs requires authorized projects and bounded PR IDs")
    links = raw.get("web_links", {})
    if not isinstance(links, dict):
        raise ConfigError("feedback.web_links requires a trusted object")
    if not enabled or links.get("verified") is not True:
        links = {}
    if links and (not isinstance(links.get("project"), str)
                  or not allowlist.get(links.get("project"))
                  or not isinstance(links.get("origin"), str)
                  or not re.fullmatch(r"https://[A-Za-z0-9.-]+(?::[0-9]{1,5})?", links["origin"])
                  or not isinstance(links.get("server"), str)
                  or not links["server"].startswith("https://")):
        raise ConfigError("feedback.web_links must be verified for a configured project")
    return FeedbackConfig(
        web_links=links,
        memory_prs=memory,
        enabled=enabled,
        store_path=store_path,
        allowlist=allowlist,
        verified_contract=contract,
        max_store_bytes=_feedback_int(
            raw,
            "max_store_bytes",
            DEFAULT_FEEDBACK_MAX_STORE_BYTES,
            1024 * 1024,
            MAX_FEEDBACK_STORE_BYTES,
        ),
        retention_days=_feedback_int(raw, "retention_days", 0, 0, 36500),
        overlap_comments=_feedback_int(
            raw,
            "overlap_comments",
            DEFAULT_FEEDBACK_OVERLAP_COMMENTS,
            0,
            MAX_FEEDBACK_OVERLAP_COMMENTS,
        ),
        max_comments_per_sync=_feedback_int(
            raw,
            "max_comments_per_sync",
            DEFAULT_FEEDBACK_MAX_COMMENTS_PER_SYNC,
            1,
            MAX_FEEDBACK_COMMENTS_PER_SYNC,
        ),
    )


def _parse_recovery(raw: object) -> RecoveryConfig:
    where = "review.recovery"
    if raw is None:
        return RecoveryConfig()
    if not isinstance(raw, dict):
        raise ConfigError("{0}: must be an object or null".format(where))
    _check_unknown(set(raw), _RECOVERY_KEYS, where)
    enabled = raw.get("enabled", True)
    if not isinstance(enabled, bool):
        raise ConfigError("{0}.enabled: must be a boolean".format(where))
    max_retries = raw.get("max_retries", DEFAULT_RECOVERY_MAX_RETRIES)
    if (
        isinstance(max_retries, bool)
        or not isinstance(max_retries, int)
        or not 0 <= max_retries <= MAX_RECOVERY_RETRIES
    ):
        raise ConfigError(
            "{0}.max_retries: must be an integer in 0..{1}".format(
                where, MAX_RECOVERY_RETRIES
            )
        )
    return RecoveryConfig(enabled=enabled, max_retries=max_retries)


def parse_source_tools_config(raw, *, where, base=None):
    # type: (object, str, object) -> SourceToolsConfig
    """Parse a trusted source_tools object over an optional base.

    ``raw`` may be ``None`` (base/defaults), a boolean (only the
    ``enabled`` override, used by profiles) or an object whose
    supplied fields override ``base`` field-by-field. Unknown keys,
    wrong types and out-of-bound values fail closed.
    """
    if base is None:
        base = SourceToolsConfig()
    if raw is None:
        return base
    if isinstance(raw, bool):
        values = {"enabled": raw}
    elif isinstance(raw, dict):
        _check_unknown(set(raw), _SOURCE_TOOLS_KEYS, where)
        values = dict(raw)
    else:
        raise ConfigError(
            "{0}: must be an object, boolean or null".format(where)
        )
    merged = {
        "enabled": base.enabled,
        "enabled_explicit": getattr(base, "enabled_explicit", False),
    }
    for name in SOURCE_TOOLS_BOUNDS:
        merged[name] = getattr(base, name)
    for key, value in values.items():
        if key == "enabled":
            if not isinstance(value, bool):
                raise ConfigError(
                    "{0}.enabled: must be a boolean".format(where)
                )
        else:
            _default, minimum, maximum = SOURCE_TOOLS_BOUNDS[key]
            if (
                isinstance(value, bool)
                or not isinstance(value, int)
                or not minimum <= value <= maximum
            ):
                raise ConfigError(
                    "{0}.{1}: must be an integer in {2}..{3}".format(
                        where, key, minimum, maximum
                    )
                )
        merged[key] = value
        if key == "enabled":
            merged["enabled_explicit"] = True
    try:
        return SourceToolsConfig(**merged)
    except ConfigError as exc:
        # Re-label cross-field errors with the actual trusted source.
        raise ConfigError(
            str(exc).replace("review.source_tools", where, 1)
        ) from exc


def _parse_review(raw: object) -> ReviewConfig:
    where = "review"
    if raw is None:
        return ReviewConfig()
    if not isinstance(raw, dict):
        raise ConfigError("{0}: must be an object or null".format(where))
    _check_unknown(set(raw), _REVIEW_KEYS, where)
    return ReviewConfig(
        instructions_file=_parse_optional_path(
            raw.get("instructions_file"), "{0}.instructions_file".format(where)
        ),
        default_profile=_parse_profile_id(
            raw.get("default_profile"), "{0}.default_profile".format(where)
        ),
        recovery=_parse_recovery(raw.get("recovery")),
        source_tools=parse_source_tools_config(
            raw.get("source_tools"), where="review.source_tools"
        ),
    )


def _parse_profiles(raw: object) -> ProfilesConfig:
    where = "profiles"
    if raw is None:
        return ProfilesConfig()
    if not isinstance(raw, dict):
        raise ConfigError("{0}: must be an object or null".format(where))
    _check_unknown(set(raw), _PROFILES_KEYS, where)
    root = _parse_optional_path(raw.get("root"), "{0}.root".format(where))
    default = _parse_profile_id(raw.get("default"), "{0}.default".format(where))
    projects_raw = raw.get("projects", {})
    if projects_raw is None:
        projects_raw = {}
    if not isinstance(projects_raw, dict):
        raise ConfigError("{0}.projects: must be an object".format(where))
    if len(projects_raw) > _MAX_PROFILE_PROJECTS:
        raise ConfigError(
            "{0}.projects: exceeds {1} entries".format(
                where, _MAX_PROFILE_PROJECTS
            )
        )
    projects = {}  # type: Dict[str, str]
    for key, value in projects_raw.items():
        if (
            not isinstance(key, str)
            or not key.strip()
            or len(key) > 512
            or any(ord(c) < 0x20 or ord(c) == 0x7F for c in key)
        ):
            raise ConfigError(
                "{0}.projects: keys must be project paths".format(where)
            )
        profile_id = _parse_profile_id(
            value, "{0}.projects[{1!r}]".format(where, key)
        )
        if profile_id is None:
            raise ConfigError(
                "{0}.projects[{1!r}]: must be a profile id".format(where, key)
            )
        projects[key] = profile_id
    if (default is not None or projects) and root is None:
        raise ConfigError(
            "{0}.root: required when a default profile or project mapping "
            "is set".format(where)
        )
    return ProfilesConfig(root=root, default=default, projects=projects)


def _parse_tls(raw: object) -> ServiceTlsConfig:
    where = "tls"
    if raw is None:
        return ServiceTlsConfig()
    if not isinstance(raw, dict):
        raise ConfigError("{0}: must be an object".format(where))
    _check_unknown(set(raw), _TLS_KEYS, where)
    from oar.http import TlsConfigError, parse_tls_settings

    def one(service: str):
        try:
            return parse_tls_settings(raw.get(service), "{0}.{1}".format(where, service))
        except TlsConfigError as exc:
            raise ConfigError(str(exc)) from exc

    onedev = one("onedev") if "onedev" in raw else parse_tls_settings(None, "tls.onedev")
    llm = one("llm") if "llm" in raw else parse_tls_settings(None, "tls.llm")
    return ServiceTlsConfig(
        onedev_verify=onedev.verify,
        onedev_ca_file=onedev.ca_file,
        onedev_security_level=onedev.security_level,
        llm_verify=llm.verify,
        llm_ca_file=llm.ca_file,
        llm_security_level=llm.security_level,
    )


def parse_config(raw: object, *, source: str) -> Config:
    """Validate already-decoded JSON. Raises ConfigError; never echoes values
    of credential-like fields (they are rejected by name only)."""
    if not isinstance(raw, dict):
        raise ConfigError("config: top level must be a JSON object")
    _reject_secret_keys(raw, "config")
    _check_unknown(set(raw), _TOP_KEYS, "config")

    version = raw.get("version")
    if type(version) is not int or version != 1:
        raise ConfigError("config.version: must be the integer 1")

    default_model = raw.get("default_model")
    if default_model is not None and (
        not isinstance(default_model, str) or not _ALIAS_RE.fullmatch(default_model)
    ):
        raise ConfigError("config.default_model: must be a model alias or null")

    raw_models = raw.get("models")
    if not isinstance(raw_models, dict) or not raw_models:
        raise ConfigError("config.models: must be a non-empty object")
    models = {alias: _parse_model(alias, entry) for alias, entry in raw_models.items()}
    knowledge = _parse_knowledge(raw.get("knowledge"))
    skills = _parse_skills(raw.get("skills"))
    tls = _parse_tls(raw.get("tls"))
    repository = _parse_repository(raw.get("repository"))
    review = _parse_review(raw.get("review"))
    profiles = _parse_profiles(raw.get("profiles"))
    publication = _parse_publication(raw.get("publication"))
    feedback = _parse_feedback(raw.get("feedback"), source=source)
    if review.default_profile is not None and profiles.root is None:
        raise ConfigError(
            "profiles.root: required when review.default_profile is set"
        )
    if (
        review.default_profile is not None
        and profiles.default is not None
        and review.default_profile != profiles.default
    ):
        raise ConfigError(
            "review.default_profile and profiles.default conflict"
        )
    _cross_validate_unified_budgets(models, knowledge)
    return Config(
        models=models,
        default_model=default_model,
        knowledge=knowledge,
        skills=skills,
        tls=tls,
        repository=repository,
        review=review,
        profiles=profiles,
        publication=publication,
        feedback=feedback,
        source=source,
    )


def _cross_validate_unified_budgets(models, knowledge):
    # type: (Mapping[str, ModelConfig], KnowledgeConfig) -> None
    """Validate each model floor against unified max_output+reasoning reserve.

    Null ``max_output_tokens`` uses the default 16000 for the reserve check
    (same as runtime ``unified_reserve_for``). Null ``context_length`` skips
    the adaptive floor check for that alias.
    """
    from oar.budget import BudgetConfigError, validate_budget_limits

    for alias, model in models.items():
        context = model.context_limit_tokens
        if context is None:
            continue
        try:
            # Null max_output uses the same default as unified_reserve_for.
            reserve = unified_reserve_for(model, knowledge)
            validate_budget_limits(
                context,
                max_context_length=model.max_context_length,
                server_context_limit=model.server_context_limit,
                safety_margin_ratio=model.safety_margin_ratio,
                output_reserve_tokens=reserve,
            )
        except BudgetConfigError as exc:
            raise ConfigError(
                "models.{0}: unified output+reasoning reserve invalid: {1}".format(
                    alias, exc
                )
            ) from exc



def load_config(
    path: Optional[Union[str, Path]] = None,
    *,
    environ: Optional[Mapping[str, str]] = None,
) -> Config:
    """Load from explicit path, else $OAR_CONFIG, else built-in defaults.

    ``OAR_CONFIG`` set but empty is a hard error (distinct from unset,
    which selects built-in defaults); same for an empty explicit path.
    """
    env = os.environ if environ is None else environ
    if path is not None:
        chosen: Optional[Union[str, Path]] = path
        chosen_via = "--config"
    elif ENV_CONFIG in env:
        chosen = env[ENV_CONFIG]
        chosen_via = ENV_CONFIG
    else:
        return builtin_config()
    if isinstance(chosen, str) and chosen == "":
        raise ConfigError(
            f"{chosen_via} is set but empty; unset it or give a config "
            "path; no fallback applied"
        )
    config_path = Path(chosen)
    try:
        with config_path.open("rb") as handle:
            # Bounded read: never pull an unbounded file into memory.
            data = handle.read(MAX_CONFIG_BYTES + 1)
    except OSError as exc:
        raise ConfigError(f"cannot read config file {config_path}: {exc.strerror or exc}") from exc
    if len(data) > MAX_CONFIG_BYTES:
        raise ConfigError(f"config file {config_path} exceeds {MAX_CONFIG_BYTES} bytes")
    try:
        raw = json.loads(
            data.decode("utf-8"),
            object_pairs_hook=_object_no_duplicates,
            parse_constant=_reject_json_constant,
        )
    except ConfigError as exc:
        raise ConfigError(f"config file {config_path}: {exc}") from exc
    except (UnicodeDecodeError, ValueError, RecursionError) as exc:
        # ValueError covers JSONDecodeError and oversized-integer limits.
        raise ConfigError(f"config file {config_path} is not valid JSON") from exc
    return parse_config(raw, source=str(config_path))


def _object_no_duplicates(pairs: List[Tuple[str, object]]) -> Dict[str, object]:
    obj: Dict[str, object] = {}
    for key, value in pairs:
        if key in obj:
            raise ConfigError(f"duplicate key {key!r} in config JSON")
        obj[key] = value
    return obj


def _reject_json_constant(name: str) -> object:
    raise ConfigError(f"nonstandard JSON constant {name} is not allowed")


def config_directory(config):
    # type: (Config) -> Optional[Path]
    """Directory of the loaded config.json, or None for built-in defaults."""
    source = config.source
    if not source or source == "built-in defaults":
        return None
    return Path(source).parent


def resolve_configured_capability_evidence_path(config, alias):
    # type: (Config, str) -> Optional[Path]
    """Resolve the configured evidence path for one alias.

    Relative paths resolve against the config.json directory, not cwd.
    Absolute paths are returned unchanged. There is no directory scan
    and no fallback to another alias.
    """
    model = config.models.get(alias)
    if model is None:
        return None
    raw = model.capability_evidence
    if raw is None:
        return None
    path = Path(raw)
    if path.is_absolute():
        return path
    base = config_directory(config)
    if base is None:
        raise ConfigError(
            "models.{0}.capability_evidence: relative path requires a "
            "config file directory".format(alias)
        )
    return base / path


def resolve_model(
    config: Config,
    *,
    explicit: Optional[str] = None,
    environ: Optional[Mapping[str, str]] = None,
    profile_default: Optional[str] = None,
) -> SelectedModel:
    """Resolve alias by precedence; unknown/disabled never falls back.

    Precedence: explicit CLI > OAR_MODEL > profile default > config
    default_model > built-in default. Architecture also names a project
    default; that is expressed by the selected project profile.
    """
    env = os.environ if environ is None else environ
    if explicit is not None:
        alias, source = explicit, "explicit"
    elif ENV_MODEL in env:
        alias, source = env[ENV_MODEL], "environment"
    elif profile_default is not None:
        alias, source = profile_default, "profile-default"
    elif config.default_model is not None:
        alias, source = config.default_model, "config-default"
    else:
        alias, source = BUILTIN_DEFAULT_MODEL, "built-in-default"

    if not isinstance(alias, str) or not alias.strip():
        if source == "environment":
            raise ConfigError(
                f"{ENV_MODEL} is set but empty; unset it or set a model "
                "alias; no fallback applied"
            )
        raise ConfigError(f"--model must not be empty (selection via {source})")
    alias = alias.strip()
    model = config.models.get(alias)
    if model is None:
        known = ", ".join(sorted(config.models)) or "(none)"
        raise ConfigError(
            f"unknown model alias {alias!r} selected via {source}; "
            f"configured aliases: {known}; no fallback applied"
        )
    if not model.enabled:
        raise ConfigError(
            f"model alias {alias!r} selected via {source} is disabled; "
            "no fallback applied"
        )
    return SelectedModel(alias=alias, model=model, source=source)
