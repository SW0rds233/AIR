"""Quarantine unreadable source passages without inventing a repaired quotation."""
from __future__ import annotations

import hashlib
import re


def text_quality_issues(text: str) -> list[str]:
    text = str(text or "")
    issues = []
    if any((ord(c) < 32 and c not in "\t\n\r") or 127 <= ord(c) < 160 for c in text):
        issues.append("原文含非文本控制字符，编码或提取结果不可直接引用")
    if text.count("\ufffd") >= 2 and text.count("\ufffd") / max(1, len(text)) >= .01:
        issues.append("原文含重复解码替代字符，须重新获取原文")
    if len(re.findall(r"[ÃÂâäåæçèéïð][\u0080-\u00bf]", text)) >= 3:
        issues.append("原文疑似发生 UTF-8 错误解码，须核对来源编码")
    return issues


def source_text_issues(source: dict) -> list[str]:
    issues = [issue for key in ("excerpt", "support_evidence")
              for issue in text_quality_issues(source.get(key) or "")]
    if source.get("content_quality") == "unreadable":
        issues.extend(source.get("content_quality_notes") or ["原文已标记不可读，尚待重新读取"])
    return list(dict.fromkeys(issues))


def quarantine_source_text(source: dict) -> dict:
    row = dict(source)
    issues = source_text_issues(row)
    if not issues:
        row["content_quality"] = "readable" if row.get("excerpt") else "unknown"
        return row
    original = str(row.get("excerpt") or row.get("support_evidence") or "")
    row.update(content_quality="unreadable", content_quality_notes=issues,
               unreadable_text_hash=row.get("unreadable_text_hash") or hashlib.sha256(original.encode("utf-8")).hexdigest(),
               excerpt="", support_evidence="", content_level="metadata", support="insufficient",
               support_reason="原文不可读，须重新读取；书目身份不构成内容支持")
    if "relation" in row:
        row["relation"] = "insufficient"
    return row
