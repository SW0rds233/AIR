"""Exercise the actual step path, not just the otherwise unreachable retry helper."""
from types import SimpleNamespace
import pytest

from src.agents.protocol import AgentTask, AgentResult
from src.agents.runtime import CancelToken
from src.agents.supervisor import ResearchBrief, SupervisorAgent, TeamPlan
from src.graph.research_graph import TeamLoopState, TeamRunOutcome, _review_recovery
from src.publication.manuscript_state import manuscript_identity
from team_run_stub import bare_team_run


@pytest.mark.parametrize("failure", ["recoverable", "permanent", "quota", "account"])
def test_review_failure_reaches_bounded_retry_instead_of_finishing_first(failure):
    draft = {"manuscript_id": "ms", "version": 1, "sections": [{"blocks": [{"text": "当前正文"}]}]}
    task = AgentTask(agent="review", objective="独立审阅")
    plan = TeamPlan()
    plan.add_task(task)
    run = bare_team_run()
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
    def finish(state, reason, **kwargs):
        state.stop_reason = reason
        state.finished = True
    run._finish = finish
    calls = []

    def execute(task, _):
        calls.append(task.agent)
        good = len(calls) > 1 and failure in {"recoverable", "account"}
        if failure == "account" and not good:
            return AgentResult(task_id=task.task_id, agent="review", outcome="blocked",
                failure_reason="HTTP 402", payload={"pending_resume": True, "deferred_kind": "review_account",
                    "recovery_required": "审阅服务商返回 HTTP 402（余额不足），已核准 32/62 批",
                    "review_coverage": {"signature": "same", "completed": 32, "total": 62}})
        return AgentResult(task_id=task.task_id, agent="review", outcome="completed" if good else "partial",
            payload={"semantic_reviewed": good, "accepted": good,
                     "reviewed_manuscript": manuscript_identity(draft),
                     **({} if good else {"recovery_required": "格式与定位无效，需有界复核",
                                          "recovery_blocked": failure == "quota"})})

    run._execute_one = execute
    if failure == "account":
        assert not run.step() and run.loop.finished and not run.loop.pending_retries
        assert "HTTP 402" in run.loop.stop_reason and "32/62" in run.loop.stop_reason
        assert "checkpoint_resume" not in run.loop.plan.tasks[0]["hints"]
        run.run_id = "run"
        assert run.reopen_deferred()
        assert run.step()
        assert calls == ["review", "review"] and list(run.loop.results) == [task.task_id]
        return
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
    assert result.pending_resume and result.payload["deferred_kind"] == "review_account"
    assert not result.followup_needs


def test_balance_failure_preserves_certified_pages_and_blocks_delivery(monkeypatch, tmp_path):
    from src import config
    from src.research.delivery import apply_review_gate
    from src.research.store import ResearchStore
    from src.utils.network_budget import NetworkBudget
    from test_round16_review_dispatch import setup_review

    monkeypatch.setattr(config, "REVIEW_PARALLELISM", 1)
    with ResearchStore("p", tmp_path / "review.db") as store:
        run, state, pages = setup_review(monkeypatch, store, NetworkBudget(seconds=600), n=4)
        def fail(prompt):
            if prompt == "b1":
                raise RuntimeError("Error code: 402 - {'code': 30001, 'message': "
                                   "'Sorry, your account balance is insufficient'}")
        state["before_read"] = fail
        failed = run()
        assert state["calls"] == ["b0", "b1"]
        assert failed.payload["deferred_kind"] == "review_account"
        reason = failed.payload["recovery_required"]
        assert "402" in reason and "余额" in reason and "1/4" in reason
        delivery = apply_review_gate({"accepted": False, "level": "研究备忘录"}, failed.payload)
        assert reason in delivery["blocking"]
        assert failed.payload["review_coverage"]["completed_batch_ids"] == [pages[0][0].key]
        del state["before_read"]
        resumed = run()
        assert resumed.payload["review_coverage"]["status"] == "complete"
        assert resumed.payload["review_coverage"]["reused_batch_ids"] == [pages[0][0].key]


@pytest.mark.parametrize("status,blocked", [(401, True), (402, True), (403, True), (429, False), (503, False)])
def test_provider_http_status_applies_across_review_pages(status, blocked):
    import httpx
    from src.utils.network_budget import (NetworkBudget, ReviewAccountState, ReviewAccountError,
        model_call, page_model_meter, review_account_reason, task_network_budget)

    req = httpx.Request("POST", "https://example.test/review")
    response = httpx.Response(status, request=req)
    error = httpx.HTTPStatusError("Request rejected", request=req, response=response)
    wrapped = RuntimeError("SDK request failed")
    wrapped.__cause__ = error
    account = ReviewAccountState()
    budget = NetworkBudget(seconds=120)
    def fail():
        raise wrapped
    with task_network_budget(budget), page_model_meter("first", account=account):
        with pytest.raises((RuntimeError, ReviewAccountError)):
            model_call(fail, timeout=10, phase="llm")
    assert bool(account.reason) is blocked
    assert (str(status) in review_account_reason(wrapped)) is blocked
    with task_network_budget(budget), page_model_meter("second", account=account):
        if blocked:
            with pytest.raises(ReviewAccountError):
                model_call(lambda: pytest.fail("unexpected upstream call"), timeout=10, phase="llm")
            assert budget.model_attempts == 1
        else:
            assert model_call(lambda: "retry allowed", timeout=10, phase="llm") == "retry allowed"
