from types import SimpleNamespace

from src.agents.protocol import AgentTask, ContextPack
from src.agents.writer_plan import rank_sources
from src.agents.writing import (WritingAgent, _manuscript_from_payload, build_packet_from_context,
                                finalise_manuscript)
from src.graph.research_graph import TeamRun
from src.publication.references import cited_reference_rows


DOC = {"id": "doc", "source_id": "doc", "title": "Observation", "doi": "10.1234/example",
       "authors": "A Researcher", "year": "2024", "venue": "J", "publication_type": "journal-article",
       "publication_status": "published", "publication_verified_by": "crossref", "version": 3,
       "claim_id": "claim", "claim_version": 1, "relation": "supports", "support_reason": "obsolete",
       "locator": "p. 1", "excerpt": "The sample is limited to the test region."}
READING = {**DOC, "id": "assessment-a", "version": 2, "claim_version": 2, "reviewer": "llm",
           "relation": "partially_supports", "support_scope": "mechanism_link", "support_reason": "local"}
CLAIM = {"id": "claim", "version": 2}
TASK = AgentTask(agent="writing", objective="撰写论文")


def test_document_after_context_cut_supplies_version_not_old_claim_verdict():
    rows = [READING, *[{"id": f"other-{i}"} for i in range(70)], DOC]
    team = TeamRun.__new__(TeamRun)
    team._cached_default_builder = None
    team.projection = SimpleNamespace(rows=lambda k: {"evidence": rows, "claim": [CLAIM]}.get(k, []))
    team._source_set_rows, team.attachments, team.request, team.outcome = [], [], "研究", SimpleNamespace(brief=None)
    context = team._default_context_builder()(TASK, {})
    packet = build_packet_from_context(TASK, context)
    assert packet.input_versions["doc"] == 3
    source, = rank_sources(packet.sources)
    assert source["version"] == 2 and source["source_version"] == 3
    assert [a["support_reason"] for a in source["_support_assessments"]] == ["local"]
    paper = _manuscript_from_payload({"sections": [{"heading": "范围", "blocks": [
        {"text": "样本限于试验区。", "ref_ids": ["doc"]}]}]}, packet)
    finalise_manuscript(paper, packet)
    cited, = cited_reference_rows(paper, rows)
    assert cited["id"] == "doc" and cited["version"] == 3
    assert not any("来源" in issue for issue in WritingAgent().audit_manuscript(paper, packet))


def test_current_assessment_cannot_override_canonical_publication_identity_or_eligibility():
    for document in ({**DOC, "doi": "10.1234/different"}, {**DOC, "publication_status": "unknown"}):
        packet = build_packet_from_context(TASK, ContextPack(objects={
            "claim": [CLAIM], "evidence": [READING, document]}))
        assert not rank_sources(packet.sources)
    for reading in ({**READING, "source_version": 1}, {**READING, "relation": "insufficient"}):
        packet = build_packet_from_context(TASK, ContextPack(objects={
            "claim": [CLAIM], "evidence": [reading, DOC]}))
        assert not rank_sources(packet.sources)


def test_document_and_reading_order_do_not_change_citation_audit():
    document = {**DOC, "claim_id": "", "relation": "insufficient"}
    for rows in ([document, READING], [READING, document]):
        packet = build_packet_from_context(TASK, ContextPack(objects={"claim": [CLAIM], "evidence": rows}))
        paper = _manuscript_from_payload({"sections": [{"heading": "范围", "blocks": [
            {"text": "样本限于试验区。", "ref_ids": ["doc"]}]}]}, packet)
        assert not any("关系不足" in issue for issue in WritingAgent().audit_manuscript(paper, packet))


def test_another_claims_reading_does_not_override_a_scoped_negative_finding():
    negative = {**READING, "id": "assessment-b", "claim_id": "other", "relation": "insufficient"}
    packet = build_packet_from_context(TASK, ContextPack(objects={
        "claim": [CLAIM, {"id": "other", "version": 2}], "evidence": [negative, READING, DOC]}))
    paper = _manuscript_from_payload({"sections": [{"heading": "范围", "blocks": [
        {"text": "只支持前一命题。", "ref_ids": ["doc", "other"]}]}]}, packet)
    assert any("关系不足" in issue for issue in WritingAgent().audit_manuscript(paper, packet))
    other_only = build_packet_from_context(TASK, ContextPack(objects={
        "claim": [CLAIM, {"id": "other", "version": 2}], "evidence": [READING, DOC]}))
    assert any("关系不足" in issue for issue in WritingAgent().audit_manuscript(paper, other_only))
