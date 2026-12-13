"""Scientific questions and workflow tasks are different parts of a research brief."""
from __future__ import annotations

import hashlib

_WORKFLOW_STATEMENTS = {
    "收集支撑或反驳候选结论的可定位来源", "把结论与依据写成连贯稿件",
    "从原始任务与证据独立审阅稿件与图表",
}


def is_workflow_subquestion(row: dict) -> bool:
    # Explicit workflow is authoritative. Old saved briefs used scientific kinds
    # for delivery tasks, so retain a narrow migration for those known producers.
    return (row.get("purpose") == "workflow"
            or row.get("owner") in {"argument", "writing", "review", "figures"}
            or row.get("kind") in {"writing", "review", "formatting", "figure"}
            or str(row.get("statement") or "").strip().rstrip("。.") in _WORKFLOW_STATEMENTS)


def research_questions_from_brief(brief: dict) -> list[dict]:
    questions, seen = [], set()
    for row in brief.get("subquestions") or []:
        if not isinstance(row, dict) or is_workflow_subquestion(row):
            continue
        statement = str(row.get("statement") or "").strip()
        if not statement:
            continue
        key = str(row.get("question_id") or row.get("subquestion_id") or
                  "rq-" + hashlib.sha256(statement.encode("utf-8")).hexdigest()[:12])
        if key not in seen:
            seen.add(key)
            questions.append({"question_id": key, "statement": statement,
                              "kind": str(row.get("kind") or "mechanism"),
                              "needs": [str(n) for n in row.get("needs") or [] if n]})
    if not questions:
        statement = str(brief.get("main_question") or brief.get("original_request") or "").strip()
        if statement:
            questions.append({"question_id": "rq-" + hashlib.sha256(statement.encode("utf-8")).hexdigest()[:12],
                              "statement": statement, "kind": "research", "needs": []})
    return questions
