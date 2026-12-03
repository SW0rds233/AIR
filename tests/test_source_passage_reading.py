"""Trace a library hit through the reader and the evidence returned to the agent."""
import pytest

from src.kb.bridge import gather_sources, ref_to_evidence
from src.kb.schema import Chunk, LitRecord, Section
from src.kb.service import KnowledgeService, SourceRef
from src.kb.store import KBStore
from src.research.evidence import quote_is_locatable
from src.research.schemas import SourcePolicy


@pytest.fixture
def library(monkeypatch):
    store = KBStore("papers", db_path=":memory:")
    monkeypatch.setattr(KnowledgeService, "_vector_hits", lambda *args: [])
    try:
        yield KnowledgeService("papers", store=store)
    finally:
        store.close()


def test_neighbor_text_is_not_quoted_from_the_selected_page(library):
    store = library.store
    store.upsert_document(LitRecord(doc_id="a", title="Field report", has_fulltext=True))
    paragraphs = ["A baseline was measured.", "This is a different finding."]
    store.add_chunks([Chunk(doc_id="a", index=i, section_index=i, text=text, page=5+i,
                            char_start=0, char_end=len(text)) for i, text in enumerate(paragraphs)])
    row = ref_to_evidence(library, library.document_ref("a"))
    assert row.excerpt == paragraphs[0]
    assert (row.page, row.char_start, row.char_end) == (5, 0, len(row.excerpt))
    assert not quote_is_locatable(row, paragraphs[1])


def test_section_context_records_the_span_actually_read(library):
    text = "Preamble. A field survey measured vessel arrivals. Observations continued."
    store = library.store
    store.upsert_document(LitRecord(doc_id="a", title="Field report", has_fulltext=True))
    store.add_sections([Section(doc_id="a", index=2, heading="Findings", page=8, text=text)])
    ref = SourceRef(source_id="a", excerpt="survey measured vessel arrivals", char_start=200, char_end=230)
    row = ref_to_evidence(library, ref)
    assert text[row.char_start:row.char_end] == row.excerpt
    assert row.char_end - row.char_start == len(row.excerpt)


def test_metadata_match_does_not_manufacture_an_abstract(library):
    doc = LitRecord(doc_id="a", title="Harbor traffic", authors="A Researcher")
    library.store.upsert_document(doc, search_text="Harbor traffic A Researcher")
    items, _ = gather_sources(library, None, topic="papers", policy=SourcePolicy.user_kb,
                              extra_queries=["harbor"], max_queries=1)
    row, = items
    assert row.content_level == "metadata" and not row.excerpt
    assert not quote_is_locatable(row, "harbor traffic")


def test_library_hits_retain_only_the_queries_that_found_each_document(library):
    for doc_id, title, abstract in (("a", "Harbor traffic", "Buoy and vessel."),
                                    ("b", "Fishing survey", "Vessel counts.")):
        library.store.upsert_document(LitRecord(doc_id=doc_id, title=title, abstract=abstract),
                                      search_text=f"{title} {abstract}")
    items, coverage = gather_sources(library, None, topic="papers", policy=SourcePolicy.user_kb,
                                     extra_queries=["buoy", "vessel"], max_queries=2)
    assert coverage.queries == ["buoy", "vessel"]
    assert {r.source_id: r.retrieval_queries for r in items} == {"a": ["buoy", "vessel"], "b": ["vessel"]}


def test_degraded_indexes_recover_a_locatable_abstract_without_claim_support(monkeypatch):
    from types import SimpleNamespace
    import httpx
    from src.kb.bridge import _harvest_external
    from src.research.schemas import RetrievalCoverage
    from src.tools import search_tools

    requests = []
    def respond(url, *, params, **kwargs):
        requests.append((url, params))
        if 'crossref.org' in url:
            return SimpleNamespace(json=lambda: {"message": {"items": [{
                "title": ["Harbor communications"], "DOI": "10.1234/harbor",
                "abstract": "<jats:p>Measured harbor traffic.</jats:p>"}]}})
        if 'semanticscholar.org' in url:
            assert 'retractionReason' not in params['fields'] and 'isRetracted' not in params['fields']
            assert kwargs["headers"]["x-api-key"] == "fixture-key"
            return SimpleNamespace(json=lambda: {"data": [{"title": "Harbor communications",
                "authors": None, "year": None, "externalIds": None}]})
        if 'arxiv.org' in url:
            httpx.Response(429, request=httpx.Request("GET", url)).raise_for_status()
        raise TimeoutError("offline index")

    monkeypatch.setenv("SEMANTIC_SCHOLAR_API_KEY", "fixture-key")
    monkeypatch.setattr(search_tools, "get_with_retry", respond)
    coverage = RetrievalCoverage()
    hits = _harvest_external(["harbor"], SourcePolicy.autonomous, coverage, topic="test-fallback",
                             search_fn=search_tools.search_all_sources.func, per_query=2, ingest=False)
    assert len(hits) == 1 and hits[0].excerpt == "Measured harbor traffic."
    assert hits[0].location and hits[0].content_level == "abstract"
    assert hits[0].support.value != "supports"
    assert set(coverage.engines) == {"Crossref", "Semantic Scholar"}
    assert len(coverage.failures) == 2 and len(requests) == 4
    assert any("HTTP 429" in reason for reason in coverage.failures)


def test_offline_external_indexes_do_not_report_successful_empty_search(monkeypatch):
    from src.kb.bridge import _harvest_external
    from src.research.schemas import RetrievalCoverage
    from src.tools import search_tools

    def offline(*args, **kwargs):
        raise TimeoutError("fixture")

    monkeypatch.setattr(search_tools, "get_with_retry", offline)
    coverage = RetrievalCoverage()
    hits = _harvest_external(["harbor"], SourcePolicy.autonomous, coverage, topic="test-offline",
                             search_fn=search_tools.search_all_sources.func, per_query=1, ingest=False)
    assert not hits and not coverage.executed and not coverage.engines
    assert all(name in str(coverage.failures) for name in ("arXiv", "Semantic Scholar", "OpenAlex"))


def test_novelty_lookup_invokes_search_tool_and_propagates_service_failures(monkeypatch):
    from types import SimpleNamespace
    from src.research.novelty import assess
    from src.research.retrieval import build_lookup
    from src.research.schemas import Claim
    from src.tools import search_tools

    claim = Claim(statement="Harbor capacity")
    def search(query, limit):
        assert query == claim.statement
        return [{"title": "Harbor field study", "abstract": "A survey of four ports."}]
    monkeypatch.setattr(search_tools, "search_all_sources", SimpleNamespace(func=search))
    assert build_lookup()(claim)[0].result == "Harbor field study"
    def unavailable(query, limit):
        raise RuntimeError("coverage unavailable")
    record = assess(claim, build_lookup(unavailable))
    assert "coverage unavailable" in str(record.inaccessible)


def test_evidence_agent_searches_all_granted_libraries_and_skips_ungranted_one(monkeypatch):
    from src.agents.evidence import EvidenceAgent, _topic_of
    from src.agents.protocol import AgentTask, ContextPack, grant_for
    from src.agents.runtime import AgentRuntime

    topics = ["outside", "primary", "additional"]
    services = {}
    for topic in topics:
        store = KBStore(topic, db_path=":memory:")
        store.upsert_document(LitRecord(doc_id=f"paper-{topic}", title="Harbor study",
                                        abstract="Vessel arrivals."), search_text="Harbor study Vessel arrivals.")
        services[topic] = KnowledgeService(topic, store=store)
    task = AgentTask(agent="evidence", objective="read materials", source_policy="user_kb", source_set_ids=topics)
    pack = ContextPack(grant=grant_for(task, authorized_source_sets=topics[1:]))
    opened = []
    def open_library(topic, **kwargs):
        opened.append(topic)
        return services[topic]
    monkeypatch.setattr(KnowledgeService, "_vector_hits", lambda *args: [])
    monkeypatch.setattr("src.kb.service.KnowledgeService", open_library)
    monkeypatch.setattr("src.kb.bridge._open_service", open_library)
    try:
        assert _topic_of(task, pack) == "primary"
        rows, coverage, _ = EvidenceAgent().retrieve(task, pack, AgentRuntime(), topic="outside",
            query="harbor", policy="user_kb", selected_queries=["harbor"])
        assert {r["source_set_id"] for r in rows} == {"primary", "additional"}
        assert set(opened) == {"primary", "additional"}
        assert all(r["retrieval_queries"] for r in rows) and coverage.executed
        assert not _topic_of(task, ContextPack(grant=grant_for(task, authorized_source_sets=[])))
    finally:
        for service in services.values():
            service.store.close()


def test_external_query_allowance_counts_attempts_and_reuses_cached_results(monkeypatch):
    from src.agents.evidence import EvidenceAgent
    from src.agents.protocol import AgentTask, ContextPack, TaskBudget, UsageRecord
    from src.agents.runtime import AgentRuntime

    sent = []
    def send(query, limit):
        sent.append(query)
        raise TimeoutError("fixture outage")
    monkeypatch.setattr("src.kb.bridge._default_search_fn", lambda: send)
    task = AgentTask(agent="evidence", objective="search", source_policy="autonomous",
                     budget=TaskBudget(max_tool_calls=1))
    usage = UsageRecord()
    agent = EvidenceAgent()
    agent.max_queries = 3
    _, coverage, _ = agent.retrieve(task, ContextPack(), AgentRuntime(), query="harbor", topic="",
        policy="autonomous", selected_queries=["port", "vessel", "harbor"], search_cache={"vessel": []}, usage=usage)
    assert sent == ["port"] and usage.tool_calls == 1
    assert coverage.executed and "fixture outage" in str(coverage.failures)
    assert "harbor" in str(coverage.uncovered) and "额度" in str(coverage.uncovered)


def test_model_can_screen_the_last_search_results_and_preserves_index_errors():
    from types import SimpleNamespace
    from src.agents.evidence import EvidenceAgent
    from src.agents.protocol import AgentTask, ContextPack, TaskBudget, UsageRecord
    from src.agents.runtime import AgentRuntime

    model = SimpleNamespace(invoke=lambda messages: SimpleNamespace(
        content='{"selected":[{"index":0,"reason":"survey of vessels"}]}'))
    runtime = AgentRuntime(llm_factory=lambda stage: model)
    task = AgentTask(agent="evidence", objective="evaluate", budget=TaskBudget(max_tool_calls=1))
    error = {"source": "OpenAlex", "error": "unavailable"}
    rows = EvidenceAgent().select_related([error, {"title": "Vessel survey"}], "vessel",
        task, ContextPack(), runtime, UsageRecord(tool_calls=1))
    assert rows[0].get("_relevance_verified") is True and rows[1] == error


def test_same_title_with_distinct_dois_keeps_each_abstract_and_library_identity(tmp_path, monkeypatch):
    from src.kb import bridge
    from src.research.schemas import RetrievalCoverage
    from src.tools.search_tools import merge_papers

    monkeypatch.setattr("src.config.DATA_DIR", tmp_path)
    monkeypatch.setattr("src.kb.publication.verify_publication", dict)
    monkeypatch.setattr(bridge, "_download_fulltext_for", lambda papers, **kwargs: papers)
    monkeypatch.setattr(bridge, "_embedding_enabled", lambda: False)
    papers = [{"title": "Harbor study", "authors": "L. Wang", "year": "2020",
               "doi": f"10.1234/{key}", "abstract": excerpt} for key, excerpt in
              (("a", "Western port sample."), ("b", "Eastern port sample."))]
    hits = merge_papers([], papers)
    assert len(hits) == 2
    items = bridge._harvest_external(["harbor study"], SourcePolicy.autonomous, RetrievalCoverage(),
        topic="harbor", search_fn=lambda *args: hits, per_query=2, ingest=True)
    assert {item.doi: item.excerpt for item in items} == {p["doi"]: p["abstract"] for p in papers}
    assert len({item.source_id for item in items}) == 2
