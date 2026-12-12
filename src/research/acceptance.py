from __future__ import annotations

"""根据研究证据和验证结果评估结论及交付等级。"""

import re
from dataclasses import dataclass, field

from src.research.classification import is_applied_assertion, is_design_disclosure
from src.research.dependency_graph import DependencyGraph
from src.research.schemas import (
    Assurance,
    Claim,
    ClaimStatus,
    ClaimType,
    Coverage,
    EvidenceGrade,
    ObligationStatus,
    ProofObligation,
    ResearchSnapshot,
    StudyDesign,
    SupportKind,
    ValidationStatus,
    VerificationRecord,
)


_EXPERIMENT_RESULT_ASSERTION = re.compile(
    r"(?:实验|实测|试验|仿真)(?:结果|数据).{0,8}(?:表明|显示|证实|发现|证明|支持)"
    r"|(?:本研究|本文|我们).{0,12}(?:实测|实验|试验|仿真).{0,8}(?:得到|获得|发现|显示|表明)"
)


def _asserts_experiment_result(text: str) -> bool:
    # A disclaimer cannot join a later clause to manufacture an assertion.
    for clause in re.split(r"[。！？!?；;，,\n]|然而|但是|不过|反而|(?<!不)但", text):
        for match in _EXPERIMENT_RESULT_ASSERTION.finditer(clause):
            prefix = clause[:match.start()]
            statement = match.group()
            if re.search(r"(?:若|如果|假如|假设|倘若|一旦)[^，,]*$", prefix):
                continue
            if re.search(r"(?:并非|不是|不属于|不能声称|尚未|未曾|并未|没有|尚无|未获得|未取得)[^，,]*$", prefix):
                continue
            if re.search(r"(?:本文|本研究|我们).{0,5}(?:尚未|未曾|没有|并未).{0,5}(?:实验|实测|试验|仿真)", statement):
                continue
            return True
    return False


def _symbol_text(text: str) -> str:
    # Only normalize subscript braces, not all punctuation (which joins words).
    return re.sub(r"_\{([^{}]+)\}", r"_\1", text)


@dataclass
class GateResult:
    passed: bool
    reasons: list[str] = field(default_factory=list)
    unresolved: list[str] = field(default_factory=list)

    def render(self) -> str:
        status = "通过" if self.passed else "未通过"
        lines = [f"门槛{status}"]
        for r in self.reasons:
            lines.append(f"- {r}")
        for u in self.unresolved:
            lines.append(f"- 未决: {u}")
        return "\n".join(lines)


def gate_excerpt(text: str, limit: int = 80) -> str:
    """Keep status messages compact; the complete statement stays in the referenced object."""
    text = " ".join(text.split())
    return text if len(text) <= limit else text[:limit - 1] + "…"


def _judgement_gap_hint(bound: list, reviewed: list, targets: int) -> str:
    """Say why the semantic judgement count is zero instead of only reporting it."""
    if not bound:
        return (f"（已登记 {targets} 条待判读命题，但没有材料绑定到这些版本: "
                "本轮证据任务未把材料交给判读，或判读目标为空）")
    if not reviewed:
        return "（材料已绑定到命题版本，但未产生模型判读: 判读预算被跳过或模型不可用）"
    return ""


def evidence_support_gap(claim: Claim, materials: list, *, label: str) -> str:
    """Describe evidence for this exact assertion, independent of other claims or theorem proofs."""
    from src.research.evidence import judged_support, quote_is_locatable

    bound = [row for row in materials if (row.claim_id, row.claim_version) == (claim.id, claim.version)]
    reviewed = [row for row in bound if row.reviewer in {"llm", "human"}]
    if any(row.content_supports for row in reviewed):
        return ""
    quoted = sum(quote_is_locatable(row, row.support_evidence) for row in reviewed)
    partial = sum(judged_support(row) for row in reviewed)
    historic = [row for row in materials if row.claim_id == claim.id and row.claim_version < claim.version
                and row.reviewer in {"llm", "human"}]
    if historic and not reviewed:
        versions = "、".join(f"v{version}" for version in sorted({row.claim_version for row in historic}))
        hint = f"（旧版本 {versions} 有 {len(historic)} 条语义判读，当前版本尚待逐段复判）"
    else:
        hint = _judgement_gap_hint(bound, reviewed, 1)
    return (f"{label} {claim.id} v{claim.version} 的整条支持为 0 条。"
            f"全库记录 {len(materials)}，绑定当前版本 {len(bound)}，语义判读 {len(reviewed)}，"
            f"判读引文可定位 {quoted}，局部支持 {partial}。"
            + hint)


def theory_validity_gate(
    claims: list[Claim],
    obligations: list[ProofObligation],
    verifications: list[VerificationRecord],
    edges: list[tuple[str, str]],
    snapshot: ResearchSnapshot | None = None,
) -> GateResult:
    reasons: list[str] = []
    unresolved: list[str] = []
    current_claim_versions = {claim.id: claim.version for claim in claims}
    if not claims:
        unresolved.append("没有已登记命题可供核验")
    if snapshot is not None and snapshot.evidence:
        for claim in claims:
            if is_applied_assertion(claim) and claim.status not in (ClaimStatus.supported, ClaimStatus.refuted):
                gap = evidence_support_gap(claim, snapshot.evidence, label="未定应用命题")
                if gap:
                    unresolved.append(gap)
    obligations = [obligation for obligation in obligations
                   if current_claim_versions.get(obligation.claim_id,
                                                  obligation.claim_version)
                   == obligation.claim_version]
    verifications = [record for record in verifications
                     if current_claim_versions.get(record.claim_id,
                                                    record.claim_version)
                     == record.claim_version]

    graph = DependencyGraph()
    for src, dst in edges:
        try:
            graph.add_edge(src, dst)
        except Exception:  # noqa: BLE001
            reasons.append(f"存在循环/非法依赖: {src} -> {dst}")
    cycle = graph.find_cycle()
    if cycle:
        reasons.append("存在循环证明: " + " -> ".join(cycle))

    # 只检查本次快照实际引用的记录
    if snapshot is not None and snapshot.verification_index:
        referenced: set[str] = set()
        for ids in snapshot.verification_index.values():
            referenced.update(ids)
        in_scope = [v for v in verifications if v.id in referenced]
    else:
        in_scope = verifications

    for obligation in obligations:
        if obligation.required and obligation.status == ObligationStatus.open:
            unresolved.append(f"未关闭义务 {obligation.id}: {gate_excerpt(obligation.statement)}")
        if (obligation.status == ObligationStatus.refuted
                and not obligation.counterexample
                and obligation.validation_status != ValidationStatus.counterexample_found):
            reasons.append(
                f"义务 {obligation.id} 被标记为被否决, 但没有满足前提的反例或可审查反证"
            )
        if obligation.validation_status in (ValidationStatus.timeout,
                                            ValidationStatus.unavailable,
                                            ValidationStatus.execution_error):
            unresolved.append(
                f"义务 {obligation.id} 因运行/能力问题未决 ({obligation.validation_status.value})"
            )

    for claim in claims:
        from src.verification.definitions import is_notation_definition
        if is_design_disclosure(claim):
            continue  # Keep proposed status; open obligations above still block.
        if is_notation_definition(claim) and claim.status not in (ClaimStatus.supported, ClaimStatus.refuted):
            continue  # A notation disclosure is not a verified scientific conclusion.
        if checked_definition(claim, in_scope):
            # A declared notation is not a theorem awaiting proof. Its encoding
            # certificate never upgrades scientific status to supported.
            continue
        if claim.status in (ClaimStatus.proposed, ClaimStatus.in_progress):
            unresolved.append(f"结论未定 {claim.id}: {gate_excerpt(claim.statement)}")
            continue
        if claim.status == ClaimStatus.blocked:
            unresolved.append(f"结论受阻 {claim.id}: {gate_excerpt(claim.statement)}")
            continue
        if claim.status not in (ClaimStatus.supported, ClaimStatus.refuted):
            continue

        own = [v for v in in_scope if v.claim_id == claim.id and not v.stale]
        if not own:
            reasons.append(f"结论 {claim.id} 缺少有效验证记录")
        for record in own:
            if not _aligned(record, claim):
                reasons.append(f"结论 {claim.id} 的验证编码与原命题不一致 (陈述被偷换)")
            if record.validation_status == ValidationStatus.counterexample_found \
                    and claim.status == ClaimStatus.supported:
                reasons.append(f"结论 {claim.id} 存在反例记录却被标记为 supported")
        if claim.assurance == Assurance.unverified:
            reasons.append(f"结论 {claim.id} 已定但验证等级为 unverified")
        if claim.verification_scope is None:
            reasons.append(f"结论 {claim.id} 未标注验证覆盖范围")
        if claim.status == ClaimStatus.supported:
            required = [o for o in obligations if o.claim_id == claim.id and o.required]
            not_closed = [o for o in required if o.status != ObligationStatus.closed]
            if not_closed:
                reasons.append(
                    f"结论 {claim.id} 被标记为 supported, 但仍有 {len(not_closed)} 条必要义务未关闭"
                )
            if required and claim.coverage != Coverage.target:
                reasons.append(f"结论 {claim.id} 的全部义务已关闭但覆盖范围仍为 {claim.coverage.value}")
            if claim.support_kind == SupportKind.none:
                reasons.append(f"结论 {claim.id} 未声明支持方式 (support_kind)")
            # 以原文/非形式化论证支持的强结论, 必须有可定位引文;
            # 工具核验类结论 (符号/求解/形式化/数值/统计) 另有验证输入作依据。
            if claim.support_kind in (SupportKind.textual_support,
                                      SupportKind.informal_argument):
                linked_ids = {lk.source_ref.id for lk in (snapshot.evidence_links
                                                          if snapshot is not None else [])
                              if lk.claim_ref.id == claim.id}
                quotes = [e for e in (snapshot.evidence if snapshot is not None else [])
                          if (e.claim_id == claim.id or e.id in linked_ids)
                          and e.support_evidence and (e.location or e.page)]
                if not quotes:
                    reasons.append(
                        f"结论 {claim.id} 以 {claim.support_kind.value} 支持, 但缺少可定位引文 "
                        f"(需要原文引文 + 页/节)")
            # 具名定理的机器可复核应用: 必须留下定理陈述与参数输入 (证书), 不允许
            # 用"引用了一条定理"当作无条件成立。
            if claim.support_kind == SupportKind.theorem_application:
                with_certificate = [
                    r for r in own
                    if (r.premises or r.checked_formula)
                    and (r.arguments or {}).get("design_report", {}).get("evidence")]
                if not with_certificate:
                    reasons.append(
                        f"结论 {claim.id} 以 {claim.support_kind.value} 支持, "
                        "但验证记录缺少可复核的定理陈述与参数证书")
        # 条件性结论必须写明适用域, 不得当无条件结论
        if claim.status == ClaimStatus.refuted and claim.coverage != Coverage.target:
            reasons.append(f"否定性结论 {claim.id} 未覆盖完整目标条件")
        if claim.verification_closure and snapshot is not None:
            stale_deps = _stale_closure(claim, snapshot)
            if stale_deps:
                reasons.append(
                    f"结论 {claim.id} 的验证依赖已换代, 需重验: {', '.join(stale_deps)}"
                )

    for claim in claims:
        if claim.claim_type == ClaimType.causal and claim.status == ClaimStatus.supported:
            estimate = claim.effect_estimate or {}
            if estimate.get("ci_low") is None or estimate.get("ci_high") is None:
                reasons.append(f"因果结论 {claim.id} 缺少不确定性区间 (CI)")
            if claim.study.design == StudyDesign.none:
                reasons.append(f"因果结论 {claim.id} 未声明研究设计")
            from src.research.classification import uses_population_scope
            if uses_population_scope(claim):
                if not (claim.scope_population and claim.scope_region and claim.scope_period):
                    reasons.append(f"因果结论 {claim.id} 未限定人群/地区/时期")
            elif not claim.scope_conditions.strip():
                reasons.append(f"因果结论 {claim.id} 未限定研究对象、环境与适用条件")
            if not claim.study.confounders and not claim.study.confounder_handling:
                reasons.append(f"因果结论 {claim.id} 未声明混淆处理")
            if claim.evidence_grade == EvidenceGrade.unsupported:
                reasons.append(f"因果结论 {claim.id} 缺少带可信度分级的证据")
            # 识别假设 / 设计可行性 / 测量与缺失 / 误差结构必须各自成立,
            # 且不得用占位或合成数据产出"现实因果结论"。
            if not claim.study.identification_assumptions:
                reasons.append(f"因果结论 {claim.id} 未列出识别假设 (设计声明不等于识别成立)")
            if not claim.study.design_feasibility.strip():
                reasons.append(f"因果结论 {claim.id} 未说明设计在现有数据上的可行性")
            if not claim.study.measurement_notes.strip():
                reasons.append(f"因果结论 {claim.id} 未说明测量方案")
            if not claim.study.missing_data_handling.strip():
                reasons.append(f"因果结论 {claim.id} 未说明缺失数据机制与处理")
            if not claim.study.error_structure.strip():
                reasons.append(f"因果结论 {claim.id} 未说明误差结构 (区间估计可靠性未知)")
            if claim.study.data_source_kind in ("placeholder", "synthetic"):
                reasons.append(
                    f"因果结论 {claim.id} 使用 {claim.study.data_source_kind} 数据, "
                    "只能作为方法演示, 不得作为现实因果结论"
                )
        if (claim.claim_type == ClaimType.normative
                and claim.status in (ClaimStatus.supported, ClaimStatus.refuted)):
            reasons.append(f"规范判断 {claim.id} 不得标记为真/假, 应记录为价值选择")

    # 只对本次快照实际引用且已 stale 的记录报错
    referenced_ids = set()
    if snapshot is not None:
        for ids in snapshot.verification_index.values():
            referenced_ids.update(ids)
    stale = [v for v in in_scope if v.stale and v.id in referenced_ids]
    if stale:
        reasons.append(f"存在 {len(stale)} 条被本次交付引用的过期验证记录, 需重算")

    passed = not reasons and not unresolved
    return GateResult(passed=passed, reasons=reasons, unresolved=unresolved)


def _stale_closure(claim: Claim, snapshot: ResearchSnapshot) -> list[str]:
    """检查结论的验证依赖闭包是否已换代 (假设/模型版本变化)。"""
    stale: list[str] = []
    current: dict[str, int] = {}
    for assumption in snapshot.assumptions:
        current[assumption.id] = assumption.version
    for model in snapshot.models:
        current[model.id] = model.version
    for obj_id, version in (claim.verification_closure or {}).items():
        if obj_id == claim.id:
            continue
        latest = current.get(obj_id)
        if latest is not None and latest != version:
            stale.append(f"{obj_id} v{version}→v{latest}")
    return stale


def _normalize_expr(text: str) -> str:
    return "".join(str(text or "").split()).replace("**", "^")


def checked_definition(claim: Claim, records: list[VerificationRecord]) -> bool:
    from src.verification.definitions import is_definition_assignment
    if claim.statement_role != "definition" or claim.formal_spec or not is_definition_assignment(claim):
        return False
    return any(record.claim_id == claim.id and record.claim_version == claim.version
               and not record.stale and record.status == "passed" and record.scope.value == "step"
               and record.tool == "sympy" and ":=" in record.certificate
               and record.arguments.get("lhs") == claim.lhs and record.arguments.get("rhs") == claim.rhs
               and record.arguments.get("variables") == claim.variables
               and record.arguments.get("assumptions", {}) == claim.variable_domains
               for record in records)


def _aligned(record: VerificationRecord, claim: Claim) -> bool:
    """核对验证请求编码的变量域/关系/表达式与原命题是否一致 (防止陈述被偷换)。"""
    if record.scope.value != 'target' or record.usable is False or record.claim_version != claim.version:
        return False
    args = record.arguments or {}
    if claim.formal_spec:
        from src.research.theorist import _domain_premises
        spec = claim.formal_spec
        expected = spec.premises + [f"{v} {op} 0" for v, op in _domain_premises(claim.variable_domains)]
        if (args.get("premises") != expected or args.get("conclusion") != spec.conclusion
                or args.get("variables") != spec.variables):
            return False
    # 设计/计数类命题: 判定输入 (v,k,λ,b,r) 必须与命题记录的一致, 否则"换一组
    # 参数再引用旧证书"就能伪造结论 (陈述偷换)。**先于**空参数短路检查。
    if claim.design_v is not None or claim.design_k is not None:
        for key, expected in (("design_v", claim.design_v), ("design_k", claim.design_k),
                              ("design_lambda", claim.design_lambda),
                              ("design_b", claim.design_b), ("design_r", claim.design_r)):
            if key not in args:
                return False
            recorded = args.get(key)
            if (recorded is None) != (expected is None):
                return False
            if recorded is not None and int(recorded) != int(expected):
                return False
        verdict = args.get("design_verdict")
        if claim.design_verdict and verdict and str(verdict) != claim.design_verdict:
            return False
    if not args:
        return True
    if "relation" in args and args["relation"] and args["relation"] != claim.relation.value:
        return False
    if "lhs" in args and args["lhs"] and _normalize_expr(args["lhs"]) != _normalize_expr(claim.lhs):
        return False
    if "rhs" in args and args["rhs"] and _normalize_expr(args["rhs"]) != _normalize_expr(claim.rhs):
        return False
    if args.get("expr") and claim.expr and _normalize_expr(args["expr"]) != _normalize_expr(claim.expr):
        return False
    if args.get("wrt") and claim.wrt and args["wrt"] != claim.wrt:
        return False
    if args.get("direction") and claim.direction and args["direction"] != claim.direction:
        return False
    if not claim.formal_spec and args.get("variables") and claim.variables and list(args["variables"]) != list(claim.variables):
        return False
    # 域/量词一致性
    assumptions = args.get("assumptions") or {}
    if assumptions and claim.variable_domains:
        for var, domain in claim.variable_domains.items():
            got = assumptions.get(var)
            if got is not None and str(got).lower() != str(domain).lower():
                return False
    return True


def _pending_disclosure_problems(claim_id: str, version: int, blocks: list | None) -> list[str]:
    from src.publication.claims import asserts_completed_proof, discloses_pending_claim

    problems = []
    found = False
    for block in blocks or []:
        row = block.model_dump(mode='json') if hasattr(block, 'model_dump') else block
        refs = [ref for kind, ref in zip(row.get('ref_kinds') or [], row.get('refs') or [])
                if kind == 'claim' and ref.get('id') == claim_id]
        if not refs:
            continue
        found = True
        block_id = row.get('block_id') or '未登记位置'
        text = str(row.get('text') or '')
        if any(ref.get('version', 1) != version for ref in refs):
            problems.append(f"{block_id} 引用的命题版本不符")
        if not row.get('needs_check'):
            problems.append(f"{block_id} 缺少待核查标记")
        if not discloses_pending_claim(text + "\n" + str(row.get("pending_disclosure") or "")):
            problems.append(f"{block_id} 未匹配到命题的逐段待核验标识，需复核措辞及命题引用")
        if asserts_completed_proof(text) or _asserts_experiment_result(text):
            problems.append(f"{block_id} 未经核准的结论被写入正文（声称完成证明或得到实测结果）")
        for clause in re.split(r'[。！？；\n]', text):
            for match in re.finditer(r'(?:已|已经)(?:证明|证实|核验)|定理成立', clause):
                if not re.search(r'不(?:能|得|可)?|并非|未', clause[max(0, match.start()-10):match.start()]):
                    problems.append(f"{block_id} 未经核准的结论被写入正文（声称已证实）")
    return list(dict.fromkeys(problems)) if found else ["没有可定位的命题正文块"]


def delivery_gate(manuscript: str, snapshot: ResearchSnapshot,
                  theory_gate: GateResult | None = None, *, blocks: list | None = None) -> GateResult:
    """论文表达门槛 + 研究有效性门槛的联合出口检查。"""
    reasons: list[str] = []
    unresolved: list[str] = []

    if not manuscript or len(manuscript.strip()) < 200:
        reasons.append("研究稿过短或为空")

    mapped = set(snapshot.writing_map.keys())
    if snapshot.claims and not mapped:
        unresolved.append("正文结论映射缺失，无法判断未关闭义务对应的论断是否进入正文")
    for claim in snapshot.claims:
        if claim.status in (ClaimStatus.supported, ClaimStatus.refuted) and claim.id not in mapped:
            reasons.append(f"主要结论 {claim.id} 未映射到正文位置")

    # 未决义务的结论不得作为定理写入正文
    claim_versions = {claim.id: claim.version for claim in snapshot.claims}
    for obligation in snapshot.obligations:
        if claim_versions.get(obligation.claim_id, obligation.claim_version) != obligation.claim_version:
            continue  # History is retained, but only the current version governs delivery.
        if obligation.required and obligation.status in (ObligationStatus.open, ObligationStatus.blocked) \
                and obligation.claim_id in mapped:
            problems = _pending_disclosure_problems(obligation.claim_id, obligation.claim_version, blocks)
            if not problems:
                unresolved.append(f"未关闭义务 {obligation.id} 已作为待核验候选披露，仍不构成已证结论")
            else:
                reasons.append(f"未关闭义务 {obligation.id} 对应 {obligation.claim_id} v{obligation.claim_version}，"
                               + "；".join(problems))

    # 正文不得把"证明计划"当作"已完成证明"陈述
    if snapshot.attempts:
        complete = {(a.target_claim_id, a.target_version) for a in snapshot.attempts
                    if a.status == "complete"}
        proof_claims = [c for c in snapshot.claims
                        if c.claim_type.value in ("definitional", "descriptive")
                        and c.status == ClaimStatus.supported]
        missing_attempts = [c.id for c in proof_claims
                            if (c.id, c.version) not in complete]
        if missing_attempts:
            unresolved.append(
                "已定结论缺少对应版本的完整证明尝试记录: "
                + ", ".join(missing_attempts[:5])
                + "；正文引用证明时须标明为非形式化论证"
            )

    # 结论的条件必须出现在正文中 (不得删去条件后仍声称交付)
    for claim in snapshot.claims:
        if claim.status != ClaimStatus.supported:
            continue
        # Real is a solver sort, not an empirical applicability condition.
        # Keep actual restrictions (positive, nonzero, integer, etc.) visible.
        restricted_domains = {v: d for v, d in claim.variable_domains.items()
                              if d.strip().lower() not in {'real', 'reals', 'r'}}
        if restricted_domains:
            missing = [f"{v}∈{d}" for v, d in restricted_domains.items()
                       if not re.search(r"(?<![A-Za-z0-9_])" + re.escape(_symbol_text(v))
                                        + r"(?![A-Za-z0-9_])", _symbol_text(manuscript))]
            if missing and len(missing) == len(restricted_domains):
                reasons.append(f"结论 {claim.id} 的适用条件未出现在正文中: {', '.join(missing)}")

    # 实验建议不得出现"已执行"结果
    for spec in snapshot.experiment_specs or []:
        status = str(spec.get("execution_status", "proposed"))
        if status in ("proposed", "spec_validated") \
                and _asserts_experiment_result(manuscript):
            reasons.append(
                f"实验规格 {spec.get('id')} 尚未执行 ({status}), 正文不得出现实验结果"
            )

    # 没有命题就不是论文: 空快照 + 有正文骨架最容易伪装成"完整交付"
    #。
    if not snapshot.claims:
        unresolved.append("没有任何已确定结论 (快照里没有命题), 只能作为研究备忘录导出")
    elif not any(c.status == ClaimStatus.supported for c in snapshot.claims) \
            and not any(c.status == ClaimStatus.refuted for c in snapshot.claims):
        unresolved.append(f"已登记 {len(snapshot.claims)} 条命题，没有任何已确定结论，只能作为研究备忘录导出")

    if theory_gate is not None and not theory_gate.passed:
        unresolved.append("研究有效性门槛未通过, 只能作为研究备忘录/条件性报告导出")

    passed = not reasons and not unresolved
    return GateResult(passed=passed, reasons=reasons, unresolved=unresolved)


def publication_gate(manuscript: str, snapshot: ResearchSnapshot,
                     references: list[dict] | None = None,
                     compile_status: str = "",
                     blocks: list | None = None,
                     checklist: dict | None = None,
                     latex_source: str = "") -> GateResult:
    """出版完备门槛: 判断能否称为"完整论文"。"""
    reasons: list[str] = []
    unresolved: list[str] = []
    text = manuscript or ""
    references = list(references or [])
    # 1) 摘要与关键词
    if not re.search(r"(?m)^#{1,3}\s*摘要\s*$", text) \
            and r"\begin{abstract}" not in latex_source:
        reasons.append("缺少摘要")
    if not re.search(r"(?m)^\*\*关键词[：:]\*\*", text) \
            and r"\textbf{关键词：}" not in latex_source:
        reasons.append("缺少关键词")

    # 2) 参考文献章节必须在位 (即便为空, 也要说明检索范围)
    ref_heading = re.search(r"(?im)^#{1,6}[ \t]+(?:\d+(?:\.\d+)*[.、]?[ \t]*)?"
                            r"(?:参考文献|references)[ \t]*\r?$|\\begin\{thebibliography\}", text)
    if not ref_heading:
        reasons.append("缺少参考文献章节")

    # 3) 正文引用与文献表双向一致
    body, bibliography = text, ""
    if ref_heading:
        tail = text[ref_heading.end():]
        next_section = re.search(r"(?m)^#{1,6}[ \t]+|\\end\{thebibliography\}", tail)
        end = next_section.start() if next_section else len(tail)
        body, bibliography = text[:ref_heading.start()] + "\n" + tail[end:], tail[:end]
    cited = _cited_numbers(body)
    entries = _printed_references(bibliography)
    listed = set(entries)
    unlisted = sorted(n for n in cited if n not in listed)
    uncited = sorted(n for n in listed if n not in cited)
    if unlisted:
        reasons.append(f"正文引用了参考文献表中没有的编号: {unlisted}")
    if uncited and references:
        unresolved.append(f"参考文献表中未被正文引用的条目: {uncited}")
    if references and not cited:
        unresolved.append("参考文献表存在，但正文没有文献引用")
    for row in references:
        mismatch = row.get("version_mismatch")
        if mismatch:
            versions = sorted({v for values in mismatch["requested_by_block"].values() for v in values})
            reasons.append(f"参考文献 [{row['index']}] 的正文引用版本 {versions} 与冻结证据不能唯一对应"
                           f"（快照版本 {mismatch['available_versions']}）；须按原文复核引用段落")
    from src.publication.references import citation_eligible, normalize_doi
    registered = {row.get("index", i): row for i, row in enumerate(references, 1)}
    for number, lines in entries.items():
        if len(lines) != 1:
            reasons.append(f"参考文献编号 [{number}] 重复")
        if number not in registered:
            reasons.append(f"参考文献 [{number}] 没有对应的来源记录")
            continue
        expected = normalize_doi(registered[number].get("doi", "")).casefold()
        for entry in lines:
            doi = re.search(r"(?:\bdoi\s*[:：]\s*|https?://(?:dx\.)?doi\.org/)(10\.\d{4,9}/[^\s{}]+)", entry, re.I)
            if doi and expected:
                printed = re.sub(r"\\([_%&#])", r"\1", doi.group(1)).rstrip(".,。").casefold()
                if printed != expected:
                    reasons.append(f"参考文献 [{number}] 的 DOI 与登记来源不一致")
    unlocated = [row for row in references if not str(row.get("locator", "") or "").strip()]
    if unlocated:
        unresolved.append(f"{len(unlocated)} 条参考文献缺少可回到原文的定位")
    untitled = [row for row in references if not str(row.get("title", "") or "").strip()]
    if untitled:
        unresolved.append(f"{len(untitled)} 条来源缺少书目标题")
    ineligible = [row.get("source_id") for row in references if not citation_eligible(row)]
    if ineligible:
        reasons.append(f"参考文献未确认正式出版或缺少必要书目信息: {', '.join(str(i) for i in ineligible[:5])}")

    # 4) 核心结论通过稿件块的结构化引用反查；内部 id 不进入读者正文。
    linked_claims = {
        ref.id for block in (blocks or [])
        for kind, ref in zip(getattr(block, "ref_kinds", []), getattr(block, "refs", []))
        if kind == "claim" and getattr(ref, "id", "")
    }
    unresolved_claim_ids = {claim.id for claim in snapshot.claims
                            if claim.status not in (ClaimStatus.supported, ClaimStatus.refuted)}
    from src.publication.claims import asserts_completed_proof
    for block in blocks or []:
        block_claims = {ref.id for kind, ref in zip(getattr(block, "ref_kinds", []), getattr(block, "refs", []))
                        if kind == "claim"}
        if block_claims & unresolved_claim_ids and asserts_completed_proof(getattr(block, "text", "")):
            reasons.append(f"未定/未核验结论在正文中被写成已完成证明: {', '.join(sorted(block_claims & unresolved_claim_ids))}")
    if not any(record.validation_status == ValidationStatus.verified and not record.stale
               for record in snapshot.verifications) and asserts_completed_proof(text):
        reasons.append("正文/摘要自述已完成证明，但冻结快照没有有效核验记录；需独立核验或改为待审论证")
    for claim in snapshot.claims:
        if claim.status in (ClaimStatus.supported, ClaimStatus.refuted) \
                and ((blocks and claim.id not in linked_claims)
                     or (not blocks and claim.id not in text)):
            reasons.append(f"核心结论 {claim.id} 未通过正文块引用建立追溯关系")

    if not references:
        if snapshot.claims:
            unresolved.append("没有已登记可引用文献；不得将未检索/无命中写成完整论文")

    internal_ids = re.findall(r"\b(?:clm|obl|ver|model|evi|src)-[A-Za-z0-9_-]{5,}\b", text)
    if internal_ids:
        reasons.append(f"读者正文暴露了内部追溯 ID: {', '.join(sorted(set(internal_ids))[:5])}")

    # 文中写出的章节编号必须在稿件标题中存在，避免手写交叉引用悬空。
    missing_sections = missing_section_references(text)
    if missing_sections:
        reasons.append(f"正文引用了不存在的章节: {', '.join(missing_sections)}")

    # 5) 悬空引用与未标注占位符
    if _dangling_refs(text):
        reasons.append(f"存在悬空的 \\ref/\\cite: {', '.join(_dangling_refs(text)[:5])}")
    if latex_source:
        labels = re.findall(r"\\label\{([^}]+)\}", latex_source)
        duplicates = sorted({label for label in labels if labels.count(label) > 1})
        if duplicates:
            reasons.append(f"LaTeX 标签重复定义: {', '.join(duplicates[:5])}")
        if _dangling_refs(latex_source):
            reasons.append("LaTeX 源码包含悬空的 \\ref/\\cite")
    placeholders = _unlabelled_placeholders(text)
    if placeholders:
        reasons.append(f"存在未标注的占位符: {', '.join(placeholders[:5])}")

    # 6) 编译状态: 环境性缺项 (没有 xelatex) 记未决, 不虚升等级
    if compile_status == "ok":
        pass
    elif compile_status == "unavailable":
        unresolved.append("本机没有可用的 LaTeX 引擎: 只交付 .tex, 无法交付 .pdf")
    elif compile_status in ("", "not_attempted") or compile_status.startswith("deferred"):
        unresolved.append("尚未尝试编译 .tex: 无法确认能否交付 .pdf")
    else:
        reasons.append(f"LaTeX 编译失败: {compile_status}")

    passed = not reasons and not unresolved
    return GateResult(passed=passed, reasons=reasons, unresolved=unresolved)


def missing_section_references(text: str) -> list[str]:
    section_ids = set(re.findall(r"^#{1,4}\s*(?:第\s*)?(\d+(?:\.\d+)*)(?![\d.])", text, re.M))
    refs = set(re.findall(r"第\s*(\d+(?:\.\d+)*)(?![\d.])\s*(?:节|小节)", text))
    refs.update(re.findall(r"§\s*(\d+(?:\.\d+)*)(?![\d.])", text))
    return sorted(refs - section_ids)


def _cited_numbers(text: str) -> set[int]:
    """正文里出现的引用编号: `[1]` / `[1,2]` / `\\cite{...}` / `\\upcite{...}`。"""
    # 数学区间、数组下标和示例代码不是文献引用。
    text = re.sub(r"```.*?```|~~~.*?~~~|`[^`\n]*`", "", text or "", flags=re.S)
    text = re.sub(r"\$\$.*?\$\$|(?<!\\)\$[^$]*?(?<!\\)\$|\\\(.*?\\\)|\\\[.*?\\\]",
                  "", text, flags=re.S)
    text = re.sub(r"\\begin\{(equation\*?|align\*?|gather\*?|displaymath|math)\}.*?\\end\{\1\}",
                  "", text, flags=re.S)
    numbers: set[int] = set()
    for match in re.finditer(r"\[(\d+(?:\s*[,\-–]\s*\d+)*)\]", text or ""):
        group = match.group(1)
        prefix = text[max(0, match.start() - 40):match.start()].rstrip()
        # Plain-text intervals have not passed through the LaTeX renderer yet.
        if re.search(r"(?:[∈∉=]|\\(?:in|notin)|区间|取值范围|数值范围|\binterval|\brange)\s*[:：]?\s*$|范围\s*[:：]\s*$", prefix, re.I):
            continue
        values = [int(value) for value in re.findall(r"\d+", group)]
        if not all(value > 0 for value in values):
            continue
        for part in group.split(','):
            bounds = [int(value) for value in re.split(r"[-–]", part)]
            if len(bounds) == 2 and 0 <= bounds[1] - bounds[0] <= 1000:
                numbers.update(range(bounds[0], bounds[1] + 1))
            else:
                numbers.update(bounds)
    for group in re.findall(r"\\(?:up)?cite\{([^}]*)\}", text or ""):
        for key in re.split(r"[,\s]+", group):
            match = re.fullmatch(r"ref(\d+)", key.strip())
            if match and int(match.group(1)) > 0:
                numbers.add(int(match.group(1)))
    return numbers


def _printed_references(text: str) -> dict[int, list[str]]:
    """参考文献表里实际存在的编号 (按 `[n]` 行或 `\\bibitem{refN}` 计)。"""
    markers = list(re.finditer(r"(?m)^[ \t]*(?:\[(\d+)\]|\\bibitem\{ref(\d+)\})", text))
    entries: dict[int, list[str]] = {}
    for i, marker in enumerate(markers):
        end = markers[i + 1].start() if i + 1 < len(markers) else len(text)
        number = int(marker.group(1) or marker.group(2))
        entries.setdefault(number, []).append(text[marker.end():end])
    return entries


def _dangling_refs(text: str) -> list[str]:
    """`\\ref{}`/`\\cite{}` 的目标是否在同文件里定义。"""
    body = text or ""
    labels = set(re.findall(r"\\label\{([^}]*)\}", body))
    bibitems = set(re.findall(r"\\bibitem\{([^}]*)\}", body))
    dangling: list[str] = []
    for target in re.findall(r"\\ref\{([^}]*)\}", body):
        if target and target not in labels:
            dangling.append(f"\\ref{{{target}}}")
    for group in re.findall(r"\\(?:up)?cite\{([^}]*)\}", body):
        for key in re.split(r"[,\s]+", group):
            if key and key not in bibitems:
                dangling.append(f"\\cite{{{key}}}")
    return dangling


# 允许的占位符: 必须带"待补"标注, 否则视为未标注占位符
_PLACEHOLDER_ALLOWED = ("待作者补充", "待补", "占位", "TODO(作者)")
_PLACEHOLDER_PAT = re.compile(r"(XXXX|xxx+|待填写|\{作者\}|作者姓名|单位名称)")


def _unlabelled_placeholders(text: str) -> list[str]:
    found: list[str] = []
    for match in _PLACEHOLDER_PAT.finditer(text or ""):
        window = (text or "")[max(0, match.start() - 12): match.end() + 12]
        if any(mark in window for mark in _PLACEHOLDER_ALLOWED):
            continue
        found.append(match.group(0))
    return found


def publication_complete(publication: GateResult) -> bool:
    """出版完备判定: 没有缺项理由 且 没有未决项。"""
    return bool(publication.passed and not publication.unresolved)


def classify_deliverable(theory_gate: GateResult, delivery: GateResult,
                         publication: GateResult | None = None) -> str:
    """四级交付。"""
    if theory_gate.passed and delivery.passed:
        if publication is None or publication_complete(publication):
            return "完整论文"
        return "论文草稿"
    if any(c and "没有任何已确定结论" in c for c in delivery.unresolved):
        return "研究备忘录"
    if any(g for g in theory_gate.reasons) or delivery.reasons:
        return "条件性研究报告"
    return "研究备忘录"
