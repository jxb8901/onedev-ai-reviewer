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
3. ``default_model`` in the config file
4. built-in default (``qwen``)

An explicitly selected (CLI or env) alias that is unknown or disabled is a
hard error: there is no silent fallback to another model. The same holds
for a configured default that is unknown or disabled.
"""

from __future__ import annotations

import json
import math
import os
import re
from dataclasses import dataclass
from pathlib import Path
from types import MappingProxyType
from typing import Mapping
from urllib.parse import urlsplit

ENV_CONFIG = "OAR_CONFIG"
ENV_MODEL = "OAR_MODEL"

BUILTIN_DEFAULT_MODEL = "qwen"
_MAX_CONFIG_BYTES = 256 * 1024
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
_TOP_KEYS = frozenset({"version", "default_model", "models"})
_MODEL_KEYS = frozenset(
    {
        "enabled",
        "model_id",
        "endpoint",
        "api_key_env",
        "context_limit_tokens",
        "timeout_seconds",
    }
)


class ConfigError(ValueError):
    """Invalid configuration or model selection. Messages never carry secrets."""


@dataclass(frozen=True)
class ModelConfig:
    alias: str
    enabled: bool = True
    model_id: str | None = None
    endpoint: str | None = None
    api_key_env: str | None = None
    context_limit_tokens: int | None = None
    timeout_seconds: float = 60.0

    def secret_from_env(self, environ: Mapping[str, str] | None = None) -> str | None:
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
                f"environment variable {self.api_key_env} for model "
                f"{self.alias!r} is not set"
            )
        return value

    def redacted_summary(self) -> dict[str, object]:
        return {
            "alias": self.alias,
            "enabled": self.enabled,
            "model_id": self.model_id,
            "endpoint": self.endpoint,
            "api_key_env": self.api_key_env,
            "api_key": "<redacted>" if self.api_key_env else None,
            "context_limit_tokens": self.context_limit_tokens,
            "timeout_seconds": self.timeout_seconds,
        }


@dataclass(frozen=True)
class Config:
    models: Mapping[str, ModelConfig]
    default_model: str | None = None
    source: str = "built-in defaults"

    def __post_init__(self) -> None:
        object.__setattr__(self, "models", MappingProxyType(dict(self.models)))

    def redacted_summary(self) -> dict[str, object]:
        return {
            "source": self.source,
            "default_model": self.default_model,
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
    return Config(
        models={
            "qwen": ModelConfig(alias="qwen"),
            "deepseek": ModelConfig(alias="deepseek"),
        }
    )


def _reject_secret_keys(node: object, where: str) -> None:
    if isinstance(node, dict):
        for key, value in node.items():
            if isinstance(key, str) and key.lower() in _SECRET_KEYS:
                raise ConfigError(
                    f"{where}: literal credential field {key!r} is not "
                    "allowed; name an environment variable via api_key_env"
                )
            _reject_secret_keys(value, where)
    elif isinstance(node, list):
        for item in node:
            _reject_secret_keys(item, where)


def _check_unknown(keys: set[str], allowed: frozenset[str], where: str) -> None:
    unknown = sorted(keys - allowed)
    if unknown:
        raise ConfigError(f"{where}: unknown key(s): {', '.join(unknown)}")


def _parse_model(alias: str, raw: object) -> ModelConfig:
    where = f"models.{alias}"
    if not _ALIAS_RE.match(alias):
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
        parts = urlsplit(endpoint)
        if parts.scheme != "https" or not parts.hostname:
            raise ConfigError(f"{where}.endpoint: must be an https URL")
        if parts.username or parts.password or parts.query or parts.fragment:
            raise ConfigError(
                f"{where}.endpoint: must not contain credentials, query or fragment"
            )

    api_key_env = raw.get("api_key_env")
    if api_key_env is not None and (
        not isinstance(api_key_env, str) or not _ENV_NAME_RE.match(api_key_env)
    ):
        raise ConfigError(
            f"{where}.api_key_env: must be an environment variable name or null"
        )

    context = raw.get("context_limit_tokens")
    if context is not None and (
        isinstance(context, bool)
        or not isinstance(context, int)
        or not 1 <= context <= 10_000_000
    ):
        raise ConfigError(
            f"{where}.context_limit_tokens: must be a positive integer or null"
        )

    timeout = raw.get("timeout_seconds", 60.0)
    if (
        isinstance(timeout, bool)
        or not isinstance(timeout, (int, float))
        or not math.isfinite(timeout)
        or not 0 < timeout <= 600
    ):
        raise ConfigError(
            f"{where}.timeout_seconds: must be a finite number in (0, 600]"
        )

    return ModelConfig(
        alias=alias,
        enabled=enabled,
        model_id=model_id,
        endpoint=endpoint,
        api_key_env=api_key_env,
        context_limit_tokens=context,
        timeout_seconds=float(timeout),
    )


def parse_config(raw: object, *, source: str) -> Config:
    """Validate already-decoded JSON. Raises ConfigError; never echoes values
    of credential-like fields (they are rejected by name only)."""
    if not isinstance(raw, dict):
        raise ConfigError("config: top level must be a JSON object")
    _reject_secret_keys(raw, "config")
    _check_unknown(set(raw), _TOP_KEYS, "config")

    version = raw.get("version")
    if version != 1 or isinstance(version, bool):
        raise ConfigError("config.version: must be 1")

    default_model = raw.get("default_model")
    if default_model is not None and (
        not isinstance(default_model, str) or not _ALIAS_RE.match(default_model)
    ):
        raise ConfigError("config.default_model: must be a model alias or null")

    raw_models = raw.get("models")
    if not isinstance(raw_models, dict) or not raw_models:
        raise ConfigError("config.models: must be a non-empty object")
    models = {alias: _parse_model(alias, entry) for alias, entry in raw_models.items()}
    return Config(models=models, default_model=default_model, source=source)


def load_config(
    path: str | Path | None = None,
    *,
    environ: Mapping[str, str] | None = None,
) -> Config:
    """Load from explicit path, else $OAR_CONFIG, else built-in defaults."""
    env = os.environ if environ is None else environ
    chosen = path if path is not None else env.get(ENV_CONFIG) or None
    if chosen is None:
        return builtin_config()
    config_path = Path(chosen)
    try:
        data = config_path.read_bytes()
    except OSError as exc:
        raise ConfigError(f"cannot read config file {config_path}: {exc.strerror or exc}") from exc
    if len(data) > _MAX_CONFIG_BYTES:
        raise ConfigError(f"config file {config_path} exceeds {_MAX_CONFIG_BYTES} bytes")
    try:
        raw = json.loads(data.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError, RecursionError) as exc:
        raise ConfigError(f"config file {config_path} is not valid JSON") from exc
    return parse_config(raw, source=str(config_path))


def resolve_model(
    config: Config,
    *,
    explicit: str | None = None,
    environ: Mapping[str, str] | None = None,
) -> SelectedModel:
    """Resolve alias by precedence; unknown/disabled never falls back."""
    env = os.environ if environ is None else environ
    if explicit is not None:
        alias, source = explicit, "explicit"
    elif env.get(ENV_MODEL):
        alias, source = env[ENV_MODEL], "environment"
    elif config.default_model is not None:
        alias, source = config.default_model, "config-default"
    else:
        alias, source = BUILTIN_DEFAULT_MODEL, "built-in-default"

    if not isinstance(alias, str) or not alias.strip():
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
