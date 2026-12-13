"""Read-only publication maturity projection with exact manuscript provenance."""
from __future__ import annotations

from src.publication.manuscript_state import manuscript_identity
from src.publication.research_coverage import assess_research_coverage
from src.research.questions import research_questions_from_brief
from src.publication.review_status import incomplete_coverage, review_state, scope_partial_scores
from src.utils.event_redaction import redact_event_value


def latest_review_attempt(run: dict) -> dict:
    results = run.get("results") or {}
    stored = (run.get("delivery") or {}).get("review") or {}
    frozen = run.get("status") == "stopped" or str(run.get("stop_reason") or "").startswith("运行总预算已耗尽")
    if frozen and stored.get("reviewed_manuscript") and stored.get("review_coverage"):
        # The export reconciles successful in-flight pages after a cancellation.
        return scope_partial_scores(stored)
    for tid in reversed(run.get("task_order") or []):
        result = results.get(tid) or {}
        if result.get("agent") == "review":
            payload = result.get("payload") or {}
            measured = payload if payload.get("reviewed_manuscript") else payload.get("last_measured_review")
            if measured:
                return scope_partial_scores(measured)
    return scope_partial_scores(stored.get("latest_attempt") or stored)


def publication_quality(manuscript: dict, run: dict) -> dict:
    draft = manuscript.get("manuscript", manuscript)
    identity = manuscript_identity(manuscript) if draft else {}
    delivery = dict(run.get("delivery") or {})
    stored_review = delivery.get("review") or {}
    results = run.get("results") or {}
    writers = [results[tid].get("payload") or {} for tid in run.get("task_order") or []
               if tid in results and results[tid].get("agent") == "writing"]
    writer = writers[-1] if writers else {}
    writing_progress = writer.get("checkpoint_progress") or {}
    writing_state = ("incomplete" if writer.get("pending_resume") or (writer and not writer.get("manuscript"))
                     else "completed" if draft else "not_started")
    reviews = [results[tid].get("payload") or {} for tid in run.get("task_order") or []
               if tid in results and results[tid].get("agent") == "review"]
    attempt = latest_review_attempt(run)
    semantic = next((r for r in reversed(reviews) if r.get("semantic_reviewed")), None)
    semantic = semantic or (stored_review if stored_review.get("semantic_reviewed") else {})
    reviewed = semantic.get("reviewed_manuscript") or {}
    current = bool(identity.get("content_hash") and reviewed.get("content_hash") == identity["content_hash"]
                   and reviewed.get("manuscript_id") == identity.get("manuscript_id"))
    attempt_identity = attempt.get("reviewed_manuscript") or {}
    attempt_current = bool(identity and attempt_identity.get("content_hash") == identity.get("content_hash")
                           and attempt_identity.get("manuscript_id") == identity.get("manuscript_id"))
    coverage = (attempt.get("review_coverage") or {}) if attempt_current else {}
    declared = research_questions_from_brief(run.get("brief") or {})
    questions = assess_research_coverage(draft, expected_questions=declared or None)
    if questions["scope_changed"] or questions["scope_untracked"]:
        current = False
    if attempt_current and incomplete_coverage(coverage):
        current = False
    state = "completed" if current else review_state(
        {**attempt, "semantic_reviewed": False}, attempted=attempt_current)
    blocking = list(delivery.get("blocking") or [])
    if draft and not current:
        blocking.append("最新稿件尚未完成有效语义审阅")
    if questions["status"] == "incomplete":
        blocking.append("部分研究问题尚未关联正文")
    if questions["scope_changed"]:
        blocking.append("研究问题范围或回答要求已变化，旧稿审阅不能沿用")
    if questions["scope_untracked"]:
        blocking.append("旧稿未登记问题范围，须复核与当前研究任务的一致性")
    accepted = bool(delivery.get("accepted") and current and semantic.get("accepted")
                    and questions["status"] != "incomplete")
    level = delivery.get("level") or ("论文草稿（尚未评估）" if draft else "尚无稿件")
    if not accepted and level == "完整论文":
        level = "论文草稿（待复核）"
    partial_ids = set(attempt.get("partial_finding_ids") or []) if (
        state == "incomplete" and coverage.get("signature") and not questions["scope_changed"]
        and not questions["scope_untracked"]) else set()
    findings = [{key: issue.get(key) for key in ("issue_id", "severity", "summary", "quoted_text")}
                for issue in attempt.get("issues") or [] if issue.get("issue_id") in partial_ids]
    provisional = attempt.get("provisional_scores") or {}
    show_partial_scores = (attempt_current and state == "incomplete" and bool(coverage.get("completed"))
                           and not questions["scope_changed"] and not questions["scope_untracked"]
                           and provisional.get("completed") == coverage.get("completed")
                           and provisional.get("total") == coverage.get("total"))
    return {
        "contribution_assessment": run.get("contribution_assessment") or delivery.get("contribution_assessment"),
        "manuscript": {"version": draft.get("version"), "title": draft.get("title") or "",
                       "document_kind": draft.get("document_kind")},
        "writing": {"state": writing_state, "completed": writing_progress.get("completed"),
                    "total": writing_progress.get("total"),
                    "metadata_completed": writing_progress.get("metadata_completed"),
                    "checkpoint_available": bool(writing_progress)},
        "delivery": {"level": level, "accepted": accepted, "blocking": list(dict.fromkeys(blocking))},
        "review": {"state": state, "score": None if attempt_current and incomplete_coverage(coverage) else semantic.get("score"),
                   "threshold": run.get("review_threshold", stored_review.get("threshold")),
                   "current": current if semantic else None, "semantic_reviewed": bool(current and semantic),
                   "decision": semantic.get("decision") if current else "unreviewed",
                   "reviewed_version": reviewed.get("version"),
                   "provisional_scores": ({"completed": provisional["completed"], "total": provisional["total"],
                       "category_scores": provisional.get("category_scores") or {}} if show_partial_scores else {}),
                   "partial_findings": findings,
                   "coverage": {"signature": coverage.get("signature"),
                                "completed": coverage.get("completed"), "total": coverage.get("total"),
                                "by_kind": coverage.get("by_kind") or {},
                                "errors": redact_event_value(list(dict.fromkeys(item for item in coverage.get("errors") or []
                                                            if isinstance(item, str) and item.strip())), max_items=12),
                                "status": coverage.get("status"),
                                "followup_plan_pending": coverage.get("followup_plan_pending", False)}},
        "question_coverage": questions,
    }


def quality_from_store(store, *, problem_id: str) -> dict:
    from src.research.snapshot import latest_manuscript_row
    rows = [row for row in store.list_latest("team_run") or [] if row.get("problem_id") == problem_id]
    run = max(rows, key=lambda row: str(row.get("saved_at") or "")) if rows else {}
    manuscript = latest_manuscript_row(store, problem_id=problem_id, run_id=run.get("run_id", ""))
    quality = publication_quality(manuscript, run)
    review = quality["review"]
    if review["partial_findings"]:
        identity = manuscript_identity(manuscript)
        signature = review["coverage"]["signature"]
        open_ids = {row.get("issue_id") for row in store.list_latest("review_issue") or []
                    if row.get("status") == "open" and row.get("review_scope") == "partial"
                    and row.get("review_signature") == signature and row.get("reviewed_manuscript") == identity
                    and (row.get("_scope") or {}).get("problem_id") == problem_id
                    and (row.get("_scope") or {}).get("run_id") == run.get("run_id")}
        review["partial_findings"] = [item for item in review["partial_findings"] if item["issue_id"] in open_ids]
    return quality
