import json
from types import SimpleNamespace

import pytest

from src.agents.protocol import AgentTask, ObjectRef, UsageRecord
from src.agents.writing import WritingAgent
from src.publication.schemas import Block, Manuscript, Section, WritingPacket


@pytest.mark.parametrize("field,locator,refs,category", [
    ("title", "", [{"id": "blk-manuscript-title"}], "readability"),
    ("abstract", "", [{"id": "blk-manuscript-abstract"}], "readability"),
    ("abstract", "论文摘要", [], "readability"),
    ("title", "title", [], "science"),
    ("abstract", "", [], "readability"),
])
def test_targeted_metadata_patch_accepts_empty_blocks_and_preserves_body(field, locator, refs, category):
    block = Block(block_id="blk-body", text="正文及引用必须保留。")
    block.add_ref("source", ObjectRef(id="src-1", version=3))
    paper = Manuscript(title="原标题", abstract="原摘要。", sections=[Section(blocks=[block])])
    issues = [{"issue_id": "issue-meta", "category": category, "summary": "修改表述",
               "locator": locator, "affected_refs": refs, "quoted_text": getattr(paper, field),
               "acceptance": ["保持条件与证据边界"]}]
    response = {field: "修订后的标题" if field == "title" else "条件成立时，网络能力可改善信息传递。",
                "blocks": [], ("abstract" if field == "title" else "title"): "未授权改动"}
    calls = []
    def invoke(messages):
        calls.append(messages)
        return SimpleNamespace(content=json.dumps(response))
    runtime = SimpleNamespace(llm_available=lambda *_: True, llm=lambda *_a, **_k: SimpleNamespace(invoke=invoke))
    result, note = WritingAgent()._patch_with_llm(AgentTask(agent="writing", objective="局部修订"), runtime,
        UsageRecord(), WritingPacket(prior_manuscript=paper.to_dict(), review_issues=issues))
    assert result is not None, note
    assert len(calls) == 1 and getattr(result, field) == response[field]
    other = "abstract" if field == "title" else "title"
    assert getattr(result, other) == getattr(paper, other)
    assert [section.to_dict() for section in result.sections] == [section.to_dict() for section in paper.sections]
    assert getattr(paper, field) != response[field]
    assert result.revision_log[-1]["metadata_fields"] == [field]


def test_invalid_metadata_reply_preserves_original():
    paper = Manuscript(title="原标题", abstract="原摘要。", sections=[Section(blocks=[Block(text="正文")])])
    runtime = SimpleNamespace(llm_available=lambda *_: True, llm=lambda *_a, **_k: SimpleNamespace(
        invoke=lambda *_: SimpleNamespace(content=json.dumps({"title": ""}))))
    result, note = WritingAgent()._patch_with_llm(AgentTask(agent="writing", objective="修改标题"), runtime,
        UsageRecord(), WritingPacket(prior_manuscript=paper.to_dict(), review_issues=[
            {"category": "readability", "locator": "标题", "summary": "标题不清楚"}]))
    assert result is None and note
    assert paper.title == "原标题"


def test_metadata_reply_cannot_modify_blocks_even_if_model_supplies_them():
    paper = Manuscript(title="原标题", abstract="原摘要。", sections=[Section(blocks=[Block(block_id="blk-body", text="原正文")])])
    response = {"title": "限于条件模型的分析", "blocks": [{"block_id": "blk-body", "text": "未授权改写"}]}
    runtime = SimpleNamespace(llm_available=lambda *_: True, llm=lambda *_a, **_k: SimpleNamespace(
        invoke=lambda *_: SimpleNamespace(content=json.dumps(response))))
    result, note = WritingAgent()._patch_with_llm(AgentTask(agent="writing", objective="改标题"), runtime,
        UsageRecord(), WritingPacket(prior_manuscript=paper.to_dict(), review_issues=[
            {"category": "readability", "block_id": "blk-manuscript-title", "summary": "限定标题"}]))
    assert result is not None, note
    assert result.title == response["title"] and result.all_blocks()[0].text == "原正文"
