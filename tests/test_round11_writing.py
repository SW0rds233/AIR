from types import SimpleNamespace

from src.agents.protocol import AgentTask, ContextPack, ObjectRef, UsageRecord
from src.agents.writer_plan import build_paper_outline
from src.agents.writing import WritingAgent
from src.publication.references import author_metadata_problems
from src.publication.schemas import Block, Manuscript, Section, WritingPacket
from src.publication.writing_checks import manuscript_findings


def test_missing_effect_estimate_returns_targeted_work_through_writing(monkeypatch):
    packet = WritingPacket(main_question="请提出能源设备变化的影响与推算方法。")
    assert any("可代入" in s["purpose"] for s in build_paper_outline(packet))
    block = Block(block_id="blk-method", text="本文不以效应估计为目标。")
    paper = Manuscript(title="研究", sections=[Section(role="method", heading="方法", blocks=[block])])
    agent = WritingAgent()
    monkeypatch.setattr(agent, "_draft_with_llm", lambda *_: (paper, ""))
    run = agent._run(AgentTask(agent="writing", objective="写作"),
                     ContextPack(request=packet.main_question), SimpleNamespace(llm_available=lambda *_: True),
                     UsageRecord(), [])
    need = next(n for n in run.followup_needs if "blk-method" in (n.hints.get("focus_blocks") or []))
    assert need.owner == "writing" and any("计算规则" in a for a in need.acceptance)
    block.text = "情景推算以原系统为基线，增量收益 B = Δq × p，单位为元；q 由产量记录取得。"
    assert not manuscript_findings(Manuscript(sections=[Section(role="method", blocks=[block])]), packet)
    assert not manuscript_findings(paper, WritingPacket(original_request="本次不需要推算，只讨论边界。"))


def test_cited_quote_uses_only_current_document_and_inference_gets_its_own_block():
    block = Block(block_id="blk-e", text="综述指出：“应加快应用能力”。据此本文推断服务会普及。")
    block.add_ref("source", ObjectRef(id="s", version=2))
    paper = Manuscript(sections=[Section(role="literature", blocks=[block])])
    packet = WritingPacket(sources=[{"id":"s", "version":1, "excerpt":"应加快应用能力"},
        {"id":"s", "version":2, "excerpt":"尤其是加快应用能力"},
        {"id":"other", "excerpt":"应加快应用能力"}])
    corrections = [detail for _, detail in manuscript_findings(paper, packet)]
    assert any("无法逐字核对" in detail for detail in corrections)
    assert any("分块" in detail for detail in corrections)
    paper.sections[0].blocks[0].text = "综述指出：“尤其是加快应用能力”。"
    assert not manuscript_findings(paper, packet)


def test_cited_missing_journal_locator_routes_to_metadata_repair():
    block = Block(text="既有研究的背景。")
    block.add_ref("source", ObjectRef(id="s"))
    paper = Manuscript(sections=[Section(role="literature", blocks=[block])])
    packet = WritingPacket(sources=[{"id":"s", "doi":"10.1234/example", "publication_type":"journal-article"}])
    needs = WritingAgent()._needs_from(paper, packet, [])
    need = next(n for n in needs if n.hints.get("metadata_only"))
    assert need.owner == "evidence" and need.hints["focus_blocks"] == ["s"] and not need.blocking
    packet.sources[0]["pages"] = "e042"
    assert not any(n.hints.get("metadata_only") for n in WritingAgent()._needs_from(paper, packet, []))


def test_bilingual_affiliation_misfiled_as_person_does_not_become_an_author():
    authors = [{"family":"Jiang", "given":"Xingwei"},
               {"family":"国家卫星海洋应用中心 National Satellite Ocean Application Service"}]
    assert author_metadata_problems({"author_metadata":authors})
    assert not author_metadata_problems({"author_metadata":[{"name":"National Satellite Ocean Application Service"}]})
