import json

from src.agents.protocol import AgentTask, ContextPack, UsageRecord
from src.agents.reasoning import ReasoningAgent
from src.agents.runtime import AgentRuntime
from src.research.problem_formulator import obligations_for_claim
from src.research.schemas import Claim
from src.research.verification_service import VerificationService


def reasoning_with(monkeypatch, candidate):
    agent = ReasoningAgent()
    runtime = AgentRuntime()
    prompts = []
    monkeypatch.setattr(runtime, "llm_available", lambda *args: True)

    def reply(task, runtime, tools, usage, messages, **kwargs):
        prompts.append(messages[-1].content)
        return json.dumps({"claims": [candidate]}, ensure_ascii=False), []

    monkeypatch.setattr(agent, "tool_loop", reply)

    def run(hints=None, context=None):
        task = AgentTask(agent="reasoning", objective="研究远海通信条件", hints=hints or {})
        return agent._run(task, context or ContextPack(), runtime, UsageRecord(), [])

    return run, prompts


def test_scenario_parameter_mapping_registers_without_fabricating_an_estimate(monkeypatch):
    parameters = {"船端需求": {"低情景": 0, "单位": "Mbps"}, "取值依据": "仅用于情景比较"}
    run, _ = reasoning_with(monkeypatch, {"statement": "按假设的船端需求比较可用性",
        "claim_type": "scenario", "study": {"design": "simulation", "scenario_parameters": parameters}})
    proposal, = [p for p in run().proposed_changes if p.kind == "claim"]
    assert json.loads(proposal.payload["study"]["scenario_parameters"]) == parameters
    claim = Claim.model_validate(proposal.payload)
    assert not claim.effect_estimate and claim.evidence_grade == "unsupported"
    replay = run(context=ContextPack(objects={"claim": [claim.model_dump(mode="json")]}))
    assert not replay.proposed_changes
    empty = Claim(statement="尚无情景参数", claim_type="scenario",
                  study={"design": "simulation", "scenario_parameters": {"区间": [], "来源": None}})
    obligation = next(o for o in obligations_for_claim(empty) if o.kind == "scenario_parameters")
    assert not VerificationService().check(empty, obligation).closed


def test_prediction_keeps_its_empirical_obligation_separate_from_its_encoded_lemma(monkeypatch):
    design = {"sample_split": "按海区留出", "metrics": "采纳时序的秩相关", "baseline": "共同阈值"}
    spec = {"variables": {"a": "Real", "b": "Real"}, "premises": ["a <= b", "b <= 1"], "conclusion": "a <= 1"}
    candidate = {"statement": "在共同覆盖路径下，低阈值船队预期更早采纳。", "claim_type": "predictive",
                 "formal_spec": spec, "study": {"design": "theory", "predictive_validation": design}}
    run, prompts = reasoning_with(monkeypatch, candidate)
    result = run()
    claims = [Claim.model_validate(row.payload) for row in result.proposed_changes if row.kind == "claim"]
    predicted, = [c for c in claims if c.claim_type == "predictive"]
    lemma, = [c for c in claims if c.formal_spec]
    assert lemma.id in predicted.dependencies and lemma.formal_spec.model_dump() == spec
    assert predicted.statement == candidate["statement"] and predicted.formal_spec is None
    assert predicted.status == "proposed" and predicted.evidence_grade == "unsupported"
    assert json.loads(predicted.study.predictive_validation) == design
    resumed = run(hints={"rejected_candidate": candidate})
    assert [(p.object_id, p.payload["statement"]) for p in resumed.proposed_changes if p.kind == "claim"] == [
        (claim.id, claim.statement) for claim in claims]
    assert len(prompts) == 1
    duties = {o.kind: o for o in obligations_for_claim(predicted)}
    assert "predictive_validation" in duties and not VerificationService().check(predicted, duties["evidence_support"]).closed
    predicted.study.predictive_validation = '{"metrics":"秩相关"}'
    assert not VerificationService().check(predicted, duties["predictive_validation"]).closed
    predicted.study.predictive_validation = json.dumps({**design, "baseline": [" "]})
    assert not VerificationService().check(predicted, duties["predictive_validation"]).closed


def test_variable_mismatch_gets_one_bound_repair_with_the_original_goal(monkeypatch):
    spec = {"variables": {"R": "Real"}, "premises": ["N > 0", "R >= 0"], "conclusion": "R*N >= 0"}
    candidate = {"statement": "若船数为正且速率非负，则总量非负", "claim_type": "descriptive",
        "study": {"design": "theory"}, "variables": ["R", "N"], "formal_spec": spec}
    run, prompts = reasoning_with(monkeypatch, candidate)
    first = run()
    assert not first.proposed_changes
    repair, = first.followup_needs
    assert repair.hints["repair_variable_declarations"] and "N" in repair.hints["registration_diagnostic"]
    candidate.pop("formal_spec")
    refused = run(repair.hints)
    assert not refused.proposed_changes and not refused.followup_needs
    assert "仅 variables 声明 ['N']" in prompts[-1]
    candidate["formal_spec"] = {**spec, "variables": {"R": "Real", "N": "Int"}, "conclusion": "R==R"}
    assert not run(repair.hints).proposed_changes
    candidate["formal_spec"]["conclusion"] = spec["conclusion"]
    repaired = run(repair.hints)
    proposal, = [p for p in repaired.proposed_changes if p.kind == "claim"]
    assert proposal.payload["formal_spec"]["premises"] == spec["premises"]
    assert any(n.hints.get("verification_only") for n in repaired.followup_needs)
    assert not any(p.kind == "verification" for p in repaired.proposed_changes)


def test_coverage_set_ratio_preserves_missing_conditions_through_verification(monkeypatch):
    claim = Claim(id="clm-fab815516637", version=2, statement="定义船队有效覆盖可用率 A(z,T)",
        statement_role="definition", study={"design": "theory"}, lhs="A(z,T)", relation="custom",
        rhs="|{(v,t)∈z×T : elev(v,t)>=theta_min ∧ R(v,t)>=D(v,t)}| / |z×T|",
        premises=["可取得船位轨迹与通信输入"])
    context = ContextPack(objects={"claim": [claim.model_dump(mode="json")]})
    task = AgentTask(agent="reasoning", objective="核验覆盖定义",
                     hints={"verification_only": True, "claim_id": claim.id})
    runtime = AgentRuntime()
    service = VerificationService(available={"sympy": True})
    monkeypatch.setattr(runtime, "verification_backends", service.available)
    monkeypatch.setattr(runtime, "verification_service", lambda *a, **kw: service)
    result = ReasoningAgent()._run(task, context, runtime, UsageRecord(), [])
    assert not any(p.kind == "verification" for p in result.proposed_changes)
    need = next(n for n in result.followup_needs if n.hints.get("repair_encoding"))
    assert need.kind == "derivation" and need.hints["claim_version"] == 2
    assert "A(z,T)" in need.why and "分母有限非空" in need.why
    assert any(p.kind == "obligation" and p.payload["status"] == "blocked" for p in result.proposed_changes)
    run, prompts = reasoning_with(monkeypatch, {"id": claim.id, "statement": claim.statement})
    stale = run({**need.hints, "claim_version": 1}, context)
    assert not stale.proposed_changes and not prompts
