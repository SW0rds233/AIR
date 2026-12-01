import json
from types import SimpleNamespace

from src.agents.protocol import AgentTask, ContextPack, UsageRecord
from src.agents.reasoning import ReasoningAgent


def run_candidates(monkeypatch, candidates):
    agent = ReasoningAgent()
    monkeypatch.setattr(agent, "tool_loop", lambda *a, **kw: (json.dumps({"claims": candidates}), []))
    return agent._run(AgentTask(agent="reasoning", objective="分析条件关系"),
        ContextPack(request="通信怎样影响渔业？"),
        SimpleNamespace(llm_available=lambda *a: True, emit=lambda *a: None), UsageRecord(), [])


def test_sibling_aliases_are_bound_before_claims_are_registered(monkeypatch):
    result = run_candidates(monkeypatch, [
        {"id": "clm-provisional", "statement": "在假设下时延满足给定上界。", "claim_type": "descriptive"},
        {"id": "clm-hypothesis", "statement": "依赖 clm-provisional@v1 的技术条件，远程运维具有候选可行性。",
         "claim_type": "descriptive", "dependencies": ["clm-provisional"]},
    ])
    claims = [change.payload for change in result.proposed_changes if change.kind == "claim"]
    assert len(claims) == 2
    assert claims[1]["dependencies"] == [claims[0]["id"]]
    assert claims[0]["id"] in claims[1]["statement"] and "clm-provisional" not in claims[1]["statement"]


def test_unknown_textual_dependency_is_retained_as_gap_not_registered(monkeypatch):
    result = run_candidates(monkeypatch, [{"statement": "依赖 clm-unregistered@v1，远程运维已满足条件。",
                                          "claim_type": "descriptive"}])
    assert not any(change.kind == "claim" for change in result.proposed_changes)
    assert any("clm-unregistered" in problem for problem in result.payload["candidate_problems"])
    assert result.followup_needs
