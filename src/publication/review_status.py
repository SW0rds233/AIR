"""Review execution state is separate from its grade and publication decision."""


def review_state(review: dict, *, attempted: bool | None = None) -> str:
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
