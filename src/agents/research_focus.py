"""Bind work to registered questions and spend evidence budgets across needs.

Bindings and retrieval priorities are bookkeeping, not support judgements. A
source selected for one mechanism or parameter never proves the whole claim.
"""

from __future__ import annotations


EVIDENCE_TASK_LIMIT = 8
REVISION_READ_LIMIT = 2


def revision_read_calls(total: int) -> int:
    """Keep a small part of the same run budget available for changed claims."""
    return min(4, total // EVIDENCE_TASK_LIMIT)


def revision_slots_left(results):
    used = sum(bool(r.payload.get("reassess_revision")) for r in results if r.agent == "evidence")
    return max(0, REVISION_READ_LIMIT - used)


def evidence_task_call_limit(task):
    """Share the run allowance across the evidence tasks the dispatcher admits."""
    from src.utils.network_budget import current_budget, evidence_model_limit

    total = evidence_model_limit()
    if not total:
        return task.budget.max_llm_calls  # The run-wide guard disallows model calls.
    network = current_budget()
    remaining = total - (network.state.evidence_model_attempts if network else 0)
    if task.hints.get("reassess_revision"):
        return min(task.budget.max_llm_calls or total, max(1, revision_read_calls(total)), max(1, remaining))
    remaining -= int(task.hints.get("evidence_calls_reserved") or 0)
    slots = max(1, min(EVIDENCE_TASK_LIMIT, int(task.hints.get("evidence_slots_remaining") or EVIDENCE_TASK_LIMIT)))
    share = max(1, remaining // slots)
    return min(task.budget.max_llm_calls or share, share)


def research_questions(context):
    from src.research.questions import research_questions_from_brief

    brief = (context.objects.get("brief") or [{}])[0]
    return research_questions_from_brief(brief)


def focused_questions(task, context):
    questions = research_questions(context)
    target = str(task.hints.get("subquestion_id") or task.hints.get("question_id") or "")
    if target:
        return [row for row in questions if row["question_id"] == target]
    exact = [row for row in questions if task.subquestion in {row["statement"], row["question_id"]}]
    return exact or questions


def question_ids_for(candidate, task, context):
    """Accept explicit registered IDs; do not label every output as all answers."""
    questions = research_questions(context)
    known = {row["question_id"] for row in questions}
    declared = candidate.get("question_ids") or []
    if isinstance(declared, list):
        selected = list(dict.fromkeys(value for value in declared if isinstance(value, str) and value in known))
        if selected:
            return selected
    target = str(task.hints.get("subquestion_id") or task.hints.get("question_id") or "")
    if target:
        return [target] if target in known else []
    return [row["question_id"] for row in questions
            if task.subquestion in {row["statement"], row["question_id"]}]


def evidence_focus_targets(task, context, claims):
    from src.research.mechanisms import empirical_target, evidence_targets

    groups = {"mechanism": [], "parameter": [], "boundary": [], "question": []}
    for claim in claims:
        targets = evidence_targets(claim)
        shared = {"claim_id": claim.id, "claim_version": claim.version}
        for kind, texts in (("mechanism", targets["mechanism_link"]),
                            ("parameter", [text for text in targets["parameter_assumption"] if text != claim.scope_conditions]),
                            ("boundary", [claim.scope_conditions] if claim.scope_conditions else [])):
            for text in texts:
                if empirical_target(text):
                    groups[kind].append({**shared, "kind": kind, "statement": text})
    if not any(groups.values()):
        for question in focused_questions(task, context):
            # A need can name a deliverable ("文献与案例证据清单"). The question
            # identifies the topic; needs guide the planner's choice of measures.
            if empirical_target(question["statement"]):
                groups["question"].append({"kind": "question", "statement": question["statement"],
                                          "question_id": question["question_id"]})
    # Round-robin protects parameter/boundary work from a long mechanism list.
    result, seen = [], set()
    for index in range(max((len(values) for values in groups.values()), default=0)):
        for values in groups.values():
            if index < len(values):
                row = values[index]
                key = (row["kind"], row["statement"])
                if key not in seen:
                    seen.add(key)
                    result.append(row)
    requested = str(task.hints.get("target_statement") or "")
    if requested:
        # A follow-up is about one missing premise, not the original entire
        # question. Reintroducing all targets here repeats the broad search.
        return [row for row in result if row["statement"] == requested]
    return result[:12]


def select_sources_for_targets(rows, targets, *, query="", limit=4):
    """Reserve a source per need before filling by overall topical relevance."""
    from src.kb.publication import relevance_score

    candidates = [row for row in rows if not row.get("_semantic_rejected")]
    selected, seen = [], set()

    def score(row, text):
        # Semantic selection verified the combined question, not each subtarget.
        raw = {key: value for key, value in row.items() if key != "_relevance_verified"}
        raw["abstract"] = row.get("excerpt") or row.get("abstract") or ""
        return relevance_score(raw, text)

    for target in targets:
        options = [row for row in candidates if (row.get("source_id") or row.get("id")) not in seen]
        if not options or len(selected) >= limit:
            break
        row = max(options, key=lambda item: (score(item, target["statement"]), item.get("content_level") == "fulltext"))
        if score(row, target["statement"]) > 0:
            selected.append(row)
            seen.add(row.get("source_id") or row.get("id"))
    for row in sorted(candidates, key=lambda item: -score(item, query)):
        if len(selected) >= limit:
            break
        identity = row.get("source_id") or row.get("id")
        if identity not in seen:
            selected.append(row)
            seen.add(identity)
    return selected
