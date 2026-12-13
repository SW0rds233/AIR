"""Admission to manuscript work, shared by normal scheduling and soft closure."""
from src.agents.protocol import AgentTask
from src.agents.supervisor import DecisionKind, SupervisorDecision
from src.agents.task_budget import task_budget_for
from src.research.argument_contract import argument_passed


def _dispatch(task, reason):
    return SupervisorDecision(decision=DecisionKind.dispatch, tasks=[task], reason=reason)


def _stop(assessment, reason):
    assessment["next_step"] = reason
    return SupervisorDecision(decision=DecisionKind.stop_with_report,
                              reason="保留研究成果与未决问题，暂不扩写全文。" + reason)


def route_manuscript(decision, assessment, *, state, remaining_rounds, recovery_limit):
    """No role completion, format success or looming deadline substitutes for a result."""
    review = assessment.get("argument_review") or {}
    signature = assessment["signature"]
    if argument_passed(assessment):
        for task in decision.tasks:
            if task.agent == "writing":
                task.hints["argument_signature"] = signature
                task.hints["argument"] = review["argument"]
        return decision

    if review.get("decision") == "unavailable":
        return _stop(assessment, review["reason"])
    if assessment["ready"] and not review:
        if remaining_rounds < 2:
            return _stop(assessment, "已取得核验结果，剩余轮次不足以完成核心论证、写作与独立审阅。")
        return _dispatch(AgentTask(
            agent="argument", objective="核对当前成果是否回答研究问题、推论是否成立及失效条件",
            idempotency_key="argument-" + signature,
            hints={"argument_signature": signature}, budget=task_budget_for("argument", max_llm_calls=4),
            acceptance_criteria=["只使用当前版本已核验成果，逐项记录依据、推导与反例"]),
            "先审查短论证，通过后再安排完整论文")

    # This allowance counts research redirections, never manuscript revision rounds.
    attempts = [r for r in state.plan.tasks if (r.get("hints") or {}).get("contribution_recovery")
                and r["task_id"] in state.results]
    reasons = ([review["reason"]] if review else []) + [
        reason for gap in assessment["gaps"] for reason in gap["reasons"]]
    reason = reasons[0] if reasons else "需提供一项能够直接回答原题的可核验结果。"
    if any(r["hints"].get("research_signature") == signature for r in attempts):
        return _stop(assessment, "补研究后依据和结论没有变化。请先补充新材料或改变推导路线。" + reason)
    if len(attempts) >= recovery_limit or remaining_rounds < 4:
        return _stop(assessment, "当前补研究额度或剩余轮次不足。" + reason)

    # Prefer a missing substantive question to reformulating an already documented fact.
    covered = {key for row in assessment["results"] for key in row["question_ids"]}
    questions = [q for q in state.brief.subquestions
                 if q.owner == "reasoning" and q.purpose == "research" and q.subquestion_id not in covered]
    registered = {key for gap in assessment["gaps"] for key in gap.get("question_ids", [])}
    question = min(questions, key=lambda q: q.subquestion_id in registered, default=None)
    goal = question.statement if question else state.brief.main_question
    return _dispatch(AgentTask(
        agent="reasoning", objective=f"补做第 {len(attempts)+1} 次核心推导：{goal}",
        subquestion=question.subquestion_id if question else "",
        expected_gain=reason[:480],
        hints={"contribution_recovery": True, "research_signature": signature,
               "subquestion_id": question.subquestion_id if question else "",
               "research_gaps": [item[:500] for item in reasons[:6]]},
        budget=task_budget_for("reasoning"),
        acceptance_criteria=["针对原题给出一项可验证推论或反例，显式列出前提与适用边界，禁止从空缺推定事实"]),
        "已完成的研究任务尚未形成可写作论证，优先补做核心推导")
