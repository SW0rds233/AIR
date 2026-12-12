import json
from types import SimpleNamespace

from src.agents.modeling import ModelingAgent
from src.agents.protocol import AgentTask, ContextPack, UsageRecord
from src.research.delivery import assess_delivery
from src.research.schemas import Claim, ResearchModel, ResearchSnapshot
from src.research.store import ResearchStore


def test_model_gate_distinguishes_required_and_optional_construction(tmp_path):
    snapshot = ResearchSnapshot(project_id="p")
    with ResearchStore("p", tmp_path / "run.db") as store:
        def gate(kind):
            return assess_delivery(store, project_id="p", problem_id="x", run_id="r",
                snapshot=snapshot, research_questions=[{"id": "q", "kind": kind, "statement": "研究问题"}])
        assert any("0 个候选模型" in r for r in gate("model_construction").blocking)
        assert not any("0 个候选模型" in r for r in gate("literature_synthesis").blocking)
        snapshot.claims = [Claim(id="scenario", statement="候选采用路径", claim_type="scenario",
                                 mechanism_links=["成本影响采用", "采用影响可报告性"])]
        assert any("0 个候选模型" in r for r in gate("mechanism").blocking)
        snapshot.claims[0].question_ids = ["qa"]
        snapshot.models = [ResearchModel(id="b", name="另一项模型", question_ids=["qb"])]
        assert any("场景缺少对应模型" in r for r in gate("mechanism").blocking)
        snapshot.models[0].question_ids = ["qa"]
        assert not any("场景缺少对应模型" in r for r in gate("mechanism").blocking)


def test_conditional_construction_can_start_before_claim_judgements():
    model = {"name": "采用阈值", "mechanism": "在给定成本下判断是否采用", "formal_encoding": "A=1[B>C]",
             "variables": [{"symbol": "A", "meaning": "采用", "unit": "1", "domain": "{0,1}"},
                           {"symbol": "B", "meaning": "收益", "unit": "元", "domain": "非负实数"},
                           {"symbol": "C", "meaning": "成本", "unit": "元", "domain": "非负实数"}],
             "assumptions": [{"statement": "单期决策", "origin": "proposed"}], "applicability": "一期内",
             "why_chosen": "可对比是否跨过成本线", "rejected": [{"name": "线性外推", "reason": "忽略固定成本"}],
             "open_conditions": ["待按单位观测实际采用、成本和收益"]}
    task = AgentTask(agent="modeling", objective="提出候选采用模型", source_policy="both", subquestion="q",
                     hints={"question_kind": "model_construction", "question_purpose": "research"})
    ctx = ContextPack(request="研究采用行为", objects={"brief": [{"subquestions": [
        {"subquestion_id": "q", "kind": "model_construction", "statement": "提出可检验模型"}]}]})
    ctx.objects["evidence"] = [{"id": "unregistered", "source_id": "unregistered", "location": "p2",
        "content_level": "fulltext", "claim_id": "removed", "support": "supports", "reviewer": "llm",
        "excerpt": "Only for a previous claim.", "support_evidence": "Only for a previous claim."}]
    model_service = SimpleNamespace(invoke=lambda *_: SimpleNamespace(content=json.dumps({"models": [model]})))
    runtime = SimpleNamespace(llm_available=lambda *_: True, llm=lambda *_, **k: model_service, emit=lambda *_: None)
    result = ModelingAgent()._run(task, ctx, runtime, UsageRecord(), [])
    candidate, = result.proposed_changes
    assert not candidate.payload["selected"] and result.payload["conditional_frameworks"] == {"q": candidate.payload["id"]}
    model["assumptions"] = [{"statement": "样本已观察到收益", "origin": "external", "source_ids": ["unregistered"]}]
    assert not ModelingAgent()._run(task, ctx, runtime, UsageRecord(), []).proposed_changes


def test_obsolete_validation_plan_is_renewed_for_the_current_claim_only(tmp_path):
    from src.agents.validation_planning import ValidationPlanningAgent
    from src.agents.supervisor import ResearchBrief, SupervisorAgent, TeamPlan
    from src.graph.research_graph import TeamRun
    from src.research.snapshot import stale_validation_targets
    from src.agents.writing import build_packet_from_context
    claim = Claim(id="clm-a", version=2, claim_type="scenario", statement="单期采用取决于成本",
                  mechanism_links=["成本改变采用"], evidence_requirements=["单位采用率"])
    old = {"id": "vp", "claim_id": claim.id, "claim_version": 1}
    versions = {claim.id: claim.version}
    assert stale_validation_targets([old], versions) == [claim.id]
    assert not stale_validation_targets([old, {**old, "id": "new", "claim_version": 2}], versions)
    task = AgentTask(agent="validation", hints={"claim_id": claim.id, "claim_version": 2}, objective="更新方案")
    ctx = ContextPack(objects={"claim": [claim.model_dump(mode="json")], "validation_plan": [old]})
    assert not build_packet_from_context(task, ctx).validations
    result = ValidationPlanningAgent()._run(task, ctx, SimpleNamespace(), UsageRecord(), [])
    proposal, = result.proposed_changes
    assert proposal.input_versions == versions and proposal.payload["claim_version"] == 2
    assert not proposal.payload["executed"]
    with ResearchStore("p", tmp_path / "refresh.db") as store:
        store.put("claim", claim.id, {**claim.model_dump(mode="json"), "_scope": {"run_id": "r"}})
        store.put("validation_plan", "vp", {**old, "_scope": {"run_id": "r"}})
        loop = SimpleNamespace(plan=TeamPlan(), results={}, open_needs=[])
        team = SimpleNamespace(task_store=SimpleNamespace(store=store), run_id="r", loop=loop)
        TeamRun._enqueue_unverified_formal_claims(team)
        refresh, = [n for n in loop.open_needs if n.hints.get("refresh_validation")]
        decision = SupervisorAgent().decide(brief=ResearchBrief(main_question="采用机制"), plan=loop.plan,
                                             open_needs=[refresh])
        renewal, = decision.tasks
        assert renewal.agent == "validation" and renewal.hints["claim_version"] == 2
        loop.plan.add_task(renewal)
        TeamRun._enqueue_unverified_formal_claims(team)
        assert not any(n.hints.get("refresh_validation") for n in loop.open_needs)
