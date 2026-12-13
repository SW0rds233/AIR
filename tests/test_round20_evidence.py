import json
from types import SimpleNamespace

from src.agents.evidence import EvidenceAgent
from src.agents.protocol import AgentResult, ContextPack, ResearchNeed, UsageRecord
from src.agents.research_focus import evidence_task_call_limit
from src.agents.supervisor import ResearchBrief, SupervisorAgent, TeamPlan
from src.research.schemas import Claim


def _revision(key):
    return ResearchNeed(kind="empirical_support", owner="evidence", statement=f"重读 {key} v2",
                        hints={"reassess_revision": True, "assess_registered": True,
                               "claim_id": key, "claim_version": 2, "trigger_id": f"read:{key}:2"})


def _spent():
    calls = [11, 15, 14, 4, 20, 18, 21, 21, 22]
    return {str(i): AgentResult(task_id=str(i), agent="evidence", outcome="partial",
                               payload={"model_calls": n, "reassess_revision": i == 3})
            for i, n in enumerate(calls)}


def test_two_late_revisions_share_last_four_calls_before_verification(monkeypatch):
    monkeypatch.setattr("src.config.EVIDENCE_MODEL_LIMIT", 150)
    spent = _spent()
    needs = [_revision("one"), _revision("two"), _revision("one")]
    sup = SupervisorAgent()
    def decide(used):
        return sup.decide(brief=ResearchBrief(), plan=TeamPlan(), results=spent,
                          evidence_model_calls=used, open_needs=needs).tasks
    tasks = decide(146)
    assert [task.hints["claim_id"] for task in tasks] == ["one", "two"]
    assert [evidence_task_call_limit(task) for task in tasks] == [2, 2]
    assert [evidence_task_call_limit(task) for task in decide(149)] == [1]
    assert not decide(150)

    # With one dispatch lane, the first revision must leave the other its share.
    sup.max_tasks_per_round = 1
    first, = decide(146)
    assert evidence_task_call_limit(first) == 2
    spent[first.task_id] = AgentResult(task_id=first.task_id, agent="evidence", outcome="partial",
        payload={"model_calls": 2, "reassess_revision": True})
    needs = [_revision("two")]
    second, = decide(148)
    assert evidence_task_call_limit(second) == 2


def test_recheck_reads_prior_counterexample_and_named_direct_passage_without_copying_verdict(monkeypatch):
    monkeypatch.setattr("src.config.EVIDENCE_MODEL_LIMIT", 150)
    task, _ = SupervisorAgent().decide(brief=ResearchBrief(), plan=TeamPlan(), results=_spent(),
                                      open_needs=[_revision("one"), _revision("two")]).tasks
    claim = Claim(id="one", version=2, statement="资料 doc-pilot 描述试点船队的回传频率。",
                  claim_type="descriptive").model_dump(mode="json")
    rows = [{"claim_id": "one", "claim_version": 1, "source_id": sid, "reviewer": "llm",
             "locator": "p1", "title": "试点记录", "excerpt": text, "support_evidence": text, "relation": relation}
            for sid, relation, text in (
                ("unrelated", "partially_supports", "试点船队的回传频率及船载装置。"),
                ("doc-pilot", "supports", "The pilot fleet sent status reports."),
                ("counter", "contradicts", "Several terminals were disconnected."))]
    seen = []
    def invoke(messages):
        seen.append(messages[-1].content)
        return SimpleNamespace(content=json.dumps({"relation": "background", "reason": "缺少频率"}))
    runtime = SimpleNamespace(llm_available=lambda *_: True, emit=lambda *a: None,
                              llm=lambda *a, **kw: SimpleNamespace(invoke=invoke))
    result = EvidenceAgent()._run(task, ContextPack(objects={"claim": [claim], "evidence": rows}),
                                  runtime, UsageRecord(), [])
    assert len(seen) == 2
    readings = [change.payload for change in result.proposed_changes if change.kind == "evidence"]
    assert {r["source_id"] for r in readings} == {"doc-pilot", "counter"}
    assert all(r["claim_version"] == 2 and r["relation"] == "background" for r in readings)

    # Two locators for the same source can expose a full and a nested excerpt.
    # A distinct passage should get the remaining call before the duplicate.
    seen.clear()
    rows[-1] = {**rows[1], "locator": "p1 chars 0-15", "relation": "partially_supports",
                "excerpt": "The pilot fleet", "support_evidence": "The pilot fleet"}
    result = EvidenceAgent()._run(task, ContextPack(objects={"claim": [claim], "evidence": rows}),
                                  runtime, UsageRecord(), [])
    readings = [change.payload for change in result.proposed_changes if change.kind == "evidence"]
    assert {r["source_id"] for r in readings} == {"doc-pilot", "unrelated"}
