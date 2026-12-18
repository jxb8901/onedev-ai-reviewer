"""Fixed Traditional Chinese + English bilingual review text (#36).

Every review uses one trusted bilingual system instruction and one
built-in bilingual Markdown catalog. There is no language configuration,
CLI flag, locale selection, monolingual mode, or Simplified Chinese mode.
Canonical JSON schema keys/enums, paths, SHAs, evidence structure and
the publication marker stay English/unchanged. Summary and finding
string fields carry Traditional Chinese first, then English, in one
LLM request (one finding per issue; no translation call).
"""

from typing import Dict, Mapping

# Trusted; never PR-controlled. Always appended to the reviewer system prompt.
BILINGUAL_LOCALE_INSTRUCTION = (
    "Write the JSON summary and each finding message and evidence as "
    "paired bilingual text in the same string fields: Traditional "
    "Chinese (zh-TW) first, then a single newline, then the English "
    "text immediately after. Do not emit two findings, locations, "
    "IDs, or severities for one issue; do not add a translation "
    "request or second pass. Keep every JSON key, severity enum "
    "value (critical|major|minor|info), coverage enum value, path, "
    "line, and identifier exactly as specified in English. Bilingual "
    "output uses more completion tokens than English-only."
)


def locale_instruction() -> str:
    """Fixed trusted bilingual locale instruction."""
    return BILINGUAL_LOCALE_INSTRUCTION


def system_prompt_for(base_system_prompt: str) -> str:
    """Exact system prompt measured and sent (base + fixed instruction)."""
    return base_system_prompt + " " + BILINGUAL_LOCALE_INSTRUCTION


def _pair(zh: str, en: str) -> str:
    return "{0} / {1}".format(zh, en)


def _pair_block(zh: str, en: str) -> str:
    return "{0}\n{1}".format(zh, en)


# Built-in bilingual Markdown chrome (Traditional Chinese + English).
# Attribution field names, truncation/ops footer and markers stay English.
_MARKDOWN = {
    "heading_current": "## AI 諮詢評審 / Advisory AI review",
    "heading_not_current": (
        "## AI 諮詢評審（非目前結果） / Advisory AI review (NOT CURRENT)"
    ),
    "not_current_body": _pair_block(
        "**此結果不是目前結果**（狀態：{status}）。不得將其視為對目前 "
        "source/target 的結論。請重新執行評審以取得目前結果。",
        "**This result is not current** (status: {status}). It must not "
        "be read as a verdict on the current source/target. "
        "Re-run the review for a current result.",
    ),
    "advisory_notice": _pair_block(
        "僅供參考：本評論不是正式核准，不會核准或合併任何內容，"
        "也不能取代人工評審。是否合併由人工決定。",
        "Advisory only: this comment is not a formal approval, does "
        "not approve or merge anything, and does not replace human "
        "review. A human decides whether to merge.",
    ),
    "verdict_current": _pair_block(
        "**諮詢結論：** {label}",
        "**Advisory verdict:** {label}",
    ),
    "verdict_not_current": _pair_block(
        "**評審時結論（非目前）：** {label}",
        "**Verdict at review time (not current):** {label}",
    ),
    "summary_heading": "### 摘要 / Summary",
    "findings_heading": "### 發現項 / Findings ({count})",
    "no_summary": "（未記錄摘要） / (no summary recorded)",
    "no_findings": _pair_block(
        "針對所審閱的差異未報告發現項。",
        "No findings were reported for the reviewed diff.",
    ),
    "findings_none": "無 / none",
    "evidence_label": "證據 / Evidence",
    "unknown_severity": "未知 / unknown",
    "unknown_path": "未知路徑 / unknown path",
    "not_recorded": "未記錄 / not recorded",
    "coverage_complete": "完整 / complete",
    "coverage_incomplete": "不完整 / incomplete",
    "field_truncated_marker": "[已截斷 / truncated]",
    "section_summary": "摘要 / Summary",
    "section_usage": "用量 / Usage",
    "section_knowledge": "知識庫 / Knowledge",
    "section_knowledge_digest": "知識庫摘要 / Knowledge digest",
    "section_error_stage": "錯誤階段 / Error stage",
    "truncation_showing_findings": (
        "顯示 {shown} / {total} 項發現 / showing {shown} of {total} findings"
    ),
    "truncation_sections_omitted": (
        "省略章節 / sections omitted: {names}"
    ),
    "truncation_note": (
        "[已截斷 / Truncated: {bits}；為符合 {max_chars} 字元上限而省略完整"
        "章節或發現項。上方必要出處與冪等標記仍完整。"
        " / whole sections/findings omitted to fit {max_chars} chars. "
        "Mandatory attribution and the idempotency marker above are "
        "complete.]"
    ),
    "verdicts": {
        "NO_FINDINGS": "無發現問題 / No findings",
        "CHANGES_SUGGESTED": "建議修改 / Changes suggested",
        "CHANGES_REQUIRED": "需要修改 / Changes required",
        "UNDETERMINED": "未確定 / Undetermined",
    },
    "severities": {
        "info": "資訊 / info",
        "suggestion": "建議 / suggestion",
        "warning": "警告 / warning",
        "required": "必須 / required",
    },
}  # type: Dict[str, object]


def markdown_catalog() -> Mapping[str, object]:
    """Fixed bilingual Markdown string catalog."""
    return _MARKDOWN


def verdict_label(verdict: object) -> str:
    labels = _MARKDOWN["verdicts"]  # type: ignore[assignment]
    key = getattr(verdict, "value", None)
    if not isinstance(key, str):
        key = "UNDETERMINED"
    return labels.get(key, labels["UNDETERMINED"])  # type: ignore[union-attr]


def severity_label(severity_value: str) -> str:
    labels = _MARKDOWN["severities"]  # type: ignore[assignment]
    if not isinstance(severity_value, str):
        return "unknown"
    return labels.get(severity_value, severity_value)  # type: ignore[union-attr]


__all__ = [
    "BILINGUAL_LOCALE_INSTRUCTION",
    "locale_instruction",
    "markdown_catalog",
    "severity_label",
    "system_prompt_for",
    "verdict_label",
]
