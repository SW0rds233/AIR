"""Build a read-only case for writing from the verdicts of one research snapshot.

Only the commit service decides claim status. This view checks that the same
certificates and their prerequisites are still usable. It does not certify
novelty, replace final delivery checks or turn a partial reading into a proof.
"""
from __future__ import annotations

import re
from collections import defaultdict

from src.research.acceptance import evidence_support_gap, theory_validity_gate
from src.research.classification import is_applied_assertion, is_design_disclosure
from src.research.evidence import independent_supporters
from src.research.schemas import Claim, ResearchSnapshot
from src.verification.definitions import is_notation_definition


def _formula(claim: Claim) -> str:
    if claim.formal_spec:
        return claim.formal_spec.conclusion
    if claim.lhs and claim.rhs:
        return f"{claim.lhs} {claim.relation.value} {claim.rhs}"
    return ""


def _restatement(formula: str, premises: list[str]) -> bool:
    """Exclude a copied premise or a reflexive relation, not a new equality."""
    def normalized(text):
        return re.sub(r"\s+", "", text).replace("**", "^")

    target = normalized(formula)
    if not target:
        return False
    if target in {normalized(p) for p in premises}:
        return True
    sides = re.split(r"==|>=|<=", target)
    return target == "True" or (len(sides) == 2 and sides[0] == sides[1])


def assess_contributions(snapshot: ResearchSnapshot) -> dict:
    """Return inspectable results and per-claim gaps without mutating the snapshot."""
    claims = {c.id: c for c in snapshot.claims}
    assumptions = {a.id: a for a in snapshot.assumptions}
    models = {m.id: m for m in snapshot.models}
    versions = {row.id: row.version for row in (*snapshot.claims, *snapshot.models, *snapshot.assumptions)}
    parents = {c.id: list(dict.fromkeys(c.dependencies)) for c in snapshot.claims}
    for source, target in snapshot.dependency_edges:
        if target in parents and source not in parents[target]:
            parents[target].append(source)
    by_claim = defaultdict(list)
    for record in snapshot.verifications:
        if snapshot.verification_index and record.id not in snapshot.verification_index.get(record.claim_id, []):
            continue
        by_claim[record.claim_id, record.claim_version].append(record)
    obligations = defaultdict(list)
    for duty in snapshot.obligations:
        obligations[duty.claim_id, duty.claim_version].append(duty)
    sources = defaultdict(list)
    for source in snapshot.evidence:
        sources[source.claim_id, source.claim_version].append(source)

    results, gaps = [], []
    dependencies_checked = {}
    visiting = set()

    def inspect(claim):
        if claim.id in dependencies_checked:
            return dependencies_checked[claim.id]
        if claim.id in visiting:
            return False
        visiting.add(claim.id)
        key = (claim.id, claim.version)
        header = dict(claim_id=claim.id, claim_version=claim.version,
                      question_ids=list(claim.question_ids), statement=claim.statement)
        records = by_claim[key]
        duties = obligations[key]
        reasons = []
        spec = claim.formal_spec
        premises = [*claim.premises, *(spec.premises if spec else [])]
        formula = _formula(claim)
        if claim.statement_role == "definition" or is_notation_definition(claim) or is_design_disclosure(claim):
            reasons.append("定义、记号或设计说明本身不能作为研究结论")
        elif claim.status == "supported" and _restatement(formula, premises):
            reasons.append("目标仅复述前提或与自身比较，需另给可检验的推论")
        else:
            # Use the publication gate on this claim's obligations. A separate
            # open hypothesis can remain a limitation without invalidating it.
            gate = theory_validity_gate([claim], duties, records, [], snapshot=snapshot)
            reasons.extend([*gate.reasons, *gate.unresolved])
        if claim.status not in {"supported", "refuted"} and not reasons:
            reasons.append("命题尚无已核验结论")

        for dependency in parents[claim.id]:
            parent = claims.get(dependency)
            if parent is None:
                reasons.append(f"缺少依赖命题 {dependency}")
            elif dependency in visiting:
                reasons.append(f"命题之间存在循环依赖 {dependency}")
            elif not inspect(parent) or parent.status != "supported":
                reasons.append(f"前提 {dependency} v{parent.version} 尚未成立")
        for aid in claim.assumption_ids:
            assumption = assumptions.get(aid)
            if not assumption or not assumption.accepted:
                reasons.append(f"假设 {aid} 缺失或未接受")
            else:
                premises.append(assumption.statement)
        model = models.get(claim.model_ref.id) if claim.model_ref else None
        if claim.model_ref and (not model or not model.selected or model.version != claim.model_ref.version
                                or (model.claim_id and versions.get(model.claim_id) != (model.claim_version or 1))):
            reasons.append("引用的模型未选定、缺失或与当前命题版本不一致")

        supporters = []
        verified = []
        if claim.status in {"supported", "refuted"}:
            refuted = claim.status == "refuted"
            if claim.verification_scope != "target" or claim.coverage != "target":
                reasons.append("核验仅覆盖局部步骤")
            for record in records:
                if record.stale or record.usable is False or record.scope != "target":
                    continue
                if refuted:
                    if record.validation_status != "counterexample_found" or not record.counterexample:
                        continue
                elif record.validation_status != "verified" or record.status not in {"passed", ""}:
                    continue
                if not (record.certificate or record.output_digest or record.raw_output or record.counterexample):
                    continue
                verified.append(record)
                for identity in [*parents[claim.id], *claim.assumption_ids]:
                    if identity not in record.verification_closure and identity not in claim.verification_closure:
                        reasons.append(f"证书未绑定依赖版本 {identity}，需重新核验")
                for identity, version in record.verification_closure.items():
                    if identity != snapshot.problem_id and versions.get(identity) != version:
                        reasons.append(f"证书引用的 {identity} v{version} 缺失或已更新")
            if not verified:
                reasons.append("缺少可回代的反例记录" if refuted else "缺少有效的目标核验证书")
            if not refuted:
                required = {d.id for d in duties if d.required}
                linked = {r.obligation_ref.id for r in verified if r.obligation_ref}
                if required - linked:
                    reasons.append("必要义务缺少当前版本的核验证书")
                supporters = independent_supporters(sources[key])
                measured = bool(claim.effect_estimate and claim.study.data_source_kind not in {"placeholder", "synthetic"}
                                and any(r.support_kind == "statistical_estimate" for r in verified))
                if (is_applied_assertion(claim) or claim.support_kind in {"textual_support", "informal_argument"}) \
                        and not measured and not supporters:
                    reasons.append(evidence_support_gap(claim, sources[key], label="应用命题")
                                   or "缺少可识别来源的完整支持证据")
                if spec and not any(r.arguments.get("conclusion") == spec.conclusion for r in verified):
                    reasons.append("缺少与本条件命题对应的推导证书")

        visiting.remove(claim.id)
        dependencies_checked[claim.id] = not reasons
        if reasons:
            gaps.append({**header, "reasons": list(dict.fromkeys(reasons))})
        else:
            domains = spec.variables if spec else {}
            scope = [claim.scope_population, claim.scope_region, claim.scope_period,
                     claim.scope_conditions, claim.study.scenario_parameters,
                     model.applicability if model else ""]
            scope.extend(f"{name} ∈ {domain}" for name, domain in {**domains, **claim.variable_domains}.items())
            results.append({**header, "status": claim.status.value, "support_kind": claim.support_kind.value,
                            "scope": "；".join(filter(None, scope)), "premises": list(dict.fromkeys(premises)),
                            "dependencies": parents[claim.id], "verification_ids": [r.id for r in verified],
                            "evidence_ids": [s.id for s in supporters], "checked_formula": formula,
                            "counterexample": dict(verified[0].counterexample) if claim.status == "refuted" else {},
                            # Author-supplied interpretation for independent review, never a certificate.
                            "argument": claim.model_dump(mode="json", include={"argument"})["argument"]})
        return not reasons

    for claim in snapshot.claims:
        inspect(claim)
    if not claims:
        gaps.append({"claim_id": "", "claim_version": 0, "statement": "", "question_ids": [],
                     "reasons": ["尚未登记可核验的命题"]})
    return {"ready": bool(results), "results": results, "gaps": gaps}
