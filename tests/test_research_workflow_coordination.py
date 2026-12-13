"""The seventh run exposed workflow tasks masquerading as research and wrong ordering."""
import pytest

from src.agents.protocol import RunBudget, TaskBudget, UsageRecord
from src.agents.supervisor import ResearchBrief, SubQuestion, SupervisorAgent
from team_run_stub import bare_team_run


def test_automatic_publication_tasks_are_not_scientific_questions():
    brief = SupervisorAgent().brief("研究卫星通信对渔业的作用，产出完整论文", project_id="p", problem_id="q")
    workflow = [q for q in brief.subquestions if q.owner in {"writing", "review"}]
    assert workflow and all(q.to_dict().get("purpose") == "workflow" for q in workflow)


def test_parameter_and_validation_work_wait_for_their_registered_inputs():
    brief = ResearchBrief(subquestions=[
        SubQuestion(subquestion_id="background", statement="研究边界", kind="literature_synthesis", owner="evidence"),
        SubQuestion(subquestion_id="model", statement="需求公式", kind="model_construction", owner="modeling"),
        SubQuestion(subquestion_id="parameters", statement="参数可得性", kind="data_availability", owner="evidence"),
        SubQuestion(subquestion_id="validate", statement="验证公式", kind="validation_plan", owner="validation"),
    ])
    plan = SupervisorAgent().plan(brief)
    ids = {t["subquestion"]: t["task_id"] for t in plan.tasks}
    assert ids["parameters"] not in plan.ready([])
    assert ids["validate"] not in plan.ready([])
    assert ids["model"] in plan.edges[ids["parameters"]]
    assert ids["model"] in plan.edges[ids["validate"]]
    assert ids["parameters"] not in plan.edges[ids["model"]]


def test_declared_dependencies_override_generic_role_order_even_for_later_questions():
    brief = ResearchBrief(subquestions=[
        SubQuestion(subquestion_id="model", statement="由业态推算容量", owner="modeling", kind="model_construction", depends_on=["mechanism"]),
        SubQuestion(subquestion_id="mechanism", statement="先识别业态机制", owner="reasoning", kind="mechanism"),
    ])
    plan = SupervisorAgent().plan(brief)
    ids = {t["subquestion"]: t["task_id"] for t in plan.tasks}
    assert plan.edges[ids["model"]] == [ids["mechanism"]]
    assert ids["model"] not in plan.edges[ids["mechanism"]]
    assert ids["mechanism"] in plan.ready([])


def test_invalid_dependency_cycle_is_not_silently_replaced():
    brief = ResearchBrief(subquestions=[
        SubQuestion(subquestion_id="a", statement="A", owner="modeling", depends_on=["b"]),
        SubQuestion(subquestion_id="b", statement="B", owner="reasoning", depends_on=["a"]),
    ])
    with pytest.raises(ValueError, match="循环"):
        SupervisorAgent().plan(brief)


def test_hypothesis_development_precedes_quantification_but_formal_proof_waits_for_model():
    brief = ResearchBrief(subquestions=[
        SubQuestion(subquestion_id="mechanism", statement="业态机制", owner="reasoning", kind="mechanism"),
        SubQuestion(subquestion_id="model", statement="需求推算", owner="modeling", kind="model_construction"),
        SubQuestion(subquestion_id="proof", statement="验证推导", owner="reasoning", kind="existence_proof"),
    ])
    plan = SupervisorAgent().plan(brief)
    ids = {t["subquestion"]: t["task_id"] for t in plan.tasks}
    assert ids["mechanism"] in plan.edges[ids["model"]]
    assert ids["model"] in plan.edges[ids["proof"]]
    assert ids["model"] not in plan.edges[ids["mechanism"]]


def test_unused_reservation_returns_to_run_and_zero_balance_cannot_be_unlimited():
    budget = RunBudget(total=TaskBudget(max_llm_calls=5, max_tokens=1000))
    grant, _ = budget.allocate(TaskBudget(), "first")
    repeated, _ = budget.allocate(TaskBudget(), "first")
    assert repeated.max_llm_calls == grant.max_llm_calls and len(budget.allocations) == 1
    budget.settle("first", UsageRecord(llm_calls=2, input_tokens=80, output_tokens=20))
    assert budget.allocated.max_llm_calls == 2 and budget.allocated.max_tokens == 100
    second, _ = budget.allocate(TaskBudget(), "second")
    assert second.max_llm_calls == 3 and second.max_tokens == 900
    with pytest.raises(ValueError, match="耗尽"):
        budget.allocate(TaskBudget(), "third")


def test_executor_settles_actual_usage_and_blocks_without_calling_after_limit():
    from src.agents.protocol import AgentResult, AgentTask
    from src.agents.runtime import AgentRuntime, InProcessExecutor
    calls = []

    class Agent:
        role = "writing"

        def run(self, task, context, runtime):
            calls.append(task.task_id)
            return AgentResult(task_id=task.task_id, agent="writing", outcome="completed",
                               summary="one call", usage=UsageRecord(llm_calls=1))

    runtime = AgentRuntime(run_budget=RunBudget(total=TaskBudget(max_llm_calls=2)))
    executor = InProcessExecutor(runtime)
    executor.register(Agent())
    for _ in range(2):
        assert executor.execute(AgentTask(agent="writing", objective="test")).outcome.value == "completed"
    assert executor.execute(AgentTask(agent="writing", objective="third")).payload["budget_exhausted"]
    assert len(calls) == 2 and not runtime.run_budget.reservations


def test_timed_out_submitted_calls_do_not_replenish_finite_run_budget():
    budget = RunBudget(total=TaskBudget(max_llm_calls=2, max_tokens=1000, max_cost_usd=1))
    budget.allocate(TaskBudget(), "failed")
    budget.settle("failed", UsageRecord(llm_calls=0), model_attempts=2)
    assert budget.allocated.max_llm_calls == 2
    assert budget.allocated.max_tokens == 1000 and budget.allocated_cost_usd == 1
    assert "failed" in budget.unaccounted_usage


def test_checkpoint_continuation_requires_progress_and_preserves_same_task():
    from types import SimpleNamespace
    from src.agents.protocol import AgentTask, AgentResult
    from src.agents.runtime import CancelToken
    from src.graph.research_graph import TeamLoopState

    brief = ResearchBrief(project_id="p", problem_id="q")
    task = AgentTask(agent="writing", objective="写论文")
    plan = SupervisorAgent().plan(brief)
    plan.add_task(task)
    state = TeamLoopState(brief=brief, plan=plan, rounds=4)
    team = bare_team_run()
    team.cancel = CancelToken()
    team.max_rounds = 12
    team.runtime = SimpleNamespace(run_budget=None, emit=lambda *args: None)
    team.save_state = lambda: True
    result = AgentResult(task_id=task.task_id, agent="writing", outcome="partial",
                         payload={"pending_resume": True, "deferred_kind": "deadline",
                                  "checkpoint_progress": {"signature": "same-input", "completed": 3, "total": 7}})
    assert team._recover_checkpoint_task(task, result, state)
    assert plan.tasks[0]["task_id"] == task.task_id and plan.tasks[0]["attempt"] == 2
    assert team._recover_checkpoint_task(task, result, state)
    assert not team._recover_checkpoint_task(task, result, state)
    result.payload["checkpoint_progress"]["completed"] = 4
    assert team._recover_checkpoint_task(task, result, state)
    team.runtime.run_budget = RunBudget(total=TaskBudget(max_llm_calls=1), allocated=TaskBudget(max_llm_calls=1))
    assert not team._recover_checkpoint_task(task, result, state)


def test_total_wall_window_is_not_reset_by_task_continuation():
    from types import SimpleNamespace
    team = bare_team_run()
    team.runtime = SimpleNamespace(run_budget=RunBudget(total=TaskBudget(max_seconds=20)))
    team._elapsed_base, team._clock_started = 21, None
    assert "max_seconds" in team._budget_exhausted()


def test_task_window_checkpoint_continues_then_reaches_independent_review():
    from types import SimpleNamespace
    from src.agents.protocol import AgentTask, AgentResult
    from src.agents.runtime import CancelToken
    from src.agents.supervisor import TeamPlan
    from src.graph.research_graph import TeamLoopState, TeamRunOutcome
    from src.publication.manuscript_state import manuscript_identity

    brief = ResearchBrief(main_question="星网渔业", deliverables=["full_paper"])
    from src.utils.network_budget import evidence_model_limit
    source = AgentTask(agent="evidence", objective="未执行的补检索")
    writer = AgentTask(agent="writing", objective="写稿", depends_on=[source.task_id])
    reviewer = AgentTask(agent="review", objective="审稿", depends_on=[writer.task_id])
    plan = TeamPlan()
    for task in (source, writer, reviewer):
        plan.add_task(task)
    team = bare_team_run()
    team.loop = TeamLoopState(brief=brief, plan=plan)
    team.outcome = TeamRunOutcome(run_id="r")
    team.prepare = lambda: None
    team.cancel = CancelToken()
    team.runtime = SimpleNamespace(run_budget=None, emit=lambda *args: None,
                                   network_state=SimpleNamespace(evidence_model_attempts=evidence_model_limit()))
    team.max_rounds, team.max_review_revisions = 12, 2
    # The contribution gate has its own tests; this one checks the task window
    # checkpoint still reaches independent review.
    team._route_paper = lambda decision: decision
    team.supervisor = SupervisorAgent()
    team.save_state = lambda **kwargs: True
    team._enqueue_unverified_formal_claims = lambda: None
    team._refresh_retry_allowance = lambda *args: None
    manuscript = {}
    team._latest_manuscript = lambda: manuscript
    calls = []

    def execute(task, results):
        calls.append((task.task_id, task.agent))
        if len(calls) == 1:
            return AgentResult(task_id=task.task_id, agent="writing", outcome="partial", payload={
                "pending_resume": True, "deferred_kind": "deadline",
                "checkpoint_progress": {"signature": "body-input", "completed": 3, "total": 7}})
        if task.agent == "writing":
            manuscript.update(manuscript_id="ms", version=1, title="有限结论", sections=[{"blocks": [{"text": "有边界的推导"}]}])
            return AgentResult(task_id=task.task_id, agent="writing", outcome="completed", payload={"manuscript": manuscript})
        return AgentResult(task_id=task.task_id, agent="review", outcome="completed", payload={
            "semantic_reviewed": True, "accepted": True, "reviewed_manuscript": manuscript_identity(manuscript)})

    team._execute_one = execute
    assert team.step() and not team.loop.finished
    assert team.step() and not team.loop.finished
    assert team.step()
    assert calls == [(writer.task_id, "writing"), (writer.task_id, "writing"), (reviewer.task_id, "review")]


def test_persisted_run_budget_and_elapsed_usage_survive_restore(tmp_path):
    from src.agents.runtime import AgentRuntime
    from src.agents.supervisor import TeamPlan
    from src.graph.research_graph import TeamRun
    from src.research.task_store import TaskStore

    store = TaskStore("p", db_path=str(tmp_path / "run-budget.sqlite"))
    try:
        run = TeamRun(project_id="p", problem_id="q", run_id="r", task_store=store,
                      supervisor=SupervisorAgent(), runtime=AgentRuntime(),
                      run_budget=RunBudget(total=TaskBudget(max_llm_calls=5, max_seconds=600)))
        run.loop.brief = ResearchBrief(project_id="p", problem_id="q")
        run.loop.plan = TeamPlan()
        run.loop.finished = True
        run._elapsed_base = 120
        run.runtime.run_budget.allocate(TaskBudget(), "done")
        run.runtime.run_budget.settle("done", UsageRecord(llm_calls=3))
        assert run.save_state(status="partial")
        restored = TeamRun(project_id="p", problem_id="q", run_id="r", task_store=store,
                           supervisor=SupervisorAgent(), runtime=AgentRuntime())
        assert restored.restore_state()
        assert restored.runtime.run_budget.total.max_llm_calls == 5
        assert restored.runtime.run_budget.allocated.max_llm_calls == 3
        assert restored._elapsed_seconds() == 120
    finally:
        store.close()
