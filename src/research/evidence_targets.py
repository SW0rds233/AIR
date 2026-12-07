"""Target-level evidence progress shared by retrieval and argument projection.

Reading a source, supporting one mechanism, and supporting a whole claim are
different events. This module keeps those identities without adjudicating truth.
"""
from __future__ import annotations

import hashlib
import json

from src.research.mechanisms import evidence_targets
from src.research.schemas import EvidenceLink, ObjectRef, stable_id


def material_fingerprint(row: dict) -> str:
    material = {"source_id": row.get("source_id") or row.get("id"),
                "excerpt": row.get("excerpt") or "",
                "location": row.get("locator") or row.get("location") or "",
                "content_level": row.get("content_level") or ""}
    return hashlib.sha256(json.dumps(material, ensure_ascii=False, sort_keys=True).encode("utf-8")).hexdigest()


def target_coverage(claim, rows: list[dict]) -> dict:
    """Report explicitly judged targets; never infer whole-chain support."""
    items = []
    current = [row for row in rows if row.get("claim_id") == claim.id
               and row.get("claim_version", 1) == claim.version and row.get("reviewer") in {"llm", "human"}]
    for scope, statements in evidence_targets(claim).items():
        for statement in statements:
            field = "supported_link" if scope == "mechanism_link" else "supported_target"
            matched = [row for row in current if row.get("support_scope", "claim") == scope
                       and row.get(field) == statement and row.get("support_evidence")
                       and (row.get("locator") or row.get("location"))]
            relations = {row.get("relation") or row.get("support") for row in matched}
            support = bool(relations & {"supports", "partially_supports"})
            contradict = "contradicts" in relations
            status = "conflicting" if support and contradict else "supported" if support else "contradicted" if contradict else "missing"
            items.append({"target_key": stable_id("target", claim.id, claim.version, scope, statement),
                          "scope": scope, "statement": statement, "status": status,
                          "scope_relations": sorted({row["scope_relation"] for row in matched if row.get("scope_relation")}),
                          "source_ids": list(dict.fromkeys(row.get("source_id") or row.get("id") for row in matched))})
    return {"total": len(items), "supported": sum(row["status"] == "supported" for row in items),
            "directly_supported": sum(row["status"] == "supported" and "supports" in row["scope_relations"] for row in items),
            "partially_supported": sum(row["status"] == "supported" and "supports" not in row["scope_relations"]
                                       and "partially_supports" in row["scope_relations"] for row in items),
            "contradicted": sum(row["status"] in {"contradicted", "conflicting"} for row in items),
            "missing": sum(row["status"] == "missing" for row in items), "items": items}


def evidence_link(claim_id: str, claim_version: int, row: dict, *, reviewer: str) -> EvidenceLink | None:
    """Create an exact, repeatable relation only for a genuinely bound judgement."""
    if row.get("claim_id") != claim_id or row.get("claim_version", 1) != claim_version:
        return None
    source_id = str(row.get("source_id") or row.get("id") or "")
    if not source_id:
        return None
    scope = row.get("support_scope") or "claim"
    relation = row.get("relation") or row.get("support") or "insufficient"
    conditions = row.get("condition_notes") or []
    if isinstance(conditions, str):
        conditions = [conditions] if conditions else []
    target = str((row.get("supported_link") if scope == "mechanism_link" else row.get("supported_target")) or "")
    if relation in {"supports", "partially_supports", "contradicts"}:
        if (row.get("reviewer") not in {"llm", "human"} or not row.get("support_evidence")
                or not (row.get("locator") or row.get("location"))
                or (scope != "claim" and (not target or not conditions))):
            relation = "insufficient"
    fingerprint = row.get("source_material_fingerprint") or material_fingerprint(row)
    requested = str(row.get("assessment_target") or "")
    return EvidenceLink(
        id=stable_id("lnk", claim_id, claim_version, source_id, scope, target, fingerprint,
                     *([requested] if requested and requested != target else [])),
        claim_ref=ObjectRef(id=claim_id, version=claim_version),
        source_ref=ObjectRef(id=source_id, version=int(row.get("version") or 1)),
        relation=relation, support_scope=scope,
        assessment_target=requested,
        scope_relation=row.get("scope_relation") if relation != "insufficient" and scope != "claim" else None,
        supported_link=str(row.get("supported_link") or ""),
        supported_target=str(row.get("supported_target") or ""),
        scope_conditions=conditions, source_material_fingerprint=fingerprint,
        excerpt=str(row.get("support_evidence") or row.get("excerpt") or "")[:300],
        locator=str(row.get("locator") or row.get("location") or ""),
        condition_match=scope == "claim" and relation == "supports",
        condition_notes=str(row.get("support_reason") or row.get("note") or ""),
        review_status="unchecked" if relation == "insufficient" else "verified", reviewer=reviewer)
