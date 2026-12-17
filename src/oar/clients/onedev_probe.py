"""Live OneDev connectivity probe (OAR-02).

Records sanitized endpoint outcomes and allowlisted field-key shapes. Never
prints or writes comment bodies, PR titles/descriptions, issue text, tokens,
hosts, full SHAs, raw version strings, or other enterprise content.
"""

from __future__ import annotations

import json
import os
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from oar.clients.onedev import (
    OneDevClient,
    OneDevClientConfig,
    OneDevCredentials,
    OneDevError,
    extract_commit_identity,
    sanitize_keys_only,
)


ENV_USER = "OAR_ONEDEV_USER"
ENV_TOKEN = "OAR_ONEDEV_TOKEN"
ENV_BASE_URL = "OAR_ONEDEV_URL"


@dataclass(frozen=True)
class ProbeTargets:
    base_url: str
    project_path: str
    pr_number: int
    write_comment: bool = False
    comment_marker: str = "OAR probe (synthetic)"
    timeout_s: float = 30.0
    verify_tls: bool = True
    allow_http: bool = False


def credentials_from_env(
    *,
    environ: Mapping[str, str] | None = None,
    base_url: str | None = None,
) -> tuple[str, OneDevCredentials]:
    env = environ if environ is not None else os.environ
    url = base_url or env.get(ENV_BASE_URL, "").strip()
    user = env.get(ENV_USER, "").strip()
    token = env.get(ENV_TOKEN, "").strip()
    missing = [
        name
        for name, value in (
            (ENV_BASE_URL if not base_url else None, url),
            (ENV_USER, user),
            (ENV_TOKEN, token),
        )
        if name and not value
    ]
    if missing:
        raise SystemExit(
            "Missing required environment for onedev-probe: "
            + ", ".join(missing)
        )
    return url, OneDevCredentials(username=user, token=token)


def _step(name: str, ok: bool, **detail: Any) -> dict[str, Any]:
    allowed = {
        "http_status",
        "path",
        "stage",
        "error",
        "cause_type",
        "method",
        "project_id_type",
        "request_id_type",
        "comment_id_type",
        "field_shape",
        "update_count",
        "comment_count",
        "count",
        "present",
        "has_base_commit_hash",
        "commit_identity_keys_present",
        "commit_identity_sha_lengths",
        "content_matches_marker",
        "results",
        "detail",
        "coverage",
    }
    row: dict[str, Any] = {"step": name, "ok": ok}
    for key, value in detail.items():
        if key in allowed:
            row[key] = value
    return row


def run_probe(
    targets: ProbeTargets,
    credentials: OneDevCredentials,
    *,
    client: OneDevClient | None = None,
) -> dict[str, Any]:
    """Execute read probe (optional write) and return a sanitized report."""
    try:
        config = OneDevClientConfig(
            base_url=targets.base_url,
            credentials=credentials,
            timeout_s=targets.timeout_s,
            verify_tls=targets.verify_tls,
            allow_http=targets.allow_http,
        )
    except ValueError as exc:
        return {
            "probe": "onedev",
            "status": "FAILED",
            "contract_status": "UNVERIFIED_UNTIL_INTERNAL_PROBE",
            "target_onedev_version_goal": "16.5.8",
            "timestamp_utc": datetime.now(timezone.utc).isoformat(),
            "tls_verify": targets.verify_tls,
            "project_path_provided": bool(targets.project_path),
            "pr_number_provided": True,
            "write_comment_requested": targets.write_comment,
            "steps": [
                _step(
                    "config",
                    False,
                    stage="onedev_config",
                    error="ValueError",
                    detail="invalid base URL or client configuration",
                )
            ],
            "notes": [
                "Sanitized report: allowlisted keys and statuses only.",
                "Public docs must not claim a verified 16.5.8 contract until "
                "an internal probe succeeds.",
            ],
            "config_error_type": type(exc).__name__,
        }

    od = client or OneDevClient(config)
    steps: list[dict[str, Any]] = []
    report: dict[str, Any] = {
        "probe": "onedev",
        "status": "INCOMPLETE",
        "contract_status": "UNVERIFIED_UNTIL_INTERNAL_PROBE",
        "target_onedev_version_goal": "16.5.8",
        "timestamp_utc": datetime.now(timezone.utc).isoformat(),
        "tls_verify": targets.verify_tls,
        "project_path_provided": bool(targets.project_path),
        "pr_number_provided": True,
        "write_comment_requested": targets.write_comment,
        "steps": steps,
        "notes": [
            "Sanitized report: allowlisted keys, statuses, and shapes only. "
            "No host, raw version, full SHAs, or enterprise text.",
            "Do not commit probe output; prefer local retention.",
            "Public docs must not claim a verified 16.5.8 contract until "
            "an internal probe succeeds.",
        ],
    }

    # Version endpoints — fail closed if neither path yields a version shape.
    version_probe = od.probe_version_endpoints()
    version_ok = any(
        isinstance(row, Mapping) and row.get("ok")
        for row in version_probe.values()
    )
    steps.append(
        _step(
            "version_endpoints",
            version_ok,
            results={
                label: {
                    "path": row.get("path"),
                    "ok": row.get("ok"),
                    "http_status": row.get("http_status"),
                    "version_shape_ok": row.get("version_shape_ok"),
                    "error": row.get("error"),
                    "stage": row.get("stage"),
                }
                for label, row in version_probe.items()
                if isinstance(row, Mapping)
            },
        )
    )
    if version_probe.get("17.x", {}).get("ok") and not version_probe.get(
        "16.5.x", {}
    ).get("ok"):
        steps.append(
            _step(
                "version_path_warning",
                True,
                detail=(
                    "17.x path responded; 16.5.8 path did not. "
                    "Confirm server version before treating contracts as "
                    "matching the 16.5.8 target."
                ),
            )
        )
    report["server_version_obtained"] = version_ok
    if not version_ok:
        report["status"] = "FAILED"
        return report

    # Project id + project
    try:
        project_id = od.get_project_id(targets.project_path)
        steps.append(
            _step(
                "project_id",
                True,
                http_status=200,
                project_id_type="int",
                path="/projects/ids/{path}",
            )
        )
    except OneDevError as exc:
        steps.append(_step("project_id", False, **exc.public_dict()))
        report["status"] = "FAILED"
        return report

    try:
        project = od.get_project(project_id)
        path_ok = project.get("path") == targets.project_path
        steps.append(
            _step(
                "project_get",
                path_ok,
                http_status=200,
                field_shape=sanitize_keys_only(project),
                path="/projects/{projectId}",
                detail=None if path_ok else "project path mismatch",
            )
        )
        if not path_ok:
            report["status"] = "FAILED"
            return report
    except OneDevError as exc:
        steps.append(_step("project_get", False, **exc.public_dict()))
        report["status"] = "FAILED"
        return report

    # PR resolve + get (validate number + target project before any write)
    try:
        pr_row = od.find_pull_request_by_number(
            targets.project_path,
            targets.pr_number,
            expected_project_id=project_id,
        )
        request_id = int(pr_row["id"])
        steps.append(
            _step(
                "pr_resolve",
                True,
                http_status=200,
                request_id_type="int",
                field_shape=sanitize_keys_only(pr_row),
                path="/pulls",
            )
        )
    except OneDevError as exc:
        steps.append(_step("pr_resolve", False, **exc.public_dict()))
        report["status"] = "FAILED"
        return report

    try:
        pr = od.get_pull_request(request_id)
        number_ok = pr.get("number") == targets.pr_number
        project_ok = pr.get("targetProjectId") == project_id
        identity_ok = number_ok and project_ok
        steps.append(
            _step(
                "pr_get",
                identity_ok,
                http_status=200,
                field_shape=sanitize_keys_only(pr),
                has_base_commit_hash=isinstance(pr.get("baseCommitHash"), str),
                path="/pulls/{requestId}",
                detail=None
                if identity_ok
                else "PR number or targetProjectId mismatch",
            )
        )
        if not identity_ok:
            report["status"] = "FAILED"
            return report
    except OneDevError as exc:
        steps.append(_step("pr_get", False, **exc.public_dict()))
        report["status"] = "FAILED"
        return report

    try:
        updates = od.get_pull_request_updates(request_id)
        identity = extract_commit_identity(pr, updates)
        steps.append(
            _step(
                "pr_updates",
                True,
                http_status=200,
                update_count=len(updates),
                field_shape=sanitize_keys_only(updates),
                commit_identity_keys_present={
                    key: True for key in identity
                },
                commit_identity_sha_lengths={
                    key: len(value) for key, value in identity.items()
                },
                path="/pulls/{requestId}/updates",
            )
        )
        report["commit_identity_present"] = {
            key: True for key in identity
        }
    except OneDevError as exc:
        steps.append(_step("pr_updates", False, **exc.public_dict()))
        report["status"] = "FAILED"
        return report

    try:
        preview = od.get_merge_preview(request_id)
        steps.append(
            _step(
                "pr_merge_preview",
                True,
                http_status=200,
                present=preview is not None,
                field_shape=sanitize_keys_only(preview) if preview else None,
                path="/pulls/{requestId}/merge-preview",
            )
        )
    except OneDevError as exc:
        steps.append(_step("pr_merge_preview", False, **exc.public_dict()))

    try:
        comments = od.get_pull_request_comments(request_id)
        steps.append(
            _step(
                "pr_comments_list",
                True,
                http_status=200,
                comment_count=len(comments),
                field_shape=sanitize_keys_only(comments),
                path="/pulls/{requestId}/comments",
            )
        )
    except OneDevError as exc:
        steps.append(_step("pr_comments_list", False, **exc.public_dict()))
        report["status"] = "FAILED"
        return report

    # Linked / fixed issues — optional coverage; failures => PARTIAL not COMPLETED
    linked_coverage = "none"
    try:
        fixed_ids = od.get_fixed_issue_ids(request_id)
        steps.append(
            _step(
                "pr_fixed_issue_ids",
                True,
                http_status=200,
                count=len(fixed_ids),
                path="/pulls/{requestId}/fixed-issue-ids",
            )
        )
        if not fixed_ids:
            linked_coverage = "empty"
        else:
            linked_coverage = "ids_only"
            issue_id = fixed_ids[0]
            issue_ok = True
            try:
                issue = od.get_issue(issue_id)
                steps.append(
                    _step(
                        "issue_get",
                        True,
                        http_status=200,
                        field_shape=sanitize_keys_only(issue),
                        path="/issues/{issueId}",
                    )
                )
            except OneDevError as exc:
                issue_ok = False
                steps.append(_step("issue_get", False, **exc.public_dict()))
            try:
                links = od.get_issue_links(issue_id)
                steps.append(
                    _step(
                        "issue_links",
                        True,
                        http_status=200,
                        count=len(links),
                        field_shape=sanitize_keys_only(links),
                        path="/issues/{issueId}/links",
                    )
                )
            except OneDevError as exc:
                issue_ok = False
                steps.append(_step("issue_links", False, **exc.public_dict()))
            try:
                issue_pulls = od.get_issue_pull_requests(issue_id)
                steps.append(
                    _step(
                        "issue_pulls",
                        True,
                        http_status=200,
                        count=len(issue_pulls),
                        field_shape=sanitize_keys_only(issue_pulls),
                        path="/issues/{issueId}/pulls",
                    )
                )
            except OneDevError as exc:
                issue_ok = False
                steps.append(_step("issue_pulls", False, **exc.public_dict()))
            linked_coverage = "full" if issue_ok else "partial"
    except OneDevError as exc:
        steps.append(_step("pr_fixed_issue_ids", False, **exc.public_dict()))
        linked_coverage = "failed"
    report["linked_issue_coverage"] = linked_coverage

    # Optional publish (create + update) — fail if readback mismatches
    if targets.write_comment:
        try:
            comment_id = od.create_pull_request_comment(
                request_id, targets.comment_marker
            )
            steps.append(
                _step(
                    "pr_comment_create",
                    True,
                    http_status=200,
                    comment_id_type="int",
                    path="/pull-request-comments",
                )
            )
            updated_marker = targets.comment_marker + " [updated]"
            od.update_pull_request_comment(comment_id, updated_marker)
            steps.append(
                _step(
                    "pr_comment_update",
                    True,
                    http_status=200,
                    path="/pull-request-comments/{commentId}",
                )
            )
            fetched = od.get_pull_request_comment(comment_id)
            content_matches = fetched.get("content") == updated_marker
            steps.append(
                _step(
                    "pr_comment_get_after_update",
                    content_matches,
                    http_status=200,
                    content_matches_marker=content_matches,
                    field_shape=sanitize_keys_only(fetched),
                    path="/pull-request-comments/{commentId}",
                )
            )
            if not content_matches:
                report["status"] = "FAILED"
                return report
        except OneDevError as exc:
            steps.append(_step("pr_comment_write", False, **exc.public_dict()))
            report["status"] = "FAILED"
            return report

    core = {
        "version_endpoints",
        "project_id",
        "project_get",
        "pr_resolve",
        "pr_get",
        "pr_updates",
        "pr_comments_list",
    }
    core_failed = [
        s for s in steps if s.get("step") in core and not s.get("ok")
    ]
    write_failed = targets.write_comment and any(
        str(s.get("step", "")).startswith("pr_comment") and not s.get("ok")
        for s in steps
    )
    if core_failed or write_failed:
        report["status"] = "FAILED"
    elif linked_coverage in {"failed", "partial"}:
        report["status"] = "PARTIAL"
        report["contract_status"] = (
            "PROBED_PARTIAL — linked-issue coverage incomplete; "
            "still not a public verified contract"
        )
    else:
        report["status"] = "COMPLETED"
        report["contract_status"] = (
            "PROBED_LOCALLY — still not a public verified contract; "
            "sanitize before any public paste"
        )

    report["event_trigger_investigation"] = {
        "native_comment_command_listener": "not_in_rest_surface",
        "project_webhooks": (
            "Configured via project settings webHooks. "
            "Comment-command triggers need a trusted receiver; "
            "architecture forbids a new listener unless explicitly approved."
        ),
        "feasibility_16_5_8": "unverified_pending_internal_probe",
    }
    return report


def write_report(report: Mapping[str, Any], path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(report, indent=2, sort_keys=True) + "\n", encoding="utf-8"
    )


def format_console_summary(report: Mapping[str, Any]) -> str:
    lines = [
        f"onedev-probe status={report.get('status')}",
        f"contract_status={report.get('contract_status')}",
        f"server_version_obtained={report.get('server_version_obtained')}",
        f"linked_issue_coverage={report.get('linked_issue_coverage')}",
    ]
    for step in report.get("steps", []):
        if not isinstance(step, Mapping):
            continue
        flag = "ok" if step.get("ok") else "FAIL"
        extra = ""
        if not step.get("ok") and step.get("http_status") is not None:
            extra = f" http={step.get('http_status')} stage={step.get('stage')}"
        lines.append(f"  [{flag}] {step.get('step')}{extra}")
    identity = report.get("commit_identity_present")
    if isinstance(identity, Mapping):
        lines.append("commit_identity_present=" + json.dumps(dict(identity)))
    return "\n".join(lines) + "\n"
