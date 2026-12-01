from src.agents.protocol import AgentTask, ContextPack, UsageRecord
from src.agents.research_focus import evidence_focus_targets, focused_questions, question_ids_for, select_sources_for_targets
from src.research.schemas import Claim


def context():
    return ContextPack(objects={"brief": [{"main_question": "卫星通信怎样影响渔业？", "subquestions": [
        {"subquestion_id": "q-mechanism", "statement": "连接如何影响市场决策？", "kind": "mechanism", "needs": ["信息延迟如何改变交易成本"]},
        {"subquestion_id": "q-technical", "statement": "业务需要何种通信技术？", "kind": "mechanism", "needs": ["通信时延与可用性的测量依据"]},
    ]}]})


def test_registered_question_ids_bind_task_outputs_without_claiming_all_answers():
    task = AgentTask(agent="reasoning", objective="分析", subquestion="q-technical")
    assert [row["question_id"] for row in focused_questions(task, context())] == ["q-technical"]
    assert question_ids_for({}, task, context()) == ["q-technical"]
    assert question_ids_for({"question_ids": ["invented", "q-mechanism"]}, task, context()) == ["q-mechanism"]
    assert question_ids_for({}, AgentTask(agent="reasoning", objective="分析"), context()) == []


def test_evidence_targets_cover_mechanisms_parameters_boundaries_and_skip_algebra():
    from src.research.mechanisms import evidence_targets

    claim = Claim(statement="条件影响净收益", mechanism_links=["coverage -> information", "information -> price"],
                  evidence_requirements=["terminal costs"], premises=["r(v) - c(v) > 0"],
                  variables=["r", "c"], variable_domains={"r": "Real", "c": "Real"},
                  scope_conditions="small vessels adoption constraints")
    targets = evidence_focus_targets(AgentTask(agent="evidence", objective="核查"), context(), [claim])
    assert [row["kind"] for row in targets[:3]] == ["mechanism", "parameter", "boundary"]
    assert "r(v) - c(v) > 0" not in evidence_targets(claim)["parameter_assumption"]
    assert claim.scope_conditions in evidence_targets(claim)["parameter_assumption"]
    rows = [{"source_id": str(index), "title": "coverage information", "excerpt": "coverage information"}
            for index in range(5)] + [
        {"source_id": "cost", "title": "terminal costs", "excerpt": "terminal costs"},
        {"source_id": "boundary", "title": "small vessels adoption constraints", "excerpt": "small vessels adoption constraints"},
    ]
    selected = select_sources_for_targets(rows, targets, query="coverage information", limit=4)
    assert {row["source_id"] for row in selected} >= {"cost", "boundary"}


def test_retrieval_plan_and_query_focus_on_registered_question_without_llm():
    from types import SimpleNamespace
    from src.agents.evidence import EvidenceAgent, _query_of

    task = AgentTask(agent="evidence", objective="收集资料", subquestion="q-technical")
    ctx = context()
    runtime = SimpleNamespace(llm_available=lambda *a: False, emit=lambda *a: None)
    plan = EvidenceAgent().plan_retrieval(task, ctx, runtime, UsageRecord())
    assert _query_of(task, ctx) == "业务需要何种通信技术？"
    assert plan["evidence_targets"][0]["question_id"] == "q-technical"
    assert plan["queries"][0]["text"] == "通信时延与可用性的测量依据"
