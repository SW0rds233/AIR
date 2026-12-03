from src.agents.protocol import AgentTask, ContextPack, ObjectRef
from src.agents.writing import WritingAgent, _manuscript_from_payload, apply_block_patch, build_packet_from_context
from src.publication.references import format_reference
from src.publication.schemas import Block, Manuscript, Section, WritingPacket
from src.publication.writing_checks import manuscript_findings


def test_structural_feedback_checks_numbers_against_the_cited_version_and_locates_repeated_conditions():
    counterexample = "若两个渔区面对相同的作业条件却出现相同的新增服务采用率，则预测的区域差异不成立。"
    method = Block(block_id="method", text=("模型引入带宽约束以界定可用时段。" * 26) + "规则可被证伪：" + counterexample)
    result = Block(block_id="result", text="正文列出四个链环。预测可被证伪：" + counterexample)
    result.add_ref("claim", ObjectRef(id="first", version=2))
    paper = Manuscript(sections=[Section(role="method", blocks=[method]), Section(role="result", blocks=[result])])
    packet = WritingPacket(original_request="研究技术对渔业的影响", claims=[
        {"id":"first", "version":2, "mechanism_links":list("ABCDE")},
        {"id":"second", "version":1, "mechanism_links":list("ABCD")}])
    notes = manuscript_findings(paper, packet)
    assert any(key == "method" and "长段" in msg for key, msg in notes)
    assert any(key == "result" and "重复" in msg and "method" in msg for key, msg in notes)
    assert any(key == "result" and "5" in msg and "first" in msg for key, msg in notes)
    result.refs[0] = ObjectRef(id="second", version=1)
    assert not any("命题所列" in msg for _, msg in manuscript_findings(paper, packet))


def test_writer_can_bind_registered_plan_and_limitations_in_draft_and_revision():
    context = ContextPack(objects={"gap":[{"id":"g", "version":2, "statement":"样本偏向近岸船"}],
                                   "validation_plan":[{"id":"exp", "version":3}]})
    packet = build_packet_from_context(AgentTask(agent="writing", objective="写作"), context)
    paper = _manuscript_from_payload({"sections":[{"role":"discussion","heading":"讨论与局限",
        "blocks":[{"text":"调查对象集中于近岸，有待补充外海船样本。", "role":"limitation", "ref_ids":["exp"]}]}]},packet)
    block = paper.all_blocks()[0]
    assert list(zip(block.ref_kinds, [r.version for r in block.refs])) == [("validation_plan", 3)]
    assert any("g" in msg and "局限" in msg for _, msg in manuscript_findings(paper, packet))
    patched = apply_block_patch(paper, [{"block_id":block.block_id, "text":"近岸样本难以代表外海船队，需要外海对照。", "gap_ids":["g"]}],
        {block.block_id}, gap_versions={"g":2})
    assert ("gap",ObjectRef(id="g",version=2)) in zip(patched.all_blocks()[0].ref_kinds,patched.all_blocks()[0].refs)
    assert not manuscript_findings(patched, packet)


def test_unconfirmed_zero_volume_issue_are_checked_without_inventing_or_losing_real_locators():
    source = {"id":"doc", "publication_type":"journal-article", "doi":"10.1234/j", "title":"T",
              "venue":"J", "authors":"A", "year":"2026", "volume":"0", "issue":"0", "pages":"1-27"}
    block = Block(text="文献背景")
    block.add_ref("source", ObjectRef(id="doc"))
    paper = Manuscript(sections=[Section(blocks=[block])])
    needs = WritingAgent()._needs_from(paper, WritingPacket(sources=[source]), [])
    assert any(n.hints.get("metadata_only") for n in needs)
    entry = format_reference(source)
    assert "0(0)" not in entry and "1-27" in entry and "10.1234/j" in entry
    assert "10(0)" in format_reference({**source, "volume":"10"})
