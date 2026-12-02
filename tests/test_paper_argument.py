import json

from src.agents.writer_plan import build_paper_outline, refine_outline, repeated_display_locations
from src.publication.schemas import WritingPacket


def test_outline_distinguishes_a_formal_result_from_open_empirical_claims():
    claims = [{"status": "supported", "support_kind": "constraint_solve", "claim_type": "descriptive"},
              {"status": "proposed", "support_kind": "none", "claim_type": "causal"}]
    def results_heading():
        return next(row["heading"] for row in build_paper_outline(WritingPacket(claims=claims))
                    if row["role"] == "result")

    assert results_heading() == "形式推导与待检验命题"
    claims[1].update(status="supported", support_kind="statistical_estimate")
    assert results_heading() == "研究结果与证据链"


def test_long_chapter_purpose_keeps_the_planned_chapters_and_question_ids():
    baseline = build_paper_outline(WritingPacket())
    baseline[2]["question_ids"] = ["sq-method"]
    research_design = "交代研究对象、指标单位与条件。" * 24
    rows = [{"role": role, "heading": heading, "purpose": purpose, "question_ids": ids}
            for role, heading, purpose, ids in (
                ("introduction", "两种预测", "提出问题", []),
                ("method", "分析框架与识别边界", research_design, ["sq-method"]),
                ("result", "证据可支持的条件", "推导有限结论", []),
                ("conclusion", "可区分的预测", "说明边界", []))]
    result = refine_outline({"sections": rows}, baseline)
    assert [item["heading"] for item in result] == [item["heading"] for item in rows]
    assert result[1]["purpose"] == research_design and result[1]["question_ids"] == ["sq-method"]


def test_repeated_display_review_points_to_distinct_chapters_without_merging_different_formulas():
    formula = r"\begin{aligned}x &= y \\ y &= z\end{aligned}"
    groups = repeated_display_locations([
        {"blocks": [{"block_id": "a", "math": formula}, {"block_id": "same-section", "math": "x=y"}]},
        {"blocks": [{"block_id": "b", "math": formula}, {"block_id": "different", "math": formula.replace("z", "-z")},
                    {"block_id": "short", "math": "x=y"}]}])
    assert groups == [["a", "b"]]


def test_a_short_argument_can_integrate_related_work_and_discussion():
    from types import SimpleNamespace
    from src.agents.writing import WritingAgent

    packet = WritingPacket(claims=[{"id": "c", "statement": "条件阈值"}])
    base = build_paper_outline(packet)
    roles = ["introduction", "method", "result", "conclusion"]
    rows = [{"role": role, "heading": title, "purpose": purpose}
            for role, title, purpose in zip(roles, ["两种解释", "阈值定义", "何时跨过阈值", "可区分的预测"],
                ["比较解释与文献", "列出可比条件", "推导阈值的必要条件", "说明区分两种解释的观测"])]
    outline = refine_outline({"sections": rows}, base)
    assert [row["heading"] for row in outline] == [row["heading"] for row in rows]
    assert refine_outline({"sections": rows[:2] + rows[3:]}, base) == base
    payload = {"sections": [{**row, "blocks": [{"text": row["purpose"]}]} for row in rows]}
    llm = SimpleNamespace(invoke=lambda messages: SimpleNamespace(content=json.dumps(payload)))
    manuscript, note = WritingAgent()._draft_compact_with_llm(llm, packet, base, [])
    assert not note and [section.role for section in manuscript.sections] == roles


def test_planning_and_abstract_get_exact_checked_targets_and_open_links():
    from src.agents.writer_plan import claim_basis
    packet = WritingPacket(claims=[{"id":"c", "version":2, "status":"supported",
        "statement":"检测率上升，行为改变", "formal_spec":{"premises":["x>=0"], "conclusion":"x+1>x"}}],
        verifications=[{"claim_id":"c", "claim_version":1, "id":"old", "validation_status":"verified",
                        "arguments":{"conclusion":"obsolete"}},
                       {"claim_id":"c", "claim_version":2, "id":"v2", "validation_status":"verified",
                        "scope":"target", "arguments":{"premises":["x>=0"], "conclusion":"x+1>x"}}],
        obligations=[{"claim_id":"c","claim_version":2,"status":"open","statement":"观测个体行为"}])
    basis = claim_basis(packet)
    assert basis[0]["checked"] == [{"id":"v2","scope":"target","premises":["x>=0"],"target":"x+1>x"}]
    assert "观测个体行为" in basis[0]["open_conditions"]
    assert "obsolete" not in json.dumps(basis)


def test_section_and_fallback_read_the_checked_claim_version():
    from src.agents.writing import _abstract_of, _manuscript_from_payload, finalise_manuscript
    packet = WritingPacket(
        claims=[{"id": "clm-cost", "version": 2, "status": "supported",
                 "statement": "提高查获率后渔船必然合规", "formal_spec": {"conclusion": "q2*F>=C"}}],
        verifications=[{"id": "v2", "claim_id": "clm-cost", "claim_version": 2,
                        "scope": "target", "validation_status": "verified",
                        "arguments": {"premises": ["q1*F>=C", "q2>q1", "F>0"], "conclusion": "q2*F>=C"}}],
        input_versions={"clm-cost": 2},
    )
    summary = _abstract_of(packet)
    assert "渔船必然合规" not in summary
    assert all(term in summary for term in ("q1*F>=C", "q2>q1", "F>0", "q2*F>=C"))
    manuscript = _manuscript_from_payload({"sections": [{"role": "result", "blocks": [
        {"role": "claim", "ref_ids": ["clm-cost"], "text": "达到阈值。"},
        {"role": "claim", "text": "旧结果 clm-cost。"},
    ]}]}, packet)
    current, prior = manuscript.sections[0].blocks
    prior.input_versions = {"clm-cost": 1}
    finalise_manuscript(manuscript, packet)
    assert [(ref.id, ref.version) for ref in current.refs] == [("clm-cost", 2)]
    assert [(ref.id, ref.version) for ref in prior.refs] == [("clm-cost", 1)]
