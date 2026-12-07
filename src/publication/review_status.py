"""Review execution state is separate from its grade and publication decision."""


def incomplete_coverage(coverage: dict) -> bool:
    done, total = coverage.get("completed"), coverage.get("total")
    return (coverage.get("status") == "incomplete" or bool(coverage.get("followup_plan_pending"))
            or type(done) is int and type(total) is int and done < total)


def scope_partial_scores(review: dict) -> dict:
    """Scope page assessments to the receipts that produced them, including legacy reports."""
    coverage = review.get("review_coverage") or {}
    if not incomplete_coverage(coverage):
        return review
    fields = ("category_scores", "reported_category_scores", "category_notes")
    scoped = dict(review.get("provisional_scores") or {})
    if any(review.get(key) for key in fields):
        scoped = {"completed": coverage.get("completed"), "total": coverage.get("total"),
                  **{key: review.get(key) or {} for key in fields}}
    return {**review, **{key: {} for key in fields}, "provisional_scores": scoped,
            "score": None, "accepted": False, "semantic_reviewed": False, "decision": "unreviewed"}


def review_state(review: dict, *, attempted: bool | None = None) -> str:
    if incomplete_coverage(review.get("review_coverage") or {}):
        return "incomplete"
    if review.get("semantic_reviewed") is True:
        return "completed"
    # Older stored verdicts carried an explicit decision/current flag before the
    # semantic-review flag existed. Preserve their execution state, not upgrade
    # their provenance: manuscript matching is still checked by the caller.
    if ("semantic_reviewed" not in review and review.get("decision") not in {None, "", "unreviewed"}
            and "current" in review):
        return "completed"
    if attempted is None:
        latest = review.get("latest_attempt") or review
        attempted = bool(latest.get("reviewed_manuscript") or latest.get("model_attempts")
                         or latest.get("review_coverage") or latest.get("recovery_required")
                         or latest.get("state") == "incomplete")
    return "incomplete" if attempted else "not_started"
