"""Regression contracts for the boundary between science, writing and delivery."""
import json
from types import SimpleNamespace

import pytest

from src.agents.protocol import AgentResult, AgentTask, ContextPack, ResearchNeed
from src.agents.runtime import AgentRuntime
from src.agents.supervisor import DecisionKind, ResearchBrief, SupervisorAgent, SupervisorDecision, TeamPlan
from src.agents.writing import build_packet_from_context, _section_material
from src.graph.contribution_workflow import route_manuscript
from src.graph.research_graph import TeamLoopState, TeamRun, build_default_team
from src.graph.team_session import _record_delivery_verdict
from src.research.argument_contract import adjudicate, assessment_for, report_markdown, validate_argument
from src.research.schemas import Claim, ResearchSnapshot, VerificationRecord
from src.research.task_store import TaskStore


def _paper():
    return SupervisorDecision(decision=DecisionKind.dispatch, reason="综合",
        tasks=[AgentTask(agent="writing", objective="提交论文", hints={"closing_synthesis": True})])


def _state():
    brief = ResearchBrief(main_question="为何会超过阈值？")
    brief.add_subquestion("给出阈值", "mechanism", owner="reasoning")
    return TeamLoopState(brief=brief, plan=TeamPlan())


def _proof():
    claim = Claim(id="x", statement="当 x>2 时 2x>3", coverage="target", verification_scope="target",
                  status="supported", validation_status="verified", support_kind="constraint_solve",
                  assurance="solver_checked")
    verification = VerificationRecord(id="v", claim_id="x", certificate="certificate", status="passed",
        validation_status="verified", support_kind="constraint_solve", usable=True)
    return ResearchSnapshot(project_id="p", claims=[claim], verifications=[verification])


STEP = {"claim_id": "x", "claim_version": 1, "basis_ids": ["v"], "contribution": "可给出保证下界",
        "derivation": "x>2 推出 2x>4>3", "boundary": "仅适用于实数"}
CHECK = {"claim_id": "x", "answers_question": True, "follows_from_basis": True,
         "scope_respected": True, "challenge": "去掉前提时 x=0 即为反例"}


def test_empty_or_unchanged_science_cannot_be_forced_to_full_text(tmp_path):
    state = _state()
    view, _ = assessment_for(ResearchSnapshot(project_id="p"), state.brief.to_dict())
    def route():
        return route_manuscript(_paper(), view, state=state, recovery_limit=2, remaining_rounds=9)
    recovery, = route().tasks
    assert recovery.agent == "reasoning" and recovery.hints["contribution_recovery"]
    state.plan.add_task(recovery)
    state.results[recovery.task_id] = AgentResult(agent="reasoning", task_id=recovery.task_id, outcome="partial")
    assert route().decision == DecisionKind.stop_with_report
    (tmp_path / "manifest.json").write_text("{}", encoding="utf-8")
    _record_delivery_verdict(tmp_path, {"accepted": False, "contribution_assessment": view})
    manifest = json.loads((tmp_path / "manifest.json").read_text("utf-8"))
    assert not manifest["delivery_accepted"] and not manifest["contribution_assessment"]["can_draft"]
    assert "补研究后" in (tmp_path / manifest["research_report"]).read_text("utf-8")


def test_proof_review_uses_two_stages_and_writer_consumes_exact_version():
    state, snapshot = _state(), _proof()
    view, material = assessment_for(snapshot, state.brief.to_dict())
    assert view["ready"] and not view["can_draft"]
    opts = dict(state=state, remaining_rounds=8, recovery_limit=1)
    task, = route_manuscript(_paper(), view, **opts).tasks
    assert task.agent == "argument"
    calls = []

    def model(stage):
        def invoke(messages):
            data = json.loads(messages[-1].content)
            assert "v" in data["verification"]
            calls.append(stage)
            if stage == "review":
                assert data["draft_argument"] == [STEP]
                return SimpleNamespace(content=json.dumps({"checks": [CHECK]}))
            return SimpleNamespace(content=json.dumps({"argument": [STEP]}))
        return SimpleNamespace(invoke=invoke)

    executor = build_default_team()
    executor.runtime = AgentRuntime(llm_factory=model)
    result = executor.execute(task, ContextPack(objects={"argument_material": [material]}))
    assert result.outcome == "completed", result.failure_reason
    assert calls == ["writing", "review"] and result.usage.llm_calls == 2
    assert not result.proposed_changes
    checked, _ = assessment_for(snapshot, state.brief.to_dict(), result.payload)
    assert "去掉前提" in report_markdown(checked)
    incomplete = {"argument_review": {**checked["argument_review"], "checks": []}}
    assert not assessment_for(snapshot, state.brief.to_dict(), incomplete)[0]["can_draft"]
    writer, = route_manuscript(_paper(), checked, **opts).tasks
    assert checked["can_draft"] and writer.agent == "writing"
    context = ContextPack(objects={"claim": [snapshot.claims[0].model_dump(mode="json")]})
    packet = build_packet_from_context(writer, context)
    assert packet.argument_signature == view["signature"]
    assert CHECK["challenge"] in _section_material(packet, "result", [])
    snapshot.verifications[0].certificate = "replaced"
    other, _ = assessment_for(snapshot, state.brief.to_dict(), checked)
    assert not other["can_draft"] and "argument_review" not in other


def test_invalid_or_negative_argument_review_never_silently_passes():
    state = _state()
    view, material = assessment_for(_proof(), state.brief.to_dict())
    for step in ({**STEP, "basis_ids": ["unknown"]}, {**STEP, "claim_version": 2}):
        with pytest.raises(ValueError):
            validate_argument({"argument": [step]}, material)
    for checks in ([], [CHECK, CHECK], [{**CHECK, "scope_respected": "true"}]):
        with pytest.raises(ValueError):
            adjudicate([STEP], {"checks": checks})
    decision = adjudicate([STEP], {"checks": [{**CHECK, "answers_question": False}]})
    view["argument_review"] = {**decision, "signature": view["signature"]}
    reroute = route_manuscript(_paper(), view, state=state, recovery_limit=1, remaining_rounds=8)
    assert reroute.tasks[0].agent == "reasoning"
    assert CHECK["challenge"] in reroute.tasks[0].hints["research_gaps"]


def test_unregistered_candidates_and_proof_have_bounded_slots_after_generation():
    state = _state()
    supervisor = SupervisorAgent()
    for n in range(12):
        job = AgentTask(agent="reasoning", objective=f"推导 {n}")
        state.plan.add_task(job)
        state.results[job.task_id] = AgentResult(agent="reasoning", task_id=job.task_id, outcome="partial")
    state.plan.add_task(_paper().tasks[0])
    needs = [ResearchNeed(kind="derivation", owner="reasoning", statement="修复参数类型",
                         hints={"rejected_candidate": {"id": "a"}, "trigger_id": "schema:a"}),
             ResearchNeed(kind="derivation", owner="reasoning", statement="证明新版推论",
                         hints={"verification_only": True, "claim_id": "b", "claim_version": 2})]
    for key in ("rejected_candidate", "verification_only"):
        decision = supervisor.decide(brief=state.brief, plan=state.plan, results=state.results,
                                     pending=state.plan.task_ids(), open_needs=needs)
        task, = decision.tasks
        assert task.hints[key]
        supervisor.adopt(state.plan, task)
        state.results[task.task_id] = AgentResult(agent="reasoning", task_id=task.task_id, outcome="partial")


def test_soft_closure_stops_without_paper_and_preserves_decision(tmp_path):
    with TaskStore("p", db_path=str(tmp_path / "run.sqlite")) as store:
        run = TeamRun(project_id="p", run_id="r", task_store=store, max_rounds=9)
        run.loop = _state()
        run.loop.rounds = 6
        run.loop.plan.add_task(_paper().tasks[0])
        run.outcome.brief = run.loop.brief
        run.outcome.plan = run.loop.plan
        assert not run.step()
        assert not run.outcome.delivery["accepted"]
        assert not run.loop.results and "暂不扩写" in run.outcome.stop_reason
        assert not store.store.list_latest("manuscript")
        saved = store.store.list_latest("team_run")[-1]
        assert not saved["contribution_assessment"]["can_draft"]


def test_argument_task_committed_and_reusable_after_restart(tmp_path, monkeypatch):
    from src.research.delivery import assess_delivery
    from src.publication.quality import publication_quality
    from src.research import progress

    monkeypatch.setattr(progress, "write_run_progress", lambda *a, **k: tmp_path)
    def model(stage):
        reply = {"checks": [CHECK]} if stage == "review" else {"argument": [STEP]}
        return SimpleNamespace(invoke=lambda _: SimpleNamespace(content=json.dumps(reply)))

    with TaskStore("p", db_path=str(tmp_path / "arg.sqlite")) as store:
        run = TeamRun(project_id="p", problem_id="problem", run_id="r", task_store=store,
                      supervisor=SupervisorAgent(), llm_factory=model)
        run.loop = _state()
        run.loop.plan.add_task(AgentTask(agent="writing", objective="写作"))
        run.outcome.brief = run.loop.brief
        run.outcome.plan = run.loop.plan
        proof = _proof()
        for kind, value in [("claim", proof.claims[0]), ("verification", proof.verifications[0])]:
            store.store.put(kind, value.id, {**value.model_dump(mode="json"),
                            "_scope": {"run_id": "r", "problem_id": "problem"}})
        assert run.step()
        assert run.contribution_assessment.get("can_draft"), run.contribution_assessment
        assert [r.agent for r in run.loop.results.values()] == ["argument"]
        saved = store.store.list_latest("team_run")[-1]
        assert publication_quality({}, saved)["contribution_assessment"]["can_draft"]
        restored = TeamRun(project_id="p", problem_id="problem", run_id="r", task_store=store)
        assert restored.restore_state()
        assert restored._route_paper(_paper()).tasks[0].agent == "writing"
        # Technical readiness alone must not accept a missing/obsolete manuscript.
        verdict = assess_delivery(store.store, project_id="p", problem_id="problem", run_id="r")
        assert verdict.contribution_assessment["can_draft"] and not verdict.accepted
        assert any("核心论证" in reason for reason in verdict.delivery.reasons)


def test_configuration_is_shared_with_api_and_explicit_zero_wins():
    from src.config import CONTRIBUTION_RECOVERY_ROUNDS, MAX_REVISIONS, REVIEW_ACCEPT_THRESHOLD
    from src.team_api import TeamRunRequest, team_defaults

    defaults = team_defaults()
    assert defaults["review_threshold"] == TeamRunRequest(request="test").review_threshold == REVIEW_ACCEPT_THRESHOLD
    assert defaults["max_review_revisions"] == MAX_REVISIONS
    assert defaults["contribution_recovery_rounds"] == CONTRIBUTION_RECOVERY_ROUNDS
    explicit = TeamRunRequest(request="test", max_review_revisions=0, review_threshold=0)
    assert explicit.max_review_revisions == explicit.review_threshold == 0
