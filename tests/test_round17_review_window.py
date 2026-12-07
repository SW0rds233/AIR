from types import SimpleNamespace

import pytest

from src.agents.protocol import AgentResult, AgentTask, RunBudget, TaskBudget
from src.agents.runtime import CancelToken
from src.agents.supervisor import ResearchBrief, TeamPlan, SupervisorAgent, assignment_key
from src.graph.research_graph import TeamLoopState, TeamRun, TeamRunOutcome


@pytest.mark.parametrize("remaining,should_start", [(202, True), (42, False), (6.9, False)])
def test_checkpoint_dispatch_uses_actual_paid_page_duration(remaining, should_start):
    task = AgentTask(agent="review", objective="续审正文", budget={"max_wall_seconds": 1800})
    plan = TeamPlan()
    plan.add_task(task)
    coverage = {"status": "incomplete", "signature": "same", "completed": 35, "total": 42,
                "page_timing": {"count": 39, "elapsed_seconds": 6508.5}}
    previous = AgentResult(task_id=task.task_id, agent="review", outcome="partial",
                           payload={"pending_resume": True, "review_coverage": coverage})
    run = TeamRun.__new__(TeamRun)
    run.loop = TeamLoopState(brief=ResearchBrief(main_question="研究"), plan=plan,
                             results={task.task_id: previous})
    run.loop.pending_retries.add(assignment_key(run.loop.brief, task.agent, task.objective))
    run.outcome = TeamRunOutcome(run_id="r")
    run.runtime = SimpleNamespace(run_budget=RunBudget(total=TaskBudget(max_seconds=5400)),
                                  emit=lambda *args: None)
    run._elapsed_seconds = lambda: 5400 - remaining
    run.cancel = CancelToken()
    run.prepare = run._enqueue_unverified_formal_claims = lambda: None
    run.save_state = lambda **kwargs: None
    run.supervisor = SupervisorAgent()
    run.max_rounds, run.max_review_revisions = 20, 2
    run._finish = lambda state, reason, **kw: setattr(state, "stop_reason", reason)
    calls = []
    def execute(dispatched, results):
        calls.append(dispatched.task_id)
        return previous
    run._execute_one = execute
    run.step()
    assert calls == ([task.task_id] if should_start else [])
    if not should_start:
        assert "剩余预算不足以完成审阅" in run.loop.stop_reason
        assert "35/42" in run.loop.stop_reason


def test_progress_delivery_preview_reports_full_counts():
    from src.utils.event_redaction import redact_event_payload

    payload = {"blocking": [f"issue-{i}" for i in range(89)], "unresolved": ["gap"] * 9}
    preview = redact_event_payload("delivery_assessed", payload)
    journal = redact_event_payload("delivery_assessed", preview)
    assert len(journal["blocking"]) == 30
    assert (journal["blocking_count"], journal["unresolved_count"]) == (89, 9)


def test_admitted_page_can_finish_a_short_check_when_another_page_would_not_fit():
    from src.utils.network_budget import review_call_fits, review_page_window

    timing = {"count": 39, "elapsed_seconds": 6508.5}
    assert review_page_window(timing, 300, 1800) == pytest.approx(200.26, abs=0.1)
    tail = SimpleNamespace(seconds=1800, remaining=lambda: 42)
    assert tail.remaining() < review_page_window(timing, 300, 1800)
    assert review_call_fits(tail, 300)
