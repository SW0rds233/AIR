"""Regressions for broad requests collapsing into one formally true statement."""
import json
from types import SimpleNamespace

from src.agents.protocol import AgentTask, ContextPack, ObjectRef, UsageRecord
from src.agents.writing import WritingAgent, build_packet_from_context, revision_targets, _section_overview
from src.agents.writer_plan import build_paper_outline, refine_outline
from src.publication.manuscript_state import manuscript_identity
from src.publication.quality import publication_quality, quality_from_store
from src.publication.research_coverage import assess_research_coverage, research_questions_from_brief
from src.publication.schemas import Block, Manuscript, Section, WritingPacket


BRIEF = {"main_question": "星网如何支持渔业？", "subquestions": [
    {"subquestion_id": "activity", "statement": "支持哪些活动？", "kind": "mechanism", "needs": ["活动与结果的传导链"]},
    {"subquestion_id": "business", "statement": "业态如何改变？", "kind": "case_comparison", "needs": ["反事实与边界"]},
    {"subquestion_id": "technical", "statement": "技术要求如何推导？", "kind": "model_construction", "needs": ["业务负载与技术阈值"]},
]}


def test_question_scope_and_needs_survive_packet_and_merged_outline():
    packet = build_packet_from_context(AgentTask(agent="writing", objective="成文"),
                                       ContextPack(objects={"brief": [BRIEF]}))
    assert packet.research_questions[2]["needs"] == ["业务负载与技术阈值"]
    baseline = build_paper_outline(packet)
    merged = refine_outline({"sections": [dict(heading=r, role=r, purpose="回答具体问题")
                             for r in ("introduction", "method", "result", "conclusion")]}, baseline)
    assert {key for row in merged for key in row["question_ids"]} == {"activity", "business", "technical"}


def test_mapping_does_not_count_empty_or_limitations_only_as_answer():
    manuscript = Manuscript(research_questions=research_questions_from_brief(BRIEF), sections=[
        Section(question_ids=["activity"], blocks=[Block(text="信息改变作业决策，仍须验证效应。")]),
        Section(question_ids=["business"], blocks=[Block(role="limitation", text="没有业态数据。")]),
        Section(question_ids=["invented"], blocks=[Block(text="未知问题")]),
    ])
    result = assess_research_coverage(manuscript)
    assert result["mapped"] == 1 and result["total"] == 3
    assert [q["status"] for q in result["items"]] == ["mapped", "limitations_only", "missing"]
    assert result["invalid_question_ids"] == ["invented"]
    needs = WritingAgent()._needs_from(manuscript, WritingPacket(), [])
    assert {n.hints["question_id"] for n in needs if "question_id" in n.hints} == {"business", "technical"}


def test_scope_change_invalidates_review_but_empty_legacy_metadata_does_not():
    manuscript = {"manuscript_id": "ms", "version": 1, "sections": []}
    old = manuscript_identity(manuscript)
    assert manuscript_identity({**manuscript, "research_questions": []}) == old
    assert manuscript_identity({**manuscript, "research_questions": research_questions_from_brief(BRIEF)}) != old


def test_quality_preserves_historical_score_without_approving_new_draft():
    old = Manuscript(manuscript_id="ms", title="旧稿", version=2)
    new = old.model_copy(update={"title": "修改了成本基线", "version": 3})
    review = {"semantic_reviewed": True, "score": 90, "accepted": True,
              "decision": "accepted", "reviewed_manuscript": manuscript_identity(old.to_dict())}
    run = {"delivery": {"accepted": True, "level": "完整论文", "review": review}, "review_threshold": 80}
    result = publication_quality(new.to_dict(), run)
    assert result["review"]["score"] == 90 and result["review"]["current"] is False
    assert result["review"]["reviewed_version"] == 2
    assert not result["delivery"]["accepted"] and result["delivery"]["level"] != "完整论文"
    assert publication_quality(new.to_dict(), {})["review"]["score"] is None
    assert publication_quality(new.to_dict(), {})["review"]["current"] is None


def test_quality_reports_incomplete_attempt_coverage_and_does_not_mix_problems():
    draft = Manuscript(manuscript_id="current", title="当前稿").to_dict()
    attempt = {"semantic_reviewed": False, "reviewed_manuscript": manuscript_identity(draft),
               "review_coverage": {"completed": 2, "total": 2, "status": "incomplete", "followup_plan_pending": True}}
    run = {"problem_id": "p", "task_order": ["r"], "results": {"r": {"agent": "review", "payload": attempt}}}
    rows = {"manuscript": [{"problem_id": "p", "manuscript": draft}], "team_run": [run,
            {"problem_id": "other", "saved_at": "2099", "delivery": {"accepted": True, "level": "完整论文"}}]}
    result = quality_from_store(SimpleNamespace(list_latest=lambda kind: rows[kind]), problem_id="p")
    assert result["review"]["coverage"]["followup_plan_pending"] is True
    assert not result["delivery"]["accepted"]


def test_changed_brief_invalidates_current_score_even_without_manuscript_edit():
    questions = research_questions_from_brief(BRIEF)
    draft = Manuscript(manuscript_id="ms", research_questions=questions,
                       sections=[Section(question_ids=[q["question_id"] for q in questions], blocks=[Block(text="原有正文")])]).to_dict()
    review = {"semantic_reviewed": True, "score": 90, "accepted": True,
              "decision": "accepted", "reviewed_manuscript": manuscript_identity(draft)}
    changed = json.loads(json.dumps(BRIEF))
    changed["subquestions"][2]["needs"].append("必须比较共享带宽拥塞情况")
    result = publication_quality(draft, {"brief": changed, "delivery": {
        "accepted": True, "level": "完整论文", "review": review}})
    assert result["review"]["current"] is False and not result["delivery"]["accepted"]
    assert result["question_coverage"]["items"][2]["status"] == "scope_changed"
    assert result["question_coverage"]["mapped"] == 2


def test_partial_review_replaces_past_grade_and_shows_only_committed_current_findings():
    from src.research.delivery import apply_review_gate
    draft = Manuscript(manuscript_id="ms", title="已改证据").to_dict()
    identity = manuscript_identity(draft)
    issues = [{"issue_id": key, "summary": key, "quoted_text": "原句"} for key in ["fresh", "old", "missing"]]
    attempt = {"semantic_reviewed": False, "reviewed_manuscript": identity, "issues": issues,
               "partial_finding_ids": [row["issue_id"] for row in issues],
               "review_coverage": {"signature": "new", "completed": 2, "total": 18, "status": "incomplete"}}
    old = {"reviewed_manuscript": identity, "semantic_reviewed": True, "score": 92, "accepted": True,
           "decision": "accepted", "current": True, "latest_attempt": attempt}
    delivery = apply_review_gate({"level": "完整论文", "accepted": True}, old)
    assert not delivery["accepted"] and delivery["review"]["state"] == "incomplete"
    assert delivery["review"]["score"] is None
    rows = {"manuscript": [{"problem_id": "p", "manuscript": draft}],
            "team_run": [{"run_id": "r", "problem_id": "p", "delivery": {"review": old, "accepted": True}}],
            "review_issue": [{**issues[i], "_scope": {"run_id": "r", "problem_id": "p"},
                              "review_scope": "partial", "reviewed_manuscript": identity,
                              "review_signature": sig, "status": "open"} for i, sig in enumerate(["new", "past"])]}
    quality = quality_from_store(SimpleNamespace(list_latest=lambda kind: rows[kind]), problem_id="p")
    assert not quality["delivery"]["accepted"] and quality["review"]["score"] is None
    assert [item["issue_id"] for item in quality["review"]["partial_findings"]] == ["fresh"]


def test_missing_question_is_added_without_rewriting_existing_blocks():
    prior = Manuscript(manuscript_id="ms", sections=[Section(role="introduction", blocks=[Block(text="保留原文")]),
                                                         Section(role="conclusion", blocks=[Block(text="原有结论")])])
    packet = WritingPacket(prior_manuscript=prior.to_dict(), research_questions=research_questions_from_brief(BRIEF))
    response = {"sections": [{"heading": "业务约束与带宽", "blocks": [{"role": "reasoning", "text": "业务速率决定最低带宽，未知值待测。"}]}]}
    runtime = SimpleNamespace(llm_available=lambda stage: True, llm=lambda *args, **kwargs:
                              SimpleNamespace(invoke=lambda messages: SimpleNamespace(content=json.dumps(response))))
    manuscript, note = WritingAgent()._extend_question_with_llm(
        AgentTask(agent="writing", objective="补写"), runtime, UsageRecord(), packet, "technical")
    assert not note
    assert manuscript.sections[0].to_dict() == prior.sections[0].to_dict()
    assert manuscript.sections[-1].to_dict() == prior.sections[-1].to_dict()
    assert manuscript.sections[1].question_ids == ["technical"]
    assert assess_research_coverage(manuscript)["mapped"] == 1


def test_science_patch_reaches_shared_claim_uses_but_not_unrelated_citations():
    blocks = [Block(block_id=str(i), text=f"段落{i}") for i in range(3)]
    for b in blocks[:2]:
        b.add_ref("claim", ObjectRef(id="claim-cost"))
    for b in blocks:
        b.add_ref("source", ObjectRef(id="same-paper"))
    manuscript = Manuscript(sections=[Section(blocks=blocks)])
    issue = {"category": "science", "affected_refs": [{"id": "0"}]}
    assert {b.block_id for b in revision_targets(manuscript, [issue], {})} == {"0", "1"}


def test_definition_tables_are_available_to_later_sections():
    table = {"header": ["符号", "口径"], "rows": [["C0", "仍保留的旧成本"]]}
    overview = _section_overview({"heading": "方法", "blocks": [{"role": "table", "text": "", "data": table}]})
    assert overview["definition_tables"] == [table]


def test_missing_question_blocks_delivery_even_if_other_checks_pass(monkeypatch):
    import src.research.delivery as delivery
    from src.research.acceptance import GateResult
    draft = Manuscript(research_questions=research_questions_from_brief(BRIEF)).to_dict()
    store = SimpleNamespace(list_latest=lambda kind: [draft] if kind == "manuscript" else [])
    snapshot = SimpleNamespace(claims=[], obligations=[], verifications=[], dependency_edges=[], evidence=[])
    monkeypatch.setattr(delivery, "snapshot_from_store", lambda *a, **kw: snapshot)
    for name in ("theory_validity_gate", "delivery_gate", "publication_gate"):
        monkeypatch.setattr(delivery, name, lambda *a, **kw: GateResult(True))
    result = delivery.assess_delivery(store, project_id="p", problem_id="q", run_id="r", blocks=[])
    assert not result.accepted and not result.publication.passed
    assert len(result.question_coverage["missing"]) == 3
