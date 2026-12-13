"""The final harvest must reach named empirical gaps, even after query planning."""
import json
from types import SimpleNamespace

from src.agents.evidence import EvidenceAgent
from src.agents.protocol import AgentTask, ContextPack, UsageRecord
from src.research.evidence_targets import target_coverage
from src.research.schemas import Claim


def test_two_gap_searches_do_not_starve_a_missing_parameter():
    claim = Claim(id="c", statement="条件应用", claim_type="scenario",
                  mechanism_links=["传输", "接收", "响应"], evidence_requirements=["终端费用", "培训时间"])
    task = AgentTask(agent="evidence", source_policy="both", objective="核验已有材料")
    needs = EvidenceAgent()._target_followups(task, claim, [], target_coverage(claim, []))
    assert [(n.hints["target_scope"], n.hints["target_statement"]) for n in needs] == [
        ("mechanism_link", "传输"), ("parameter_assumption", "终端费用")]


def test_unnumbered_broad_queries_cannot_displace_atomic_checks_at_harvest(monkeypatch):
    agent = EvidenceAgent()
    agent.max_queries = 2
    claim = Claim(id="c", claim_type="scenario", statement="若测试条件满足，则处置更及时",
                  mechanism_links=["链路可用 → 回传及时", "回传及时 → 处置及时"],
                  evidence_requirements=["业务告警时限", "人工响应延迟"])
    context = ContextPack(request="星网与渔业", objects={"claim": [claim.model_dump(mode="json")]})
    task = AgentTask(agent="evidence", source_policy="user_kb", objective="核验候选", hints={"claim_id": "c"})
    runtime = SimpleNamespace(llm_available=lambda *a: True, emit=lambda *a: None, search_cache={},
                              llm=lambda *a, **k: SimpleNamespace(invoke=lambda _: SimpleNamespace(content=json.dumps({
                                  "queries": [{"text": "星网渔业相关研究"}, {"text": "fisheries satellite"}]}))))
    monkeypatch.setattr(agent, "tool_loop", lambda *a, **kw: ("", []))
    actual = []
    monkeypatch.setattr(agent, "retrieve", lambda *a, **kw: actual.extend(kw["selected_queries"]))
    agent._research(task, context, runtime, UsageRecord(), [])
    assert actual == ["链路可用 回传及时", "业务告警时限"]
    task.hints.update(evidence_followup=True, evidence_pass=1, claim_version=1,
                      target_scope="parameter_assumption", target_statement="人工响应延迟")
    plan = agent.plan_retrieval(task, context, runtime, UsageRecord())
    assert plan["queries"][0]["text"] == "人工响应延迟"
    assert plan["evidence_targets"][0]["statement"] == "人工响应延迟"
    assert len(plan["queries"]) == agent.max_queries
