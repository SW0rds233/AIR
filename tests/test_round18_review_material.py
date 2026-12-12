from src.agents.protocol import ContextPack
from src.agents.review import _batch_review_materials
from src.publication.review_batches import ReviewBatch


def test_review_keeps_citation_and_its_current_judgement_without_library_siblings():
    block = {"block_id": "blk", "text": "Observation", "refs": [{"id": "study"}, {"id": "claim"}],
             "ref_kinds": ["source", "claim"]}
    claim = {"id": "claim", "version": 2, "statement": "Claim"}
    def evidence(key, version, **extra):
        return {"id": key, "source_id": "study", "claim_id": "claim", "claim_version": version,
                "reviewer": "llm", "excerpt": "Observation", "locator": "p5", **extra}
    rows = [{"id": "study", "source_id": "study", "excerpt": "Cited passage"},
            evidence("current", 2, relation="partially_supports", scope_relation="supports",
                     support_evidence="Observation"),
            evidence("old", 1), evidence("candidate", 1, claim_id="", reviewer="rule")]
    ctx = ContextPack(objects={"manuscript": [{"sections": [{"blocks": [block]}]}], "claim": [claim],
                               "evidence": rows})
    material = _batch_review_materials(ctx, ReviewBatch("content", segments=[block]))
    sources = {r["id"]: r for r in material["sources"]}
    assert set(sources) == {"study", "current"}
    assert sources["current"]["scope_relation"] == "supports"
    assert sources["current"]["support_evidence"] == "Observation"
    assert sources["current"]["claim_version"] == 2


def test_review_inputs_include_all_current_readings_and_material_explicitly_used():
    from src.publication.review_batches import review_evidence_rows
    rows = [{"id": f"p-{n}", "claim_id": "c", "claim_version": 2} for n in range(70)]
    rows += [{"id": "cited", "claim_id": "c", "claim_version": 1}, {"id": "model_data"},
             {"id": "stale", "claim_id": "c", "claim_version": 1}, {"id": "background"}]
    selected = review_evidence_rows(rows, {"c": 2}, {"cited"},
                                    [{"premises": ["Units are defined by model_data."],
                                      "_input_versions": {"background": 1}}])
    assert {r["id"] for r in selected} == {f"p-{n}" for n in range(70)} | {"cited", "model_data"}
    assert next(r for r in selected if r["id"] == "cited")["stale"] is True
