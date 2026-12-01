"""Bind a candidate batch's explicit aliases before publishing dependencies."""
from __future__ import annotations

from collections import Counter
import re

from src.research.schemas import stable_id

_CLAIM_REF = re.compile(r"(?<![A-Za-z0-9_-])clm-[A-Za-z0-9_-]+")
_TEXT_FIELDS = ("statement", "reasoning", "mechanism_links", "premises", "evidence_requirements")


def bind_candidate_references(candidates, known, *, project_id="", problem_id=""):
    """Map only declared aliases; unknown claim references remain visible errors."""
    counts = Counter(str(row.get("id")) for row in candidates if row.get("id"))
    ids, aliases = [], {}
    for row in candidates:
        statement = str(row.get("statement") or "").strip()
        existing = known.get(str(row.get("id") or "")) or next(
            (old for old in known.values() if str(old.get("statement") or "").strip() == statement), None)
        identity = str(existing["id"]) if existing else stable_id("clm", {
            "project": project_id, "problem": problem_id, "statement": statement})
        ids.append(identity)
        if row.get("id") and counts[str(row["id"])] == 1:
            aliases[str(row["id"])] = identity
    known_ids = set(known) | set(ids)

    def replace(value):
        if isinstance(value, list):
            return [replace(v) for v in value]
        if not isinstance(value, str):
            return value
        for alias, identity in sorted(aliases.items(), key=lambda pair: -len(pair[0])):
            value = re.sub(r"(?<![A-Za-z0-9_-])" + re.escape(alias) + r"(?![A-Za-z0-9_-])", identity, value)
        return value

    out = []
    for raw, identity in zip(candidates, ids):
        row = dict(raw)
        for field in _TEXT_FIELDS:
            if field in row:
                row[field] = replace(row[field])
        dependencies = [aliases.get(str(dep), str(dep)) for dep in row.get("dependencies") or []]
        text = " ".join(str(row.get(field) or "") for field in _TEXT_FIELDS)
        dependencies.extend(ref for ref in _CLAIM_REF.findall(text) if ref != identity)
        row["dependencies"] = list(dict.fromkeys(dependencies))
        unknown = sorted(set(row["dependencies"]) - known_ids)
        problem = ""
        if raw.get("id") and counts[str(raw["id"])] > 1:
            problem = f"候选别名 {raw['id']} 在同批重复，不能确定引用对象"
        elif identity in dependencies:
            problem = "候选以自身为依赖，不能用自我引用证明结论"
        elif unknown:
            problem = "引用了未登记的命题依赖: " + ", ".join(unknown)
        row.update(id=identity, _binding_id=identity, _binding_error=problem)
        out.append(row)
    return out
