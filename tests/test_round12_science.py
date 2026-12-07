from types import SimpleNamespace

from src.agents.protocol import AgentResult, AgentTask, ChangeProposal, ContextPack
from src.agents.reasoning import ReasoningAgent
from src.agents.runtime import AgentRuntime
from src.graph.research_graph import TeamRun
from src.research.commit import ResearchCommitService
from src.research.schemas import Claim, ResearchSnapshot, SourceEvidence
from src.research.store import ResearchStore


def test_application_claim_registration_dispatch_and_version_bound_checks(tmp_path):
    store = ResearchStore("p", tmp_path / "research.db")
    try:
        claim = Claim(id="c", claim_type="scenario", statement="在给定费率下通信成本下降",
                      scope_conditions="每月传输量相同的在役终端")
        task = AgentTask(agent="reasoning", objective="提出情景", project_id="p", problem_id="q", run_id="r")
        proposal = ChangeProposal(kind="claim", object_id=claim.id, payload=claim.model_dump(mode="json"))
        service = ResearchCommitService(store)
        service.commit(task, AgentResult(task_id=task.task_id, agent="reasoning", proposed_changes=[proposal]))
        duties = store.list_latest("obligation", run_id="r")
        assert {d["kind"] for d in duties} == {"scope_check", "evidence_support", "scenario_parameters"}
        fake = SimpleNamespace(task_store=SimpleNamespace(store=store), run_id="r",
                               loop=SimpleNamespace(plan=SimpleNamespace(tasks=[]), results={}, open_needs=[]))
        TeamRun._enqueue_unverified_formal_claims(fake)
        need, = fake.loop.open_needs
        assert need.hints["claim_version"] == 1 and need.hints["verification_only"]
        check = AgentTask(agent="reasoning", objective="核查", project_id="p", problem_id="q", run_id="r",
                          hints=need.hints)
        context = ContextPack(objects={"claim": store.list_latest("claim"), "obligation": duties})
        result = ReasoningAgent().run(check, context, AgentRuntime())
        assert result.outcome.value == "partial" and result.unresolved
        assert service.commit(check, result).committed
        states = {d["kind"]: d["status"] for d in store.list_latest("obligation", run_id="r")}
        assert states == {"scope_check": "closed", "scenario_parameters": "blocked", "evidence_support": "blocked"}
        assert store.get("claim", claim.id)["status"] != "supported"
        records = store.list_latest("verification", run_id="r")
        assert len(records) == 3 and sum(bool(record["usable"]) for record in records) == 1
        assert all(record["detail"] and not record["certificate"] for record in records if not record["usable"])
        check.hints["claim_version"] = 2
        assert not ReasoningAgent().run(check, context, AgentRuntime()).proposed_changes
    finally:
        store.close()


def test_zero_support_diagnostics_distinguish_unjudged_subtargets_and_poor_quotes():
    from src.research.acceptance import theory_validity_gate
    claim = Claim(id="c", claim_type="causal", statement="方案改变成本")
    common = {"claim_id": "c", "location": "p. 4", "excerpt": "现有装置可接收报文。"}
    items = [SourceEvidence(**common, reviewer=""),
             SourceEvidence(**common, reviewer="llm", support="partially_supports",
                            support_scope="mechanism_link", support_evidence="现有装置可接收报文"),
             SourceEvidence(**common, reviewer="human", support="supports", support_evidence="并不存在的支持引语")]
    snapshot = ResearchSnapshot(project_id="p", claims=[claim], evidence=items)
    gate = theory_validity_gate([claim], [], [], [], snapshot)
    assert items[0].reviewer == "unknown"
    text = " ".join(gate.unresolved)
    assert "整条支持为 0 条" in text and "全库记录 3" in text and "局部支持 1" in text and "语义判读 2" in text


def test_zero_support_message_names_the_reason_instead_of_only_counts():
    """第十四轮: 门只报 "0/64, 绑定 0" 时看不出是没绑定还是没判读。"""
    from src.research.acceptance import theory_validity_gate
    claim = Claim(id="c", claim_type="causal", statement="方案改变成本")
    off_version = SourceEvidence(claim_id="c", claim_version=0, location="p. 4",
                                 excerpt="现有装置可接收报文。")
    gate = theory_validity_gate([claim], [], [], [],
                                ResearchSnapshot(project_id="p", claims=[claim], evidence=[off_version]))
    text = " ".join(gate.unresolved)
    assert "整条支持为 0 条" in text and "全库记录 1" in text and "已登记 1 条待判读命题" in text
    assert "没有材料绑定到这些版本" in text
    bound_unjudged = SourceEvidence(claim_id="c", claim_version=claim.version, location="p. 4",
                                    excerpt="现有装置可接收报文。")
    gate = theory_validity_gate([claim], [], [], [],
                                ResearchSnapshot(project_id="p", claims=[claim], evidence=[bound_unjudged]))
    assert "未产生模型判读" in " ".join(gate.unresolved)


def test_novelty_export_shows_compared_sources_and_insufficient_dimensions():
    from src.research.novelty import assess
    from src.research.package import _render_novelty
    from src.research.schemas import NoveltyComparisonRow
    claim = Claim(id="c", claim_type="scenario", statement="提高按时报位率")
    record = assess(claim, lambda _: [NoveltyComparisonRow(result="船端试点", locator="p. 3")])
    text = _render_novelty(ResearchSnapshot(project_id="p", novelty=[record]))
    assert record.status.value == "unchecked" and "船端试点" in text and "p. 3" in text
    assert "未能判断" in text and "尚未发现等价结果" not in text


def test_model_selection_blocker_tracks_research_question(tmp_path):
    from src.research.delivery import assess_delivery
    from src.research.schemas import ResearchModel
    store = ResearchStore("p", tmp_path / "research.db")
    snapshot = ResearchSnapshot(project_id="p", models=[ResearchModel(name="候选覆盖模型")])
    try:
        for kind, expected in [("model_construction", True), ("descriptive", False)]:
            decision = assess_delivery(store, project_id="p", problem_id="q", run_id="r",
                                       snapshot=snapshot, research_questions=[{
                                           "id": "q1", "kind": kind, "question": "服务覆盖的条件是什么？"}])
            assert any("尚未选定" in item for item in decision.blocking) == expected
    finally:
        store.close()


def test_evidence_uses_original_chinese_pdf_span_without_joining_omissions_or_numbers():
    import json
    from src.research.evidence import build_support_judge
    response = {"relation": "background", "quote": "卫星在本月完成17次发射。"}
    judge = build_support_judge(SimpleNamespace(invoke=lambda _: SimpleNamespace(content=json.dumps(response))))
    source = SourceEvidence(location="p. 6", excerpt="卫星在本月完\n成17 次发射。")
    claim = Claim(statement="本月完成发射")
    assert judge(claim, source.model_copy()).support_evidence == source.excerpt
    for raw in ["卫星……完成17次发射。", "卫星在本月完成1 7次发射。"]:
        response["quote"] = raw
        result = judge(claim, source.model_copy())
        assert result.support == "background" and not result.support_evidence


def test_novelty_compares_the_same_relation_and_preserves_gaps_in_mixed_rows():
    from src.research.novelty import assess
    from src.research.novelty_compare import _formal_implication
    from src.research.schemas import NoveltyComparisonRow
    claim = Claim(statement="条件公式", lhs="x+1", relation=">=", rhs="1")
    row = NoveltyComparisonRow(result="前例", conclusion="x>=0", locator="p. 1")
    assert _formal_implication(claim, row) == ("conclusion", "same")
    assert _formal_implication(claim, row.model_copy(update={"conclusion": "x>0"})) == ("", "")
    record = assess(claim, lambda _: [row.model_copy(update={"difference": "人工记录"}), row])
    assert record.rows[0].difference == "人工记录"
    assert "未能判断" in record.rows[1].difference
