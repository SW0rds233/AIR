from src.agents.tools import _read_source_material
from src.kb.bridge import gather_sources
from src.kb.schema import Chunk, LitRecord
from src.kb.service import KnowledgeService, SearchOutcome, SourceRef
from src.kb.store import KBStore
from src.research.schemas import SourcePolicy


def test_document_read_and_automatic_retrieval_choose_the_requested_body_passage(monkeypatch, tmp_path):
    """A document title hit or a journal footer must not consume the source's only reading."""
    import src.config as config
    monkeypatch.setattr(config, "DATA_DIR", tmp_path)
    topic, doc = "reports", "doc-report"
    kb = KBStore(topic)
    kb.upsert_document(LitRecord(doc_id=doc, title="Deployment report", has_fulltext=True))
    pages = [(1, "Frontiers in Marine Science\nfrontiersin.org"),
             (16, "[1] 2020. Satellite gateways aboard fishing vessels.\n[2] 2021. Fishing vessel gateway costs."),
             (56, "Field observations recorded when fishing vessels used satellite gateways to submit catch reports.")]
    kb.add_chunks([Chunk(doc_id=doc, index=i, section_index=i, text=t, page=p, char_start=20,
                         char_end=20 + len(t)) for i, (p, t) in enumerate(pages)])
    def footer_only(self, request):
        return SearchOutcome(request=request, refs=[SourceRef(source_id=doc, kind="chunk", chunk_id=doc+"#0",
            title="Deployment report", topic=topic, excerpt=pages[0][1], locator="p1")])
    monkeypatch.setattr(KnowledgeService, "search", footer_only)
    query = "fishing vessels satellite gateways catch reports"
    try:
        explicit, = _read_source_material(doc, topic, query=query).materials
        automatic, _ = gather_sources(KnowledgeService(topic, store=kb), None, topic=topic,
                                      policy=SourcePolicy.user_kb, extra_queries=[query], max_queries=1)
        assert len(automatic) == 1
        for item in [explicit, *automatic]:
            assert item.page == 56 and item.excerpt == pages[2][1]
            assert item.char_end - item.char_start == len(item.excerpt)
    finally:
        kb.close()


def test_abstract_window_keeps_the_matching_observation_and_original_offsets():
    from src.kb.bridge import ref_to_evidence

    intro = "This paragraph describes the study design. " * 45
    finding = "Catch reporting latency decreased during the trial."
    abstract = intro + finding
    kb = KBStore("reports", db_path=":memory:")
    try:
        kb.upsert_document(LitRecord(doc_id="test", title="Comparison", abstract=abstract))
        service = KnowledgeService("reports", store=kb)
        ref = service.document_ref("test", query="reporting latency")
        item = ref_to_evidence(service, ref)
        assert item.content_level == "abstract" and finding in item.excerpt
        assert item.char_start > 0 and item.excerpt == abstract[item.char_start:item.char_end]
    finally:
        kb.close()


def test_bibliography_fragment_without_a_body_match_is_only_a_document_record():
    from src.kb.bridge import ref_to_evidence

    kb = KBStore("reports", db_path=":memory:")
    try:
        kb.upsert_document(LitRecord(doc_id="test", title="Trial report", has_fulltext=True))
        tail = "fish growth and health status monitoring: a review. Aquaculture Int. 32,"
        kb.add_chunks([Chunk(doc_id="test", index=0, page=13, text=tail)])
        service = KnowledgeService("reports", store=kb)
        row = ref_to_evidence(service, service.document_ref("test", query="monitoring fisheries"))
        assert row.content_level == "metadata" and not row.excerpt
    finally:
        kb.close()
