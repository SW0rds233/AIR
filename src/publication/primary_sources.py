"""Conservative identity hints for official primary documents, never proof.

An official hostname identifies a possible issuing source. Publication metadata,
document identity and passage support still need their existing independent checks.
"""
from __future__ import annotations

import re
from urllib.parse import urlsplit

_AUTHORITIES = {"fao.org", "itu.int", "imo.org", "iso.org", "iec.ch", "etsi.org", "3gpp.org", "ietf.org"}
_TYPES = {"policy": "policy", "government-document": "policy", "statistical-release": "statistical-release",
          "dataset": "dataset", "standard": "standard", "report": "report"}


def authoritative_url(value):
    try:
        parts = urlsplit(str(value or ""))
        host = (parts.hostname or "").lower().rstrip(".")
    except ValueError:
        return False
    if parts.scheme not in {"http", "https"} or parts.username or parts.password:
        return False
    return (any(host == suffix or host.endswith("." + suffix) for suffix in ("gov.cn", "gov", "gov.uk"))
            or any(host == domain or host.endswith("." + domain) for domain in _AUTHORITIES))


def primary_source_kind(source):
    if not authoritative_url(source.get("publication_source_url") or source.get("url")):
        return ""
    explicit = str(source.get("publication_type") or source.get("source_type") or source.get("source_kind") or "")
    if explicit in _TYPES:
        return _TYPES[explicit]
    # Types are discovery hints only; title words cannot verify publication.
    title = str(source.get("title") or "")
    if re.search(r"统计公报|统计年鉴|statistical (?:bulletin|yearbook|release)|data\s*set", title, re.I):
        return "statistical-release"
    if re.search(r"\bstandard\b|技术标准|国家标准|行业标准|\b(?:GB|ISO|IEC|ITU)\s*[-/]?\s*\d", title, re.I):
        return "standard"
    if re.search(r"关于.{0,70}(?:通知|意见|办法)|发展规划|实施方案|\bpolicy\b|\bregulation\b", title, re.I):
        return "policy"
    if re.search(r"报告|白皮书|\breport\b|white paper", title, re.I):
        return "report"
    return ""


def verified_primary_document(source):
    """Additional gate for online policy/statistical/dataset references."""
    return (bool(primary_source_kind(source))
            and authoritative_url(source.get("publication_source_url"))
            and source.get("publication_verified_by") in {"official-document", "publisher", "document-frontmatter"}
            and bool(source.get("publisher"))
            and bool(re.fullmatch(r"\d{4}-\d{2}-\d{2}", str(source.get("accessed_date") or ""))))
