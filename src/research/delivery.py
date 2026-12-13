from __future__ import annotations

"""根据研究有效性、论文表达和出版完备性评估交付等级。"""

from collections.abc import Iterable
from dataclasses import dataclass, field
from typing import Any

from src.research.acceptance import (
    GateResult,
    classify_deliverable,
    delivery_gate,
    gate_excerpt,
    publication_gate,
    theory_validity_gate,
)
from src.research.snapshot import snapshot_from_store
from src.research.schemas import ResearchSnapshot

__all__ = ["DeliveryAssessment", "MANUSCRIPT_MIN_CHARS", "assess_delivery",
           "apply_review_gate", "delivery_stop_reason"]


def delivery_stop_reason(stop_reason: str, delivery: dict) -> str:
    """Summarize distinct causes for the status card; full lists remain in the manifest."""
    prefix = "" if stop_reason.startswith("交付门槛未通过") else stop_reason.split(" | 交付门槛未通过", 1)[0]
    if delivery.get("accepted"):
        return prefix
    details = list(dict.fromkeys([*delivery.get("blocking", []), *delivery.get("unresolved", [])]))
    summary = "；".join(gate_excerpt(message, 84) for message in details[:2])
    if len(details) > 2:
        summary += f"（另 {len(details) - 2} 项见交付清单）"
    gate = f"交付门槛未通过 (等级 {delivery.get('level', '')})"
    return " | ".join(part for part in (gate_excerpt(prefix, 140), gate + ("：" + summary if summary else "")) if part)


def apply_review_gate(delivery: dict[str, Any], review: dict[str, Any]) -> dict[str, Any]:
    """Keep the independent review verdict when publication reassesses a delivery."""
    result = dict(delivery)
    review = dict(review)
    from src.publication.review_status import incomplete_coverage, review_state, scope_partial_scores
    latest = scope_partial_scores(review.get("latest_attempt") or {})
    if latest:
        review["latest_attempt"] = latest
    if incomplete_coverage(latest.get("review_coverage") or {}) and (
            latest.get("reviewed_manuscript") and latest["reviewed_manuscript"] == review.get("reviewed_manuscript")):
        # A new partial review can have different evidence for the same draft.
        review.update(latest, decision="unreviewed", semantic_reviewed=False)
    review = scope_partial_scores(review)
    review["state"] = review_state(review)
    coverage = review.get("review_coverage") or {}
    partial_review = incomplete_coverage(coverage) and bool(coverage.get("completed"))
    if review.get("semantic_reviewed") is False or review.get("decision") == "unreviewed":
        review.update(score=None, accepted=False, current=False)
        if result.get('level') in {'研究备忘录','条件性研究报告','论文草稿'}:
            result['level'] += '（审阅未完成）' if partial_review else '（未审阅）'
    result["review"] = dict(review)
    accepted = review.get("accepted", review.get("decision") == "accepted")
    if not accepted or not review.get("current"):
        result["accepted"] = False
        if result.get('level') == '完整论文':
            result['level'] = '完整论文（待复审）' if not review.get('current') else '论文草稿（待修订）'
        reason = ("最后一版未审阅：独立语义审阅未完成或审阅早于最新稿件"
                  if not review.get("current") else "独立审阅尚未达到通过门槛")
        if partial_review:
            reason = f"独立审阅完成 {coverage['completed']}/{coverage.get('total', '?')} 批，全文结论待定"
        result["blocking"] = list(result.get("blocking") or [])
        attempt = latest or review
        if attempt.get("deferred_kind") == "review_account" and (cause := attempt.get("recovery_required")):
            if cause not in result["blocking"]:
                result["blocking"].insert(0, cause)
        if reason not in result["blocking"]:
            result["blocking"].append(reason)
    return result

#: 正文短于这个长度就不算"研究稿"(与 `delivery_gate` 的判据同源)。
MANUSCRIPT_MIN_CHARS = 200


@dataclass
class DeliveryAssessment:
    """一次交付评估的完整结论 (等级 + 两道门槛 + 具体理由)。"""

    level: str = "研究备忘录"
    accepted: bool = False
    #: 研究有效性 / 论文表达 / 出版完备
    theory: GateResult | None = None
    delivery: GateResult | None = None
    publication: GateResult | None = None
    #: 阻塞性理由 (有它就不能称为完整交付)
    blocking: list[str] = field(default_factory=list)
    unresolved: list[str] = field(default_factory=list)
    counts: dict[str, int] = field(default_factory=dict)
    notes: list[str] = field(default_factory=list)
    question_coverage: dict[str, Any] = field(default_factory=dict)
    contribution_assessment: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        from src.research.package import gate_manifest_fields
        return {
            "level": self.level, "accepted": self.accepted,
            "blocking": list(self.blocking), "unresolved": list(self.unresolved),
            "counts": dict(self.counts), "notes": list(self.notes),
            "question_coverage": dict(self.question_coverage),
            "contribution_assessment": dict(self.contribution_assessment),
            "theory_passed": bool(self.theory and self.theory.passed),
            "delivery_passed": bool(self.delivery and self.delivery.passed),
            "publication_passed": bool(self.publication and self.publication.passed),
            **gate_manifest_fields(self.theory, self.delivery, self.publication),
        }

    def describe(self) -> str:
        lines = [f"交付等级: {self.level}"]
        for reason in self.blocking:
            lines.append(f"- 阻塞: {reason}")
        for item in self.unresolved:
            lines.append(f"- 未决: {item}")
        return "\n".join(lines)


def assess_delivery(store: Any, *, project_id: str, problem_id: str, run_id: str,
                    manuscript_md: str = "", references: Iterable[dict[str, Any]] = (),
                    compile_status: str = "", blocks: list[Any] | None = None,
                    latex_source: str = "",
                    checklist: dict[str, Any] | None = None,
                    research_questions: list[dict[str, Any]] | None = None,
                    on_skip=None, snapshot: ResearchSnapshot | None = None) -> DeliveryAssessment:
    """按三道门槛评估当前产出, 返回等级与理由 (不写任何状态)。"""
    if snapshot is None:
        snapshot = snapshot_from_store(store, project_id=project_id, problem_id=problem_id,
                                       run_id=run_id, on_skip=on_skip)
    from src.research.snapshot import latest_manuscript_row
    from src.publication.schemas import Manuscript
    from src.publication.references import cited_reference_rows
    row = latest_manuscript_row(store, problem_id=problem_id, run_id=run_id)
    from src.publication.research_coverage import assess_research_coverage
    from src.research.questions import research_questions_from_brief
    runs = [r for r in store.list_latest("team_run") or [] if r.get("problem_id") == problem_id
            and (not run_id or r.get("run_id") == run_id)]
    run = max(runs, key=lambda r: str(r.get("saved_at") or ""), default={})
    if research_questions is None:
        research_questions = research_questions_from_brief(run.get("brief") or {}) or None
    question_coverage = assess_research_coverage(row, expected_questions=research_questions)
    if blocks is None:
        payload = row.get("manuscript") if isinstance(row.get("manuscript"), dict) else row
        if payload:
            draft = Manuscript.model_validate({k: v for k, v in payload.items() if not k.startswith("_")})
            blocks = draft.all_blocks()
            references = cited_reference_rows(draft, [source.model_dump(mode="json") for source in snapshot.evidence])
    theory = theory_validity_gate(
        snapshot.claims, snapshot.obligations, snapshot.verifications,
        snapshot.dependency_edges, snapshot=snapshot)
    draft_payload = row.get("manuscript", row)
    questions = research_questions or draft_payload.get("research_questions") or []
    models = getattr(snapshot, "models", ())
    versions = {c.id: c.version for c in snapshot.claims}
    models = [m for m in models if not m.claim_id or (m.claim_version or 1) == versions.get(m.claim_id)]
    from src.research.modeling import framework_decisions
    frameworks, missing_construction = framework_decisions([m.model_dump(mode="json") for m in models], questions)
    for model in models:
        if model.id in frameworks.values():
            theory.unresolved.append(f"模型「{model.name}」选用于条件分析，适用域为{model.applicability}。"
                                     "尚待检验：" + "；".join(model.open_conditions))
    selected_refs = {(m.id, m.version) for m in models if m.selected}
    missing_claim_models = [f"{claim.id} v{claim.version}" for claim in snapshot.claims
                            if (ref := claim.model_ref) and (ref.id, ref.version) not in selected_refs]
    scenarios = [claim for claim in snapshot.claims if claim.claim_type.value == "scenario" and claim.mechanism_links]
    question_inputs = {q["subquestion_id"]: q.get("depends_on") or [] for q in
                       (run.get("brief") or {}).get("subquestions") or [] if q.get("subquestion_id")}
    modeled_claims = {model.claim_id for model in models if model.claim_id}
    model_refs = {(model.id, model.version) for model in models}
    unbound_questions = {qid for model in models if not model.claim_id for qid in model.question_ids}
    single_unscoped_scenario = len(scenarios) == 1 and not scenarios[0].question_ids and any(
        not model.claim_id and not model.question_ids for model in models)
    missing_scenarios = []
    for claim in scenarios:
        question_ids = set(claim.question_ids)
        for qid in claim.question_ids:
            question_ids.update(question_inputs.get(qid, []))
        if claim.id in modeled_claims or question_ids & unbound_questions or single_unscoped_scenario:
            continue
        if claim.model_ref and (claim.model_ref.id, claim.model_ref.version) in model_refs:
            continue
        missing_scenarios.append(f"{claim.id} v{claim.version}")
    if missing_construction or missing_claim_models or missing_scenarios:
        construction_detail = "".join(f"建模问题 {qid}：{reason}。" for qid, reason in missing_construction.items())
        claim_detail = ("以下命题引用的模型版本尚未选定：" + "、".join(missing_claim_models) + "。"
                        if missing_claim_models else "")
        scenario_detail = "以下场景缺少对应模型：" + "、".join(missing_scenarios) + "。" if missing_scenarios else ""
        theory.reasons.append(f"建模任务共登记 {len(models)} 个候选模型，尚未选定可用于结论的模型；"
                              f"{construction_detail}{claim_detail}{scenario_detail}需给出适用条件、比较依据或可区分候选的观测。")
        theory.passed = False
    from src.research.snapshot import stale_validation_targets
    specs = getattr(snapshot, "experiment_specs", None) or ()
    for cid in stale_validation_targets(list(specs), versions):
        theory.unresolved.append(f"命题 {cid} v{versions[cid]} 的验证方案仍绑定旧版本，需按当前前提重新设计。")
    delivery = delivery_gate(manuscript_md, snapshot, theory_gate=theory, blocks=blocks)
    # A new run must export the same argument and research versions that were
    # admitted to writing. Legacy packages have no pre-writing receipt.
    contributions = {}
    if "contribution_assessment" in run:
        from src.research.argument_contract import assessment_for
        contributions, _ = assessment_for(snapshot, run.get("brief") or {}, run["contribution_assessment"])
        if not contributions["can_draft"]:
            delivery.passed = False
            delivery.reasons.append("尚无通过核心论证复核的当前研究成果")
        elif draft_payload.get("argument_signature") != contributions["signature"]:
            delivery.passed = False
            delivery.reasons.append("稿件尚未采用当前版本的核心论证，请依据新成果更新稿件")
    from src.publication.manuscript_state import manuscript_identity
    from src.publication.claims import anchored_citation_findings, anchored_science_findings
    publication = publication_gate(
        manuscript_md, snapshot, references=list(references),
        compile_status=compile_status, blocks=blocks, checklist=checklist,
        latex_source=latex_source)
    is_memo = draft_payload.get("document_kind") == "research_memo"
    has_text = bool((manuscript_md or "").strip())
    if is_memo:
        publication.passed = False
        publication.reasons.append("当前产物为研究备忘录，尚未形成论文正文")
    if question_coverage["status"] == "incomplete":
        publication.passed = False
        publication.reasons.extend(
            f"研究问题尚无实质正文映射：{item['question']}" for item in question_coverage["missing"])
        if question_coverage["invalid_question_ids"]:
            publication.reasons.append("稿件引用了未登记的研究问题，须核对问题范围")
        if question_coverage["scope_changed"]:
            publication.reasons.append("稿件的问题范围或回答要求与当前研究任务不一致")
        if question_coverage["scope_untracked"]:
            publication.reasons.append("旧稿未登记问题范围，须复核与当前研究任务的一致性")
    if row and blocks:
        from src.publication.quality import latest_review_attempt
        identity = manuscript_identity(row)
        attempt = latest_review_attempt(run)
        signature = (attempt.get("review_coverage") or {}).get("signature") if attempt.get("reviewed_manuscript") == identity else None
        current_issues = [issue for issue in store.list_latest("review_issue")
                          if issue.get("reviewed_manuscript") == identity and issue.get("status") == "open"
                          and (issue.get("review_scope") != "partial" or not signature
                               or issue.get("review_signature") == signature)
                          and (not run_id or (issue.get("_scope") or {}).get("run_id", run_id) == run_id)]
        for block_id, issue in anchored_citation_findings(blocks, current_issues):
            reason = f"正文块 {block_id} 的引文用途仍待核对（{issue.get('issue_id') or issue.get('id', '')}）：{issue.get('summary', '')}"
            if reason not in publication.reasons:
                publication.reasons.append(reason)
                publication.passed = False
        for block_id, issue in anchored_science_findings(blocks, current_issues):
            reason = f"正文块 {block_id} 的科学推论仍有待修正的原句（{issue.get('issue_id') or issue.get('id', '')}）"
            if reason not in publication.reasons:
                publication.reasons.append(reason)
                publication.passed = False
    level = classify_deliverable(theory, delivery, publication)
    if is_memo or not has_text:
        level = "研究备忘录"
    assessment = DeliveryAssessment(
        level=level,
        accepted=bool(has_text and theory.passed and delivery.passed and publication.passed),
        theory=theory, delivery=delivery, publication=publication,
        question_coverage=question_coverage,
        contribution_assessment=contributions,
        blocking=[*theory.reasons, *delivery.reasons, *publication.reasons],
        unresolved=[*theory.unresolved, *delivery.unresolved,
                    *publication.unresolved],
        counts={
            "claims": len(snapshot.claims),
            "obligations": len(snapshot.obligations),
            "verifications": len(snapshot.verifications),
            "evidence": len(snapshot.evidence),
            "manuscript_chars": len(manuscript_md or ""),
        })
    # A verified conditional identity does not resolve the separately registered
    # empirical premises needed for its real-world application.
    from src.research.acceptance import evidence_support_gap
    from src.research.classification import is_theoretical_claim
    for claim in snapshot.claims:
        if (claim.status.value == "supported" and claim.mechanism_links and claim.evidence_requirements
                and is_theoretical_claim(claim)):
            gap = evidence_support_gap(claim, snapshot.evidence, label="条件命题的现实应用")
            if gap:
                assessment.unresolved.append(gap + "形式核验仅适用于所列前提。")
    if not has_text:
        assessment.notes.append("没有正文: 只能作为研究备忘录导出")
    if assessment.unresolved:
        assessment.notes.append(
            f"{len(assessment.unresolved)} 项未决: 交付物必须如实标注未决项, "
            "不得表述为已完成的结论")
    return assessment
