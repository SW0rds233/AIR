"""Separate the research method from a claim's semantic type."""
from __future__ import annotations

import re
from typing import Any


def _study(claim: Any) -> dict:
    value = claim.get("study", {}) if isinstance(claim, dict) else claim.study
    return value.model_dump(mode="json") if hasattr(value, "model_dump") else dict(value or {})


def has_empirical_context(claim: Any) -> bool:
    study = _study(claim)
    get = claim.get if isinstance(claim, dict) else lambda key: getattr(claim, key, None)
    if get("claim_type") == "predictive" and study.get("predictive_validation"):
        return True
    if study.get("design", "none") not in ("none", "theory", ""):
        return True
    if any(study.get(key) for key in (
        "rows", "data_ref", "data_table", "population", "region", "period",
        "treatment", "outcome", "treatment_col", "outcome_col")):
        return True
    if get("effect_estimate") or study.get("data_source_kind") not in (None, "", "unspecified"):
        return True
    if study.get("design") == "theory" and get("formal_spec") and not uses_population_scope(claim):
        # A parameter's measurement notes may describe what would be needed to
        # apply a conditional theorem. They are not themselves observations.
        return False
    return bool(study.get("measurement_notes"))


def uses_population_scope(claim: Any) -> bool:
    """Population wording requires an explicitly registered population scope."""
    study = _study(claim)
    fields = ("scope_population", "scope_region", "scope_period")
    explicit = (claim.get(key) for key in fields) if isinstance(claim, dict) else (
        getattr(claim, key, "") for key in fields)
    return any(explicit) or any(study.get(key) for key in ("population", "region", "period"))


def is_theoretical_claim(claim: Any) -> bool:
    if is_empirical_mechanism(claim):
        return False
    if has_empirical_context(claim):
        return False
    if _study(claim).get("design") == "theory":
        return True
    kind = claim.get("claim_type", "") if isinstance(claim, dict) else claim.claim_type.value
    strategy = claim.get("strategy", "") if isinstance(claim, dict) else claim.strategy
    # Do not erase an empirical assertion merely because it mentions a matrix.
    return kind in ("definitional", "descriptive") and strategy in ("derivation", "proof")


def is_design_disclosure(claim: Any) -> bool:
    row = claim if isinstance(claim, dict) else claim.model_dump(mode="json")
    statement = str(row.get("statement") or "")
    return (row.get("claim_type") == "scenario" and row.get("status", "proposed") == "proposed"
            and not any(row.get(k) for k in ("formal_spec", "lhs", "rhs", "effect_estimate"))
            and bool(re.search(r"候选设计|候选分组|分层建议|设计提案", statement))
            and bool(re.search(r"尚非已证实|尚未证实|未经验证|待验证|不构成.*因果", statement)))


def is_applied_assertion(claim: Any) -> bool:
    row = claim if isinstance(claim, dict) else claim.model_dump(mode="json")
    return (row.get("statement_role", "assertion") == "assertion"
            and row.get("claim_type") in {"causal", "descriptive", "associational",
                                          "predictive", "scenario", "normative"}
            and not is_design_disclosure(row) and not is_theoretical_claim(row))


def is_empirical_mechanism(claim: Any) -> bool:
    """A prose mechanism needs evidence even if its study is labelled theory."""
    row = claim if isinstance(claim, dict) else claim.model_dump(mode="json")
    study = _study(claim)
    return bool(row.get("claim_type") in {"causal", "descriptive"}
        and row.get("mechanism_links")
        and (row.get("claim_type") == "causal" or row.get("evidence_requirements"))
        and not (row.get("formal_spec") or row.get("lhs") or row.get("rhs") or row.get("expr"))
        and study.get("design", "none") in {"theory", "simulation", "none"}
        and not (study.get("rows") or study.get("data_ref") or study.get("data_table")))


def is_formal_question(text: str) -> bool:
    """Recognise a requested proof from its constraints, not its subject vocabulary.

    An ambiguous existence question remains unclassified.  A declared study
    design or claim strategy is authoritative once a claim has been created;
    this text-only fallback is for the intake stage.
    """
    body = str(text or "")
    intent = re.search(r"是否存在|能否存在|存在性|不存在|证明|推导|构造|等价|"
                       r"does .*exist|existence|prove|proof|construct|equivalen", body, re.I)
    if not intent:
        return False
    proof_action = bool(re.search(r"证明|推导|构造|prove|proof|construct", body, re.I))
    constructed_object = bool(re.search(r"这样的|使得|满足|such an|satisfying", body, re.I))
    tuple_values = re.search(r"\(\s*[A-Za-z]\w*(?:\s*,\s*[A-Za-z]\w*){1,}\s*\)\s*=\s*\(", body)
    symbolic_relation = (proof_action or constructed_object) and re.search(
        r"(?<!\w)[A-Za-z]\w*\s*(?:==|=|<=|>=|≤|≥|<|>)\s*(?:[-+]?\d|[A-Za-z])", body)
    quantified_relation = (proof_action or constructed_object or bool(
        re.search(r"两两|pairwise", body, re.I))) and re.search(
        r"(?:任意|所有|两两|forall|for every|pairwise).{0,45}"
        r"(?:为|等于|满足|=)", body, re.I)
    counted_design = len(re.findall(r"(?<!\d)\d+(?:\.\d+)?(?!\d)", body)) >= 2 and bool(
        re.search(r"每|两两|恰好|至多|至少|各|per|each|pairwise", body, re.I)) and bool(
        re.search(r"这样的|满足|such an|satisfying", body, re.I))
    implicit_constraint = bool(re.search(r"给定|规定|given|specified", body, re.I) and
                               re.search(r"两两|任意|所有|pairwise|for every", body, re.I))
    logical_relation = bool(re.search(r"证明|prove|proof", body, re.I) and
                            re.search(r"等价|当且仅当|equivalen|\biff\b", body, re.I))
    bounded_existence = bool(re.search(r"是否存在|能否存在|does there exist", body, re.I)
                             and _has_numeric_constraint(body))
    explicit_intent = bool(re.search(
        r"形式化|数学对象|抽象对象|formal proof|mathematical object", body, re.I))
    explicit_bounded_proof = explicit_intent and bounded_existence
    return bool(tuple_values or symbolic_relation or quantified_relation or counted_design
                or explicit_bounded_proof
                or implicit_constraint or logical_relation)


def _has_numeric_constraint(body: str) -> bool:
    return bool(re.search(r"\d+\s*(?:阶|个|条|点|vertices?|nodes?)", body, re.I)
                or re.search(r"(?:长度|length)\s*(?:为|是|=|of)?\s*\d+", body, re.I)
                or re.search(r"(?:每|every).{0,35}(?:\d+|one|two|three|一个|两个)", body, re.I))


def possibly_formal_question(text: str) -> bool:
    """Flag a bounded existence question that needs semantic clarification.

    One size or count does not prove that the object is mathematical: a physical
    object can have the same wording.  Callers must ask which interpretation the
    user intends instead of silently assigning a research type.
    """
    body = str(text or "")
    if is_formal_question(body) or not re.search(
        r"是否存在|能否存在|does there exist|is there", body, re.I
    ):
        return False
    return _has_numeric_constraint(body)
