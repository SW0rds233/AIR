import json
import threading
import time
from types import SimpleNamespace

from src import config
from src.agents.protocol import AgentTask, ContextPack, UsageRecord
from src.agents.review import ReviewAgent
from src.publication.review_batches import ReviewBatch, ReviewCheckpointService
from src.research.store import ResearchStore
from src.utils.network_budget import NetworkBudget, current_budget, task_network_budget


def setup_review(monkeypatch, store, clock, *, n=6):
    agent = ReviewAgent()
    state = dict(active=0, peak=0, calls=[], events=[])
    lock = threading.Lock()
    segments = [dict(segment_id=f"b{i}:0:10", block_id=f"b{i}", text=f"第{i}项观测尚待核查。",
                     offset=0, refs=[], ref_kinds=[]) for i in range(n)]
    pages = [(ReviewBatch("content", segments=[s]), s["block_id"]) for s in segments]
    context = ContextPack(objects={"manuscript": [{"sections": [{"blocks": segments}]}]})
    monkeypatch.setattr("src.agents.review._content_review_pages", lambda *a, **kw: pages)

    def model(task, runtime, tools, usage, messages, **kwargs):
        prompt = messages[-1].content
        assert current_budget() is clock
        digest = []
        with lock:
            state["active"] += 1
            state["peak"] = max(state["active"], state["peak"])
            state["calls"].append(prompt)
        try:
            if hook := state.get("before_read"):
                hook(prompt)
            if prompt in {s["block_id"] for s in segments}:
                i = int(prompt[1:])
                time.sleep(0.08 if i % 3 == 0 else 0.04)
                s = segments[i]
                digest = [{**s, "quoted_text": s["text"], "statement": f"需要独立核实第{i}项观测。"}]
            else:
                with lock:
                    assert len({data["batch_id"] for kind, data in state["events"]
                                if kind == "review_batch_completed" and data["kind"] == "content"}) == n
            usage.llm_calls += 1
            return json.dumps({"category_scores": dict.fromkeys(
                ["science", "fidelity", "citation", "readability", "completeness"], 90),
                "issues": [], "unresolved": [], "consistency_digest": digest}), []
        finally:
            with lock:
                state["active"] -= 1

    monkeypatch.setattr(agent, "tool_loop", model)
    def emit(kind, data):
        state["events"].append((kind, data))
        if hook := state.get("on_event"):
            hook(kind, data)
    runtime = SimpleNamespace(llm_available=lambda *_: True, emit=emit,
        review_checkpoint_service=lambda **kw: ReviewCheckpointService(store=store, **kw))
    def run(max_calls=0):
        task = AgentTask(task_id="review", agent="review", objective="审阅",
                         budget={"max_llm_calls": max_calls})
        with task_network_budget(clock):
            return agent._run_batched(task, context, runtime, UsageRecord(), [], limit=6000)
    return run, state, pages


def test_independent_pages_overlap_and_certified_pages_survive_restart(monkeypatch, tmp_path):
    monkeypatch.setattr(config, "REVIEW_PARALLELISM", 3, raising=False)
    with ResearchStore("p", tmp_path / "r.sqlite") as store:
        run, state, pages = setup_review(monkeypatch, store, NetworkBudget(seconds=600))
        result = run()
        assert state["peak"] == 3
        coverage = result.payload["review_coverage"]
        assert coverage["status"] == "complete"
        assert coverage["completed_batch_ids"][:len(pages)] == [p.key for p, _ in pages]
        assert result.usage.llm_calls == len(state["calls"]) == coverage["total"]
        second = run()
        assert second.usage.llm_calls == 0
        assert len(second.payload["review_coverage"]["reused_batch_ids"]) == coverage["total"]


def test_deadline_tail_keeps_pages_pending_without_starting_new_model_read(monkeypatch, tmp_path):
    clock = NetworkBudget(seconds=1800, started=time.monotonic() - 1720)
    with ResearchStore("p", tmp_path / "r.sqlite") as store:
        run, state, pages = setup_review(monkeypatch, store, clock, n=2)
        result = run()
        assert not state["calls"]
        assert result.payload["score"] is None
        assert result.payload["review_coverage"]["pending_batch_ids"] == [p.key for p, _ in pages]
        assert not result.payload["review_coverage"]["failed_batch_ids"]


def test_small_review_allowance_cannot_be_reused_by_parallel_workers(monkeypatch, tmp_path):
    with ResearchStore("p", tmp_path / "r.sqlite") as store:
        run, state, pages = setup_review(monkeypatch, store, NetworkBudget(seconds=600))
        first = run(max_calls=2)
        assert first.usage.llm_calls == len(state["calls"]) == 2
        assert first.payload["score"] is None
        resumed = run()
        assert resumed.payload["review_coverage"]["status"] == "complete"
        assert len(resumed.payload["review_coverage"]["reused_batch_ids"]) == 2


def test_cancellation_preserves_completed_sibling_and_reports_pending_pages(monkeypatch, tmp_path):
    from src.agents.runtime import TaskCancelled

    certified = threading.Event()
    def cancel_after_checkpoint(prompt):
        if prompt != "b0":
            assert certified.wait(3)
            raise TaskCancelled("用户停止")

    with ResearchStore("p", tmp_path / "r.sqlite") as store:
        run, state, pages = setup_review(monkeypatch, store, NetworkBudget(seconds=600))
        state["before_read"] = cancel_after_checkpoint
        state["on_event"] = lambda kind, data: certified.set() if kind == "review_batch_completed" else None
        stopped = run()
        assert stopped.payload["score"] is None
        assert stopped.payload["review_coverage"]["completed_batch_ids"] == [pages[0][0].key]
        assert stopped.payload["review_coverage"]["pending_batch_ids"] == [p.key for p, _ in pages[1:]]
        del state["before_read"]
        resumed = run()
        assert resumed.payload["review_coverage"]["reused_batch_ids"] == [pages[0][0].key]


def test_concurrent_model_attempts_and_events_belong_to_their_own_page():
    from src.agents.review_dispatch import PageReview, dispatch_pages
    from src.agents.runtime import AgentRuntime
    from src.utils.network_budget import model_call

    task = AgentTask(task_id="review", agent="review", objective="审阅")
    runtime = AgentRuntime()
    clock = NetworkBudget(seconds=600)
    barrier = threading.Barrier(3)
    entries = [(SimpleNamespace(key=f"page-{i}"), i + 1) for i in range(3)]
    def read(batch, calls, task, usage, stop_calls, meter):
        barrier.wait(timeout=3)
        for i in range(calls):
            model_call(lambda: runtime.emit("model_read", {}), timeout=1, phase="llm")
            usage.llm_calls += 1
        return PageReview(response={"measured": meter.attempts})

    total = UsageRecord()
    with task_network_budget(clock):
        outcomes = dispatch_pages(entries, task=task, usage=total, workers=3, review=read, on_complete=lambda *_: None)
    assert [o.response["measured"] for o in outcomes] == [1, 2, 3]
    assert total.llm_calls == clock.model_attempts == clock.logical_model_calls == 6
    assert sorted(e["payload"]["review_batch_id"] for e in runtime.events if e["kind"] == "model_read") == [
        "page-0", "page-1", "page-1", "page-2", "page-2", "page-2"]


def test_concurrent_pages_cannot_spend_the_same_remaining_model_calls():
    from src.agents.review_dispatch import PageReview, dispatch_pages

    task = AgentTask(agent="review", objective="审阅", budget={"max_llm_calls": 12})
    barrier = threading.Barrier(3)
    def read(batch, prompt, reserved, usage, cached_only, meter):
        if cached_only:
            return PageReview()
        barrier.wait(timeout=3)
        while not reserved.budget.exceeded_by(usage):
            usage.llm_calls += 1
        return PageReview(response={"calls": usage.llm_calls})

    total = UsageRecord()
    entries = [(SimpleNamespace(key=str(i)), "") for i in range(6)]
    result = dispatch_pages(entries, task=task, usage=total, workers=3, review=read, on_complete=lambda *_: None)
    assert total.llm_calls == 12
    assert [r.response for r in result] == [{"calls": 4}] * 3 + [None] * 3


def test_failed_repairs_are_charged_to_the_original_task_allowance():
    from src.agents.review_dispatch import PageReview, dispatch_pages
    from src.agents.runtime import AgentRuntime
    from src.utils.network_budget import ModelBudgetExceeded

    class Provider:
        def invoke(self, purpose):
            if purpose == "correct":
                raise ValueError("provider rejected the field correction")
            return SimpleNamespace(content="{}")

    runtime = AgentRuntime(llm_factory=lambda _: Provider())
    task = AgentTask(agent="review", objective="审阅", budget={"max_llm_calls": 8})
    usage, network = UsageRecord(), NetworkBudget(seconds=600)
    def read(batch, prompt, page_task, local, cached_only, meter):
        if not cached_only:
            model = runtime.llm(page_task, local, stage="review")
            model.invoke("read")
            if not page_task.budget.exceeded_by(local, include_tools=False):
                try:
                    model.invoke("correct")
                except (ValueError, ModelBudgetExceeded):
                    pass
        return PageReview(failed=True)

    entries = [(SimpleNamespace(key=str(i)), "") for i in range(8)]
    with task_network_budget(network):
        dispatch_pages(entries, task=task, usage=usage, workers=3, review=read, on_complete=lambda *_: None)
    assert network.model_attempts == network.logical_model_calls == 8
    assert usage.llm_calls < network.model_attempts


def test_transport_retry_cannot_reuse_a_spent_page_slot():
    from src.utils.network_budget import ModelBudgetExceeded, model_call, page_model_meter
    import pytest

    network = NetworkBudget(seconds=600)
    def dropped():
        raise ConnectionError("connection interrupted after send")
    with task_network_budget(network), page_model_meter("content", attempt_limit=1) as page:
        with pytest.raises(ModelBudgetExceeded):
            model_call(dropped, timeout=2, phase="llm")
        assert network.model_attempts == network.logical_model_calls == page.attempts == 1
        assert network.retry_attempts == 0


def test_role_limits_attempts_when_every_paid_page_needs_a_failed_digest_repair(monkeypatch, tmp_path):
    from src.agents.runtime import AgentRuntime

    segments = [{"block_id": f"b{i}", "segment_id": f"b{i}:0:4", "offset": 0,
                 "text": "仍需观测。"} for i in range(8)]
    pages = [(ReviewBatch("content", segments=[s]), "read") for s in segments]
    monkeypatch.setattr("src.agents.review._content_review_pages", lambda *_a, **_k: pages)
    scores = dict.fromkeys(("science", "fidelity", "citation", "readability", "completeness"), 85)
    class Provider:
        def invoke(self, messages):
            if messages[-1].content != "read":
                raise ValueError("simulated rejected digest repair")
            return SimpleNamespace(content=json.dumps({"issues": [], "category_scores": scores, "consistency_digest": []}))

    runtime = AgentRuntime(llm_factory=lambda _: Provider())
    task = AgentTask(agent="review", objective="审阅", budget={"max_llm_calls": 8})
    network = NetworkBudget(role="review", seconds=600)
    ctx = ContextPack(objects={"manuscript": [{"sections": [{"blocks": segments}]}]})
    with ResearchStore("p", tmp_path / "limits.sqlite") as store, task_network_budget(network):
        runtime.research_store = store
        result = ReviewAgent()._run_batched(task, ctx, runtime, UsageRecord(), [], limit=6000)
    assert result.payload["score"] is None and not result.payload["semantic_reviewed"]
    assert 0 < result.usage.llm_calls < network.logical_model_calls == network.model_attempts == 8
    assert len([e for e in runtime.events if e["kind"] == "llm_started"]) == 8
