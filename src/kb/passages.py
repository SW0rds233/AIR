"""Rank passages inside an identified source; never infer a support relation."""
import re
import unicodedata

from src.kb.store import _tokenize


def passage_terms(query: str) -> set[str]:
    stop = {"the", "of", "in", "and", "on", "from", "to", "for", "with", "an", "as", "by"}
    return {term for line in query.splitlines() for term in _tokenize(unicodedata.normalize("NFKC", line))
            if term not in stop}


def abstract_offset(abstract: str, terms: set[str], width: int = 600) -> int:
    """Select a literal abstract window so a long introduction cannot hide the matched result."""
    if len(abstract) <= width or not terms:
        return 0
    starts = range(0, len(abstract), width // 2)
    return max(starts, key=lambda start: passage_rank(abstract[start:start + width], terms))


def passage_rank(text: str, terms: set[str], locator: str = "") -> tuple[int, int]:
    """Prefer actual prose to metadata and reference lists, then count distinct query terms."""
    if not text.strip():
        return (0, 0)
    normalized = unicodedata.normalize("NFKC", text).casefold()
    if (re.search(r"(?:参考文献|bibliography|\breferences\b)", locator or "", re.I)
            or len(re.findall(r"(?:\.{4,}|…{2,}|·{4,})\s*\d+", text)) >= 2
            or len(re.findall(r"(?m)^\s*\[\d+\]\s*\S", text)) >= 2
            or len(re.findall(r"\((?:19|20)\d{2}[a-z]?\)\.", normalized)) >= 2
            or (len(text) < 220 and re.search(
                r"\.\s+[A-Z][\w-]*(?:\s+[A-Z][\w-]*\.)+\s+\d{1,4}\s*[,;]\s*$", text))
            or (len(text.strip()) < 90 and re.search(
                r"(?m)^\s*(?:https?://)?(?:[\w-]+\.)+[a-z]{2,}/?\s*$", normalized))):
        return (-1, 0)
    return (1, sum(len(term) for term in terms if term in normalized))
