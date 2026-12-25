"""Host doctor: prerequisites, config, LLM and optional OneDev checks (OAR-11).

LLM probe defaults to **live** (one real synthetic ping via the configured
OpenAI-compatible adapter). Offline/CI must pass ``--llm mock``; there is
no silent fallback to mock. Live gateway protocol remains unverified until
#13. Optional OneDev connectivity uses the existing OAR-02 client only when
credentials are present and ``--connect`` is requested; it never invents
API contracts beyond the provisional probe surfaces.

``--connect`` with missing credentials fails closed (does not skip).
Selecting the ``llm`` check always resolves trusted config / model alias
so disabled or unknown aliases cannot be bypassed.

The ``git`` check (#74) is explicit opt-in only (``--check git
--project <path>``): a read-only ``ls-remote`` against the trusted
OneDev clone URL using the same scoped TLS policy and noninteractive
credential-helper path as live review. It is never part of the default
suite, makes no LLM calls and no OneDev writes.
"""


import os
import shutil
import subprocess
import sys
from oar.compat import dataclass, field
from pathlib import Path
from typing import Any, List, Mapping, Optional, Sequence, Tuple

from oar import __version__
from oar.clients.onedev import (
    OneDevClient,
    OneDevClientConfig,
    OneDevCredentials,
    OneDevError,
    format_onedev_diagnostic,
)
from oar.clients.onedev_probe import ENV_BASE_URL, ENV_TOKEN, ENV_USER
from oar.config import Config, ConfigError, load_config, resolve_model
from oar.diagnostics import expand_credential_secrets
from oar.llm import MockLLMClient, build_openai_client, doctor_probe

# Approved baseline: RHEL 8.10 / CPython 3.6.8 (OAR-29 / ADR-018).
MIN_PYTHON = (3, 6)
MIN_PYTHON_MICRO = 8  # 3.6.8 floor when major.minor == 3.6
CHECK_NAMES = ("prereq", "config", "llm", "onedev", "git")
# Default suite excludes the opt-in network Git probe (#74).
DEFAULT_CHECK_NAMES = ("prereq", "config", "llm", "onedev")


@dataclass(frozen=True)
class CheckResult:
    name: str
    ok: bool
    detail: str
    skipped: bool = False

    def render(self) -> str:
        if self.skipped:
            status = "skip"
        else:
            status = "ok" if self.ok else "fail"
        return f"check {self.name}: {status} — {self.detail}"


@dataclass
class DoctorSuiteReport:
    version: str
    package_version: str = ""
    checks: List[CheckResult] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        # Skipped checks do not fail the suite; failed non-skipped ones do.
        return all(c.ok for c in self.checks if not c.skipped)

    def render(self) -> str:
        lines = [
            f"oar doctor suite: version={self.version}",
        ]
        if self.package_version and self.package_version != self.version:
            lines.append(f"package_version: {self.package_version}")
        lines.append(f"overall: {'ok' if self.ok else 'fail'}")
        lines.extend(c.render() for c in self.checks)
        lines.append(
            "note: mock/offline evidence unless a live check is explicitly "
            "requested and labelled; a successful live transport probe is "
            "not full OneDev/gateway contract acceptance (#13)"
        )
        return "\n".join(lines)


def _package_version_nearby() -> str:
    """Read VERSION beside an installed tree when present."""
    # Installed layout: <prefix>/src/oar/doctor.py → <prefix>/VERSION
    here = Path(__file__).resolve()
    candidates = (
        here.parents[2] / "VERSION",  # <prefix>/VERSION
        here.parents[3] / "VERSION",  # repo root when running from checkout
    )
    for path in candidates:
        try:
            if path.is_file() and not path.is_symlink():
                text = path.read_text(encoding="utf-8").strip()
                if text and not any(ch.isspace() for ch in text):
                    return text
        except OSError:
            continue
    return ""


def check_prerequisites(*, git_executable: str = "git") -> CheckResult:
    py = sys.version_info
    if py[:2] < MIN_PYTHON or (
        py[:2] == MIN_PYTHON and py[2] < MIN_PYTHON_MICRO
    ):
        return CheckResult(
            "prereq",
            False,
            "Python {0}.{1}.{2}+ required; running {3}.{4}.{5}".format(
                MIN_PYTHON[0],
                MIN_PYTHON[1],
                MIN_PYTHON_MICRO,
                py.major,
                py.minor,
                py.micro,
            ),
        )
    git_path = shutil.which(git_executable)
    if git_path is None:
        return CheckResult(
            "prereq",
            False,
            f"git executable not found on PATH ({git_executable!r})",
        )
    try:
        completed = subprocess.run(
            [git_path, "--version"],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, universal_newlines=True,
            timeout=10,
            check=False,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        return CheckResult(
            "prereq",
            False,
            f"git --version failed: {type(exc).__name__}",
        )
    if completed.returncode != 0:
        return CheckResult(
            "prereq",
            False,
            f"git --version exited {completed.returncode}",
        )
    return CheckResult(
        "prereq",
        True,
        f"python={py.major}.{py.minor}.{py.micro} git=present",
    )


def check_config(
    config_path: Optional[str],
    *,
    explicit_model: Optional[str] = None,
    environ: Optional[Mapping[str, str]] = None,
) -> Tuple[CheckResult, Optional[Config], str]:
    """Validate trusted config and resolve the selected model alias."""
    try:
        _ = environ  # reserved; CLI patches os.environ for tests
        config = load_config(config_path)
        selected = resolve_model(config, explicit=explicit_model)
        from oar.profiles import ProfileError, validate_configured_profiles

        try:
            validate_configured_profiles(config)
        except ProfileError as exc:
            raise ConfigError(str(exc)) from exc
        evidence_detail = _validate_configured_capability_evidence(
            config, selected.alias
        )
    except ConfigError as exc:
        return (
            CheckResult("config", False, f"invalid config: {exc}"),
            None,
            "",
        )
    except ValueError as exc:
        return (
            CheckResult(
                "config",
                False,
                "invalid capability evidence: {0}".format(exc),
            ),
            None,
            "",
        )
    detail = (
        "source={0} alias={1} selection={2}".format(
            config.source, selected.alias, selected.source
        )
    )
    # Construct both per-service SSL contexts so misconfiguration fails here.
    try:
        from oar.http import build_ssl_context

        build_ssl_context(config.tls.onedev_settings())
        build_ssl_context(config.tls.llm_settings())
    except Exception as exc:
        return (
            CheckResult(
                "config",
                False,
                "TLS context construction failed: {0}".format(
                    type(exc).__name__
                ),
            ),
            None,
            "",
        )
    warnings = config.tls.warning_messages()
    if warnings:
        detail = detail + " tls_warnings={0}".format(len(warnings))
        for message in warnings:
            detail = detail + " | WARN {0}".format(message)
    if evidence_detail:
        detail = detail + " " + evidence_detail
    return CheckResult("config", True, detail), config, selected.alias


def _validate_configured_capability_evidence(config, selected_alias):
    # type: (Config, str) -> str
    """Offline validation of per-alias configured capability evidence.

    Does not probe the gateway, switch models, or mutate configuration.
    Diagnostics are sanitized matrix fields only.
    """
    from oar.config import resolve_configured_capability_evidence_path
    from oar.telemetry import (
        load_capability_evidence,
        sanitized_capability_status,
        unknown_capability,
    )

    bits = []  # type: List[str]
    selected_reported = False
    for alias in sorted(config.models):
        path = resolve_configured_capability_evidence_path(config, alias)
        if path is None:
            if alias == selected_alias:
                bits.append(
                    "capability_evidence selected={0} source=absent {1}".format(
                        alias,
                        sanitized_capability_status(
                            unknown_capability(alias)
                        ),
                    )
                )
                selected_reported = True
            continue
        try:
            evidence = load_capability_evidence(path, expected_alias=alias)
        except ValueError as exc:
            raise ValueError(
                "models.{0}.capability_evidence: {1}".format(alias, exc)
            ) from exc
        bits.append(
            "capability_evidence alias={0} source=config {1}".format(
                alias, sanitized_capability_status(evidence)
            )
        )
        if alias == selected_alias:
            selected_reported = True
    if not selected_reported:
        bits.append(
            "capability_evidence selected={0} source=absent".format(
                selected_alias
            )
        )
    return " ".join(bits)


def _llm_check_detail(report, secrets_list=None):
    # type: (Any, Optional[Sequence[str]]) -> str
    """Format doctor probe fields for the llm check line.

    Known secrets are redacted before display escaping/truncation.
    Prompt and completion usage are exposed when present; live probes without
    usage metadata report unavailable rather than omitting the fields.
    """
    from oar.diagnostics import public_identifier, redact_known, safe_message

    # Prefer explicit caller secrets; fall back to DoctorReport._secrets so
    # probe-time credentials still redact before display escape/truncation.
    combined = []
    seen = set()
    for source in (secrets_list or (), getattr(report, "_secrets", ()) or ()):
        for item in source:
            if isinstance(item, str) and item and item not in seen:
                seen.add(item)
                combined.append(item)
    secrets = tuple(combined)
    bits = [
        "mode={0}".format(report.mode),
        safe_message(report.detail, secrets_list=secrets, limit=240),
        "request_max_tokens={0}".format(report.request_max_tokens),
    ]
    actual_model = public_identifier(
        report.actual_model, secrets_list=secrets
    )
    if actual_model:
        bits.append("actual_model={0}".format(actual_model))
    request_id = public_identifier(
        report.request_id, secrets_list=secrets
    )
    if request_id:
        bits.append("request_id={0}".format(request_id))
    if report.http_status is not None:
        bits.append("http_status={0}".format(report.http_status))
    finish_reason = public_identifier(
        report.finish_reason, secrets_list=secrets
    )
    if finish_reason:
        bits.append("finish_reason={0}".format(finish_reason))
    if report.latency_ms is not None:
        bits.append("latency_ms={0}".format(report.latency_ms))
    if report.usage.total_tokens is not None:
        bits.append("usage_total_tokens={0}".format(report.usage.total_tokens))
        if report.usage.prompt_tokens is not None:
            bits.append(
                "usage_prompt_tokens={0}".format(report.usage.prompt_tokens)
            )
        if report.usage.completion_tokens is not None:
            bits.append(
                "usage_completion_tokens={0}".format(
                    report.usage.completion_tokens
                )
            )
    elif report.mode == "live":
        bits.append("usage_total_tokens=unavailable")
        bits.append("usage_prompt_tokens=unavailable")
        bits.append("usage_completion_tokens=unavailable")
    bits.append(
        "reasoning_present={0}".format(
            "true" if report.reasoning_present else "false"
        )
    )
    if report.trusted_diagnostic and not report.ok:
        bits.append(
            redact_known(
                report.trusted_diagnostic.replace("\n", " | "),
                secrets_list=secrets,
            )
        )
    return " ".join(bits)


def check_llm(
    mode,  # type: str
    model_alias,  # type: str
    config=None,  # type: Optional[Config]
    environ=None,  # type: Optional[Mapping[str, str]]
    opener=None,  # type: Optional[Any]
    debug=False,  # type: bool
):
    # type: (...) -> CheckResult
    """LLM doctor check. Live is the default (#33); mock is explicit-only.

    Live performs one real synthetic ping via the configured OpenAI-
    compatible adapter (independent of OneDev/Git). No silent fallback
    to mock. CI/offline suites must pass ``mode=\"mock\"``. Doctor probe
    uses a bounded model-aware ``max_tokens`` budget (#32).
    """
    max_out = None  # type: Optional[int]
    if config is not None:
        configured = config.models.get(model_alias)
        if configured is not None and getattr(
            configured, "max_output_tokens", None
        ):
            max_out = configured.max_output_tokens

    if mode == "mock":
        report = doctor_probe(
            MockLLMClient(),
            model=model_alias,
            max_output_tokens=max_out,
            debug=debug,
        )
        return CheckResult("llm", report.ok, _llm_check_detail(report))
    if mode != "live":
        return CheckResult(
            "llm",
            False,
            "unknown llm mode {0!r}; use live or mock".format(mode),
        )
    if config is None:
        return CheckResult(
            "llm",
            False,
            "mode=live requires trusted config for endpoint/credentials",
        )
    model = config.models.get(model_alias)
    if model is None or not model.enabled:
        return CheckResult(
            "llm",
            False,
            "mode=live model alias {0!r} missing or disabled".format(
                model_alias
            ),
        )
    env = environ if environ is not None else os.environ
    api_key = ""
    if model.api_key_env:
        api_key = (env.get(model.api_key_env) or "").strip()
    llm_secrets = expand_credential_secrets(api_key=api_key)
    try:
        client = build_openai_client(
            model, config.tls, environ=environ, opener=opener
        )
    except ConfigError as exc:
        return CheckResult(
            "llm",
            False,
            "mode=live credentials/config failed: {0}".format(exc),
        )
    report = doctor_probe(
        client,
        model=model_alias,
        max_output_tokens=max_out,
        debug=debug,
    )
    return CheckResult(
        "llm",
        report.ok,
        _llm_check_detail(report, secrets_list=llm_secrets),
    )


def check_onedev(
    connect,  # type: bool
    environ=None,  # type: Optional[Mapping[str, str]]
    timeout_s=15.0,  # type: float
    tls=None,  # type: Optional[Any]
    debug=False,  # type: bool
):
    # type: (...) -> CheckResult
    """OneDev connectivity using provisional OAR-02 surfaces.

    Without ``connect``, missing credentials skip; with ``connect``,
    missing credentials fail closed (exit path must not look successful).
    TLS comes from trusted config (independent of LLM); defaults verify=true.
    """
    from oar.config import ServiceTlsConfig
    from oar.http import TlsConfigError, build_ssl_context

    env = environ if environ is not None else os.environ
    url = (env.get(ENV_BASE_URL) or "").strip()
    user = (env.get(ENV_USER) or "").strip()
    token = (env.get(ENV_TOKEN) or "").strip()
    service_tls = tls if tls is not None else ServiceTlsConfig()
    secrets = expand_credential_secrets(username=user, token=token)
    missing = [
        name
        for name, value in (
            (ENV_BASE_URL, url),
            (ENV_USER, user),
            (ENV_TOKEN, token),
        )
        if not value
    ]
    if missing:
        detail = "credentials not configured: " + ", ".join(missing)
        if connect:
            return CheckResult(
                "onedev",
                False,
                "connect requested but {0}".format(detail),
            )
        return CheckResult(
            "onedev",
            True,
            "skipped ({0})".format(detail),
            skipped=True,
        )
    # Validate SSL context construction even when not connecting.
    try:
        onedev_settings = service_tls.onedev_settings()
        build_ssl_context(onedev_settings)
    except (TlsConfigError, OSError, ValueError) as exc:
        return CheckResult(
            "onedev",
            False,
            "onedev TLS context invalid: {0}".format(type(exc).__name__),
        )
    warn_bits = list(onedev_settings.warning_messages("onedev"))
    if not connect:
        detail = (
            "credentials present; pass --connect to attempt a live "
            "server-version probe (provisional; contracts unverified)"
        )
        if warn_bits:
            detail = detail + " | WARN " + " | WARN ".join(warn_bits)
        return CheckResult(
            "onedev",
            True,
            detail,
            skipped=True,
        )
    try:
        client = OneDevClient(
            OneDevClientConfig(
                base_url=url,
                credentials=OneDevCredentials(username=user, token=token),
                timeout_s=timeout_s,
                verify_tls=onedev_settings.verify,
                ca_file=onedev_settings.ca_file,
                tls_security_level=onedev_settings.security_level,
                allow_http=False,
            )
        )
        version_info = client.get_server_version()
    except OneDevError as exc:
        diag = format_onedev_diagnostic(
            exc, secrets_list=secrets, debug=debug
        )
        # Concise single-line check detail; full multiline stays in diag.
        public = exc.public_dict()
        return CheckResult(
            "onedev",
            False,
            "connect failed stage={0} http_status={1} error={2} "
            "path={3} content_type={4} tls_verify={5} | {6}".format(
                public.get("stage"),
                public.get("http_status"),
                public.get("error"),
                public.get("path"),
                public.get("content_type"),
                onedev_settings.verify,
                diag.replace("\n", " | "),
            ),
        )
    except (OSError, ValueError) as exc:
        diag = format_onedev_diagnostic(
            exc, secrets_list=secrets, debug=debug
        )
        return CheckResult(
            "onedev",
            False,
            "connect failed: {0} | {1}".format(
                type(exc).__name__, diag.replace("\n", " | ")
            ),
        )
    detail = (
        "server-version probe ok version={0} http_status=200 "
        "tls_verify={1}; provisional evidence only — not full OneDev "
        "contract acceptance".format(version_info, onedev_settings.verify)
    )
    if onedev_settings.ca_file:
        detail = detail + " ca_file={0}".format(onedev_settings.ca_file)
    if onedev_settings.security_level is not None:
        detail = detail + " tls_security_level={0}".format(
            onedev_settings.security_level
        )
    if warn_bits:
        detail = detail + " | WARN " + " | WARN ".join(warn_bits)
    return CheckResult("onedev", True, detail)


def check_git_remote(
    config=None,  # type: Optional[Config]
    project=None,  # type: Optional[str]
    ref="refs/heads/main",  # type: str
    environ=None,  # type: Optional[Mapping[str, str]]
    git_executable="git",  # type: str
    timeout_s=15.0,  # type: float
):
    # type: (...) -> CheckResult
    """Opt-in read-only Git remote/ref probe (#74).

    Uses the identical scoped TLS policy and credential-helper path as
    live review ``ls-remote``. No LLM calls, no OneDev writes, no
    repository mutation. Explicit selection with missing project or
    base URL fails closed.
    """
    from oar.clients.git import (
        GitError,
        GitTlsPolicy,
        build_onedev_clone_url,
        format_git_diagnostic,
        ls_remote_ref,
        safe_remote_display,
    )
    from oar.config import ServiceTlsConfig

    env = environ if environ is not None else os.environ
    base_url = (env.get(ENV_BASE_URL) or "").strip()
    user = (env.get(ENV_USER) or "").strip()
    token = (env.get(ENV_TOKEN) or "").strip()
    secrets = expand_credential_secrets(username=user, token=token)
    if not project or not str(project).strip():
        return CheckResult(
            "git", False, "git check requires --project <project-path>"
        )
    if not base_url:
        return CheckResult(
            "git",
            False,
            "git check requires {0} (trusted OneDev base URL)".format(
                ENV_BASE_URL
            ),
        )
    service_tls = config.tls if config is not None else ServiceTlsConfig()
    try:
        settings = service_tls.onedev_settings()
        policy = GitTlsPolicy.for_onedev(base_url, settings)
        url = build_onedev_clone_url(base_url, str(project).strip())
    except (GitError, ValueError) as exc:
        detail = (
            format_git_diagnostic(exc, secrets_list=secrets)
            if isinstance(exc, GitError)
            else type(exc).__name__
        )
        return CheckResult(
            "git", False, "git TLS policy invalid: {0}".format(detail)
        )
    warn_bits = list(policy.warning_messages())
    try:
        sha = ls_remote_ref(
            url,
            ref,
            git_executable=git_executable,
            timeout_s=float(timeout_s),
            tls_policy=policy,
        )
    except GitError as exc:
        detail = "ls-remote failed {0}".format(
            format_git_diagnostic(exc, secrets_list=secrets)
        )
        if warn_bits:
            detail = detail + " | WARN " + " | WARN ".join(warn_bits)
        return CheckResult("git", False, detail)
    detail = (
        "ls-remote ok remote={0} ref={1} sha={2} tls_verify={3}; "
        "read-only probe, no LLM or publication".format(
            safe_remote_display(url), ref, sha[:12], settings.verify
        )
    )
    if settings.ca_file:
        detail = detail + " ca_file={0}".format(settings.ca_file)
    if settings.security_level is not None:
        detail = detail + " tls_security_level={0}".format(
            settings.security_level
        )
    if warn_bits:
        detail = detail + " | WARN " + " | WARN ".join(warn_bits)
    return CheckResult("git", True, detail)


def run_doctor_suite(
    checks=None,  # type: Optional[Sequence[str]]
    config_path=None,  # type: Optional[str]
    explicit_model=None,  # type: Optional[str]
    llm_mode="live",  # type: str
    connect_onedev=False,  # type: bool
    git_executable="git",  # type: str
    environ=None,  # type: Optional[Mapping[str, str]]
    llm_opener=None,  # type: Optional[Any]
    debug=False,  # type: bool
    git_project=None,  # type: Optional[str]
    git_ref="refs/heads/main",  # type: str
    git_timeout_s=15.0,  # type: float
):
    # type: (...) -> DoctorSuiteReport
    wanted = tuple(checks) if checks else DEFAULT_CHECK_NAMES
    unknown = [name for name in wanted if name not in CHECK_NAMES]
    if unknown:
        raise ValueError(f"unknown doctor checks: {', '.join(unknown)}")

    report = DoctorSuiteReport(
        version=__version__,
        package_version=_package_version_nearby(),
    )
    model_alias = "qwen"
    loaded_config = None  # type: Optional[Config]

    if "prereq" in wanted:
        report.checks.append(check_prerequisites(git_executable=git_executable))

    # Config resolution is mandatory whenever config, llm, or onedev is
    # selected so TLS and aliases cannot be bypassed.
    need_config = (
        "config" in wanted
        or "llm" in wanted
        or "onedev" in wanted
        or "git" in wanted
    )
    if need_config:
        cfg_result, loaded_config, model_alias = check_config(
            config_path,
            explicit_model=explicit_model,
            environ=environ,
        )
        # Always record config when requested, or when resolution failed.
        if "config" in wanted or not cfg_result.ok:
            report.checks.append(cfg_result)
        if not cfg_result.ok:
            if "llm" in wanted:
                report.checks.append(
                    CheckResult(
                        "llm", False, "skipped (config failed)", skipped=True
                    )
                )
            if "onedev" in wanted:
                report.checks.append(
                    CheckResult(
                        "onedev", False, "skipped (config failed)", skipped=True
                    )
                )
            if "git" in wanted:
                report.checks.append(
                    CheckResult(
                        "git", False, "skipped (config failed)", skipped=True
                    )
                )
            return report

    if "llm" in wanted:
        report.checks.append(
            check_llm(
                mode=llm_mode,
                model_alias=model_alias,
                config=loaded_config,
                environ=environ,
                opener=llm_opener,
                debug=debug,
            )
        )

    if "onedev" in wanted:
        tls = loaded_config.tls if loaded_config is not None else None
        report.checks.append(
            check_onedev(
                connect=connect_onedev,
                environ=environ,
                tls=tls,
                debug=debug,
            )
        )

    if "git" in wanted:
        report.checks.append(
            check_git_remote(
                config=loaded_config,
                project=git_project,
                ref=git_ref,
                environ=environ,
                git_executable=git_executable,
                timeout_s=git_timeout_s,
            )
        )

    return report
