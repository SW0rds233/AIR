import json
from types import SimpleNamespace

import pytest

from src.agents.protocol import AgentTask, ObjectRef, UsageRecord
from src.agents.writing import WritingAgent, _section_material
from src.publication.schemas import Block, Manuscript, Section, WritingPacket
from src.publication.writing_checks import manuscript_findings
from src.research.problem_formulator import obligations_for_claim
from src.research.schemas import Claim


def test_document_location_is_not_a_sample_or_an_effect_estimate():
    study = {"data_ref": "doc-abc", "data_source_kind": "document", "design": "none"}

    def kinds(claim_type="descriptive", **extra):
        claim = Claim(statement="技术综述列举了远洋渔业。", claim_type=claim_type,
                      study={**study, **extra}, strategy="derivation")
        return {o.kind for o in obligations_for_claim(claim)}

    assert kinds() == {"scope_check", "evidence_support"}
    assert "estimate_effect" in kinds("causal")
    assert "estimate_effect" in kinds(rows=[{"delay": 1}])
    assert "estimate_effect" in kinds(outcome_col="delay")
    assert "estimate_effect" in kinds(data_ref="fleet.csv", data_source_kind="real")


def test_unattributed_external_facts_are_localized_even_in_conclusion():
    body = Block(block_id="b", text="另有材料称替代方案采用不同组网。")
    body.add_ref("claim", ObjectRef(id="c"))
    paper = Manuscript(sections=[Section(role="conclusion", blocks=[
        body, Block(block_id="n", text="已登记材料显示，规划数量为 500 颗。"),
        Block(block_id="a", text="缺少公开材料，不能判断规划规模。"),
        Block(block_id="h", text="若时延降至 50 ms，则可测试实时性。")])])
    assert {i for i, _ in manuscript_findings(paper, WritingPacket())} == {"b", "n"}
    body.add_ref("source", ObjectRef(id="doc"))
    assert {i for i, _ in manuscript_findings(paper, WritingPacket())} == {"n"}


@pytest.mark.parametrize("quote,expected", [("计划建设 500 个终端。", True), ("已建成 500 个终端。", False)])
def test_single_pass_before_abstract_requires_verbatim_basis_for_new_citations(quote, expected):
    source = {"id": "doc", "source_id": "doc", "title": "Study", "venue": "Journal", "year": "2025",
              "authors": "A Chen", "publication_type": "journal-article", "publication_status": "published",
              "publication_verified_by": "crossref", "doi": "10.1234/study", "excerpt": "计划建设 500 个终端。",
              "locator": "p1", "content_level": "fulltext"}
    packet = WritingPacket(sources=[source], claims=[{"id": "c", "statement": "终端建设计划。"}])
    calls = []

    def invoke(messages):
        prompt = messages[-1].content
        calls.append(prompt)
        if "只写第 " in prompt:
            out = {"blocks": [{"role": "reasoning", "text": "解释边界。"}]}
            if "只写第 1 " in prompt:
                out = {"blocks": [{"role": "evidence", "text": "公开材料显示计划建设 500 个终端。", "ref_ids": ["c"]}]}
        elif "补核缺少来源" in prompt:
            out = {"corrections": [{"index": 1, "text": "公告记载计划建设 500 个终端。",
                                    "sources": [{"id": "doc", "quote": quote}]}]}
        else:
            out = {}
        return SimpleNamespace(content=json.dumps(out))

    runtime = SimpleNamespace(llm=lambda *a, **kw: SimpleNamespace(invoke=invoke))
    paper, _ = WritingAgent()._draft_with_llm(AgentTask(agent="writing", objective="起草"),
                                              runtime, UsageRecord(), packet)
    block = paper.sections[0].blocks[0]
    assert sum("补核缺少来源" in prompt for prompt in calls) == 1
    assert "据实际正文生成准确" in calls[-1]
    assert ("source" in block.ref_kinds) is expected
    assert "claim" in block.ref_kinds
    assert ("公告记载" in block.text) is expected


def test_early_and_closing_sections_see_the_same_variable_meanings_and_units():
    packet = WritingPacket(models=[{"id": "m", "name": "采用模型", "variables": [
        {"symbol": "D", "meaning": "边际变化", "unit": "小时"}]}])
    for role in ("introduction", "literature", "conclusion"):
        material = _section_material(packet, role, [])
        assert "边际变化" in material and "小时" in material


def test_wrong_numbers_and_ambiguous_edits_do_not_silently_create_references():
    blocks = [{"text": "公告显示计划部署 500 个终端。", "role": "evidence", "ref_ids": ["c"]} for _ in range(3)]
    quote = "已完成部署 500 个终端。"
    row = {"text": "公告显示完成 500 个终端。", "sources": [{"id": "doc", "quote": quote}]}
    response = {"corrections": [{**row, "index": 1, "text": "公告显示完成 500% 的任务。"},
                                {**row, "index": 2}, {**row, "index": 2},
                                {"index": 3, "text": "缺少终端部署的原始公告，数量尚待核实。", "sources": []}]}
    llm = SimpleNamespace(invoke=lambda _: SimpleNamespace(content=json.dumps(response)))
    WritingAgent._check_attributions(llm, [{"blocks": blocks}], [{"id": "doc", "excerpt": quote}])
    assert all(block["ref_ids"] == ["c"] for block in blocks)
    assert [b["role"] for b in blocks] == ["evidence", "evidence", "limitation"]
    assert blocks[2]["needs_check"] and "500" not in blocks[2]["text"]
