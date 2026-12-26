"""Command-line entry point for OAR.

Subcommands are added only by the issues that implement them: OAR-02
adds ``onedev-probe``, OAR-03 adds ``doctor`` for the LLM gateway probe,
OAR-04 adds ``git-diff``, OAR-05 adds trusted configuration/model-alias
selection to ``doctor``, OAR-06 adds ``diagnostics-demo``, OAR-07 adds
``review`` (synthetic mock path), OAR-08 adds ``validate-result``,
OAR-09 adds the publisher library, OAR-10 adds ``knowledge-load``,
OAR-11 expands ``doctor`` with prerequisites, config and optional OneDev
checks plus offline packaging, #33 wires live ``review`` (project +
PR number, trusted config/model, dry-run default, explicit ``--publish``),
#54 adds the shared tool controller, #81 adds ``feedback``
sync/import/stats/prune, #48 adds
``skill-catalog`` / ``skill-load``, and #55 adds catalog-ID skill
retrieval on an explicit json/native protocol.
"""


from typing import Any, List, Optional, Sequence, Tuple

import argparse
import json
import os
import sys
from pathlib import Path

from oar import __version__
from oar.clients.git import (
    DiffResult,
    GitError,
    GitRepoConfig,
    GitRepository,
    diff_result_to_summary,
)
from oar.clients.onedev_probe import (
    ENV_BASE_URL,
    ProbeTargets,
    credentials_from_env,
    format_console_summary,
    run_probe,
    write_report,
)
from oar.config import (
    ENV_CONFIG,
    ENV_MODEL,
    Config,
    ConfigError,
    KnowledgeConfig,
    SkillsConfig,
    load_config,
    resolve_model,
)
from oar.diagnostics import (
    SCENARIO_NAMES,
    build_scenario,
    display_identifier,
    exit_code_for,
    format_log_line,
    safe_message,
    write_public_report,
)
from oar.knowledge import (
    ContextBudget,
    FileKnowledgeProvider,
    KnowledgeError,
    KnowledgeSpec,
    manifest_to_summary,
)
from oar.reviewer import MAX_DIFF_BYTES, ReviewEngine, ReviewInput
from oar.skills import (
    CombinedKnowledgeProvider,
    SkillError,
    SkillKnowledgeProvider,
    SkillSpec,
    build_skill_catalog,
    manifest_to_summary as skill_manifest_to_summary,
)
from oar.doctor import CHECK_NAMES, DEFAULT_CHECK_NAMES, run_doctor_suite
from oar.live_review import LiveReviewAdapters, LiveReviewError, run_live_review
from oar.llm import MockLLMClient
from oar.result import (
    FIXTURE_NAMES,
    MAX_RESULT_BYTES,
    ValidationError,
    build_fixture_payload,
    console_summary as result_console_summary,
    parse_review_result,
    parse_review_result_json,
    write_result,
)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="oar",
        description=(
            "OneDev AI Reviewer: advisory AI code review for self-hosted "
            "OneDev. Advisory review only; humans merge."
        ),
    )
    parser.add_argument(
        "--version",
        action="version",
        version=f"oar {__version__}",
        help="show the OAR version and exit",
    )
    subparsers = parser.add_subparsers(dest="command")

    probe = subparsers.add_parser(
        "onedev-probe",
        help=(
            "Probe OneDev REST auth, project/PR identity, SHAs, comments "
            "and optional publish (OAR-02). Credentials from env only."
        ),
    )
    probe.add_argument(
        "--base-url",
        default=None,
        help=f"OneDev base URL (default: env {ENV_BASE_URL})",
    )
    probe.add_argument(
        "--project-path",
        required=True,
        help='Project path as used in OneDev URLs (e.g. "group/name")',
    )
    probe.add_argument(
        "--pr-number",
        required=True,
        type=int,
        help="Pull request number (UI number, not internal id)",
    )
    probe.add_argument(
        "--timeout",
        type=float,
        default=30.0,
        help="HTTP timeout in seconds (default: 30)",
    )
    probe.add_argument(
        "--insecure",
        action="store_true",
        help="Disable TLS certificate verification (not for production)",
    )
    probe.add_argument(
        "--allow-http",
        action="store_true",
        help=(
            "Allow http:// base URLs (lab only). HTTPS is required by "
            "default; there is no silent TLS downgrade."
        ),
    )
    probe.add_argument(
        "--write-comment",
        action="store_true",
        help=(
            "Also create and update a synthetic probe comment "
            "(requires comment write permission)"
        ),
    )
    probe.add_argument(
        "--output",
        type=Path,
        default=None,
        help="Write sanitized JSON report to this path",
    )

    git_diff = subparsers.add_parser(
        "git-diff",
        help=(
            "Compute merge-base-to-source diff for explicit SHAs in a local "
            "repository (OAR-04). Never checks out reviewed commits."
        ),
        description=(
            "Compute a merge-base-to-source unified diff from explicit "
            "source/target commit object ids in a local Git repository. "
            "Never checks out reviewed commits or runs repository hooks."
        ),
    )
    git_diff.add_argument(
        "--repo",
        type=Path,
        required=True,
        help="Path to an existing local Git repository (worktree or bare)",
    )
    git_diff.add_argument(
        "--source",
        required=True,
        help="Source / PR head commit object id",
    )
    git_diff.add_argument(
        "--target",
        required=True,
        help="Target branch tip commit object id",
    )
    git_diff.add_argument(
        "--git",
        default="git",
        help="Trusted git executable (default: git on PATH)",
    )
    git_diff.add_argument(
        "--timeout",
        type=float,
        default=60.0,
        help="Git subprocess timeout in seconds (default: 60)",
    )
    git_diff.add_argument(
        "--max-diff-bytes",
        type=int,
        default=8 * 1024 * 1024,
        help="Unified diff byte budget before truncation (default: 8MiB)",
    )
    git_diff.add_argument(
        "--output",
        type=Path,
        default=None,
        help="Write sanitized JSON summary to this path",
    )
    git_diff.add_argument(
        "--show-diff",
        action="store_true",
        help=(
            "Also print the unified diff body (synthetic fixtures only; "
            "do not paste enterprise diffs into public logs)"
        ),
    )

    doctor = subparsers.add_parser(
        "doctor",
        help=(
            "host diagnostics: prerequisites, config, LLM mock probe, "
            "optional OneDev connectivity (OAR-11)"
        ),
        description=(
            "Host diagnostics: Python/Git prerequisites, trusted config, "
            "and an LLM probe. LLM default is live (one real synthetic "
            "ping; consumes tokens; enterprise contracts unverified). "
            "Pass --llm mock for offline/CI. OneDev connectivity is "
            "skipped unless credentials are set; pass --connect to "
            "attempt the provisional server-version probe."
        ),
    )
    doctor.add_argument(
        "--check",
        action="append",
        choices=CHECK_NAMES,
        dest="checks",
        default=None,
        help=(
            "limit to one check (repeatable): "
            + ", ".join(CHECK_NAMES)
            + " (default: "
            + ", ".join(DEFAULT_CHECK_NAMES)
            + "; git is opt-in only)"
        ),
    )
    doctor.add_argument(
        "--llm",
        choices=("mock", "live"),
        default="live",
        help=(
            "LLM adapter mode for the llm check (default: live; "
            "consumes tokens). Use --llm mock for offline/CI."
        ),
    )
    doctor.add_argument(
        "--model",
        default=None,
        help=(
            "explicit model alias; unknown/disabled aliases fail with no "
            f"fallback (default: env {ENV_MODEL}, then config "
            "default_model, then built-in qwen)"
        ),
    )
    doctor.add_argument(
        "--config",
        default=None,
        help=(
            "path to trusted JSON config "
            f"(default: env {ENV_CONFIG}; no implicit discovery)"
        ),
    )
    doctor.add_argument(
        "--connect",
        action="store_true",
        help=(
            "attempt a live OneDev server-version probe when "
            "OAR_ONEDEV_URL/USER/TOKEN are set (provisional; unverified)"
        ),
    )
    doctor.add_argument(
        "--git",
        default="git",
        help="trusted git executable for prereq/git checks (default: git)",
    )
    doctor.add_argument(
        "--project",
        default=None,
        help=(
            "OneDev project path for the opt-in git check "
            "(--check git --project group/name); read-only ls-remote "
            "with the trusted OneDev TLS policy, no LLM or writes"
        ),
    )
    doctor.add_argument(
        "--git-ref",
        default="refs/heads/main",
        help="ref for the opt-in git check (default: refs/heads/main)",
    )
    doctor.add_argument(
        "--debug",
        action="store_true",
        help=(
            "include full redacted exception traceback chains in trusted "
            "local doctor diagnostics (never prints Authorization or "
            "response bodies)"
        ),
    )
    doctor.add_argument(
        "--probe-capabilities",
        action="store_true",
        help=(
            "opt-in bounded synthetic capability probe for --model ALIAS "
            "(native tools and explicit JSON fallback; consumes tokens; "
            "never runs during review)"
        ),
    )
    doctor.add_argument(
        "--probe-limits",
        action="store_true",
        help=(
            "explicit expensive limits probe for --model ALIAS; requires "
            "separate --limits-max-requests/--limits-max-input-tokens/"
            "--limits-max-output-tokens caps"
        ),
    )
    doctor.add_argument(
        "--json",
        action="store_true",
        help="print sanitized probe JSON on stdout (probe modes)",
    )
    doctor.add_argument(
        "--output",
        type=Path,
        default=None,
        help="write sanitized probe JSON to this path (probe modes)",
    )
    doctor.add_argument(
        "--probe-max-requests",
        type=int,
        default=None,
        help="capability-mode request cap (default: 6)",
    )
    doctor.add_argument(
        "--probe-max-input-tokens",
        type=int,
        default=None,
        help="capability-mode estimated cumulative input cap (default: 8192)",
    )
    doctor.add_argument(
        "--probe-max-output-tokens",
        type=int,
        default=None,
        help="capability-mode reserved cumulative output cap (default: 4096)",
    )
    doctor.add_argument(
        "--probe-timeout",
        type=float,
        default=None,
        help="capability-mode per-request timeout seconds (default: 60)",
    )
    doctor.add_argument(
        "--probe-total-timeout",
        type=float,
        default=None,
        help="capability-mode total timeout seconds (default: 180)",
    )
    doctor.add_argument(
        "--probe-reasoning-omit",
        action="store_true",
        help=(
            "optional separately bounded native continuation without "
            "returned reasoning, to distinguish required/optional"
        ),
    )
    doctor.add_argument(
        "--limits-max-requests",
        type=int,
        default=None,
        help="required in limits mode: maximum probe requests",
    )
    doctor.add_argument(
        "--limits-max-input-tokens",
        type=int,
        default=None,
        help="required in limits mode: estimated cumulative input cap",
    )
    doctor.add_argument(
        "--limits-max-output-tokens",
        type=int,
        default=None,
        help="required in limits mode: reserved cumulative output cap",
    )
    doctor.add_argument(
        "--limits-request-timeout",
        type=float,
        default=None,
        help="limits-mode per-request timeout seconds (default: 60)",
    )
    doctor.add_argument(
        "--limits-total-timeout",
        type=float,
        default=None,
        help="limits-mode total timeout seconds (default: 180)",
    )
    doctor.add_argument(
        "--limits-input-tokens",
        type=int,
        default=None,
        help=(
            "optional limits-mode long-input marker probe size; bounded by "
            "the explicit input cap; omitted by default"
        ),
    )
    doctor.add_argument(
        "--limits-probe-max-tokens",
        type=int,
        default=None,
        help=(
            "optional limits-mode oversized max_tokens validation with "
            "short synthetic input; bounded by the explicit output cap"
        ),
    )

    diag = subparsers.add_parser(
        "diagnostics-demo",
        help=(
            "Emit a synthetic structured diagnostic report (OAR-06). "
            "No network; proves status, redaction and exit codes."
        ),
        description=(
            "Build a synthetic DiagnosticReport for one execution status "
            "(COMPLETED / INCOMPLETE / FAILED / STALE). Demonstrates "
            "run ID, stage, SHA identity lengths, model, duration, "
            "request ID, coverage, HTTP status and redacted causes. "
            "Never contacts OneDev or a gateway."
        ),
    )
    diag.add_argument(
        "--scenario",
        choices=SCENARIO_NAMES,
        default="failed",
        help="synthetic execution outcome (default: failed)",
    )
    diag.add_argument(
        "--output",
        type=Path,
        default=None,
        help="Write sanitized public JSON report to this path",
    )
    diag.add_argument(
        "--json",
        action="store_true",
        help="Print sanitized public JSON on stdout (in addition to summary)",
    )

    validate = subparsers.add_parser(
        "validate-result",
        help=(
            "Validate structured review result JSON (OAR-08). "
            "Synthetic fixtures or a local file; no network."
        ),
        description=(
            "Parse and validate oar.review_result.v1 JSON. Rejects "
            "malformed/truncated JSON, invalid severity/path/line, and "
            "verdict/status mismatches. Distinguishes empty completed "
            "findings from incomplete reviews. Never contacts OneDev or "
            "a gateway."
        ),
    )
    validate_src = validate.add_mutually_exclusive_group(required=True)
    validate_src.add_argument(
        "--fixture",
        choices=FIXTURE_NAMES,
        help="Validate a built-in synthetic fixture",
    )
    validate_src.add_argument(
        "--input",
        type=Path,
        help="Path to a review-result JSON document",
    )
    validate.add_argument(
        "--output",
        type=Path,
        default=None,
        help="Write the validated result JSON to this path (valid docs only)",
    )
    validate.add_argument(
        "--json",
        action="store_true",
        help="Print validated JSON on stdout (valid docs only)",
    )

    knowledge = subparsers.add_parser(
        "knowledge-load",
        help=(
            "Load explicitly selected Markdown knowledge under a trusted "
            "root with context budget (OAR-10). Synthetic fixtures only; "
            "no network."
        ),
        description=(
            "Read mandatory/optional Markdown under a knowledge root, "
            "apply output/safety reserves, reject oversized mandatory "
            "context (never truncate), and omit optional files when the "
            "remaining budget is insufficient. Prints a digest manifest "
            "(selected/skipped + estimates). Paths are root-relative; "
            "traversal and symlinks fail closed."
        ),
    )
    knowledge.add_argument(
        "--root",
        type=Path,
        default=None,
        help="trusted knowledge root directory (overrides config)",
    )
    knowledge.add_argument(
        "--mandatory",
        action="append",
        default=[],
        help="root-relative mandatory .md path (repeatable)",
    )
    knowledge.add_argument(
        "--optional",
        action="append",
        default=[],
        help="root-relative optional .md path (repeatable)",
    )
    knowledge.add_argument(
        "--config",
        default=None,
        help="trusted JSON config path (knowledge section + model limit)",
    )
    knowledge.add_argument(
        "--model",
        default=None,
        help="model alias whose context_limit_tokens feeds the budget",
    )
    knowledge.add_argument(
        "--context-limit-tokens",
        type=int,
        default=None,
        help="override context limit for budget planning",
    )
    knowledge.add_argument(
        "--already-used-bytes",
        type=int,
        default=0,
        help=(
            "bytes already consumed by non-knowledge context "
            "(e.g. oversized diff simulation; default 0)"
        ),
    )
    knowledge.add_argument(
        "--output-reserve-tokens",
        type=int,
        default=None,
        help="override output reserve (default from config or 4096)",
    )
    knowledge.add_argument(
        "--safety-margin-tokens",
        type=int,
        default=None,
        help="override safety margin (default from config or 512)",
    )
    knowledge.add_argument(
        "--json",
        action="store_true",
        help="Print manifest JSON on stdout (in addition to summary)",
    )
    knowledge.add_argument(
        "--output",
        type=Path,
        default=None,
        help="Write manifest JSON to this path",
    )

    skill_catalog = subparsers.add_parser(
        "skill-catalog",
        help=(
            "List trusted skill catalog metadata under operator roots "
            "(#48). No model call; bodies are not printed."
        ),
        description=(
            "Scan trusted skill roots, validate SKILL.md / skill.json / "
            "references, and print bounded catalog metadata (IDs, "
            "descriptions, tags, match rules). Does not load skill bodies "
            "into a review prompt."
        ),
    )
    skill_catalog.add_argument(
        "--root",
        action="append",
        default=[],
        dest="skill_roots",
        help="trusted skill root directory (repeatable; overrides config)",
    )
    skill_catalog.add_argument(
        "--config",
        default=None,
        help="trusted JSON config path (skills section)",
    )
    skill_catalog.add_argument(
        "--json",
        action="store_true",
        help="Print catalog JSON on stdout",
    )

    skill_load = subparsers.add_parser(
        "skill-load",
        help=(
            "Select and load trusted skills with context budget (#48). "
            "Synthetic fixtures only; no network."
        ),
        description=(
            "Build the skill catalog, load mandatory skills and required "
            "references, apply optional ID / path / import selection, "
            "reject oversized mandatory context (never truncate), and "
            "print a SHA256 manifest of supplied content."
        ),
    )
    skill_load.add_argument(
        "--root",
        action="append",
        default=[],
        dest="skill_roots",
        help="trusted skill root directory (repeatable; overrides config)",
    )
    skill_load.add_argument(
        "--mandatory",
        action="append",
        default=[],
        dest="skill_mandatory",
        help="mandatory skill id (repeatable)",
    )
    skill_load.add_argument(
        "--optional",
        action="append",
        default=[],
        dest="skill_optional",
        help="optional skill id (repeatable)",
    )
    skill_load.add_argument(
        "--changed-path",
        action="append",
        default=[],
        help="changed path used for match.paths (repeatable)",
    )
    skill_load.add_argument(
        "--diff-file",
        type=Path,
        default=None,
        help="optional unified diff used for match.imports",
    )
    skill_load.add_argument(
        "--config",
        default=None,
        help="trusted JSON config path (skills section + model limit)",
    )
    skill_load.add_argument(
        "--model",
        default=None,
        help="model alias whose context_limit_tokens feeds the budget",
    )
    skill_load.add_argument(
        "--context-limit-tokens",
        type=int,
        default=None,
        help="override context limit for budget planning",
    )
    skill_load.add_argument(
        "--already-used-bytes",
        type=int,
        default=0,
        help="bytes already consumed by non-skill context (default 0)",
    )
    skill_load.add_argument(
        "--json",
        action="store_true",
        help="Print manifest JSON on stdout (in addition to summary)",
    )
    skill_load.add_argument(
        "--output",
        type=Path,
        default=None,
        help="Write manifest JSON to this path",
    )

    review = subparsers.add_parser(
        "review",
        help=(
            "run one advisory review (live default: project+PR; "
            "explicit --mode mock for synthetic; dry-run default)"
        ),
        description=(
            "Orchestrate PR identity, immutable merge-base diff, "
            "knowledge and the LLM into one advisory review. Mode "
            "defaults to live: --project/--pr-number, repository.root "
            "or --repo, OpenAI-compatible adapter (consumes tokens even "
            "on dry-run). Dry-run means no OneDev writes. Explicit "
            "--publish creates the advisory summary comment after a "
            "SHA recheck. Optional native inline comments require trusted "
            "publication.inline_comments.enabled plus an operator-verified "
            "deployment contract for the actual server and version; "
            "otherwise publication stays summary-only. "
            "Mock/synthetic mode requires --mode mock plus "
            "explicit SHAs/diff and never publishes to OneDev."
        ),
    )
    review.add_argument(
        "--mode",
        choices=("live", "mock"),
        default="live",
        help=(
            "review mode (default: live). Use mock only for offline/"
            "synthetic fixtures; never writes to OneDev."
        ),
    )
    review.add_argument("--project", required=True, help="project path")
    review.add_argument("--pr-number", required=True, type=int, help="PR number")
    review.add_argument(
        "--repo",
        type=Path,
        default=None,
        help=(
            "override trusted local Git repository path (default: "
            "repository.root project mapping from config; never checks "
            "out reviewed commits)"
        ),
    )
    review.add_argument(
        "--fetch",
        action="store_true",
        help=(
            "allow one controlled git fetch when objects/refs are missing "
            "(or set repository.allow_fetch in trusted config)"
        ),
    )
    review.add_argument("--title", default="", help="PR title (synthetic mode)")
    review.add_argument(
        "--description", default="", help="PR description (synthetic mode)"
    )
    review.add_argument(
        "--source-sha",
        default=None,
        help="source/head commit id (synthetic mode only)",
    )
    review.add_argument(
        "--target-sha",
        default=None,
        help="target commit id (synthetic mode only)",
    )
    review.add_argument(
        "--merge-base-sha",
        default=None,
        help="merge-base commit id (synthetic mode only)",
    )
    review.add_argument(
        "--diff-file",
        type=Path,
        default=None,
        help="merge-base unified diff file (synthetic mode only)",
    )
    review.add_argument(
        "--changed-path",
        action="append",
        default=[],
        help="changed path (repeatable; synthetic mode)",
    )
    review.add_argument("--model", default=None, help="explicit model alias")
    review.add_argument(
        "--profile",
        default=None,
        help="trusted review profile id (overrides project mapping)",
    )
    review.add_argument(
        "--instructions-file",
        type=Path,
        default=None,
        help="trusted UTF-8 review instructions file (overrides profile/config)",
    )
    review.add_argument("--config", default=None, help="trusted JSON config path")
    review.add_argument(
        "--mock-response-file",
        type=Path,
        default=None,
        help="synthetic mock model JSON response file (bounded read)",
    )
    review.add_argument(
        "--diff-complete",
        action="store_true",
        help=(
            "caller asserts the diff file is the complete merge-base "
            "diff (synthetic CLI evidence, unverified; without this the "
            "review is INCOMPLETE and the LLM is not called)"
        ),
    )
    review.add_argument(
        "--diff-truncated",
        action="store_true",
        help="caller labels the diff truncated (review will be INCOMPLETE)",
    )
    review.add_argument(
        "--publish",
        action="store_true",
        help=(
            "explicitly publish the advisory summary comment and, only "
            "when trusted config enables inline comments and the 16.8 "
            "API is present, eligible native code comments (live mode only; "
            "dry-run is the default and performs no writes)"
        ),
    )
    review.add_argument(
        "--allow-http",
        action="store_true",
        help=(
            "allow http:// OneDev base URL for live mode (lab only; "
            "no silent TLS downgrade)"
        ),
    )
    review.add_argument(
        "--git",
        default="git",
        help="trusted git executable for live mode (default: git)",
    )
    review.add_argument(
        "--timeout",
        type=float,
        default=30.0,
        help="OneDev HTTP timeout in seconds for live mode (default: 30)",
    )
    review.add_argument(
        "--knowledge-root",
        type=Path,
        default=None,
        help="trusted knowledge root (overrides config; OAR-10)",
    )
    review.add_argument(
        "--knowledge-mandatory",
        action="append",
        default=[],
        dest="knowledge_mandatory",
        help="root-relative mandatory .md path (repeatable; OAR-10)",
    )
    review.add_argument(
        "--knowledge-optional",
        action="append",
        default=[],
        dest="knowledge_optional",
        help="root-relative optional .md path (repeatable; OAR-10)",
    )
    review.add_argument(
        "--skill-root",
        action="append",
        default=[],
        dest="skill_roots",
        help="trusted skill root (repeatable; overrides config; #48)",
    )
    review.add_argument(
        "--skill-mandatory",
        action="append",
        default=[],
        dest="skill_mandatory",
        help="mandatory skill id (repeatable; #48)",
    )
    review.add_argument(
        "--skill-optional",
        action="append",
        default=[],
        dest="skill_optional",
        help="optional skill id (repeatable; #48)",
    )
    review.add_argument(
        "--debug",
        action="store_true",
        help=(
            "per-call LLM telemetry on stderr plus redacted traceback "
            "chains in trusted local review diagnostics (never prints "
            "Authorization, prompt, or response bodies)"
        ),
    )
    review.add_argument(
        "--show-reasoning",
        action="store_true",
        help=(
            "with --debug, display gateway-returned reasoning on a "
            "trusted interactive terminal only; suppressed in CI/non-TTY "
            "and never persisted or published"
        ),
    )
    review.add_argument(
        "--capability-evidence",
        type=Path,
        default=None,
        help=(
            "trusted sanitized #30 capability probe JSON for the selected "
            "alias (operator path only; never PR-controlled). Overrides the "
            "configured models.<alias>.capability_evidence path; an invalid "
            "override does not fall back"
        ),
    )
    feedback = subparsers.add_parser(
        "feedback",
        help=(
            "Authorized human feedback collection (#81): explicit sync, "
            "trusted local import, counts-only stats, retention prune. "
            "No LLM calls; no knowledge edits; no public export."
        ),
        description=(
            "Collect /oar-feedback comments into the local SQLite "
            "feedback store from trusted config (feedback.enabled, "
            "store_path, project allowlist). Live sync fails closed "
            "unless trusted config records an operator-verified OneDev "
            "comment contract for the exact server and version; the "
            "attested local import is the fallback route."
        ),
    )
    feedback_sub = feedback.add_subparsers(dest="feedback_command")
    fb_sync = feedback_sub.add_parser(
        "sync",
        help="Sync authorized feedback for one PR from OneDev (explicit)",
    )
    fb_sync.add_argument("--config", default=None,
                         help="trusted JSON config path (feedback section)")
    fb_sync.add_argument("--project", required=True, help="project path")
    fb_sync.add_argument("--pr-number", required=True, type=int,
                         help="PR number (UI number)")
    fb_sync.add_argument("--allow-http", action="store_true",
                         help="lab only: allow http OneDev base URL")
    fb_sync.add_argument("--timeout", type=float, default=30.0,
                         help="HTTP timeout seconds (default 30)")
    fb_import = feedback_sub.add_parser(
        "import",
        help="Import attested local feedback/run records (provenance kept)",
    )
    fb_import.add_argument("--config", default=None,
                           help="trusted JSON config path (feedback section)")
    fb_import.add_argument("--input", required=True, type=Path,
                           help="oar.feedback_import.v1 JSON file")
    fb_import.add_argument(
        "--attested-by",
        required=True,
        help="operator identity attesting author IDs in the file",
    )
    fb_stats = feedback_sub.add_parser(
        "stats", help="Counts-only feedback store statistics (no export)"
    )
    fb_stats.add_argument("--config", default=None,
                          help="trusted JSON config path (feedback section)")
    fb_stats.add_argument("--project", help="project-scoped quality page")
    fb_stats.add_argument("--server", help="canonical server for project analytics")
    fb_stats.add_argument("--offset", type=int, default=None)
    fb_stats.add_argument("--limit", type=int, default=None)
    fb_candidate = feedback_sub.add_parser(
        "candidate", help="Record or withdraw one isolated evidence candidate")
    for key in ("config", "server", "project", "run-id", "finding-id", "rule"):
        fb_candidate.add_argument("--" + key, required=True)
    fb_candidate.add_argument("--pr-number", type=int, required=True)
    fb_prune = feedback_sub.add_parser(
        "prune",
        help="Explicit retention prune of expired runs (operator only)",
    )
    fb_prune.add_argument("--config", default=None,
                          help="trusted JSON config path (feedback section)")
    fb_prune.add_argument(
        "--retention-days",
        type=int,
        default=None,
        help="override trusted feedback.retention_days",
    )
    fb_prune.add_argument(
        "--confirm",
        action="store_true",
        help="required: confirm irreversible retention deletion",
    )

    return parser


def _merge_knowledge_config(
    config: Config,
    *,
    root: Optional[Path],
    mandatory: List[str],
    optional: List[str],
    output_reserve_tokens: Optional[int] = None,
    safety_margin_tokens: Optional[int] = None,
) -> KnowledgeConfig:
    """CLI overrides layered on trusted config knowledge section."""
    base = config.knowledge
    chosen_root = str(root) if root is not None else base.root
    chosen_mandatory = tuple(mandatory) if mandatory else base.mandatory
    chosen_optional = tuple(optional) if optional else base.optional
    if chosen_root is None and (chosen_mandatory or chosen_optional):
        raise ConfigError(
            "knowledge root is required when mandatory or optional "
            "paths are set"
        )
    return KnowledgeConfig(
        root=chosen_root,
        mandatory=chosen_mandatory,
        optional=chosen_optional,
        max_file_bytes=base.max_file_bytes,
        max_total_bytes=base.max_total_bytes,
        output_reserve_tokens=(
            base.output_reserve_tokens
            if output_reserve_tokens is None
            else output_reserve_tokens
        ),
        safety_margin_tokens=(
            base.safety_margin_tokens
            if safety_margin_tokens is None
            else safety_margin_tokens
        ),
        reasoning_reserve_tokens=base.reasoning_reserve_tokens,
    )


def _build_knowledge_provider(
    knowledge,  # type: KnowledgeConfig
    context_limit_tokens,  # type: Optional[int]
    already_used_bytes=0,  # type: int
    output_reserve_tokens=None,  # type: Optional[int]
    max_context_length=None,  # type: Optional[int]
    server_context_limit=None,  # type: Optional[int]
    safety_margin_ratio=None,  # type: Optional[float]
    extra_system="",  # type: str
):
    # type: (...) -> Optional[FileKnowledgeProvider]
    if knowledge.root is None:
        return None
    if not knowledge.mandatory and not knowledge.optional:
        # Root alone with empty selection: explicit empty load.
        pass
    reserve = (
        knowledge.output_reserve_tokens
        if output_reserve_tokens is None
        else output_reserve_tokens
    )
    spec = KnowledgeSpec(
        root=Path(knowledge.root),
        mandatory=knowledge.mandatory,
        optional=knowledge.optional,
        max_file_bytes=knowledge.max_file_bytes,
        max_total_bytes=knowledge.max_total_bytes,
    )
    budget = ContextBudget(
        context_limit_tokens=context_limit_tokens,
        output_reserve_tokens=reserve,
        safety_margin_tokens=knowledge.safety_margin_tokens,
        already_used_bytes=already_used_bytes,
        max_context_length=max_context_length,
        server_context_limit=server_context_limit,
        safety_margin_ratio=safety_margin_ratio,
    )
    return FileKnowledgeProvider(
        spec=spec, budget=budget, extra_system=extra_system or ""
    )


def _merge_skills_config(
    config: Config,
    *,
    roots: List[str],
    mandatory: List[str],
    optional: List[str],
    base=None,  # type: Optional[SkillsConfig]
) -> SkillsConfig:
    """CLI overrides layered on trusted config or profile skills."""
    if base is None:
        base = config.skills
    chosen_roots = tuple(str(root) for root in roots) if roots else base.roots
    chosen_mandatory = tuple(mandatory) if mandatory else base.mandatory
    chosen_optional = tuple(optional) if optional else base.optional
    if not chosen_roots and (chosen_mandatory or chosen_optional):
        raise ConfigError(
            "skill roots are required when mandatory or optional "
            "skill IDs are set"
        )
    return SkillsConfig(
        roots=chosen_roots,
        mandatory=chosen_mandatory,
        optional=chosen_optional,
        match_optional=base.match_optional,
        max_file_bytes=base.max_file_bytes,
        max_total_bytes=base.max_total_bytes,
    )


def _build_skill_provider(
    skills,  # type: SkillsConfig
    context_limit_tokens,  # type: Optional[int]
    already_used_bytes=0,  # type: int
    output_reserve_tokens=None,  # type: Optional[int]
    safety_margin_tokens=512,  # type: int
    max_context_length=None,  # type: Optional[int]
    server_context_limit=None,  # type: Optional[int]
    safety_margin_ratio=None,  # type: Optional[float]
    extra_system="",  # type: str
):
    # type: (...) -> Optional[SkillKnowledgeProvider]
    if not skills.roots:
        return None
    reserve = 4096 if output_reserve_tokens is None else output_reserve_tokens
    spec = SkillSpec(
        roots=skills.roots,
        mandatory=skills.mandatory,
        optional=skills.optional,
        match_optional=skills.match_optional,
        max_file_bytes=skills.max_file_bytes,
        max_total_bytes=skills.max_total_bytes,
    )
    budget = ContextBudget(
        context_limit_tokens=context_limit_tokens,
        output_reserve_tokens=reserve,
        safety_margin_tokens=safety_margin_tokens,
        already_used_bytes=already_used_bytes,
        max_context_length=max_context_length,
        server_context_limit=server_context_limit,
        safety_margin_ratio=safety_margin_ratio,
    )
    return SkillKnowledgeProvider(
        spec=spec, budget=budget, extra_system=extra_system or ""
    )


def _build_review_provider(
    knowledge,  # type: KnowledgeConfig
    skills,  # type: SkillsConfig
    context_limit_tokens,  # type: Optional[int]
    already_used_bytes=0,  # type: int
    output_reserve_tokens=None,  # type: Optional[int]
    max_context_length=None,  # type: Optional[int]
    server_context_limit=None,  # type: Optional[int]
    safety_margin_ratio=None,  # type: Optional[float]
    extra_system="",  # type: str
):
    knowledge_provider = _build_knowledge_provider(
        knowledge,
        context_limit_tokens,
        already_used_bytes=already_used_bytes,
        output_reserve_tokens=output_reserve_tokens,
        max_context_length=max_context_length,
        server_context_limit=server_context_limit,
        safety_margin_ratio=safety_margin_ratio,
        extra_system=extra_system or "",
    )
    skill_provider = _build_skill_provider(
        skills,
        context_limit_tokens,
        already_used_bytes=already_used_bytes,
        output_reserve_tokens=output_reserve_tokens,
        safety_margin_tokens=knowledge.safety_margin_tokens,
        max_context_length=max_context_length,
        server_context_limit=server_context_limit,
        safety_margin_ratio=safety_margin_ratio,
        extra_system=extra_system or "",
    )
    if knowledge_provider is None:
        return skill_provider
    if skill_provider is None:
        return knowledge_provider
    return CombinedKnowledgeProvider(
        knowledge=knowledge_provider, skills=skill_provider
    )


def _run_onedev_probe(args: argparse.Namespace) -> int:
    base_url, credentials = credentials_from_env(base_url=args.base_url)
    targets = ProbeTargets(
        base_url=base_url,
        project_path=args.project_path,
        pr_number=args.pr_number,
        write_comment=args.write_comment,
        timeout_s=args.timeout,
        verify_tls=not args.insecure,
        allow_http=args.allow_http,
    )
    report = run_probe(targets, credentials)
    sys.stdout.write(format_console_summary(report))
    if args.output is not None:
        write_report(report, args.output)
        sys.stdout.write(f"wrote_sanitized_report={args.output}\n")
    # COMPLETED = success; INCOMPLETE/FAILED (and any other non-success)
    # stay non-zero. Shared 0/1/2/3 mapping is for diagnostics-demo and
    # the future orchestrator — existing subcommands keep this convention
    # until then (Jeff 2026-12-18).
    return 0 if report.get("status") == "COMPLETED" else 1


def _format_git_diff_summary(result: DiffResult) -> str:
    summary = diff_result_to_summary(result)
    lines = [
        "oar git-diff",
        f"change_count={summary['change_count']}",
        f"empty={summary['empty']}",
        f"truncated={summary['truncated']}",
        f"byte_length={summary['byte_length']}",
        f"binary_change_count={summary['binary_change_count']}",
        f"statuses={','.join(summary['statuses']) or '-'}",
        (
            "identity "
            f"source_len={summary['identity']['source_sha_len']} "
            f"target_len={summary['identity']['target_sha_len']} "
            f"merge_base_len={summary['identity']['merge_base_sha_len']}"
        ),
    ]
    for path in summary["paths"]:
        lines.append(f"path={path}")
    return "\n".join(lines) + "\n"


def _run_git_diff(args: argparse.Namespace) -> int:
    try:
        config = GitRepoConfig(
            path=args.repo,
            git_executable=args.git,
            timeout_s=args.timeout,
            max_diff_bytes=args.max_diff_bytes,
        )
        repo = GitRepository(config)
        result = repo.diff_merge_base_to_source(
            source_sha=args.source,
            target_sha=args.target,
        )
        sys.stdout.write(_format_git_diff_summary(result))
        if args.output is not None:
            args.output.write_text(
                json.dumps(diff_result_to_summary(result), indent=2, sort_keys=True)
                + "\n",
                encoding="utf-8",
            )
            sys.stdout.write(f"wrote_sanitized_summary={args.output}\n")
        if args.show_diff:
            sys.stdout.write(result.unified_diff)
            if result.unified_diff and not result.unified_diff.endswith("\n"):
                sys.stdout.write("\n")
    except (GitError, ValueError, OSError) as exc:
        stage = getattr(exc, "stage", "git_diff")
        sys.stderr.write(f"git-diff failed stage={stage}: {exc}\n")
        return 1
    # Truncated diffs are incomplete coverage — non-zero for automation.
    return 1 if result.truncated else 0


# Test-only opener injection for synthetic capability/limits probes.
# Production CLI leaves this None; never set from untrusted PR content.
_PROBE_OPENER_FOR_TESTS = None  # type: Optional[Any]


def _same_path(left: Path, right: Path) -> bool:
    try:
        if left.exists() and right.exists():
            return left.samefile(right)
    except OSError:
        pass
    try:
        return left.resolve() == right.resolve()
    except OSError:
        return str(left) == str(right)


def _refuse_unsafe_probe_output(output, config) -> None:
    # type: (Optional[Path], Any) -> None
    if output is None:
        return
    from oar.capability_probe import ProbeConfigError

    out = Path(output)
    candidates = []
    source = getattr(config, "source", "") or ""
    if source and source != "built-in defaults":
        candidates.append(Path(source))
    env_cfg = (os.environ.get(ENV_CONFIG) or "").strip()
    if env_cfg:
        candidates.append(Path(env_cfg))
    for candidate in candidates:
        if _same_path(out, candidate):
            raise ProbeConfigError(
                "--output must not overwrite the trusted config"
            )
    if out.exists():
        raise ProbeConfigError(
            "--output path already exists; refusing to overwrite"
        )


def _run_doctor_probe(args: argparse.Namespace) -> int:
    from oar.capability_probe import (
        ProbeConfigError,
        capability_budget_from_args,
        limits_budget_from_args,
        load_probe_config,
        render_probe_summary,
        run_capability_probe,
        run_limits_probe,
        sanitized_report_json,
        validate_positive_int,
    )
    from oar.diagnostics import expand_credential_secrets

    if args.llm == "mock":
        print(
            "error: capability/limits probes require live transport; "
            "omit --llm mock",
            file=sys.stderr,
        )
        return 2
    if args.checks:
        print(
            "error: --check cannot be combined with --probe-capabilities "
            "or --probe-limits",
            file=sys.stderr,
        )
        return 2
    if getattr(args, "project", None) is not None:
        print(
            "error: --project cannot be combined with --probe-capabilities "
            "or --probe-limits",
            file=sys.stderr,
        )
        return 2
    try:
        config, alias = load_probe_config(args.config, args.model)
        _refuse_unsafe_probe_output(args.output, config)
        selected = resolve_model(config, explicit=alias)
        api_key = ""
        if selected.model.api_key_env:
            api_key = (os.environ.get(selected.model.api_key_env) or "").strip()
        secrets = expand_credential_secrets(api_key=api_key)
        if args.probe_capabilities:
            if any(
                getattr(args, name) is not None
                for name in (
                    "limits_max_requests",
                    "limits_max_input_tokens",
                    "limits_max_output_tokens",
                    "limits_request_timeout",
                    "limits_total_timeout",
                    "limits_input_tokens",
                    "limits_probe_max_tokens",
                )
            ):
                raise ProbeConfigError(
                    "limits flags require --probe-limits, not --probe-capabilities"
                )
            budget = capability_budget_from_args(args)
            sys.stderr.write(
                "capability_probe: alias={0} max_requests={1} "
                "max_input_tokens={2} max_output_tokens={3} "
                "request_timeout_s={4} total_timeout_s={5}\n".format(
                    alias,
                    budget.max_requests,
                    budget.max_input_tokens,
                    budget.max_output_tokens,
                    budget.request_timeout_s,
                    budget.total_timeout_s,
                )
            )
            report = run_capability_probe(
                config,
                alias,
                budget,
                opener=_PROBE_OPENER_FOR_TESTS,
                debug=bool(args.debug),
                reasoning_omit=bool(args.probe_reasoning_omit),
            )
        else:
            stray_probe = []
            if getattr(args, "probe_reasoning_omit", False):
                stray_probe.append("--probe-reasoning-omit")
            for name, flag in (
                ("probe_max_requests", "--probe-max-requests"),
                ("probe_max_input_tokens", "--probe-max-input-tokens"),
                ("probe_max_output_tokens", "--probe-max-output-tokens"),
                ("probe_timeout", "--probe-timeout"),
                ("probe_total_timeout", "--probe-total-timeout"),
            ):
                if getattr(args, name, None) is not None:
                    stray_probe.append(flag)
            if stray_probe:
                raise ProbeConfigError(
                    "{0} require --probe-capabilities, not --probe-limits".format(
                        ", ".join(stray_probe)
                    )
                )
            budget = limits_budget_from_args(args)
            input_tokens = args.limits_input_tokens
            probe_max_tokens = args.limits_probe_max_tokens
            if input_tokens is not None:
                input_tokens = validate_positive_int(
                    "limits input tokens", int(input_tokens), 1, 10000000
                )
                if input_tokens > budget.max_input_tokens:
                    raise ProbeConfigError(
                        "--limits-input-tokens exceeds --limits-max-input-tokens"
                    )
            if probe_max_tokens is not None:
                probe_max_tokens = validate_positive_int(
                    "limits probe max tokens",
                    int(probe_max_tokens),
                    1,
                    10000000,
                )
                if probe_max_tokens > budget.max_output_tokens:
                    raise ProbeConfigError(
                        "--limits-probe-max-tokens exceeds "
                        "--limits-max-output-tokens"
                    )
            sys.stderr.write(
                "limits_probe: alias={0} max_requests={1} "
                "max_input_tokens={2} max_output_tokens={3}\n".format(
                    alias,
                    budget.max_requests,
                    budget.max_input_tokens,
                    budget.max_output_tokens,
                )
            )
            report = run_limits_probe(
                config,
                alias,
                budget,
                opener=_PROBE_OPENER_FOR_TESTS,
                debug=bool(args.debug),
                input_tokens=input_tokens,
                probe_max_tokens=probe_max_tokens,
            )
    except (ProbeConfigError, ConfigError, ValueError) as exc:
        print("error: {0}".format(exc), file=sys.stderr)
        return 2
    summary = render_probe_summary(report, secrets_list=secrets)
    payload = sanitized_report_json(report, secrets_list=secrets)
    if args.json:
        sys.stderr.write(summary)
        sys.stdout.write(payload)
    else:
        sys.stdout.write(summary)
        if args.output is None:
            pass
    if args.output is not None:
        try:
            # Recheck after the probe: a concurrent create or symlink must
            # not truncate an existing report or the trusted config.
            _refuse_unsafe_probe_output(args.output, config)
            with args.output.open("x", encoding="utf-8") as handle:
                handle.write(payload)
        except (FileExistsError, OSError, ProbeConfigError) as exc:
            path_s = safe_message(str(args.output), limit=200)
            reason = safe_message(exc, limit=160)
            sys.stderr.write(
                "doctor probe failed to write report "
                "path={0} error={1}: {2}\n".format(
                    path_s, type(exc).__name__, reason
                )
            )
            return 2
        if not args.json:
            sys.stdout.write("wrote_sanitized_report={0}\n".format(args.output))
    if report.get("ok"):
        return 0
    error_code = report.get("error_code")
    if error_code in ("auth", "tls"):
        return 2
    return 1


def _run_doctor(args: argparse.Namespace) -> int:
    probe_capabilities = bool(getattr(args, "probe_capabilities", False))
    probe_limits = bool(getattr(args, "probe_limits", False))
    if probe_capabilities and probe_limits:
        print(
            "error: --probe-capabilities and --probe-limits are mutually exclusive",
            file=sys.stderr,
        )
        return 2
    if probe_capabilities or probe_limits:
        return _run_doctor_probe(args)
    stray = []
    if getattr(args, "json", False):
        stray.append("--json")
    if getattr(args, "output", None) is not None:
        stray.append("--output")
    if getattr(args, "probe_reasoning_omit", False):
        stray.append("--probe-reasoning-omit")
    for name, flag in (
        ("probe_max_requests", "--probe-max-requests"),
        ("probe_max_input_tokens", "--probe-max-input-tokens"),
        ("probe_max_output_tokens", "--probe-max-output-tokens"),
        ("probe_timeout", "--probe-timeout"),
        ("probe_total_timeout", "--probe-total-timeout"),
        ("limits_max_requests", "--limits-max-requests"),
        ("limits_max_input_tokens", "--limits-max-input-tokens"),
        ("limits_max_output_tokens", "--limits-max-output-tokens"),
        ("limits_request_timeout", "--limits-request-timeout"),
        ("limits_total_timeout", "--limits-total-timeout"),
        ("limits_input_tokens", "--limits-input-tokens"),
        ("limits_probe_max_tokens", "--limits-probe-max-tokens"),
    ):
        if getattr(args, name, None) is not None:
            stray.append(flag)
    if stray:
        print(
            "error: {0} require --probe-capabilities or --probe-limits".format(
                ", ".join(stray)
            ),
            file=sys.stderr,
        )
        return 2
    checks = tuple(args.checks) if args.checks else DEFAULT_CHECK_NAMES
    if getattr(args, "project", None) is not None and "git" not in checks:
        print(
            "error: --project requires --check git",
            file=sys.stderr,
        )
        return 2
    if "git" in checks and not getattr(args, "project", None):
        print(
            "error: --check git requires --project <project-path>",
            file=sys.stderr,
        )
        return 2
    try:
        report = run_doctor_suite(
            checks=checks,
            config_path=args.config,
            explicit_model=args.model,
            llm_mode=args.llm,
            connect_onedev=args.connect,
            git_executable=args.git,
            debug=bool(getattr(args, "debug", False)),
            git_project=getattr(args, "project", None),
            git_ref=getattr(args, "git_ref", "refs/heads/main"),
        )
    except ValueError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    print(report.render())
    # Preserve prior conventions: invalid config / live-unverified → 2;
    # other failed checks → 1; all ok (skips allowed) → 0.
    failed = [c for c in report.checks if not c.skipped and not c.ok]
    if not failed:
        return 0
    if any(c.name == "config" for c in failed) or (
        any(c.name == "llm" for c in failed) and args.llm == "live"
    ):
        return 2
    return 1


def _run_diagnostics_demo(args: argparse.Namespace) -> int:
    try:
        report = build_scenario(args.scenario)
    except ValueError as exc:
        sys.stderr.write(f"diagnostics-demo failed: {exc}\n")
        return 2
    sys.stdout.write(format_log_line(report) + "\n")
    sys.stdout.write(report.console_summary() + "\n")
    if args.json:
        sys.stdout.write(report.to_json(trusted=False))
    if args.output is not None:
        try:
            write_public_report(report, args.output)
        except OSError as exc:
            path_s = safe_message(str(args.output), limit=200)
            reason = safe_message(exc, limit=160)
            sys.stderr.write(
                "diagnostics-demo failed to write report "
                f"path={path_s} error={type(exc).__name__}: {reason}\n"
            )
            return 2
        sys.stdout.write(f"wrote_sanitized_report={args.output}\n")
    return exit_code_for(report.status)


_MOCK_REVIEW_JSON = json.dumps(
    {
        "version": 1,
        "summary": "Synthetic mock review: no findings.",
        "coverage": "complete",
        "findings": [],
    }
)


def _read_bounded(path: Path, limit: int) -> str:
    with path.open("rb") as handle:
        data = handle.read(limit + 1)
    if len(data) > limit:
        raise ValueError(f"{path} exceeds {limit} bytes; not truncated")
    return data.decode("utf-8")


def _run_knowledge_load(args: argparse.Namespace) -> int:
    try:
        config = load_config(args.config)
        selected = resolve_model(config, explicit=args.model)
        knowledge_cfg = _merge_knowledge_config(
            config,
            root=args.root,
            mandatory=args.mandatory,
            optional=args.optional,
            output_reserve_tokens=args.output_reserve_tokens,
            safety_margin_tokens=args.safety_margin_tokens,
        )
        if knowledge_cfg.root is None:
            raise ConfigError(
                "knowledge root is required "
                "(--root or config knowledge.root)"
            )
        from oar.config import unified_reserve_for

        limit = (
            args.context_limit_tokens
            if args.context_limit_tokens is not None
            else selected.model.context_limit_tokens
        )
        if args.already_used_bytes < 0:
            raise ConfigError("--already-used-bytes must be non-negative")
        reserve = unified_reserve_for(selected.model, knowledge_cfg)
        if args.output_reserve_tokens is not None:
            reserve = args.output_reserve_tokens
        # Explicit --safety-margin-tokens keeps the fixed-token standalone
        # path (knowledge-load budget tests). Otherwise use adaptive ratio.
        # An explicit --context-limit-tokens is a hard cap for this run.
        ratio = None
        max_ctx = selected.model.max_context_length
        if args.safety_margin_tokens is None:
            ratio = selected.model.safety_margin_ratio
        if limit is not None:
            if max_ctx is None or max_ctx > limit:
                max_ctx = limit
        provider = _build_knowledge_provider(
            knowledge_cfg,
            context_limit_tokens=limit,
            already_used_bytes=args.already_used_bytes,
            output_reserve_tokens=reserve,
            max_context_length=max_ctx,
            server_context_limit=selected.model.server_context_limit,
            safety_margin_ratio=ratio,
        )
        assert provider is not None
        _items, manifest = provider.load_with_manifest()
    except (ConfigError, KnowledgeError, ValueError, OSError) as exc:
        stage = getattr(exc, "stage", "knowledge")
        incomplete = bool(getattr(exc, "incomplete", False))
        sys.stderr.write(
            f"knowledge-load failed stage={stage}: {exc}\n"
        )
        # Incomplete coverage (missing/oversized mandatory, budget) → 1;
        # usage/config/path errors → 2.
        return 1 if incomplete else 2

    sys.stdout.write(manifest_to_summary(manifest))
    payload = manifest.to_public_dict()
    if args.json:
        sys.stdout.write(json.dumps(payload, indent=2, sort_keys=True) + "\n")
    if args.output is not None:
        try:
            args.output.write_text(
                json.dumps(payload, indent=2, sort_keys=True) + "\n",
                encoding="utf-8",
            )
        except OSError as exc:
            path_s = safe_message(str(args.output), limit=200)
            reason = safe_message(exc, limit=160)
            sys.stderr.write(
                "knowledge-load failed to write output "
                f"path={path_s} error={type(exc).__name__}: {reason}\n"
            )
            return 2
        sys.stdout.write(f"wrote_manifest={args.output}\n")
    return 0


def _run_skill_catalog(args: argparse.Namespace) -> int:
    try:
        config = load_config(args.config)
        skills_cfg = _merge_skills_config(
            config,
            roots=args.skill_roots,
            mandatory=[],
            optional=[],
        )
        if not skills_cfg.roots:
            raise ConfigError(
                "skill roots are required (--root or config skills.roots)"
            )
        catalog = build_skill_catalog(
            skills_cfg.roots, max_file_bytes=skills_cfg.max_file_bytes
        )
    except (ConfigError, SkillError, KnowledgeError, ValueError, OSError) as exc:
        stage = getattr(exc, "stage", "skills")
        sys.stderr.write("skill-catalog failed stage={0}: {1}\n".format(stage, exc))
        return 1 if bool(getattr(exc, "incomplete", False)) else 2
    payload = catalog.to_public_dict()
    if args.json:
        sys.stdout.write(json.dumps(payload, indent=2, sort_keys=True) + "\n")
    else:
        sys.stdout.write("oar skill-catalog\n")
        sys.stdout.write("roots={0}\n".format(",".join(catalog.roots)))
        sys.stdout.write("skill_count={0}\n".format(len(catalog.entries)))
        for entry in catalog.entries:
            sys.stdout.write(
                "skill id={0} tags={1} refs={2} desc={3}\n".format(
                    entry.id,
                    ",".join(entry.tags) or "-",
                    len(entry.references),
                    entry.description or "-",
                )
            )
    return 0


def _skill_review_stub(args):
    # type: (argparse.Namespace) -> Optional[ReviewInput]
    changed = tuple(getattr(args, "changed_path", []) or [])
    diff = ""
    diff_file = getattr(args, "diff_file", None)
    if diff_file is not None:
        diff = _read_bounded(diff_file, MAX_DIFF_BYTES)
    if not changed and not diff:
        return None
    dummy = "a" * 40
    return ReviewInput(
        project="skill-load",
        pr_number=1,
        title="",
        description="",
        source_sha=dummy,
        target_sha=dummy,
        merge_base_sha=dummy,
        diff=diff or "diff --git a/x b/x\n",
        changed_paths=changed or ("x",),
        diff_complete=True,
        diff_truncated=False,
        diff_empty=not bool(diff.strip()) if diff else False,
        diff_byte_length=len((diff or "diff --git a/x b/x\n").encode("utf-8")),
        diff_evidence_source="skill-load match fixture",
    )


def _run_skill_load(args: argparse.Namespace) -> int:
    try:
        config = load_config(args.config)
        selected = resolve_model(config, explicit=args.model)
        skills_cfg = _merge_skills_config(
            config,
            roots=args.skill_roots,
            mandatory=args.skill_mandatory,
            optional=args.skill_optional,
        )
        if not skills_cfg.roots:
            raise ConfigError(
                "skill roots are required (--root or config skills.roots)"
            )
        from oar.config import unified_reserve_for

        limit = (
            args.context_limit_tokens
            if args.context_limit_tokens is not None
            else selected.model.context_limit_tokens
        )
        if args.already_used_bytes < 0:
            raise ConfigError("--already-used-bytes must be non-negative")
        reserve = unified_reserve_for(selected.model, config.knowledge)
        provider = _build_skill_provider(
            skills_cfg,
            context_limit_tokens=limit,
            already_used_bytes=args.already_used_bytes,
            output_reserve_tokens=reserve,
            safety_margin_tokens=config.knowledge.safety_margin_tokens,
            max_context_length=selected.model.max_context_length,
            server_context_limit=selected.model.server_context_limit,
            safety_margin_ratio=selected.model.safety_margin_ratio,
        )
        assert provider is not None
        review = _skill_review_stub(args)
        _items, manifest = provider.load_with_manifest(review)
    except (ConfigError, SkillError, KnowledgeError, ValueError, OSError) as exc:
        stage = getattr(exc, "stage", "skills")
        incomplete = bool(getattr(exc, "incomplete", False))
        sys.stderr.write("skill-load failed stage={0}: {1}\n".format(stage, exc))
        return 1 if incomplete else 2

    sys.stdout.write(skill_manifest_to_summary(manifest))
    payload = manifest.to_public_dict()
    if args.json:
        sys.stdout.write(json.dumps(payload, indent=2, sort_keys=True) + "\n")
    if args.output is not None:
        try:
            args.output.write_text(
                json.dumps(payload, indent=2, sort_keys=True) + "\n",
                encoding="utf-8",
            )
        except OSError as exc:
            path_s = safe_message(str(args.output), limit=200)
            reason = safe_message(exc, limit=160)
            sys.stderr.write(
                "skill-load failed to write output "
                "path={0} error={1}: {2}\n".format(
                    path_s, type(exc).__name__, reason
                )
            )
            return 2
        sys.stdout.write("wrote_manifest={0}\n".format(args.output))
    return 0


# Test-only injection for synthetic HTTP/Git CLI E2E (#33). Production
# CLI leaves this None; never set from untrusted PR content.
_LIVE_ADAPTERS_FOR_TESTS = None  # type: Optional[LiveReviewAdapters]


def _review_cli_guard(args):
    # type: (argparse.Namespace) -> Optional[int]
    if getattr(args, "show_reasoning", False) and not getattr(args, "debug", False):
        print("error: --show-reasoning requires --debug", file=sys.stderr)
        return 2
    return None


def _effective_source_tools(settings, tool_protocol, *, mock=False):
    """Source policy for the engine under the V0.3 defaults.

    Default-on (not explicitly enabled) source tools are disabled
    for this invocation, with a diagnostic, when no capability
    protocol is available or in synthetic mock mode (no immutable
    source context). Explicitly enabled policy is passed through
    unchanged so it fails closed instead of silently degrading.
    """
    source_tools = settings.source_tools
    if not source_tools.enabled or getattr(
        source_tools, "enabled_explicit", False
    ):
        return source_tools
    if mock:
        print(
            "source_tools: default-enabled but synthetic mock has no "
            "immutable source context; disabled for mock review",
            file=sys.stderr,
        )
    elif tool_protocol not in ("json", "native"):
        print(
            "source_tools: default-enabled but model capability "
            "evidence selects no tool protocol; single-shot review "
            "(configure models.<alias>.capability_evidence to enable "
            "source tools)",
            file=sys.stderr,
        )
    else:
        return source_tools
    from oar.compat import replace as _replace

    return _replace(source_tools, enabled=False)


def _load_review_capability(args, alias, config=None):
    # type: (argparse.Namespace, str, Any) -> Any
    from oar.config import resolve_configured_capability_evidence_path
    from oar.telemetry import load_selected_capability_evidence

    cli_path = getattr(args, "capability_evidence", None)
    configured_path = None
    if config is not None:
        configured_path = resolve_configured_capability_evidence_path(
            config, alias
        )
    return load_selected_capability_evidence(
        cli_path, configured_path, expected_alias=alias
    )


def _make_cli_telemetry(args, alias, capability, secrets, protocol="none"):
    # type: (argparse.Namespace, str, Any, Sequence[str], str) -> Any
    from oar.telemetry import TelemetrySession

    def _emit(line):
        # type: (str) -> None
        sys.stderr.write(line)

    return TelemetrySession(
        alias=alias,
        protocol=protocol if protocol in ("none", "json", "native") else "none",
        debug=bool(getattr(args, "debug", False)),
        emit=_emit,
        secrets_list=secrets,
        capability=capability,
    )


def _reasoning_display_callback(args, secrets):
    # type: (argparse.Namespace, Sequence[str]) -> Optional[Any]
    from oar.telemetry import reasoning_display_allowed, sanitize_reasoning_text

    if not getattr(args, "show_reasoning", False):
        return None

    def _show(text):
        # type: (str) -> None
        allowed = reasoning_display_allowed(
            bool(getattr(args, "debug", False)),
            True,
            stream=sys.stderr,
        )
        if not allowed:
            sys.stderr.write(
                "review_reasoning: suppressed "
                "(trusted interactive terminal required; CI/non-TTY)\n"
            )
            return
        cleaned = sanitize_reasoning_text(text, secrets_list=secrets)
        sys.stderr.write("review_reasoning:\n")
        sys.stderr.write(cleaned)
        if not cleaned.endswith("\n"):
            sys.stderr.write("\n")

    return _show


def _emit_review_side_channel(
    config,  # type: Config
    selected,  # type: Any
    report,  # type: Any
    *,
    publish,  # type: bool
    mode_label,  # type: str
    diff_evidence,  # type: str
    provider=None,  # type: Any
    debug=False,  # type: bool
    profile_id=None,  # type: Optional[str]
    profile_source="none",  # type: str
    instructions_source="none",  # type: str
    telemetry=None,  # type: Any
):
    # type: (...) -> None
    sys.stderr.write(
        "config_source: {0}\n".format(
            display_identifier(config.source, limit=200)
        )
    )
    sys.stderr.write(
        "model_alias: {0} (selection: {1})\n".format(
            display_identifier(selected.alias),
            display_identifier(selected.source),
        )
    )
    sys.stderr.write(
        "review_profile: {0} (selection: {1})\n".format(
            display_identifier(profile_id or "none"),
            display_identifier(profile_source),
        )
    )
    sys.stderr.write(
        "review_instructions: {0}\n".format(
            display_identifier(instructions_source)
        )
    )
    sys.stderr.write(
        "review_mode: {0}\n".format(display_identifier(mode_label))
    )
    # Fixed Traditional Chinese (#57); no language selector.
    sys.stderr.write("review_text: zh-TW Chinese only\n")
    sys.stderr.write(
        "dry_run: {0}\n".format("false" if publish else "true")
    )
    publication_outcome = getattr(report, "publication_outcome", "") or ""
    publication_detail = getattr(report, "publication_detail", "") or ""
    if publication_outcome:
        sys.stderr.write(
            "publication_outcome: {0}\n".format(
                display_identifier(publication_outcome, limit=64)
            )
        )
    if publication_detail:
        sys.stderr.write(
            "publication_detail: {0}\n".format(
                display_identifier(publication_detail, limit=240)
            )
        )
    publication_marker = getattr(report, "publication_marker", "") or ""
    if publication_marker:
        sys.stderr.write(
            "publication_marker: {0}\n".format(
                display_identifier(publication_marker, limit=240)
            )
        )
    if getattr(report, "inline_receipts", ()) or publication_outcome in (
        "complete",
        "partial",
        "summary_only",
    ):
        sys.stderr.write(
            "inline_planned: {0}\ninline_created: {1}\n"
            "inline_skipped: {2}\ninline_capped: {3}\n"
            "inline_failed: {4}\ninline_unknown: {5}\n"
            "inline_not_attempted: {6}\n".format(
                int(getattr(report, "inline_planned", 0) or 0),
                int(getattr(report, "inline_created", 0) or 0),
                int(getattr(report, "inline_skipped", 0) or 0),
                int(getattr(report, "inline_capped", 0) or 0),
                int(getattr(report, "inline_failed", 0) or 0),
                int(getattr(report, "inline_unknown", 0) or 0),
                int(getattr(report, "inline_not_attempted", 0) or 0),
            )
        )
        for item in tuple(getattr(report, "inline_receipts", ()) or ())[:100]:
            sys.stderr.write(
                "inline_receipt: {0} {1} {2}\n".format(
                    display_identifier(
                        getattr(item, "finding_id", "") or "", limit=64
                    ),
                    display_identifier(
                        getattr(item, "outcome", "") or "", limit=32
                    ),
                    display_identifier(
                        getattr(item, "receipt_id", "") or "", limit=64
                    ),
                )
            )
    # Diff evidence labels are operator-facing provenance strings from
    # trusted CLI/engine code (not free-form PR text). Keep spaces/punct
    # readable; still bound length for log safety.
    evidence = diff_evidence if isinstance(diff_evidence, str) else ""
    if len(evidence) > 200:
        evidence = evidence[:200]
    sys.stderr.write("diff_evidence: {0}\n".format(evidence))
    if provider is not None and getattr(provider, "last_manifest", None) is not None:
        manifest = provider.last_manifest
        sys.stderr.write(
            "knowledge_selected={0} knowledge_skipped={1} "
            "knowledge_digest={2}\n".format(
                len(manifest.selected),
                len(manifest.skipped),
                manifest.content_digest,
            )
        )
        if report.rule_digest:
            sys.stderr.write(
                "supplied_rules={0} rule_digest={1}\n".format(
                    len(report.supplied_rule_ids),
                    report.rule_digest,
                )
            )
        for skip in manifest.skipped:
            est = (
                str(skip.estimated_bytes)
                if skip.estimated_bytes is not None
                else "-"
            )
            sys.stderr.write(
                "knowledge_skip path={0} reason={1} estimated_bytes={2}\n".format(
                    skip.path, skip.reason, est
                )
            )
    elif report.knowledge_skipped:
        sys.stderr.write(
            "knowledge_skipped={0}\n".format(",".join(report.knowledge_skipped))
        )
    else:
        sys.stderr.write("knowledge: none configured\n")
    sys.stderr.write(report.render_diagnostics())
    session = telemetry
    if session is None:
        session = getattr(report, "_telemetry_session", None)
    if session is not None and hasattr(session, "render_summary"):
        sys.stderr.write(session.render_summary())
    elif getattr(report, "telemetry", None) is not None:
        snap = report.telemetry
        sys.stderr.write(
            "review_usage: alias={0} protocol={1} calls={2} tools={3} "
            "reported_total={4}\n".format(
                getattr(snap, "alias", "") or "-",
                getattr(snap, "protocol", "none"),
                getattr(snap, "llm_calls", 0),
                getattr(snap, "tool_calls", 0),
                getattr(snap, "reported_total_tokens", None)
                if getattr(snap, "reported_total_tokens", None) is not None
                else "unknown",
            )
        )
    # Trusted local detail for engine failures only via the session-aware
    # path built into the report — never format_cause_chain here without
    # known secrets / prompt redaction context.
    if hasattr(report, "render_trusted_failure"):
        trusted = report.render_trusted_failure()
        if trusted:
            sys.stderr.write(trusted)
    sys.stdout.write(report.render_result())


def _run_synthetic_review(args: argparse.Namespace) -> int:
    guarded = _review_cli_guard(args)
    if guarded is not None:
        return guarded
    required = {
        "source_sha": args.source_sha,
        "target_sha": args.target_sha,
        "merge_base_sha": args.merge_base_sha,
        "diff_file": args.diff_file,
    }
    missing = [name for name, value in required.items() if value is None]
    if missing:
        print(
            "error: --mode mock requires --{0}".format(
                ", --".join(name.replace("_", "-") for name in missing)
            ),
            file=sys.stderr,
        )
        return 2
    if args.publish:
        print(
            "error: refusing to publish synthetic/mock review results to "
            "OneDev; use --mode live with --publish",
            file=sys.stderr,
        )
        return 2
    if args.repo is not None or getattr(args, "fetch", False):
        print(
            "error: --repo/--fetch are live-mode only; omit them for "
            "--mode mock",
            file=sys.stderr,
        )
        return 2
    try:
        config = load_config(args.config)
        from oar.profiles import resolve_review_settings

        settings = resolve_review_settings(
            config,
            project=args.project,
            explicit_profile=args.profile,
            explicit_instructions=args.instructions_file,
            explicit_model=args.model,
            knowledge_root=args.knowledge_root,
            knowledge_mandatory=args.knowledge_mandatory,
            knowledge_optional=args.knowledge_optional,
        )
        selected = settings.selected
        diff = _read_bounded(args.diff_file, MAX_DIFF_BYTES)
        mock_content = (
            _read_bounded(args.mock_response_file, 1024 * 1024)
            if args.mock_response_file is not None
            else _MOCK_REVIEW_JSON
        )
        review = ReviewInput(
            project=args.project,
            pr_number=args.pr_number,
            title=args.title,
            description=args.description,
            source_sha=args.source_sha,
            target_sha=args.target_sha,
            merge_base_sha=args.merge_base_sha,
            diff=diff,
            changed_paths=tuple(args.changed_path),
            # Synthetic CLI: evidence is caller-supplied and explicitly
            # labelled unverified -- it is not OAR-04 git-diff evidence.
            diff_complete=args.diff_complete and not args.diff_truncated,
            diff_truncated=args.diff_truncated,
            diff_empty=not diff.strip(),
            diff_byte_length=len(diff.encode("utf-8")),
            diff_evidence_source=(
                "caller-supplied synthetic CLI evidence (unverified)"
            ),
        )
        knowledge_cfg = settings.knowledge
        skills_cfg = settings.skills
        if args.skill_roots or args.skill_mandatory or args.skill_optional:
            skills_cfg = _merge_skills_config(
                config,
                roots=args.skill_roots,
                mandatory=args.skill_mandatory,
                optional=args.skill_optional,
                base=skills_cfg,
            )
        from oar.config import unified_reserve_for

        reserve = unified_reserve_for(selected.model, knowledge_cfg)
        provider = _build_review_provider(
            knowledge_cfg,
            skills_cfg,
            context_limit_tokens=selected.model.context_limit_tokens,
            already_used_bytes=0,
            output_reserve_tokens=reserve,
            max_context_length=selected.model.max_context_length,
            server_context_limit=selected.model.server_context_limit,
            safety_margin_ratio=selected.model.safety_margin_ratio,
            extra_system=settings.extra_system,
        )
    except (
        ConfigError,
        KnowledgeError,
        SkillError,
        ValueError,
        OSError,
        UnicodeDecodeError,
    ) as exc:
        print("error: {0}".format(exc), file=sys.stderr)
        return 2
    known_secrets = ()  # type: Tuple[str, ...]
    if selected.model.api_key_env:
        value = os.environ.get(selected.model.api_key_env, "")
        if value:
            known_secrets = (value,)
    try:
        capability = _load_review_capability(args, selected.alias, config)
        from oar.profiles import resolve_tool_protocol

        tool_protocol = resolve_tool_protocol(settings, capability)
    except (OSError, ValueError) as exc:
        print("error: {0}".format(exc), file=sys.stderr)
        return 2
    telemetry = _make_cli_telemetry(
        args,
        selected.alias,
        capability,
        known_secrets,
        protocol=tool_protocol,
    )
    engine = ReviewEngine(
        MockLLMClient(content=mock_content),
        knowledge=provider,
        context_limit_tokens=selected.model.context_limit_tokens,
        max_context_length=selected.model.max_context_length,
        server_context_limit=selected.model.server_context_limit,
        output_reserve_tokens=reserve,
        safety_margin_tokens=knowledge_cfg.safety_margin_tokens,
        safety_margin_ratio=selected.model.safety_margin_ratio,
        known_secrets=known_secrets,
        debug=bool(getattr(args, "debug", False)),
        extra_system=settings.extra_system,
        telemetry=telemetry,
        capability=capability,
        on_reasoning=_reasoning_display_callback(args, known_secrets),
        tool_protocol=tool_protocol,
        max_output_tokens=selected.model.max_output_tokens,
        recovery=getattr(
            getattr(config, "review", None), "recovery", None
        ),
        profile_id=settings.profile_id or "",
        # #88: synthetic mock has no immutable Git source context;
        # explicitly enabled policy fails closed in the engine,
        # default-on policy is disabled above with a diagnostic.
        source_tools=_effective_source_tools(
            settings, tool_protocol, mock=True
        ),
    )
    report = engine.run(review, model=selected.alias, publish=False)
    _emit_review_side_channel(
        config,
        selected,
        report,
        publish=False,
        mode_label="synthetic",
        diff_evidence=(
            "caller-supplied synthetic CLI evidence "
            "(unverified; not OAR-04 git-diff)"
        ),
        provider=provider,
        debug=bool(getattr(args, "debug", False)),
        profile_id=settings.profile_id,
        profile_source=settings.profile_source,
        instructions_source=settings.instructions_source,
        telemetry=telemetry,
    )
    return exit_code_for(report.status)


def _run_live_review(args: argparse.Namespace) -> int:
    guarded = _review_cli_guard(args)
    if guarded is not None:
        return guarded
    if any(
        getattr(args, name) is not None
        for name in ("source_sha", "target_sha", "merge_base_sha", "diff_file")
    ):
        print(
            "error: --source-sha/--target-sha/--merge-base-sha/--diff-file "
            "are --mode mock only; live mode resolves identity via "
            "OneDev+Git",
            file=sys.stderr,
        )
        return 2
    if args.mock_response_file is not None:
        print(
            "error: --mock-response-file is --mode mock only",
            file=sys.stderr,
        )
        return 2
    if args.diff_complete or args.diff_truncated or args.changed_path:
        print(
            "error: --diff-complete/--diff-truncated/--changed-path are "
            "--mode mock only; live mode derives evidence from Git",
            file=sys.stderr,
        )
        return 2
    try:
        config = load_config(args.config)
        from oar.profiles import resolve_review_settings

        settings = resolve_review_settings(
            config,
            project=args.project,
            explicit_profile=args.profile,
            explicit_instructions=args.instructions_file,
            explicit_model=args.model,
            knowledge_root=args.knowledge_root,
            knowledge_mandatory=args.knowledge_mandatory,
            knowledge_optional=args.knowledge_optional,
        )
        selected = settings.selected
        knowledge_cfg = settings.knowledge
        skills_cfg = settings.skills
        if args.skill_roots or args.skill_mandatory or args.skill_optional:
            skills_cfg = _merge_skills_config(
                config,
                roots=args.skill_roots,
                mandatory=args.skill_mandatory,
                optional=args.skill_optional,
                base=skills_cfg,
            )
        capability = _load_review_capability(args, selected.alias, config)
        from oar.profiles import live_protocol_allowed, resolve_tool_protocol

        tool_protocol = resolve_tool_protocol(settings, capability)
        if not live_protocol_allowed(tool_protocol, capability):
            print(
                "error: live tool protocol {0!r} requires verified #30 "
                "capability evidence for alias {1}".format(
                    tool_protocol, selected.alias
                ),
                file=sys.stderr,
            )
            return 2
        known_secrets = ()  # type: Tuple[str, ...]
        if selected.model.api_key_env:
            value = os.environ.get(selected.model.api_key_env, "")
            if value:
                known_secrets = (value,)
        telemetry = _make_cli_telemetry(
            args,
            selected.alias,
            capability,
            known_secrets,
            protocol=tool_protocol,
        )
        report = run_live_review(
            project=args.project,
            pr_number=args.pr_number,
            config=config,
            selected=selected,
            knowledge=knowledge_cfg,
            skills=skills_cfg,
            repo_override=args.repo,
            publish=bool(args.publish),
            allow_http=bool(args.allow_http),
            allow_fetch=True if args.fetch else None,
            git_executable=args.git,
            timeout_s=float(args.timeout),
            adapters=_LIVE_ADAPTERS_FOR_TESTS,
            debug=bool(getattr(args, "debug", False)),
            extra_system=settings.extra_system,
            telemetry=telemetry,
            capability=capability,
            on_reasoning=_reasoning_display_callback(args, known_secrets),
            tool_protocol=tool_protocol,
            profile_id=settings.profile_id or "",
            source_tools=_effective_source_tools(settings, tool_protocol),
        )
    except LiveReviewError as exc:
        stage = getattr(exc, "stage", "live_review")
        from oar.clients.onedev_probe import ENV_TOKEN, ENV_USER
        from oar.diagnostics import expand_credential_secrets
        from oar.live_review import _format_cause

        # run_live_review clears process-local secrets in finally before
        # this handler runs — rebuild from the trusted environment.
        api_key = ""
        selected_model = locals().get("selected")
        if selected_model is not None:
            env_name = getattr(
                getattr(selected_model, "model", None), "api_key_env", None
            )
            if env_name:
                api_key = (os.environ.get(env_name) or "").strip()
        secrets = expand_credential_secrets(
            username=(os.environ.get(ENV_USER) or "").strip(),
            token=(os.environ.get(ENV_TOKEN) or "").strip(),
            api_key=api_key,
        )
        detail = _format_cause(
            exc,
            secrets_list=secrets,
            debug=bool(getattr(args, "debug", False)),
        )
        print(
            "error: live review failed stage={0}: {1}".format(
                stage, detail or exc
            ),
            file=sys.stderr,
        )
        return 2
    except (ConfigError, KnowledgeError, SkillError, ValueError, OSError) as exc:
        print("error: {0}".format(exc), file=sys.stderr)
        return 2
    _emit_review_side_channel(
        config,
        selected,
        report,
        publish=bool(args.publish),
        mode_label="live",
        diff_evidence=report.diff_evidence_source or "oar-04-git-diff",
        debug=bool(getattr(args, "debug", False)),
        profile_id=settings.profile_id,
        profile_source=settings.profile_source,
        instructions_source=settings.instructions_source,
        telemetry=telemetry,
    )
    return exit_code_for(report.status)


def _run_review(args: argparse.Namespace) -> int:
    mode = getattr(args, "mode", "live") or "live"
    if mode == "mock":
        return _run_synthetic_review(args)
    if mode == "live":
        return _run_live_review(args)
    print("error: unknown --mode {0!r}".format(mode), file=sys.stderr)
    return 2


def _run_validate_result(args: argparse.Namespace) -> int:
    try:
        if args.fixture is not None:
            payload = build_fixture_payload(args.fixture)
            if isinstance(payload, str):
                result = parse_review_result_json(payload)
            else:
                result = parse_review_result(payload)
        else:
            try:
                with args.input.open("rb") as handle:
                    # Bound the read like trusted config loading (OAR-05).
                    raw = handle.read(MAX_RESULT_BYTES + 1)
            except OSError as exc:
                path_s = safe_message(str(args.input), limit=200)
                reason = safe_message(exc, limit=160)
                sys.stderr.write(
                    "validate-result failed to read input "
                    f"path={path_s} error={type(exc).__name__}: {reason}\n"
                )
                return 2
            result = parse_review_result_json(raw)
    except ValidationError as exc:
        # Public stderr: fixed message + legitimate path only.
        sys.stderr.write(f"validate-result failed: {exc.public_message()}\n")
        return 1
    except ValueError as exc:
        sys.stderr.write(
            "validate-result failed: "
            f"{safe_message(exc, limit=160)}\n"
        )
        return 2

    sys.stdout.write(result_console_summary(result))
    if args.json:
        sys.stdout.write(result.to_json())
    if args.output is not None:
        try:
            write_result(result, args.output)
        except OSError as exc:
            path_s = safe_message(str(args.output), limit=200)
            reason = safe_message(exc, limit=160)
            sys.stderr.write(
                "validate-result failed to write output "
                f"path={path_s} error={type(exc).__name__}: {reason}\n"
            )
            return 2
        sys.stdout.write(f"wrote_validated_result={args.output}\n")
    return 0


def _feedback_store_from_config(config):
    """Open the configured feedback store or raise ValueError."""
    from oar.feedback_store import FeedbackStore

    feedback_cfg = getattr(config, "feedback", None)
    if feedback_cfg is None or not getattr(feedback_cfg, "enabled", False):
        raise ValueError(
            "feedback collection is disabled in trusted config "
            "(set feedback.enabled=true; store_path defaults beside "
            "the config file)"
        )
    forbidden = []
    knowledge_root = getattr(getattr(config, "knowledge", None), "root", None)
    if knowledge_root:
        forbidden.append(knowledge_root)
    for root in tuple(
        getattr(getattr(config, "skills", None), "roots", ()) or ()
    ):
        forbidden.append(root)
    from oar.config import resolve_feedback_store_path

    return FeedbackStore(
        resolve_feedback_store_path(config),
        max_store_bytes=feedback_cfg.max_store_bytes,
        forbidden_roots=forbidden,
    )


def _run_feedback(args: argparse.Namespace) -> int:
    from oar.feedback_store import FeedbackStoreError

    command = getattr(args, "feedback_command", None)
    if command is None:
        print(
            "error: feedback requires sync|import|stats|prune|candidate",
            file=sys.stderr,
        )
        return 2
    try:
        config = load_config(args.config)
        if command == "sync":
            return _run_feedback_sync(args, config)
        if command == "import":
            return _run_feedback_import(args, config)
        if command == "stats":
            if any(v is not None for v in (args.server, args.project, args.offset, args.limit)):
                from oar.analytics import quality_page
                stats = quality_page(config, args.server, args.project,
                                     offset=0 if args.offset is None else args.offset,
                                     limit=25 if args.limit is None else args.limit)
            else:
                with _feedback_store_from_config(config) as store:
                    stats = store.stats()
            sys.stdout.write(
                json.dumps(stats, indent=2, sort_keys=True) + "\n"
            )
            return 0
        if command == "candidate":
            from oar.candidates import collect
            with _feedback_store_from_config(config) as store:
                outcome = collect(store, server=args.server, project=args.project,
                                  pr_number=args.pr_number, run_id=args.run_id,
                                  finding_id=args.finding_id, rule=args.rule,
                                  actors=config.feedback.allowlist_for(args.project))
            print("candidate " + outcome)
            return 0
        if command == "prune":
            if not args.confirm:
                print(
                    "error: feedback prune requires --confirm",
                    file=sys.stderr,
                )
                return 2
            retention = args.retention_days
            if retention is None:
                retention = config.feedback.retention_days
            with _feedback_store_from_config(config) as store:
                removed = store.prune_expired(retention)
            sys.stdout.write(
                "feedback_prune removed_runs={0} retention_days={1}\n".format(
                    removed, retention
                )
            )
            return 0
    except FeedbackStoreError as exc:
        print(
            "error: feedback {0} failed code={1}: {2}".format(
                command, exc.code, safe_message(exc, limit=300)
            ),
            file=sys.stderr,
        )
        return 2
    except (ConfigError, ValueError, OSError) as exc:
        print(
            "error: feedback {0} failed: {1}".format(
                command, safe_message(exc, limit=300)
            ),
            file=sys.stderr,
        )
        return 2
    print("error: unknown feedback command", file=sys.stderr)
    return 2


def _run_feedback_import(args: argparse.Namespace, config: Config) -> int:
    import hashlib

    from oar.feedback_store import (
        MAX_IMPORT_BYTES,
        import_records,
        parse_import_payload,
    )

    with args.input.open("rb") as handle:
        raw = handle.read(MAX_IMPORT_BYTES + 1)
    runs, entries = parse_import_payload(raw)
    allowlists = {
        project: config.feedback.allowlist_for(project)
        for project in config.feedback.allowlist
    }
    with _feedback_store_from_config(config) as store:
        results = import_records(
            store,
            runs,
            entries,
            attested_by=args.attested_by,
            file_digest=hashlib.sha256(raw).hexdigest(),
            allowlists=allowlists,
        )
        if not results:
            sys.stdout.write(
                "feedback_import registered_runs={0} batches=0\n".format(
                    len(runs)
                )
            )
        for result in results:
            sys.stdout.write(
                "feedback_import "
                + " ".join(
                    "{0}={1}".format(key, value)
                    for key, value in sorted(result.to_dict().items())
                )
                + "\n"
            )
    return 0


def _run_feedback_sync(args: argparse.Namespace, config: Config) -> int:
    """Explicit OneDev feedback sync; fail-closed contract gate (#81).

    No LLM call, no knowledge access, no review side effects. Any
    failure leaves the checkpoint untouched (single transaction).
    """
    from oar.clients.onedev import OneDevError
    from oar.clients.onedev_probe import ENV_BASE_URL
    from oar.config import normalize_inline_server
    from oar.feedback import normalize_server_id
    from oar.feedback_store import (
        FeedbackStoreError,
        collect_onedev_comments,
    )
    from oar.live_review import LiveReviewError, build_onedev_client

    feedback_cfg = config.feedback
    if not feedback_cfg.enabled:
        raise ValueError(
            "feedback collection is disabled in trusted config"
        )
    contract = feedback_cfg.verified_contract
    if contract is None:
        raise FeedbackStoreError(
            "unverified_contract",
            "no operator-verified OneDev comment contract is recorded "
            "in trusted config; live sync fails closed. Verify the "
            "16.5.8 comment read/pagination/author contract in human "
            "acceptance, record feedback.verified_contract, or use "
            "the attested local import",
        )
    allowlist = feedback_cfg.allowlist_for(args.project)
    if allowlist is None:
        raise FeedbackStoreError(
            "unauthorized",
            "no trusted feedback allowlist is configured for this "
            "project; sync fails closed",
        )
    base_url = (os.environ.get(ENV_BASE_URL) or "").strip()
    if normalize_inline_server(base_url) != contract.server:
        raise FeedbackStoreError(
            "unverified_contract",
            "configured OneDev server does not match the verified "
            "feedback contract server",
        )
    try:
        client = build_onedev_client(
            config,
            os.environ,
            allow_http=bool(args.allow_http),
            timeout_s=float(args.timeout),
        )
        actual_version = client.read_server_version()
        if str(actual_version).strip() != contract.version:
            raise FeedbackStoreError(
                "unverified_contract",
                "OneDev server version does not match the verified "
                "feedback contract version; sync fails closed",
            )
        project_id = client.get_project_id(args.project)
        pr_row = client.find_pull_request_by_number(
            args.project, args.pr_number, expected_project_id=project_id
        )
        request_id = int(pr_row["id"])
        comments = collect_onedev_comments(
            client,
            request_id=request_id,
            max_comments=feedback_cfg.max_comments_per_sync,
        )
    except FeedbackStoreError:
        raise
    except (OneDevError, LiveReviewError, KeyError, TypeError, ValueError) as exc:
        stage = getattr(exc, "stage", "onedev")
        raise FeedbackStoreError(
            "collection_failed",
            "OneDev feedback read failed stage={0} ({1}); checkpoint "
            "unchanged".format(stage, type(exc).__name__),
        )
    with _feedback_store_from_config(config) as store:
        result = store.ingest_comments(
            comments,
            source="onedev",
            server=normalize_server_id(base_url),
            project=args.project,
            pr_number=args.pr_number,
            allowlist=allowlist,
            provenance="onedev verified_contract version={0}".format(
                contract.version
            ),
            complete_listing=True,
            overlap_comments=feedback_cfg.overlap_comments,
        )
    sys.stdout.write(
        "feedback_sync "
        + " ".join(
            "{0}={1}".format(key, value)
            for key, value in sorted(result.to_dict().items())
        )
        + "\n"
    )
    return 0


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.command is None:
        parser.print_help()
        return 0
    if args.command == "onedev-probe":
        return _run_onedev_probe(args)
    if args.command == "git-diff":
        return _run_git_diff(args)
    if args.command == "doctor":
        return _run_doctor(args)
    if args.command == "diagnostics-demo":
        return _run_diagnostics_demo(args)
    if args.command == "validate-result":
        return _run_validate_result(args)
    if args.command == "knowledge-load":
        return _run_knowledge_load(args)
    if args.command == "skill-catalog":
        return _run_skill_catalog(args)
    if args.command == "skill-load":
        return _run_skill_load(args)
    if args.command == "review":
        return _run_review(args)
    if args.command == "feedback":
        return _run_feedback(args)
    parser.error(f"unknown command: {args.command}")
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
