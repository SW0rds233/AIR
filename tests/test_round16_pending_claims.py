from src.agents.writing import _section_material, finalise_manuscript
from src.publication.schemas import Block, Manuscript, Section, WritingPacket
from src.research.acceptance import delivery_gate
from src.research.schemas import Claim, ObjectRef, ProofObligation, ResearchSnapshot


def test_pending_claims_reach_writer_and_keep_local_gate_checks():
    claim = Claim(id="clm-now", version=2, statement="装机降低通信中断时长。", claim_type="predictive")
    obligation = ProofObligation(id="obl-now", claim_id=claim.id, claim_version=2,
                                 statement="需要通信日志与未装机船对照。", status="blocked")
    packet = WritingPacket(claims=[claim.model_dump(mode="json")], obligations=[
        obligation.model_dump(mode="json"), {**obligation.model_dump(mode="json"), "id": "obl-old", "claim_version": 1}])
    for role in ["introduction", "method", "result", "discussion", "conclusion", "revision"]:
        material = _section_material(packet, role, [])
        assert "obl-now" in material and "obl-old" not in material and "待核验" in material

    block = Block(block_id="b-current", text="本样本是否下降仍是待核验的预测。",
                  refs=[ObjectRef(id=claim.id, version=2)], ref_kinds=["claim"])
    stale = Block(block_id="b-old", text="旧命题仍待核验。", refs=[ObjectRef(id=claim.id, version=1)],
                  ref_kinds=["claim"])
    manuscript = Manuscript(sections=[Section(blocks=[block, stale])])
    finalise_manuscript(manuscript, packet)
    assert block.needs_check and not stale.needs_check
    assert block.text == "本样本是否下降仍是待核验的预测。"
    snapshot = ResearchSnapshot(project_id="p", claims=[claim], obligations=[obligation], writing_map={claim.id: block.block_id})
    def assess(blocks):
        return delivery_gate("研究背景。" * 55, snapshot, blocks=blocks)
    assert any("仍不构成已证结论" in text for text in assess([block]).unresolved)
    assert any("b-old" in text for text in assess([block, stale]).reasons)
    block.text = "这是待检验的预测，尚未取得航次日志。"
    assert any("仍不构成已证结论" in text for text in assess([block]).unresolved)
    block.text = "这是待检验的预测。实测结果表明中断时长下降。"
    assert any("b-current" in text for text in assess([block]).reasons)
    block.text = "本研究已经证明通信中断时长下降。这项预测待核验。"
    assert any("b-current" in text for text in assess([block]).reasons)
