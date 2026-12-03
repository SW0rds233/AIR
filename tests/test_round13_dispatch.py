from src.agents.protocol import AgentResult, AgentTask, ResearchNeed, RunBudget, TaskBudget
from src.agents.supervisor import DecisionKind, ResearchBrief, SupervisorAgent, TeamPlan, assignment_key


def _waiting_writer():
    brief = ResearchBrief(project_id="p", problem_id="q", main_question="哪条船岸链路先饱和？")
    optional = AgentTask(agent="evidence", objective="比较相近的应用案例")
    writer = AgentTask(agent="writing", objective="形成研究全文", depends_on=[optional.task_id])
    reviewer = AgentTask(agent="review", objective="复核全文", depends_on=[writer.task_id])
    plan = TeamPlan()
    for task in (optional, writer, reviewer):
        plan.add_task(task)
    result = AgentResult(task_id=writer.task_id, agent="writing", outcome="partial", payload={
        "pending_resume": True, "deferred_kind": "deadline",
        "checkpoint_progress": {"completed": 4, "total": 6, "signature": "current"},
    })
    return brief, plan, optional, writer, reviewer, result


def test_resume_writer_uses_same_dependency_waivers_as_first_dispatch(monkeypatch):
    from src.utils import network_budget
    monkeypatch.setattr(network_budget, "evidence_model_limit", lambda: 150)
    brief, plan, _, writer, _, result = _waiting_writer()
    decision = SupervisorAgent().decide
    arguments = dict(brief=brief, plan=plan, evidence_model_calls=150)
    assert [t.task_id for t in decision(**arguments).tasks] == [writer.task_id]
    key = assignment_key(brief, "writing", writer.objective)
    resumed = decision(**arguments, results={writer.task_id: result}, pending_retries=[key], dispatched=[key])
    assert [t.task_id for t in resumed.tasks] == [writer.task_id]


def test_resume_names_unmet_dependency_or_real_budget():
    brief, plan, prereq, writer, _, result = _waiting_writer()
    kwargs = dict(brief=brief, plan=plan, results={writer.task_id: result},
                  pending_retries=[assignment_key(brief, "writing", writer.objective)])
    decision = SupervisorAgent().decide(**kwargs)
    assert decision.decision == DecisionKind.stop_with_report
    assert "依赖" in decision.reason and prereq.task_id in decision.note
    budget = RunBudget(total=TaskBudget(max_tokens=10), allocated=TaskBudget(max_tokens=10))
    decision = SupervisorAgent().decide(**kwargs, remaining_budget=budget)
    assert "总预算" in decision.reason and "max_tokens" in decision.note


def test_required_evidence_question_precedes_followup_search():
    brief, plan, evidence, _, _, _ = _waiting_writer()
    plan.tasks[0].update(subquestion="case", hints={"question_purpose": "research", "question_kind": "case_comparison"})
    need = ResearchNeed(kind="more_sources", statement="追加同一论断的一项补检索", why="缺少可定位引文")
    decision = SupervisorAgent().decide(brief=brief, plan=plan, open_needs=[need])
    assert [task.task_id for task in decision.tasks] == [evidence.task_id]
