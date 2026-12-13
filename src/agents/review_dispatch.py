"""Run independent review pages concurrently while preserving the plan's order."""
from __future__ import annotations

from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from collections import deque
from contextvars import copy_context
from dataclasses import dataclass, field

from src.agents.protocol import UsageRecord
from src.agents.runtime import TaskCancelled
from src.utils.network_budget import ReviewAccountState, current_budget, page_model_meter


@dataclass
class PageReview:
    response: dict | None = None
    reused: bool = False
    verified_hash: str = ""
    repair_progress_hash: str = ""
    errors: list[str] = field(default_factory=list)
    failed: bool = False
    repeated: list[str] = field(default_factory=list)
    halt: bool = False
    recovery_reason: str = ""
    recovery_blocked: bool = False
    account_reason: str = ""
    metrics: dict = field(default_factory=dict)
    spent_calls: int = 0


def dispatch_pages(entries, *, task, usage, workers, review, on_complete, stop_calls=False, previous_attempts=0,
                   interleave_kinds=False):
    """Checkpoint writes happen in review(); only aggregation uses plan order.

    Token, cost and tool budgets depend on actual replies. Keep those tasks on
    one lane; finite model-call slots can be reserved before a page starts.
    """
    budget = task.budget
    network = current_budget()
    spent = max(previous_attempts, usage.llm_calls, network.model_attempts if network else 0)
    if budget.max_tool_calls or budget.max_tokens or budget.max_cost_usd is not None:
        workers = 1
    elif budget.max_llm_calls:
        # A material page can search and read, produce its structured answer,
        # and need an anchor correction. Avoid fragmenting a small allowance.
        workers = min(workers, max(1, (budget.max_llm_calls - spent) // 4))
    scheduled, results = [], []
    queues, ready = {}, deque()

    def enqueue(new_entries):
        for batch, prompt in new_entries:
            kind = batch.kind if interleave_kinds else None
            queue = queues.setdefault(kind, deque())
            if not queue:
                ready.append(kind)
            queue.append(len(scheduled))
            scheduled.append((batch, prompt))
            results.append(None)

    enqueue(entries)
    active = {}
    reserved = 0
    account = ReviewAccountState()

    def execute(batch, prompt, page_task, local, cached_only, allowance):
        before = local.llm_calls
        with page_model_meter(batch.key, attempt_limit=allowance, account=account) as meter:
            try:
                outcome = review(batch, prompt, page_task, local, cached_only, meter)
            except TaskCancelled as error:
                # In-flight siblings can still return paid checkpoints. The
                # task runner stamps cancellation after receiving their coverage.
                outcome = PageReview(halt=True, recovery_reason=str(error))
            outcome.spent_calls = max(meter.attempts, local.llm_calls - before)
            return outcome

    with ThreadPoolExecutor(max_workers=workers, thread_name_prefix="review-page") as pool:
        try:
            while ready or active:
                while ready and len(active) < workers:
                    free = workers - len(active)
                    room = budget.max_llm_calls - spent - reserved
                    if budget.max_llm_calls and room <= 0 and active and not stop_calls:
                        break
                    cached_only = (stop_calls or bool(account.reason) or bool(budget.max_llm_calls and room <= 0)
                                   or bool(budget.exceeded_by(usage, include_tools=False)))
                    # In serial mode existing usage is available to every guard.
                    page_task, local, allowance = task, usage, 0
                    if budget.max_llm_calls and not cached_only:
                        allowance = (room + free - 1) // free
                        reserved += allowance
                    if workers > 1:
                        local = UsageRecord()
                        if allowance:
                            page_task = task.model_copy(update={"budget": budget.model_copy(
                                update={"max_llm_calls": allowance})})
                    kind = ready.popleft()
                    index = queues[kind].popleft()
                    if queues[kind]:
                        ready.append(kind)
                    future = pool.submit(copy_context().run, execute, *scheduled[index],
                                         page_task, local, cached_only, allowance)
                    active[future] = (index, local, allowance)
                done, _ = wait(active, return_when=FIRST_COMPLETED)
                for future in done:
                    index, local, allowance = active.pop(future)
                    reserved -= allowance
                    try:
                        result = future.result()
                    finally:
                        if local is not usage:
                            _add_usage(usage, local)
                    results[index] = result
                    spent += result.spent_calls
                    stop_calls |= result.halt
                    if result.response is not None:
                        enqueue(on_complete(scheduled[index][0], result) or ())
        finally:
            # A cancellation/exception can race with other already-paid reads.
            for future, (_, local, _) in active.items():
                if not future.cancel():
                    try:
                        future.result()
                    except Exception:
                        pass
                    if local is not usage:
                        _add_usage(usage, local)
    return results


def _add_usage(total, delta):
    merged = total.merge(delta)
    for key in UsageRecord.model_fields:
        setattr(total, key, getattr(merged, key))
