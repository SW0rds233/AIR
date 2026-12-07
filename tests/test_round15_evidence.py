import json
from types import SimpleNamespace

from src.agents.evidence import EvidenceAgent
from src.agents.protocol import AgentTask, ContextPack, TaskBudget, UsageRecord
from src.research.acceptance import theory_validity_gate
from src.research.evidence import grade_evidence
from src.research.schemas import Claim, ResearchSnapshot, SourceEvidence


def test_partial_verdict_about_a_whole_claim_cannot_hide_its_evidence_gap():
    claims = [Claim(id=name, claim_type="causal", statement="服务改变作业成本。") for name in ("a", "b")]
    quote = "Some vessels received the price messages."
    source = SourceEvidence(source_id="doc", title="Study", excerpt=quote, location="p.1",
                            reviewer="llm", support_evidence=quote, support_scope="claim")
    partial = SourceEvidence.model_validate({**source.model_dump(), "claim_id": "a", "support": "partially_supports"})
    whole = SourceEvidence.model_validate({**source.model_dump(), "claim_id": "b", "support": "supports"})
    snapshot = ResearchSnapshot(project_id="p", claims=claims, evidence=[partial, whole])
    gap = theory_validity_gate(claims, [], [], [], snapshot).unresolved
    assert not partial.content_supports and grade_evidence([partial]).value == "unsupported"
    assert whole.content_supports and any("a v1" in msg and "整条支持为 0 条" in msg
                                          and "全库记录 2，绑定当前版本 1" in msg for msg in gap)
    assert not any("b v1" in msg and "整条支持为 0" in msg for msg in gap)


def test_registered_assessment_spends_available_calls_and_reports_exact_unreviewed_pool(monkeypatch, tmp_path):
    from src.agents.supervisor import ResearchBrief, TeamPlan, unresolved_report
    from src.research.package import write_unresolved_report
    claim = Claim(id="clm", statement="市场信息的及时到达改变交易条件。")
    sources = [{"id": f"d{i}", "title": f"market information {i}", "location": "p.1",
                "excerpt": "A market message arrived at the test receiver.", "content_level": "fulltext"}
               for i in range(10)]
    task = AgentTask(agent="evidence", objective="判读已有摘录", hints={"assess_registered":True,
                     "claim_id":claim.id, "claim_version":1}, budget=TaskBudget(max_llm_calls=7))
    agent = EvidenceAgent()
    monkeypatch.setattr(agent, "select_related", lambda rows, *args, **kw: rows)
    usage = UsageRecord()
    def invoke(messages):
        usage.llm_calls += 1
        return SimpleNamespace(content=json.dumps({"relation":"background","reason":"背景"}))
    runtime = SimpleNamespace(llm_available=lambda *args: True, emit=lambda *args: None,
                              llm=lambda *args, **kw: SimpleNamespace(invoke=invoke))
    context = ContextPack(objects={"claim":[claim.model_dump(mode="json")],"evidence":sources})
    result = agent._run(task, context, runtime, usage, [])
    assert usage.llm_calls == 7
    assert result.payload["remaining_sources"] == 3
    assert any("7/10" in text and "3" in text for text in result.unresolved)
    assert result.outcome.value == "partial"
    notes = unresolved_report(ResearchBrief(main_question=task.objective), TeamPlan(), {task.task_id: result})
    path = write_unresolved_report(tmp_path, ResearchSnapshot(project_id="p"), notes["unresolved"])
    assert "7/10" in path.read_text("utf-8")
    assert result.unresolved[0] in json.loads((tmp_path / "unresolved-details.json").read_text("utf-8"))


def test_formal_result_retains_its_proof_and_discloses_missing_application_evidence(tmp_path):
    from src.research.delivery import assess_delivery
    from src.research.store import ResearchStore

    claim = Claim(id="c", statement="若采用量为零，则模型下的总效应为零。", claim_type="descriptive",
                  lhs="a * b", rhs="0", strategy="derivation", study={"design":"theory"},
                  status="supported", validation_status="verified", coverage="target", support_kind="constraint_solve",
                  mechanism_links=["采纳到实际效应"], evidence_requirements=["实测采纳量"])
    partial = SourceEvidence(claim_id="c", source_id="sample", title="样本", location="p.3", reviewer="human",
                             excerpt="样本中观察到一次采纳。", support_evidence="样本中观察到一次采纳。",
                             support="partially_supports", support_scope="mechanism_link")
    snapshot = ResearchSnapshot(project_id="p", claims=[claim], evidence=[partial])
    with ResearchStore("p", tmp_path / "store.sqlite") as store:
        result = assess_delivery(store, project_id="p", problem_id="q", run_id="r", snapshot=snapshot)
    assert any("现实应用 c v1" in msg and "整条支持为 0 条" in msg and "局部支持 1" in msg for msg in result.unresolved)
    assert snapshot.claims[0].status.value == "supported"
