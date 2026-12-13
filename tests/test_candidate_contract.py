"""Regression contracts for scenario registration and single-goal repairs."""
import json
from types import SimpleNamespace

import pytest
from pydantic import ValidationError

from src.agents.protocol import AgentTask, ContextPack, UsageRecord
from src.agents.reasoning import ReasoningAgent
from src.research.problem_formulator import obligations_for_claim
from src.research.schemas import Claim, StudyPlan
from src.research.verification_service import VerificationService


def propose(monkeypatch, *claims, hints=None, context=None):
    agent = ReasoningAgent()
    prompts = []

    def reply(task, runtime, tools, usage, messages, **kwargs):
        prompts.append(messages[-1].content)
        return json.dumps({"claims": claims}), []

    monkeypatch.setattr(agent, "tool_loop", reply)
    task = AgentTask(agent="reasoning", objective="研究通信对作业的影响", hints=hints or {})
    result = agent._run(task, context or ContextPack(), SimpleNamespace(llm_available=lambda: True),
                        UsageRecord(), [])
    return result, prompts


def candidate(index=1):
    return {"statement": f"在条件 {index} 下，备份链路提高告警及时率。", "claim_type": "scenario",
            "mechanism_links": ["原链路超时后启用备份"],
            "study": {"design": "simulation", "scenario_parameters": [
                {"parameter": "原链路失效率", "range": [0, 1], "basis": "概率定义"},
                {"parameter": "额外时延", "value": 0, "unit": "秒", "basis": "对照情景假设"}]}}


def parameter_check(claim):
    duty = next(o for o in obligations_for_claim(claim) if o.kind == "scenario_parameters")
    return VerificationService().check(claim, duty)


def test_three_scenarios_register_without_treating_parameters_as_observations(monkeypatch):
    proposals = [candidate(i) for i in range(3)]
    result, _ = propose(monkeypatch, *proposals)
    assert not result.payload["candidate_problems"]
    assert len(result.proposed_changes) == 3
    for item, source in zip(result.proposed_changes, proposals):
        assert json.loads(item.payload["study"]["scenario_parameters"]) == source["study"]["scenario_parameters"]
        claim = Claim.model_validate(item.payload)
        assert parameter_check(claim).closed
        assert claim.status == "proposed" and not claim.effect_estimate
        evidence = next(o for o in obligations_for_claim(claim) if o.kind == "evidence_support")
        assert not VerificationService().check(claim, evidence).closed


def test_missing_scenario_value_or_basis_does_not_close_an_obligation():
    for params in ([], [{}], [{"parameter": "p", "range": [0, 1]}],
                   [{"parameter": "p", "value": "未知", "basis": "待测"}], "[{}]"):
        claim = Claim(statement="比较覆盖", claim_type="scenario", study={"scenario_parameters": params})
        assert not parameter_check(claim).closed
    with pytest.raises(ValidationError):
        StudyPlan(scenario_parameters=[7])
    with pytest.raises(ValidationError):
        StudyPlan(predictive_validation=[{"metrics": "误差"}])


SPEC = {"variables": {"x": "Real"}, "premises": ["x >= 0"], "conclusion": "x+1 > 0"}


def test_role_repair_is_explicit_and_cannot_change_domain_or_drop_dependency(monkeypatch):
    original = {"statement": "若 x 非负，则 x+1 为正。", "statement_role": "definition",
                "formal_spec": SPEC, "study": {"design": "theory"}, "claim_type": "descriptive",
                "dependencies": ["clm-base"], "scope_conditions": "同一计量单位"}
    context = ContextPack(objects={"claim": [{"id": "clm-base", "statement": "x 为无量纲数", "version": 1}]})
    result, _ = propose(monkeypatch, original, context=context)
    assert not result.proposed_changes
    need, = result.followup_needs
    assert need.hints["repair_formal_conflict"] and "statement_role" in need.hints["registration_diagnostic"]
    corrected = {"statement": original["statement"], "formal_spec": SPEC, "statement_role": "assertion"}
    changed = {**SPEC, "premises": []}
    for bad in ({"formal_spec": changed}, {"formal_spec": None}, {"statement_role": "definition"}):
        failed, _ = propose(monkeypatch, {**corrected, **bad}, context=context, hints=need.hints)
        assert not failed.proposed_changes and not failed.followup_needs
    repaired, _ = propose(monkeypatch, corrected, hints=need.hints, context=context)
    claim, = [Claim.model_validate(c.payload) for c in repaired.proposed_changes]
    assert claim.dependencies == original["dependencies"] and claim.scope_conditions == original["scope_conditions"]
    assert claim.statement_role == "assertion" and claim.status == "proposed"
    assert any(n.hints.get("verification_only") for n in repaired.followup_needs)


def test_mirrored_comparison_is_safe_but_two_different_goals_remain_blocked(monkeypatch):
    candidate = {"statement": "若 x 非负，则 x+1 为正。", "formal_spec": SPEC, "claim_type": "descriptive",
                 "lhs": "0", "relation": "<", "rhs": "x+1"}
    same, _ = propose(monkeypatch, candidate)
    item, = same.proposed_changes
    assert item.payload["formal_spec"] == SPEC and item.payload["lhs"] == ""
    different, _ = propose(monkeypatch, {**candidate, "relation": "<="})
    assert not different.proposed_changes and different.followup_needs[0].hints["repair_formal_conflict"]


def test_recovery_derives_from_model_instead_of_rechecking_a_background_lemma(monkeypatch):
    model = {"id": "mdl-a", "version": 3, "selected": True, "formal_encoding": "p1=p0+(1-p0)*q",
             "open_conditions": ["备份不损害原链路"], "variables": [{"symbol": "q", "unit": "概率"}]}
    ctx = ContextPack(objects={"model": [model, {"id": "mdl-old", "formal_encoding": "废弃公式", "stale": True}],
                               "claim": [{"id": "clm-bg", "statement": "已登记的引理", "formal_spec": SPEC}]})
    argument = {"steps": ["按原链路是否及时送达分解概率"], "baseline": "原链路", "rebuttals": ["同时失效"]}
    source = {**candidate(), "model_ref": "mdl-a@v3", "argument": argument}
    hints = {"contribution_recovery": True, "need_kind": "derivation", "research_gaps": ["未推导及时率边界"]}
    result, prompts = propose(monkeypatch, source, hints=hints, context=ctx)
    prompt, = prompts
    assert all(text in prompt for text in ("未推导及时率边界", "p1=p0+(1-p0)*q", "备份不损害原链路"))
    assert "废弃公式" not in prompt
    item, = result.proposed_changes
    assert item.payload["argument"] == argument and item.payload["model_ref"] == {"id": "mdl-a", "version": 3}
    no_answer, _ = propose(monkeypatch, hints=hints, context=ctx)
    assert not no_answer.proposed_changes and not no_answer.followup_needs


def test_scenario_with_an_algebraic_part_keeps_a_separate_empirical_target(monkeypatch):
    source = {**candidate(), "formal_spec": SPEC}
    result, _ = propose(monkeypatch, source)
    lemma, application = [Claim.model_validate(c.payload) for c in result.proposed_changes]
    assert lemma.formal_spec and not application.formal_spec and application.dependencies == [lemma.id]
    assert application.claim_type == "scenario" and application.status == "proposed"
    assert {o.kind for o in obligations_for_claim(application)} >= {"scenario_parameters", "evidence_support"}
