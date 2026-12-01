"""Exercise the actual step path, not just the otherwise unreachable retry helper."""
from types import SimpleNamespace
import pytest

from src.agents.protocol import AgentTask, AgentResult
from src.agents.runtime import CancelToken
from src.agents.supervisor import ResearchBrief, SupervisorAgent, TeamPlan
from src.graph.research_graph import TeamRun, TeamLoopState, TeamRunOutcome, _review_recovery
from src.publication.manuscript_state import manuscript_identity


@pytest.mark.parametrize("failure", ["recoverable", "permanent", "quota"])
def test_review_failure_reaches_bounded_retry_instead_of_finishing_first(failure):
    draft = {"manuscript_id": "ms", "version": 1, "sections": [{"blocks": [{"text": "当前正文"}]}]}
    task = AgentTask(agent="review", objective="独立审阅")
    plan = TeamPlan()
    plan.add_task(task)
    run = TeamRun.__new__(TeamRun)
    run.loop = TeamLoopState(brief=ResearchBrief(main_question="研究", deliverables=["full_paper"]), plan=plan)
    run.outcome = TeamRunOutcome(run_id="run")
    run.prepare = lambda: None
    run.save_state = lambda **kwargs: True
    run.cancel = CancelToken()
    run.runtime = SimpleNamespace(run_budget=None, emit=lambda *args: None)
    run.max_rounds, run.max_review_revisions = 12, 2
    run.supervisor = SupervisorAgent()
    run._enqueue_unverified_formal_claims = lambda: None
    run._refresh_retry_allowance = lambda *args: None
    run._latest_manuscript = lambda: draft
    run._finish = lambda state, reason, **kwargs: setattr(state, "finished", True)
    calls = []

    def execute(task, _):
        calls.append(task.agent)
        good = len(calls) > 1 and failure == "recoverable"
        return AgentResult(task_id=task.task_id, agent="review", outcome="completed" if good else "partial",
            payload={"semantic_reviewed": good, "accepted": good,
                     "reviewed_manuscript": manuscript_identity(draft),
                     **({} if good else {"recovery_required": "格式与定位无效，需有界复核",
                                          "recovery_blocked": failure == "quota"})})

    run._execute_one = execute
    if failure == "quota":
        assert not run.step() and run.loop.finished
        assert calls == ["review"]
        return
    assert run.step() and not run.loop.finished
    assert run.step()
    assert calls == ["review", "review"]
    if failure == "permanent":
        assert not run.step() and run.loop.finished
        assert calls == ["review", "review"]


@pytest.mark.parametrize("fingerprinted", [False, True])
def test_failed_checkpoint_attempts_count_as_one_review_for_format_recovery(fingerprinted):
    draft = {"manuscript_id": "ms", "version": 1, "sections": []}
    state = TeamLoopState()
    task = AgentTask(agent="review", objective="首审")
    payload = {"semantic_reviewed": False}
    if fingerprinted:
        payload["reviewed_manuscript"] = manuscript_identity(draft)
    state.results[task.task_id] = AgentResult(
        task_id=task.task_id, agent="review", outcome="partial", payload=payload)
    order = [task.task_id, task.task_id, task.task_id]
    retry, reason = _review_recovery(state, order, draft)
    assert retry is not None and not reason
    state.results[retry.task_id] = AgentResult(
        task_id=retry.task_id, agent="review", outcome="partial", payload=payload)
    order.append(retry.task_id)
    retry, reason = _review_recovery(state, order, draft)
    assert retry is None and "连续两次无效" in reason


@pytest.mark.parametrize("batched", [False, True])
def test_review_quota_never_becomes_checkpoint_retry(monkeypatch, batched):
    from src.agents.review import ReviewAgent
    from src.agents.protocol import ContextPack, UsageRecord
    agent = ReviewAgent()
    def unavailable(*args, **kwargs):
        raise RuntimeError("insufficient_quota")
    monkeypatch.setattr(agent, "tool_loop", unavailable)
    runtime = SimpleNamespace(llm_available=lambda *_: True, emit=lambda *_: None)
    text = "正文" * (9000 if batched else 5)
    context = ContextPack(objects={"manuscript": [{"manuscript_id": "ms", "sections": [
        {"heading": "结果", "blocks": [{"block_id": "b", "text": text}]}]}]})
    result = agent._run(AgentTask(agent="review", objective="独立审阅"), context, runtime, UsageRecord(), [])
    assert result.payload["recovery_blocked"]
    assert not result.pending_resume and not result.followup_needs
