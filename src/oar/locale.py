"""Trusted review language selection and built-in Markdown catalogs (#36).

Locales are operator-controlled (config ``review.language`` or
``oar review --language``). PR content never selects a language.

Default is bilingual ``zh-TW-en`` (Traditional Chinese + English). Also
supported: ``zh-CN-en``, and monolingual ``en`` / ``zh-CN`` / ``zh-TW``.
Canonical JSON schema keys/enums, paths, SHAs, evidence structure and
the publication marker stay English/unchanged. Bilingual modes put
Chinese first and English immediately after in the same summary and
finding string fields (one finding per issue; no translation call).
"""

from typing import Dict, Mapping, Optional, Tuple

DEFAULT_LANGUAGE = "zh-TW-en"
SUPPORTED_LANGUAGES = (
    "zh-TW-en",
    "zh-CN-en",
    "en",
    "zh-CN",
    "zh-TW",
)
SUPPORTED_LANGUAGE_SET = frozenset(SUPPORTED_LANGUAGES)
BILINGUAL_LANGUAGES = frozenset({"zh-TW-en", "zh-CN-en"})

# Trusted locale instructions appended to the reviewer system prompt
# (never PR-controlled). Empty for ``en`` so explicit English stays
# byte-identical to the base system prompt.
_LOCALE_INSTRUCTIONS = {
    "zh-TW-en": (
        "Write the JSON summary and each finding message and evidence as "
        "paired bilingual text in the same string fields: Traditional "
        "Chinese (zh-TW) first, then a single newline, then the English "
        "text immediately after. Do not emit two findings, locations, "
        "IDs, or severities for one issue; do not add a translation "
        "request or second pass. Keep every JSON key, severity enum "
        "value (critical|major|minor|info), coverage enum value, path, "
        "line, and identifier exactly as specified in English. Bilingual "
        "output uses more completion tokens than English-only."
    ),
    "zh-CN-en": (
        "Write the JSON summary and each finding message and evidence as "
        "paired bilingual text in the same string fields: Simplified "
        "Chinese (zh-CN) first, then a single newline, then the English "
        "text immediately after. Do not emit two findings, locations, "
        "IDs, or severities for one issue; do not add a translation "
        "request or second pass. Keep every JSON key, severity enum "
        "value (critical|major|minor|info), coverage enum value, path, "
        "line, and identifier exactly as specified in English. Bilingual "
        "output uses more completion tokens than English-only."
    ),
    "zh-CN": (
        "Write the JSON summary and each finding message and evidence in "
        "Simplified Chinese (zh-CN). Keep every JSON key, severity enum "
        "value (critical|major|minor|info), coverage enum value, path, "
        "line, and identifier exactly as specified in English."
    ),
    "zh-TW": (
        "Write the JSON summary and each finding message and evidence in "
        "Traditional Chinese (zh-TW). Keep every JSON key, severity enum "
        "value (critical|major|minor|info), coverage enum value, path, "
        "line, and identifier exactly as specified in English."
    ),
}


class LanguageError(ValueError):
    """Invalid review language. Messages never carry secrets."""


def normalize_language(value: object) -> str:
    """Return a supported language tag or raise :class:`LanguageError`.

    Exact tags only. Rejects blank, wrong case, underscores, and unknown
    values before any network call.
    """
    if not isinstance(value, str):
        raise LanguageError(
            "review language must be one of: {0}".format(
                ", ".join(SUPPORTED_LANGUAGES)
            )
        )
    text = value.strip()
    if text not in SUPPORTED_LANGUAGE_SET:
        raise LanguageError(
            "unsupported review language {0!r}; supported: {1}".format(
                value if isinstance(value, str) else type(value).__name__,
                ", ".join(SUPPORTED_LANGUAGES),
            )
        )
    return text


def resolve_language(
    config_language,  # type: object
    *,
    explicit=None,  # type: Optional[str]
):
    # type: (...) -> str
    """CLI explicit > config > ``zh-TW-en``. Invalid values fail closed."""
    if explicit is not None:
        return normalize_language(explicit)
    if config_language is None or config_language == "":
        return DEFAULT_LANGUAGE
    return normalize_language(config_language)


def is_bilingual(language: str) -> bool:
    return normalize_language(language) in BILINGUAL_LANGUAGES


def locale_instruction(language: str) -> str:
    """Trusted locale instruction appended for non-English locales.

    Empty for ``en`` so explicit English prompts stay byte-identical.
    """
    lang = normalize_language(language)
    return _LOCALE_INSTRUCTIONS.get(lang, "")


def system_prompt_for(base_system_prompt: str, language: str = DEFAULT_LANGUAGE) -> str:
    """Compose the exact system prompt measured and sent for ``language``."""
    lang = normalize_language(language)
    extra = locale_instruction(lang)
    if not extra:
        return base_system_prompt
    return base_system_prompt + " " + extra


def _pair(zh: str, en: str) -> str:
    return "{0} / {1}".format(zh, en)


def _pair_block(zh: str, en: str) -> str:
    return "{0}\n{1}".format(zh, en)


# Built-in Markdown catalogs (headings, advisory notice, verdict/severity).
# Attribution field names, truncation/ops footer and markers stay English.
# Bilingual catalogs are understandable in both languages; technical IDs
# stay canonical.
_MARKDOWN = {
    "en": {
        "heading_current": "## Advisory AI review",
        "heading_not_current": "## Advisory AI review (NOT CURRENT)",
        "not_current_body": (
            "**This result is not current** (status: {status}). It must not "
            "be read as a verdict on the current source/target. "
            "Re-run the review for a current result."
        ),
        "advisory_notice": (
            "Advisory only: this comment is not a formal approval, does "
            "not approve or merge anything, and does not replace human "
            "review. A human decides whether to merge."
        ),
        "verdict_current": "**Advisory verdict:** {label}",
        "verdict_not_current": (
            "**Verdict at review time (not current):** {label}"
        ),
        "summary_heading": "### Summary",
        "findings_heading": "### Findings ({count})",
        "no_summary": "(no summary recorded)",
        "no_findings": "No findings were reported for the reviewed diff.",
        "findings_none": "none",
        "verdicts": {
            "NO_FINDINGS": "No findings",
            "CHANGES_SUGGESTED": "Changes suggested",
            "CHANGES_REQUIRED": "Changes required",
            "UNDETERMINED": "Undetermined",
        },
        "severities": {
            "info": "info",
            "suggestion": "suggestion",
            "warning": "warning",
            "required": "required",
        },
    },
    "zh-CN": {
        "heading_current": "## AI 咨询评审",
        "heading_not_current": "## AI 咨询评审（非当前结果）",
        "not_current_body": (
            "**此结果不是当前结果**（状态：{status}）。不得将其视为对当前 "
            "source/target 的结论。请重新运行评审以获取当前结果。"
        ),
        "advisory_notice": (
            "仅供参考：本评论不是正式批准，不会批准或合并任何内容，"
            "也不能替代人工评审。是否合并由人工决定。"
        ),
        "verdict_current": "**咨询结论：** {label}",
        "verdict_not_current": "**评审时结论（非当前）：** {label}",
        "summary_heading": "### 摘要",
        "findings_heading": "### 发现项（{count}）",
        "no_summary": "（未记录摘要）",
        "no_findings": "针对所审阅的差异未报告发现项。",
        "findings_none": "无",
        "verdicts": {
            "NO_FINDINGS": "无发现问题",
            "CHANGES_SUGGESTED": "建议修改",
            "CHANGES_REQUIRED": "需要修改",
            "UNDETERMINED": "未确定",
        },
        "severities": {
            "info": "信息",
            "suggestion": "建议",
            "warning": "警告",
            "required": "必须",
        },
    },
    "zh-TW": {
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
        "summary_heading": "### 摘要",
        "findings_heading": "### 發現項（{count}）",
        "no_summary": "（未記錄摘要）",
        "no_findings": "針對所審閱的差異未報告發現項。",
        "findings_none": "無",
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
    },
}  # type: Dict[str, Dict[str, object]]


def _strip_md_heading(text: str, level: int) -> str:
    prefix = "#" * level + " "
    if text.startswith(prefix):
        return text[len(prefix) :]
    return text


def _bilingual_catalog(zh_key: str) -> Dict[str, object]:
    """Merge Chinese + English catalogs for bilingual Markdown chrome."""
    zh = _MARKDOWN[zh_key]
    en = _MARKDOWN["en"]
    return {
        "heading_current": "## {0}".format(
            _pair(
                _strip_md_heading(str(zh["heading_current"]), 2),
                _strip_md_heading(str(en["heading_current"]), 2),
            )
        ),
        "heading_not_current": "## {0}".format(
            _pair(
                _strip_md_heading(str(zh["heading_not_current"]), 2),
                _strip_md_heading(str(en["heading_not_current"]), 2),
            )
        ),
        "not_current_body": _pair_block(
            str(zh["not_current_body"]), str(en["not_current_body"])
        ),
        "advisory_notice": _pair_block(
            str(zh["advisory_notice"]), str(en["advisory_notice"])
        ),
        "verdict_current": _pair_block(
            str(zh["verdict_current"]), str(en["verdict_current"])
        ),
        "verdict_not_current": _pair_block(
            str(zh["verdict_not_current"]), str(en["verdict_not_current"])
        ),
        "summary_heading": "### {0}".format(
            _pair(
                _strip_md_heading(str(zh["summary_heading"]), 3),
                _strip_md_heading(str(en["summary_heading"]), 3),
            )
        ),
        # Single {count} placeholder — Chinese label / English label (N).
        "findings_heading": "### {0} / Findings ({{count}})".format(
            "發現項" if zh_key == "zh-TW" else "发现项"
        ),
        "no_summary": _pair(str(zh["no_summary"]), str(en["no_summary"])),
        "no_findings": _pair_block(str(zh["no_findings"]), str(en["no_findings"])),
        "findings_none": _pair(str(zh["findings_none"]), str(en["findings_none"])),
        "verdicts": {
            key: _pair(str(zh["verdicts"][key]), str(en["verdicts"][key]))  # type: ignore[index]
            for key in (
                "NO_FINDINGS",
                "CHANGES_SUGGESTED",
                "CHANGES_REQUIRED",
                "UNDETERMINED",
            )
        },
        "severities": {
            key: _pair(str(zh["severities"][key]), str(en["severities"][key]))  # type: ignore[index]
            for key in ("info", "suggestion", "warning", "required")
        },
    }


_MARKDOWN["zh-TW-en"] = _bilingual_catalog("zh-TW")
_MARKDOWN["zh-CN-en"] = _bilingual_catalog("zh-CN")


def markdown_catalog(language: str = DEFAULT_LANGUAGE) -> Mapping[str, object]:
    """Return the built-in Markdown string catalog for ``language``."""
    lang = normalize_language(language)
    return _MARKDOWN[lang]


def verdict_label(verdict: object, language: str = DEFAULT_LANGUAGE) -> str:
    catalog = markdown_catalog(language)
    labels = catalog["verdicts"]  # type: ignore[assignment]
    key = getattr(verdict, "value", None)
    if not isinstance(key, str):
        key = "UNDETERMINED"
    return labels.get(key, labels["UNDETERMINED"])  # type: ignore[union-attr]


def severity_label(severity_value: str, language: str = DEFAULT_LANGUAGE) -> str:
    catalog = markdown_catalog(language)
    labels = catalog["severities"]  # type: ignore[assignment]
    if not isinstance(severity_value, str):
        return "unknown"
    return labels.get(severity_value, severity_value)  # type: ignore[union-attr]


__all__ = [
    "BILINGUAL_LANGUAGES",
    "DEFAULT_LANGUAGE",
    "SUPPORTED_LANGUAGES",
    "SUPPORTED_LANGUAGE_SET",
    "LanguageError",
    "is_bilingual",
    "locale_instruction",
    "markdown_catalog",
    "normalize_language",
    "resolve_language",
    "severity_label",
    "system_prompt_for",
    "verdict_label",
]
