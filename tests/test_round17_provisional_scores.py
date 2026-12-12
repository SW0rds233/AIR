from src.research.delivery import apply_review_gate


def test_bibliography_page_identifies_citations_outside_its_text_window():
    from src.agents.protocol import ContextPack
    from src.agents.review import _batch_review_materials
    from src.publication.review_batches import ReviewBatch

    body = {"block_id": "blk-body", "text": "沿岸可用。",
            "refs": [{"id": "doc-source", "version": 1}], "ref_kinds": ["source"]}
    ref = {"block_id": "blk-ref", "text": "[1] 沿岸研究"}
    ctx = ContextPack(objects={"manuscript": [{"sections": [
        {"heading": "正文", "blocks": [body]}, {"heading": "参考文献", "role": "references", "blocks": [ref]}]}]})
    row = _batch_review_materials(ctx, ReviewBatch("material", segments=[ref]))["sources"][0]
    assert not row.get("cited_by_blocks")
    assert row["manuscript_citation_count"] == 1 and row["manuscript_citation_examples"] == ["blk-body"]


def test_legacy_partial_scores_stay_with_their_reading_scope_on_export():
    coverage = {"status": "incomplete", "completed": 35, "total": 42}
    review = {"review_coverage": coverage, "category_scores": {"science": 55},
              "category_notes": {"science": "针对已审页"}, "reported_category_scores": {"science": 58},
              "score": 90, "current": True, "accepted": True, "semantic_reviewed": True, "decision": "accepted"}
    result = apply_review_gate({"accepted": True, "level": "完整论文"}, review)
    assert not result["accepted"]
    verdict = result["review"]
    assert verdict["score"] is None and verdict["category_scores"] == {} and not verdict["reported_category_scores"]
    assert verdict["state"] == "incomplete" and not verdict["semantic_reviewed"]
    provisional = verdict["provisional_scores"]
    assert (provisional["completed"], provisional["total"]) == (35, 42)
    assert provisional["category_scores"] == {"science": 55} and provisional["reported_category_scores"] == {"science": 58}
    assert provisional["category_notes"] == {"science": "针对已审页"}
    assert apply_review_gate(result, verdict)["review"]["provisional_scores"] == provisional


def test_workbench_presents_only_scores_for_the_current_manuscript_and_receipts():
    from src.publication.manuscript_state import manuscript_identity
    from src.publication.quality import publication_quality
    draft = {"manuscript_id": "draft", "title": "Current", "version": 1}
    review = {"reviewed_manuscript": manuscript_identity(draft),
              "review_coverage": {"status": "incomplete", "completed": 32, "total": 62},
              "category_scores": {"science": 65, "citation": 45}}
    run = {"delivery": {"review": review}}
    result = publication_quality(draft, run)["review"]
    assert result["score"] is None
    assert result["provisional_scores"] == {"completed": 32, "total": 62, "category_scores": review["category_scores"]}
    assert not publication_quality({**draft, "title": "Revised"}, run)["review"]["provisional_scores"]
