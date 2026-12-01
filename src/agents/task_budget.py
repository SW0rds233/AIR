"""One source for new task execution windows; explicit task limits win."""
from src.agents.protocol import RunBudget, TaskBudget


def task_budget_for(role: str = "", **overrides) -> TaskBudget:
    """Apply configured role defaults without replacing explicit resource limits.

    Overrides use TaskBudget field names. The window applies to one execution;
    total research budgets and continuation counts are enforced by the graph.
    """
    from src import config

    seconds = {"writing": config.WRITING_TASK_MAX_WALL_SECONDS,
               "review": config.REVIEW_TASK_MAX_WALL_SECONDS}.get(role, config.TASK_MAX_WALL_SECONDS)
    return TaskBudget(**{"max_wall_seconds": seconds, **overrides})


def run_budget_from_env() -> RunBudget | None:
    """Return effective run limits; all zeros explicitly mean no resource cap."""
    import math
    from src import config

    tokens, cost, seconds = config.RESEARCH_MAX_TOKENS, config.RESEARCH_MAX_COST_USD, config.RESEARCH_MAX_WALL_SECONDS
    if any(not math.isfinite(value) or value < 0 for value in (tokens, cost, seconds)):
        raise ValueError("RESEARCH_MAX_* 必须是有限非负数；0 表示该项不限制")
    if not any((tokens, cost, seconds)):
        return None
    return RunBudget(total=TaskBudget(max_tokens=tokens, max_cost_usd=cost or None, max_seconds=seconds))


def run_budget_limits(budget: RunBudget | None) -> dict:
    """Snapshot effective run limits for exports; never re-read the environment."""
    total = budget.total if budget else TaskBudget()
    return {"max_tokens": total.max_tokens, "max_cost_usd": total.max_cost_usd or 0,
            "max_wall_seconds": total.max_seconds, "max_llm_calls": total.max_llm_calls,
            "max_tool_calls": total.max_tool_calls}
