"""Preserve research questions through writing, without claiming semantic success.

A section mapping is navigational evidence only. Independent review must still
decide whether its argument, sources and result actually answer the question.
"""
from __future__ import annotations

import hashlib
from typing import Any


def research_questions_from_brief(brief: dict) -> list[dict]:
    questions, seen = [], set()
    for row in brief.get("subquestions") or []:
        if not isinstance(row, dict):
            continue
        statement = str(row.get("statement") or "").strip()
        if not statement or row.get("kind") in {"writing", "review", "formatting", "figure"}:
            continue
        key = str(row.get("question_id") or row.get("subquestion_id") or
                  "rq-" + hashlib.sha256(statement.encode("utf-8")).hexdigest()[:12])
        if key in seen:
            continue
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


def plan_question_coverage(outline: list[dict], questions: list[dict]) -> list[dict]:
    """Assign writing responsibilities; this is a plan, never a completion flag."""
    plans = [{**row, "question_ids": list(row.get("question_ids") or [])} for row in outline]
    known = {row["question_id"] for row in questions}
    for plan in plans:
        plan["question_ids"] = list(dict.fromkeys(q for q in plan["question_ids"] if q in known))
    mapped = {q for plan in plans for q in plan["question_ids"]}
    for question in questions:
        key = question["question_id"]
        if key in mapped:
            continue
        role = {"literature_synthesis": "literature", "model_construction": "method",
                "data_availability": "method", "validation_plan": "discussion"}.get(question.get("kind"), "result")
        candidates = [plan for plan in plans if plan.get("role") == role]
        if not candidates:
            candidates = [plan for plan in plans if plan.get("role") == "result"]
        if candidates:
            min(candidates, key=lambda plan: len(plan["question_ids"]))["question_ids"].append(key)
    return plans


def assess_research_coverage(manuscript: Any, *, expected_questions: list[dict] | None = None) -> dict:
    row = manuscript.to_dict() if hasattr(manuscript, "to_dict") else manuscript
    row = row.get("manuscript", row) if isinstance(row, dict) else {}
    declared = row.get("research_questions") or []
    questions = expected_questions if expected_questions is not None else declared
    def scope(values):
        return {q["question_id"]: {k: q.get(k) for k in ("statement", "kind", "needs")}
                for q in values if q.get("question_id")}
    original_scope, expected_scope = scope(declared), scope(questions)
    scope_untracked = expected_questions is not None and bool(questions) and not declared
    scope_changed = expected_questions is not None and bool(declared) and original_scope != expected_scope
    known = {q["question_id"] for q in questions if q.get("question_id")}
    sections = row.get("sections") or []
    invalid = sorted({str(q) for s in sections for q in s.get("question_ids") or [] if q not in known})
    items = []
    for question in questions:
        key = question.get("question_id")
        linked = [s for s in sections if key in (s.get("question_ids") or []) and s.get("role") != "references"]
        substantive = [s for s in linked if any(
            str(b.get("text") or b.get("math") or "").strip() or b.get("data")
            for b in s.get("blocks") or [] if b.get("role") not in {"limitation", "transition"})]
        status = "mapped" if substantive else "limitations_only" if linked else "missing"
        if linked and scope_changed and original_scope.get(key) != expected_scope.get(key):
            status = "scope_changed"
        elif linked and scope_untracked:
            status = "scope_untracked"
        items.append({"question_id": key, "question": question.get("statement", ""),
                      "needs": question.get("needs") or [], "status": status,
                      "section_ids": [s.get("section_id") for s in linked if s.get("section_id")],
                      "detail": {"mapped": "已关联正文，论证是否成立仍须语义审阅",
                                 "limitations_only": "仅有局限说明或空章节，尚无实质回答",
                                 "scope_changed": "研究问题或回答要求已变化，原正文关联待复核",
                                 "scope_untracked": "旧稿没有登记问题范围，原正文关联待核准",
                                 "missing": "尚未关联正文"}[status]})
    mapped = sum(item["status"] == "mapped" for item in items)
    missing = [item for item in items if item["status"] != "mapped"]
    return {"status": "incomplete" if scope_changed or scope_untracked or missing or invalid else "not_declared" if not questions else "mapped",
            "mapped": mapped, "covered": mapped, "total": len(items), "items": items,
            "missing": missing, "invalid_question_ids": invalid,
            "scope_changed": scope_changed, "scope_untracked": scope_untracked}
