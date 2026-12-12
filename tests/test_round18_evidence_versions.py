from types import SimpleNamespace

from src.agents.evidence import EvidenceAgent
from src.agents.protocol import AgentResult, AgentTask, ContextPack, UsageRecord
from src.agents.supervisor import ResearchBrief, SupervisorAgent, TeamPlan
from src.graph.research_graph import TeamRun
from src.research.acceptance import evidence_support_gap
from src.research.schemas import Claim
from src.research.snapshot import _evidence_of


def registered_run(monkeypatch, claims, evidence, plan):
    monkeypatch.setattr("src.graph.research_graph.object_rows",
                        lambda _, kind, **kwargs: {"claim": claims, "evidence": evidence}.get(kind, []))
    state = SimpleNamespace(plan=plan, open_needs=[], results={})
    run = SimpleNamespace(task_store=SimpleNamespace(store=SimpleNamespace(list_latest=lambda *args: [])),
                          loop=state, run_id="run")
    TeamRun._enqueue_unverified_formal_claims(run)
    return state


def test_first_locatable_batch_supplies_claim_registration_before_sibling_search(monkeypatch):
    tasks = [AgentTask(agent=role, objective=name, subquestion=name, hints={"question_purpose": "research"})
             for role, name in [("evidence", "records"), ("evidence", "mechanism cases"), ("modeling", "model")]]
    tasks[-1].depends_on = [t.task_id for t in tasks[:2]]
    plan = TeamPlan(tasks=[t.to_dict() for t in tasks], edges={t.task_id: t.depends_on for t in tasks})
    sup, brief = SupervisorAgent(), ResearchBrief(main_question="research")
    assert [t.task_id for t in sup.decide(brief=brief, plan=plan).tasks] == [tasks[0].task_id]
    state = registered_run(monkeypatch, [], [{"excerpt": "new observed relationship", "locator": "p3"}], plan)
    first = AgentResult(task_id=tasks[0].task_id, agent="evidence", outcome="completed")
    second = sup.decide(brief=brief, plan=plan, results={first.task_id: first}, open_needs=state.open_needs)
    assert len(second.tasks) == 1 and second.tasks[0].hints["register_from_passages"]


def test_archive_version_gap_gets_a_bounded_local_recheck_using_old_passages(monkeypatch):
    import json

    quote = "Satellite terminals reported hourly measurements for the pilot fleet."
    link = "Satellite terminals transmitted fleet measurements."
    claim = Claim(id="c", version=2, statement="The pilot terminals can transmit fleet measurements.",
                  claim_type="scenario", mechanism_links=[link])
    old = {"source_id": "d", "title": "Pilot observations", "locator": "p4", "excerpt": quote,
           "support_evidence": quote, "claim_id": "c", "claim_version": 1, "reviewer": "llm",
           "relation": "partially_supports", "scope_relation": "supports", "support_scope": "mechanism_link",
           "supported_link": link, "condition_notes": ["pilot only"], "content_level": "fulltext"}
    others = [{"source_id": f"other-{i}", "title": link, "locator": "p1",
               "excerpt": "Fleet measurements are being discussed."} for i in range(5)]
    materials = [*others, old]
    state = registered_run(monkeypatch, [claim.model_dump(mode="json")], materials, TeamPlan())
    needs = [n for n in state.open_needs if n.hints.get("assess_registered")]
    assert len(needs) == 1 and needs[0].hints["reassess_revision"]
    sup, brief = SupervisorAgent(), ResearchBrief(main_question="Costs")
    spent = {str(i): AgentResult(task_id=str(i), agent="evidence", outcome="partial") for i in range(8)}
    result = sup.decide(brief=brief, plan=state.plan, results=spent, open_needs=needs, evidence_model_calls=149)
    task, = result.tasks
    assert task.hints["claim_version"] == 2 and task.hints["assess_registered"]
    assert not sup.decide(brief=brief, plan=state.plan, results=spent, open_needs=needs,
                          evidence_model_calls=150).tasks
    task.budget.max_llm_calls = 1
    context = ContextPack(objects={"claim": [claim.model_dump(mode="json")], "evidence": materials})
    def invoke(messages):
        assert quote in messages[-1].content
        return SimpleNamespace(content=json.dumps({"relation": "background", "reason": "this passage lacks the required measure"}))
    runtime = SimpleNamespace(llm_available=lambda *_: True, emit=lambda *a: None,
                              llm=lambda *a, **k: SimpleNamespace(invoke=invoke))
    assessed = EvidenceAgent()._run(task, context, runtime, UsageRecord(), [])
    row, = [p.payload for p in assessed.proposed_changes if p.kind == "evidence"]
    assert (row["source_id"], row["claim_version"], row["relation"]) == ("d", 2, "background")
    assert any(n.owner == "reasoning" and n.hints.get("evidence_update") for n in assessed.followup_needs)
    gap = evidence_support_gap(claim, [_evidence_of(old)], label="应用命题")
    assert "旧版本 v1 有 1 条语义判读" in gap and "当前版本尚待逐段复判" in gap
    # Same finding on the revised assertion cannot request another scientific
    # revision. A changed condition still reaches the writing agent.
    answer = {"relation": "supports", "quote": quote, "support_scope": "mechanism_link",
              "supported_link": link, "condition_notes": ["pilot only"], "reason": "pilot measurement"}
    runtime.llm = lambda *a, **k: SimpleNamespace(invoke=lambda _: SimpleNamespace(content=json.dumps(answer)))
    matching = EvidenceAgent()._run(task, context, runtime, UsageRecord(), [])
    assert not any(n.hints.get("evidence_update") or n.owner == "writing" for n in matching.followup_needs)
    answer["condition_notes"] = ["the pilot operated only inside port"]
    narrowed = EvidenceAgent()._run(task, context, runtime, UsageRecord(), [])
    assert not any(n.hints.get("evidence_update") for n in narrowed.followup_needs)
    assert any(n.owner == "writing" and n.hints["claim_version"] == 2 for n in narrowed.followup_needs)
