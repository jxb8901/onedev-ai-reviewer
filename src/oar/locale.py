"""Fixed Traditional Chinese review text (#57).

Every review uses one trusted Chinese system instruction and one
built-in Traditional Chinese Markdown catalog for findings. There is
no language configuration, CLI flag, locale selection, or other
language. Knowledge suggestion headings and labels (#49) are also
Traditional Chinese. Canonical JSON schema keys/enums, paths, SHAs, evidence
structure and the publication marker stay English/unchanged. Summary
and finding string fields are Traditional Chinese in one LLM request
(one finding per issue; no translation call). Reviewer-authored
evidence explanations are Traditional Chinese. Original code,
identifiers, literal source excerpts and model names stay as supplied.
"""

from typing import Dict, Mapping

# Trusted; never PR-controlled. Always appended to the reviewer system prompt.
CHINESE_LOCALE_INSTRUCTION = (
    "Write the JSON summary and each finding message in Traditional "
    "Chinese (zh-TW). Each finding message must state the problem and, "
    "when a reliable correction can be inferred, a concise actionable "
    "recommendation, using this shape in the same message string: "
    "問題：… then a blank line then 建議：…. If no reliable fix can "
    "be inferred, say so honestly in Traditional Chinese and do not "
    "invent a change. Evidence must be verbatim contiguous whole "
    "lines copied exactly from the supplied diff (#76); explanation "
    "belongs in the message, never paraphrased into evidence. "
    "coverage_limitations are Traditional Chinese; the coverage "
    "and coverage_reason enum values stay English (#75). "
    "Keep original code snippets, "
    "identifiers, paths and literal source excerpts unchanged; do not "
    "translate code or rewrite identifiers. Do not add English "
    "translations of reviewer prose, duplicated English headings, a "
    "second language pass, or a translation request. Keep every JSON "
    "key, severity enum value (critical|major|minor|info), coverage "
    "enum value, path, line, and identifier exactly as specified in "
    "English."
)

# Compatibility alias for the previous bilingual instruction name.
BILINGUAL_LOCALE_INSTRUCTION = CHINESE_LOCALE_INSTRUCTION


def locale_instruction() -> str:
    """Fixed trusted Traditional Chinese locale instruction."""
    return CHINESE_LOCALE_INSTRUCTION


def system_prompt_for(base_system_prompt: str) -> str:
    """Exact system prompt measured and sent (base + fixed instruction)."""
    return base_system_prompt + " " + CHINESE_LOCALE_INSTRUCTION


# Built-in Traditional Chinese Markdown chrome.
# Attribution field names in diagnostics, truncation/ops footer tokens
# that stay machine-readable, and the publication marker stay English.
_MARKDOWN = {
    "heading_current": "## AI 諮詢評審",
    "heading_not_current": "## AI 諮詢評審（非目前結果）",
    "not_current_body": (
        "**此結果不是目前結果**（狀態：{status}）。不得將其視為對目前 "
        "source/target 的結論。請重新執行評審以取得目前結果。"
    ),
    "advisory_notice": (
        "僅供參考：本評論不是正式核准，不會核准或合併任何內容，"
        "也不能取代人工評審。是否合併由人工決定。"
    ),
    "verdict_current": "**諮詢結論：** {label}",
    "verdict_not_current": "**評審時結論（非目前）：** {label}",
    "coverage_line": "**涵蓋範圍：** {label}",
    "metrics_line": (
        "**實際模型：** {model}　**提示 token：** {prompt}　"
        "**完成 token：** {completion}　**合計 token：** {total}　"
        "**評審耗時：** {elapsed}"
    ),
    "elapsed_seconds": "{seconds} 秒",
    "unavailable": "無法取得",
    "summary_heading": "### 摘要",
    "findings_heading": "### 發現項（{count}）",
    "finding_heading": "#### {index}.",
    "finding_id_label": "**發現項識別碼：** {id}",
    "run_id_label": "**評審執行識別碼：** `{id}`",
    "feedback_hint": (
        "人工回饋：`/oar-feedback {run_id} <發現項識別碼> confirmed`"
        "（其他種類及理由要求見回饋協議）。"
    ),
    "severity_label": "**嚴重程度：** {label}",
    "location_label": "**位置：** {location}",
    "location_unlinked": "{location}（無法建立已驗證連結：{reason}）",
    "location_unverified_link": "{link}（來源推導連結，尚未實機驗證）",
    "rule_refs_label": "**規則引用：** {rules}",
    # #88: verified related-source citations support rationale only;
    # they are not the finding location or inline anchor.
    "source_refs_label": "**相關來源證據（已驗證）：** {refs}",
    "recommendation_label": "**問題及建議：**",
    "no_summary": "（未記錄摘要）",
    "no_findings": "針對所審閱的差異未報告發現項。",
    "findings_none": "無",
    "evidence_label": "**證據：**",
    "unknown_severity": "未知",
    "unknown_path": "未知路徑",
    "not_recorded": "未記錄",
    # #75: "complete" is diff coverage only, never a claim of full
    # external-context confidence. Limitation text is never
    # published; only a bounded count indication is shown.
    "coverage_complete": "完整（所提供差異）",
    "coverage_incomplete": "不完整",
    "coverage_limitations_note": (
        "；另有 {count} 項涵蓋限制"
        "（完整上下文信心受限，詳情不公開）"
    ),
    "field_truncated_marker": "[已截斷]",
    "section_summary": "摘要",
    "section_usage": "用量",
    "section_knowledge": "知識庫",
    "section_knowledge_digest": "知識庫摘要",
    "section_error_stage": "錯誤階段",
    "error_stage_line": "**錯誤階段：** {stage}",
    "truncation_showing_findings": "顯示 {shown} / {total} 項發現",
    "truncation_sections_omitted": "省略章節：{names}",
    "truncation_note": (
        "[已截斷：{bits}；為符合 {max_chars} 字元上限而省略完整"
        "章節或發現項。冪等標記仍完整。]"
    ),
    "footer_generated": (
        "本評論由 OneDev AI Reviewer 產生（僅供參考）。"
        "若發布結果不明，請先在既有評論中搜尋下列冪等標記，避免重複發布。"
    ),
    "footer_marker": "冪等標記：{marker}",
    "verdicts": {
        "NO_FINDINGS": "無發現問題",
        "CHANGES_SUGGESTED": "建議修改",
        "CHANGES_REQUIRED": "需要修改",
        "UNDETERMINED": "未確定",
    },
    "severities": {
        "info": "資訊",
        "suggestion": "建議",
        "warning": "警告",
        "required": "必須",
    },
    "suggestions_heading": "### 知識建議（{count}）",
    "suggestions_notice": (
        "僅供參考：以下建議須由人工審閱後自行修改知識庫；"
        "OAR 不會寫入技能或知識。"
    ),
    "suggestion_heading": "**{index}. {id}**",
    "suggestion_action_label": "**動作：** {label}",
    "suggestion_target_label": "**目標：** {target}",
    "suggestion_related_label": "**相關發現：** {findings}",
    "suggestion_rules_label": "**規則引用：** {rules}",
    "suggestion_title_label": "**標題：** {title}",
    "suggestion_content_label": "**建議內容：**",
    "suggestion_rationale_label": "**理由：**",
    "suggestion_none": "（未提出知識建議）",
    "section_suggestions": "知識建議",
    "suggestion_actions": {
        "add": "新增",
        "update": "更新",
        "remove": "移除",
    },
}  # type: Dict[str, object]


def markdown_catalog() -> Mapping[str, object]:
    """Fixed Traditional Chinese Markdown string catalog."""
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
    "CHINESE_LOCALE_INSTRUCTION",
    "locale_instruction",
    "markdown_catalog",
    "severity_label",
    "system_prompt_for",
    "verdict_label",
]
