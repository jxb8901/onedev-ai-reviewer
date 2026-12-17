"""Host doctor: prerequisites, config, LLM and optional OneDev checks (OAR-11).

Default checks stay offline (Python/Git, trusted config, mock LLM). Live
gateway probes remain fail-closed and unverified. Optional OneDev
connectivity uses the existing OAR-02 client only when credentials are
explicitly present and ``--connect`` is requested; it never invents API
contracts beyond the provisional probe surfaces.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
from dataclasses import dataclass, field
from typing import Mapping, Sequence

from oar import __version__
from oar.clients.onedev import (
    OneDevClient,
    OneDevClientConfig,
    OneDevCredentials,
    OneDevError,
)
from oar.clients.onedev_probe import ENV_BASE_URL, ENV_TOKEN, ENV_USER
from oar.config import Config, ConfigError, load_config, resolve_model
from oar.llm import MockLLMClient, doctor_probe

MIN_PYTHON = (3, 10)
CHECK_NAMES = ("prereq", "config", "llm", "onedev")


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
    checks: list[CheckResult] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        # Skipped checks do not fail the suite; failed non-skipped ones do.
        return all(c.ok for c in self.checks if not c.skipped)

    def render(self) -> str:
        lines = [
            f"oar doctor suite: version={self.version}",
            f"overall: {'ok' if self.ok else 'fail'}",
        ]
        lines.extend(c.render() for c in self.checks)
        lines.append(
            "note: mock/offline evidence unless a live check is explicitly "
            "requested and labelled; gateway protocol remains unverified"
        )
        return "\n".join(lines)


def check_prerequisites(*, git_executable: str = "git") -> CheckResult:
    py = sys.version_info
    if py[:2] < MIN_PYTHON:
        return CheckResult(
            "prereq",
            False,
            f"Python {MIN_PYTHON[0]}.{MIN_PYTHON[1]}+ required; "
            f"running {py.major}.{py.minor}.{py.micro}",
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
            capture_output=True,
            text=True,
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
    # Do not echo full version strings into public logs beyond major label.
    return CheckResult(
        "prereq",
        True,
        f"python={py.major}.{py.minor}.{py.micro} git=present",
    )


def check_config(
    config_path: str | None,
    *,
    explicit_model: str | None = None,
    environ: Mapping[str, str] | None = None,
) -> tuple[CheckResult, Config | None, str]:
    """Validate trusted config and resolve the selected model alias."""
    try:
        # load_config reads OAR_CONFIG from the process environment; tests
        # pass environ by temporarily adjusting os.environ in the CLI layer.
        _ = environ  # reserved for future pure injection
        config = load_config(config_path)
        selected = resolve_model(config, explicit=explicit_model)
    except ConfigError as exc:
        return (
            CheckResult("config", False, f"invalid config: {exc}"),
            None,
            "",
        )
    detail = (
        f"source={config.source} alias={selected.alias} "
        f"selection={selected.source}"
    )
    return CheckResult("config", True, detail), config, selected.alias


def check_llm(
    *,
    mode: str,
    model_alias: str,
) -> CheckResult:
    if mode == "live":
        return CheckResult(
            "llm",
            False,
            "mode=unverified gateway protocol, model IDs and limits are "
            "not verified; live probe is disabled",
        )
    report = doctor_probe(MockLLMClient(), model=model_alias)
    return CheckResult(
        "llm",
        report.ok,
        f"mode={report.mode} {report.detail}",
    )


def check_onedev(
    *,
    connect: bool,
    environ: Mapping[str, str] | None = None,
    timeout_s: float = 15.0,
) -> CheckResult:
    """Optional OneDev connectivity using provisional OAR-02 surfaces."""
    env = environ if environ is not None else os.environ
    url = (env.get(ENV_BASE_URL) or "").strip()
    user = (env.get(ENV_USER) or "").strip()
    token = (env.get(ENV_TOKEN) or "").strip()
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
        return CheckResult(
            "onedev",
            True,
            "skipped (credentials not configured: " + ", ".join(missing) + ")",
            skipped=True,
        )
    if not connect:
        return CheckResult(
            "onedev",
            True,
            "credentials present; pass --connect to attempt a live "
            "server-version probe (provisional; contracts unverified)",
            skipped=True,
        )
    # Live attempt: only the version endpoint already used by OAR-02.
    # Failures are reported honestly; success does not claim a verified
    # production contract (see docs/onedev-api.md).
    try:
        client = OneDevClient(
            OneDevClientConfig(
                base_url=url,
                credentials=OneDevCredentials(username=user, token=token),
                timeout_s=timeout_s,
                verify_tls=True,
                allow_http=False,
            )
        )
        # Prefer a bounded metadata call already exercised by the probe.
        version_info = client.get_server_version()
    except OneDevError as exc:
        public = exc.public_dict()
        return CheckResult(
            "onedev",
            False,
            "connect failed "
            f"stage={public.get('stage')} "
            f"http_status={public.get('http_status')} "
            f"error={public.get('error')}",
        )
    except (OSError, ValueError) as exc:
        return CheckResult(
            "onedev",
            False,
            f"connect failed: {type(exc).__name__}",
        )
    # Do not print raw version strings (may be enterprise-identifying).
    _ = version_info
    return CheckResult(
        "onedev",
        True,
        "server-version probe returned; treat as provisional evidence only "
        "(OneDev contracts remain unverified for production)",
    )


def run_doctor_suite(
    *,
    checks: Sequence[str] = CHECK_NAMES,
    config_path: str | None = None,
    explicit_model: str | None = None,
    llm_mode: str = "mock",
    connect_onedev: bool = False,
    git_executable: str = "git",
    environ: Mapping[str, str] | None = None,
) -> DoctorSuiteReport:
    wanted = tuple(checks) if checks else CHECK_NAMES
    unknown = [name for name in wanted if name not in CHECK_NAMES]
    if unknown:
        raise ValueError(f"unknown doctor checks: {', '.join(unknown)}")

    report = DoctorSuiteReport(version=__version__)
    model_alias = "qwen"

    if "prereq" in wanted:
        report.checks.append(check_prerequisites(git_executable=git_executable))

    if "config" in wanted:
        cfg_result, _config, model_alias = check_config(
            config_path,
            explicit_model=explicit_model,
            environ=environ,
        )
        report.checks.append(cfg_result)
        if not cfg_result.ok:
            # Still record skipped downstream checks for a clear suite view.
            if "llm" in wanted:
                report.checks.append(
                    CheckResult("llm", False, "skipped (config failed)", skipped=True)
                )
            if "onedev" in wanted:
                report.checks.append(
                    CheckResult(
                        "onedev", False, "skipped (config failed)", skipped=True
                    )
                )
            return report
    elif explicit_model:
        model_alias = explicit_model

    if "llm" in wanted:
        report.checks.append(check_llm(mode=llm_mode, model_alias=model_alias))

    if "onedev" in wanted:
        report.checks.append(
            check_onedev(connect=connect_onedev, environ=environ)
        )

    return report
