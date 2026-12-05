import json

from src.kb.publication import verify_publication
from src.kb.publisher_metadata import publisher_metadata
from src.publication.references import author_metadata_problems, citation_eligible, format_reference


def test_export_resolves_bibliography_from_the_same_evidence_as_the_snapshot(tmp_path, monkeypatch):
    from src import config
    from src.graph.research_graph import TeamRun
    from src.graph.team_session import TeamSession
    from src.publication.schemas import Block, Manuscript, Section
    from src.research.schemas import ObjectRef

    monkeypatch.setattr(config, "DATA_DIR", tmp_path / "data")
    monkeypatch.setattr(config, "OUTPUT_DIR", tmp_path / "out")
    team = TeamRun(project_id="project", problem_id="question", run_id="run")
    store = team.task_store.store
    try:
        source = {"id": "excerpt", "source_id": "document", "title": "Registered paper",
                  "authors": "Alice Smith", "year": "2025", "venue": "Journal",
                  "location": "p. 4", "publication_type": "journal-article",
                  "publication_verified_by": "crossref", "publication_status": "published",
                  "_scope": {"problem_id": "question", "run_id": "run"}}
        store.put("evidence", "excerpt", source)
        store.put("evidence", "document", {**source, "id": "document", "title": "Foreign paper",
                                         "_scope": {"problem_id": "elsewhere", "run_id": "other"}})
        paper = Manuscript(sections=[Section(heading="正文", blocks=[
            Block(text="背景。", ref_kinds=["source"], refs=[ObjectRef(id="document")])])])
        store.put("manuscript", paper.manuscript_id, {**paper.to_dict(), "_scope": source["_scope"]})
        team.outcome.status = "stopped"
        package = TeamSession(team).export()
        tex = (package / "paper.tex").read_text("utf8")
        assert "Registered paper" in tex and "Foreign paper" not in tex
        assert [row["id"] for row in json.loads((package / "evidence.json").read_text("utf8"))] == ["excerpt"]
        manifest = json.loads((package / "manifest.json").read_text("utf8"))
        assert manifest["manuscript_traceability"]["citations"] == [{
            "index": 1, "source_id": "document", "evidence_id": "excerpt", "evidence_version": 1,
            "locator": "p. 4", "cited_by_blocks": [paper.sections[0].blocks[0].block_id]}]
    finally:
        store.close()


def test_unresolved_export_uses_final_claim_count_and_preserves_research_notes(tmp_path, monkeypatch):
    from src import config
    from src.graph.research_graph import TeamRun
    from src.graph.team_session import TeamSession
    from src.research.schemas import Claim

    monkeypatch.setattr(config, "DATA_DIR", tmp_path / "data")
    monkeypatch.setattr(config, "OUTPUT_DIR", tmp_path / "out")
    team = TeamRun(project_id="project", problem_id="question", run_id="run")
    store = team.task_store.store
    try:
        for index in range(3):
            claim = Claim(statement=f"待验证假说 {index}")
            store.put("claim", claim.id, {**claim.model_dump(mode="json"),
                      "_scope": {"problem_id": "question", "run_id": "run"}})
        preliminary = "没有任何已确定结论 (快照里没有命题), 只能作为研究备忘录导出"
        team.outcome.delivery = {"unresolved": [preliminary]}
        team.outcome.unresolved_report = {"unresolved": [preliminary, "仍缺少船端测量"]}
        team.outcome.status = "stopped"
        package = TeamSession(team).export()
        notes = json.loads((package / "unresolved-details.json").read_text("utf8"))
        assert preliminary not in notes and "仍缺少船端测量" in notes
        assert any("已登记 3 条命题" in note for note in notes)
    finally:
        store.close()


def test_publication_gate_requires_the_printed_bibliography():
    from src.research.acceptance import publication_gate
    from src.research.schemas import ResearchSnapshot
    paper = "## 摘要\n摘要\n**关键词：** 研究\n## 正文\n[1] 所示的结果。\n## 参考文献\n"
    source = {"source_id": "document", "index": 1, "locator": "p. 4", "title": "Registered paper",
              "authors": "Alice Smith", "year": "2025", "venue": "Journal",
              "publication_type": "journal-article", "publication_verified_by": "crossref",
              "publication_status": "published"}
    result = publication_gate(paper, ResearchSnapshot(project_id="project"), [source], "ok")
    assert any("参考文献表中没有的编号" in reason for reason in result.reasons)
    printed = paper + "[1] Smith A. Other paper[J]. Journal, 2025. DOI:10.1234/other."
    result = publication_gate(printed, ResearchSnapshot(project_id="project"),
                              [{**source, "doi": "10.1234/original"}], "ok")
    assert any("DOI" in reason and "[1]" in reason for reason in result.reasons)
    result = publication_gate(printed, ResearchSnapshot(project_id="project"), [], "ok")
    assert any("对应的来源" in reason for reason in result.reasons)


def test_revisioned_source_is_not_replaced_by_a_new_excerpt_or_doi(tmp_path):
    from src.publication.references import cited_reference_rows
    from src.publication.schemas import Block, Manuscript, Section
    from src.research.acceptance import publication_gate
    from src.research.schemas import ObjectRef
    from src.research.snapshot import snapshot_from_store
    from src.research.store import ResearchStore

    store = ResearchStore("project", tmp_path / "versions.sqlite")
    try:
        initial = {"id": "excerpt", "source_id": "doc", "title": "Paper", "locator": "p. 1",
                   "excerpt": "Original result", "doi": "10.1234/first"}
        store.put("evidence", "excerpt", initial)
        store.put("evidence", "excerpt", {**initial, "locator": "p. 2", "excerpt": "Revised reading",
                                         "doi": "10.1234/new"})
        snapshot = snapshot_from_store(store, project_id="project", problem_id="q", run_id="r")
        source = snapshot.evidence[0].model_dump(mode="json")
    finally:
        store.close()
    assert source["version"] == 2
    block = Block(block_id="old", refs=[ObjectRef(id="doc")], ref_kinds=["source"])
    paper = Manuscript(sections=[Section(blocks=[block])])
    row, = cited_reference_rows(paper, [source])
    mismatch = {"requested_by_block": {"old": [1]}, "available_versions": [2]}
    assert row["version_mismatch"] == mismatch
    assert not row.get("doi") and not row.get("excerpt") and not row["locator"]
    from src.research.package import _traceability
    trace = _traceability(snapshot, "结果", paper)["citations"][0]
    assert trace["version_mismatch"] == mismatch and trace["evidence_id"] is None
    result = publication_gate("## 正文\n结果[1]。\n## 参考文献\n[1] Paper", snapshot, [row], "ok")
    assert not result.passed and any("引用版本" in reason for reason in result.reasons)
    block.refs[0] = ObjectRef(id="doc", version=2)
    current, = cited_reference_rows(paper, [source])
    assert "version_mismatch" not in current and current["locator"] == "p. 2"
    block.refs[0] = ObjectRef(id="doc")
    legacy, = cited_reference_rows(paper, [initial])
    assert "version_mismatch" not in legacy and legacy["doi"] == "10.1234/first"


def test_revising_from_a_ranked_assessment_keeps_the_version_of_the_cited_document():
    from types import SimpleNamespace
    from src.agents.protocol import AgentTask, ObjectRef, UsageRecord
    from src.agents.writing import WritingAgent
    from src.publication.schemas import Block, Manuscript, Section, WritingPacket

    source = {"id": "doc", "source_id": "doc", "version": 7, "publication_status": "published",
              "publication_type": "journal-article", "publication_verified_by": "crossref",
              "title": "Survey", "year": "2024", "authors": "A Researcher", "venue": "Journal",
              "relation": "insufficient", "locator": "p.1", "excerpt": "Prior description"}
    passage = {**source, "id": "assessment", "version": 1, "relation": "background",
               "excerpt": "Another passage", "locator": "p.2"}
    block = Block(text="初稿", refs=[ObjectRef(id="doc", version=7)], ref_kinds=["source"])
    prior = Manuscript(sections=[Section(heading="结果", blocks=[block])])
    packet = WritingPacket(prior_manuscript=prior.to_dict(), sources=[source, passage])
    import json
    reply = {"blocks": [{"block_id": block.block_id, "text": "修订后的材料说明", "source_ids": ["doc"]}]}
    runtime = SimpleNamespace(llm_available=lambda *a: True,
        llm=lambda *a, **kw: SimpleNamespace(invoke=lambda messages: SimpleNamespace(content=json.dumps(reply))))
    draft, note = WritingAgent()._patch_batch_with_llm(AgentTask(agent="writing", objective="修订"),
        runtime, UsageRecord(), packet, target_ids=[block.block_id], check_abstract=False)
    assert draft is not None, note
    revised = draft.all_blocks()[0]
    assert revised.refs[0].version == revised.input_versions["doc"] == 7


def test_writer_and_citation_revisions_record_the_version_the_writer_received():
    from src.agents.protocol import AgentTask, ContextPack
    from src.agents.writing import _manuscript_from_payload, apply_block_patch, build_packet_from_context
    task = AgentTask(agent="writing", objective="Write")
    context = ContextPack(objects={"evidence": [{"id": "excerpt", "source_id": "doc", "version": 2}]})
    packet = build_packet_from_context(task, context)
    assert packet.input_versions["doc"] == 2
    paper = _manuscript_from_payload({"sections": [{"heading": "Evidence", "blocks": [
        {"text": "Finding.", "ref_ids": ["doc"]}]}]}, packet)
    block = paper.sections[0].blocks[0]
    assert block.refs[0].version == 2
    patch = [{"block_id": block.block_id, "text": "Revised finding.", "source_ids": ["doc"]}]
    assert apply_block_patch(paper, patch, {block.block_id}, source_ids={"doc"}).all_blocks()[0].refs[0].version == 2
    revised = apply_block_patch(paper, patch, {block.block_id}, source_ids={"doc": 3})
    assert revised.all_blocks()[0].refs[0].version == 3
    assert revised.all_blocks()[0].input_versions["doc"] == 3


def test_mixed_byline_with_chinese_postcode_requires_publisher_names():
    people = [{'given': 'First', 'family': 'Author'},
              {'name': '研究所 北京100101'}]
    item = {'author_metadata': json.dumps(people, ensure_ascii=False)}
    assert author_metadata_problems(item)
    assert not author_metadata_problems({'author_metadata': '[{"name":"紫金山实验室"},{"name":"北京邮电大学"}]'})


def test_mixed_byline_does_not_guess_family_name_without_structured_fields():
    from src.kb.publisher_metadata import publisher_authors
    source = {"authors": "Xu Jingjun, 覃恬恬, 韩立民", "title": "海洋“碳汇渔业”研究述评"}
    assert format_reference(source).startswith("Xu Jingjun, 覃恬恬, 韩立民.")
    html = '<meta name="citation_doi" content="10.18402/resci.2018.01.15">' + ''.join(
        f'<meta name="citation_author" content="{name}">' for name in source["authors"].split(", "))
    publisher = publisher_authors(html, "10.18402/resci.2018.01.15")
    assert format_reference({**source, **publisher}).startswith("Xu Jingjun, 覃恬恬, 韩立民.")
    structured = [{"family": "Xu", "given": "Jingjun"}, {"family": "覃", "given": "恬恬"}]
    assert format_reference({**source, "author_metadata": json.dumps(structured)}).startswith("XU J, 覃恬恬.")


def test_publisher_issue_identifies_conference_contribution_despite_registry_type():
    doi = '10.1000/example'
    series = 'Sample Proceeding: Conference of Science'
    issue = 'Proceedings of the Third International Conference on Science'
    html = (f'<meta name="citation_doi" content="{doi}"><meta name="citation_journal_title" content="{series}">'
            f'<nav class="cmp_breadcrumbs"><a href="/journal/issue/view/5">{issue}</a></nav>')
    location = 'https://publisher.example/article/5'
    def publisher(*args, **kwargs):
        return publisher_metadata(html, doi, url=location)
    registry = {'title':['Research'], 'author':[{'given':'A', 'family':'Smith'}], 'DOI':doi,
                'type':'journal-article', 'container-title':[series], 'volume':'6', 'issue':'1',
                'page':'42-55', 'published':{'date-parts':[[2026]]}}
    paper = {'doi':doi, 'title':'Research', 'authors':'A Smith', 'relation':'background'}
    result = verify_publication(paper, lambda *a, **kw: {'message':registry}, publisher_fetch=publisher)
    assert citation_eligible(result)
    assert '[C]//' + issue in format_reference(result)
    assert json.loads(result['metadata_provenance'])['publication_type'] == location
    assert result['relation'] == 'background'
    assert 'publication_type' not in publisher_metadata(html, '10.1000/other')
    assert 'publication_type' not in publisher_metadata(html.replace('cmp_breadcrumbs', 'other'), doi)
    cached = verify_publication(result, lambda *a, **kw: {'message':registry}, force=True,
                                metadata_only=True, publisher_fetch=lambda *a, **kw: {})
    assert cached['venue'] == issue and cached['publication_type'] == 'proceedings-article'
