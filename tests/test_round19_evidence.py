"""A partial observation must prompt a bounded, exact-version check of the whole claim."""
import json
from types import SimpleNamespace

import pytest

from src.agents.evidence import EvidenceAgent
from src.agents.protocol import AgentResult, ContextPack, ResearchNeed, UsageRecord
from src.agents.research_focus import whole_claim_followup
from src.agents.supervisor import ResearchBrief, SupervisorAgent, TeamPlan, needs_to_tasks
from src.graph.research_graph import TeamRun
from src.research.schemas import Claim, RetrievalCoverage


CLAIM = Claim(id="fleet", version=3, claim_type="descriptive", statement="试点船队通过卫星回传每小时的观测记录。",
              mechanism_links=["试点船队接入卫星链路"]).model_dump(mode="json")
QUOTE = "试点船队通过卫星回传每小时的观测记录。"
LOCAL = {"source_id": "pilot", "title": "接入情况", "locator": "p1", "claim_id": "fleet", "claim_version": 3,
         "relation": "partially_supports", "support_scope": "mechanism_link", "scope_relation": "supports",
         "supported_link": CLAIM["mechanism_links"][0], "condition_notes": ["没有频率数据"], "reviewer": "llm",
         "excerpt": "试点船队接入卫星链路。", "support_evidence": "试点船队接入卫星链路。"}


def test_numeric_trajectories_do_not_become_truncated_mechanisms():
    from src.research.mechanisms import mechanism_links

    assert mechanism_links("53°附近最大13→18→33、平均11 → 16 → 26，比例45% -> 60%。"
                           "链路稳定→记录增加⇒时效提高") == ["链路稳定 → 记录增加", "记录增加 → 时效提高"]


def test_last_slot_checks_current_claim_once_including_after_resume(monkeypatch):
    claims = [CLAIM]
    materials = [LOCAL]
    monkeypatch.setattr("src.graph.research_graph.object_rows",
                        lambda _, kind, **kwargs: {"claim": claims, "evidence": materials}.get(kind, []))
    spent = {str(i): AgentResult(task_id=str(i), agent="evidence", outcome="partial",
                                 payload={"reassess_revision": i >= 7}) for i in range(9)}
    first = ResearchNeed(kind="empirical_support", owner="evidence", statement="首次阅读其他命题",
                         hints={"assess_registered": True, "awaiting_first_read": True,
                                "claim_id": "other", "claim_version": 1})
    claims.append({"id": "other", "version": 1, "claim_type": "descriptive", "statement": "其他命题"})
    state = SimpleNamespace(plan=TeamPlan(), open_needs=[first], results=spent)
    run = SimpleNamespace(task_store=SimpleNamespace(store=SimpleNamespace(list_latest=lambda *args: [])),
                          loop=state, run_id="run")
    TeamRun._enqueue_unverified_formal_claims(run)
    sup = SupervisorAgent()
    params = dict(brief=ResearchBrief(main_question="卫星通信"), plan=state.plan, results=spent,
                  open_needs=state.open_needs)
    task, = sup.decide(**params).tasks
    assert task.hints["claim_id"] == "fleet" and task.hints["target_scope"] == "claim"
    assert not any(t.agent == "evidence" for t in sup.decide(**params, evidence_model_calls=150).tasks)
    sup.adopt(state.plan, task)
    spent[task.task_id] = AgentResult(task_id=task.task_id, agent="evidence", outcome="partial")
    TeamRun._enqueue_unverified_formal_claims(run)
    assert not any(n.hints.get("target_scope") == "claim" for n in state.open_needs)


def test_ineligible_or_already_decided_material_never_launches_whole_claim_search():
    assert not whole_claim_followup(CLAIM, [{**LOCAL, "claim_version": 2}, {**LOCAL, "reviewer": "rule"},
                                           {**LOCAL, "support_evidence": "这句话没有出现在原文中"}])
    for relation in ("supports", "contradicts"):
        direct = {**LOCAL, "support_scope": "claim", "relation": relation,
                  "excerpt": QUOTE, "support_evidence": QUOTE}
        assert not whole_claim_followup(CLAIM, [LOCAL, direct])
        assert whole_claim_followup(CLAIM, [LOCAL, {**direct, "claim_version": 2}])


@pytest.mark.parametrize("scope,relation,expected", [
    ("claim", "supports", "completed"), ("claim", "contradicts", "partial"),
    ("mechanism_link", "supports", "partial"), (None, "supports", "partial"),
])
def test_whole_claim_search_keeps_local_findings_and_counterexamples(monkeypatch, scope, relation, expected):
    agent = EvidenceAgent()
    task, = needs_to_tasks([whole_claim_followup(CLAIM, [LOCAL])], brief=ResearchBrief(main_question="卫星通信"),
                           plan_version=1, limit=1)
    context = ContextPack(objects={"claim": [CLAIM], "evidence": [LOCAL]})
    quote = LOCAL["excerpt"] if scope == "mechanism_link" else (
        "试点船队没有通过卫星回传观测记录。" if relation == "contradicts" else QUOTE)
    source = {"source_id": "field", "title": "试点记录", "locator": "p3", "excerpt": quote}
    prompts = []

    def invoke(messages):
        prompts.append(messages[-1].content)
        reply = ({"queries": [{"text": "船队卫星回传频率", "target": 1}]} if len(prompts) == 1 else
                 {"relation": relation, "quote": quote, "reason": "原始观测", "condition_notes": ["限试点"],
                  **({"support_scope": scope} if scope else {}),
                  **({"scope_target_index": 1} if scope == "mechanism_link" else {})})
        return SimpleNamespace(content=json.dumps(reply))

    runtime = SimpleNamespace(llm_available=lambda *_: True, emit=lambda *a: None,
                              llm=lambda *a, **k: SimpleNamespace(invoke=invoke))
    monkeypatch.setattr(agent, "tool_loop", lambda *a, **k: ("", []))
    monkeypatch.setattr(agent, "_novelty_records", lambda *a: [])
    monkeypatch.setattr(agent, "retrieve", lambda *a, **k: ([source], RetrievalCoverage(executed=True, hits=1), []))
    result = agent._run(task, context, runtime, UsageRecord(), [])
    assert "没有频率数据" in prompts[0] and "本次核查整条命题" in prompts[1]
    assert result.outcome.value == expected
    assert result.payload["whole_claim_check"]["supported"] == (expected == "completed")
    assert not any(n.hints.get("evidence_followup") for n in result.followup_needs)
    link, = [p.payload for p in result.proposed_changes if p.kind == "evidence_link"]
    assert link["claim_ref"] == {"id": "fleet", "version": 3}
    if scope == "mechanism_link":
        assert link["relation"] == "partially_supports" and not link["condition_match"]
    if relation == "contradicts":
        assert any(n.kind.value == "counterexample" for n in result.followup_needs)
