from src.agents.writing import _section_material, finalise_manuscript, render_markdown
from src.publication.schemas import Block, Manuscript, Section, WritingPacket
from src.research.acceptance import _pending_disclosure_problems
from src.research.schemas import Claim, ObjectRef, ProofObligation, ResearchModel, ResearchSnapshot


def test_disclose_current_obligation_in_paper_and_review_without_certifying_claim():
    from src.publication.review_batches import review_block_text
    from src.publication.render_latex import _render_block
    from src.publication.manuscript_state import manuscript_identity

    claim = Claim(id="c", version=3, statement="采用后收入增加")
    obligation = ProofObligation(id="o", claim_id="c", claim_version=3,
                                 statement="需排除其他影响", kind="control_confound")
    packet = WritingPacket(claims=[claim.model_dump()], obligations=[obligation.model_dump(mode="json")])
    block = Block(text="采用后收入可能增加。", refs=[ObjectRef(id="o", version=1)], ref_kinds=["obligation"])
    stale = Block(refs=[ObjectRef(id="c", version=2)], ref_kinds=["claim"])
    manuscript = Manuscript(sections=[Section(blocks=[block, stale])])
    finalise_manuscript(manuscript, packet)
    finalise_manuscript(manuscript, packet)
    assert block.ref_kinds == ["obligation", "claim"] and block.refs[-1].version == 3
    assert block.needs_check and not stale.needs_check
    note = block.pending_disclosure
    assert "待核验" in note and "混杂" in note
    assert render_markdown(manuscript).count(note) == 1
    assert note in review_block_text(block.to_dict())
    assert note in "\n".join(_render_block(block, {}, {}))
    current = manuscript.to_dict()
    identity = manuscript_identity(current)
    del current["sections"][0]["blocks"][0]["pending_disclosure"]
    assert manuscript_identity(current) != identity
    assert not _pending_disclosure_problems("c", 3, [block])
    block.text = "本研究已经证明收入增加。"
    assert _pending_disclosure_problems("c", 3, [block])
    packet.obligations[0]["status"] = "closed"
    finalise_manuscript(manuscript, packet)
    assert not block.pending_disclosure


def test_conditional_framework_is_scoped_to_the_model_construction_question(tmp_path):
    from src.research.delivery import assess_delivery
    from src.research.store import ResearchStore

    question = {"question_id": "q", "kind": "model_construction", "statement": "给出条件模型"}
    model = ResearchModel(id="m", name="采用门槛", question_ids=["q"], mechanism="成本超过收益时放弃采用",
        formal_encoding="Y = 1[B>C]", variables=[{"symbol":"B","meaning":"收益","unit":"元","domain":"非负"}],
        assumptions=[{"statement":"在单期内决策","origin":"proposed"}], applicability="单船单期",
        why_chosen="可区分固定成本和经营收益", rejected=[{"name":"线性外推","reason":"缺少固定成本"}],
        open_conditions=["船级成本和收入需要航次日志"])
    snapshot = ResearchSnapshot(project_id="p", models=[model])
    store = ResearchStore("p", tmp_path / "test.sqlite")
    def run():
        return assess_delivery(store, project_id="p", problem_id="x", run_id="r", snapshot=snapshot,
                               research_questions=[question])
    try:
        result = run()
        assert any("条件分析" in s for s in result.theory.unresolved)
        assert not any("尚未选定" in s for s in result.blocking) and not model.selected
        packet = WritingPacket(research_questions=[question], models=[model.model_dump(mode="json")])
        assert '"conditional_framework": true' in _section_material(packet, "method", [])
        snapshot.claims = [Claim(id="c", statement="已有船舶采用该服务", model_ref=ObjectRef(id="m", version=1))]
        assert any("尚未选定" in s for s in run().blocking)
        snapshot.claims = []
        snapshot.models.append(model.model_copy(update={"id": "m2"}))
        assert any("尚未选定" in s for s in run().blocking)
        snapshot.models.pop()
        model.open_conditions = []
        assert any("尚未选定" in s for s in run().blocking)
    finally:
        store.close()
