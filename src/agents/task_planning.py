"""Research-input dependencies, distinct from the publication workflow."""
from __future__ import annotations


def validate_dependencies(edges: dict[str, list[str]]) -> None:
    visiting, done = set(), set()

    def visit(key):
        if key not in edges:
            raise ValueError(f"研究任务依赖不存在: {key}")
        if key in visiting:
            raise ValueError(f"研究任务存在循环依赖: {key}")
        if key in done:
            return
        visiting.add(key)
        for parent in edges[key]:
            visit(parent)
        visiting.remove(key)
        done.add(key)

    for key in edges:
        visit(key)


def wire_default_dependencies(plan) -> None:
    """Respect explicit science order; infer only absent, acyclic dependencies."""
    validate_dependencies(plan.edges)
    by_role = {}
    for row in plan.tasks:
        by_role.setdefault(row["agent"], []).append(row["task_id"])
    parameter_tasks = {row["task_id"] for row in plan.tasks if row["agent"] == "evidence"
                       and (row.get("hints") or {}).get("question_kind") == "data_availability"}
    discovery = [key for key in by_role.get("evidence", []) if key not in parameter_tasks]
    hypotheses = {row["task_id"] for row in plan.tasks if row["agent"] == "reasoning"
                  and (row.get("hints") or {}).get("question_kind") in {"mechanism", "case_comparison"}
                  and (row.get("hints") or {}).get("question_purpose") == "research"}

    def depends_on(start, target):
        return start == target or any(depends_on(parent, target) for parent in plan.edges.get(start, []))

    for row in plan.tasks:
        key, role = row["task_id"], row["agent"]
        if (row.get("hints") or {}).get("explicit_dependencies"):
            continue
        if key in parameter_tasks:
            parents = by_role.get("modeling", [])
        elif role == "modeling":
            parents = [*discovery, *sorted(hypotheses)]
        elif role == "reasoning":
            parents = discovery if key in hypotheses else [*by_role.get("modeling", []), *discovery]
        elif role == "validation":
            parents = [*by_role.get("modeling", []), *by_role.get("reasoning", []), *by_role.get("evidence", [])]
        elif role == "figures":
            parents = [*by_role.get("reasoning", []), *by_role.get("evidence", [])]
        elif role == "writing":
            parents = [key for source in ("reasoning", "evidence", "modeling", "validation", "figures")
                       for key in by_role.get(source, [])]
        elif role == "review":
            parents = [key for source in ("writing", "reasoning", "figures") for key in by_role.get(source, [])]
        else:
            parents = []
        for parent in parents:
            if parent not in plan.edges[key] and not depends_on(parent, key):
                plan.edges[key].append(parent)
    validate_dependencies(plan.edges)
    for row in plan.tasks:
        row["depends_on"] = list(plan.edges[row["task_id"]])
