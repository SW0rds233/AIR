"""Readiness depends on registered, current and checkable results."""
import json

import pytest

from src.research.contributions import assess_contributions
from src.research.projection import object_rows
from src.research.schemas import (
    Claim, ClaimStatus, ResearchSnapshot, SourceEvidence, SupportKind, ValidationStatus, VerificationRecord,
)
from src.research.snapshot import snapshot_from_store
from src.research.store import ResearchStore
from src.research.verification_service import VerificationService


def verified(claim_id="case", **fields):
    claim = Claim(id=claim_id, statement="固定窗口内超过阈值", status="supported", coverage="target",
                  verification_scope="target", validation_status="verified", question_ids=["q1"],
                  assurance="solver_checked", support_kind="constraint_solve", **fields)
    record = VerificationRecord(id=f"ver-{claim.id}", claim_id=claim.id, claim_version=claim.version,
                                status="passed", usable=True, validation_status="verified",
                                certificate="verified", support_kind=claim.support_kind,
                                arguments=claim.formal_spec.model_dump() if claim.formal_spec else {})
    return claim, record


def test_current_run_prior_revision_wins_over_other_run_and_legacy_is_readable(tmp_path):
    with ResearchStore("p", tmp_path / "scope.sqlite") as store:
        for run in ("current", "other"):
            scope = {"run_id": run, "problem_id": "problem"}
            store.put("claim", "base", {"id": "base", "statement": run, "_scope": scope,
                                        "version": 4 if run == "current" else 5})
            store.put("verification", "same", {"id": "same", "claim_id": "base", "certificate": run,
                                                "_scope": scope})
        store.put("claim", "foreign", {"id": "foreign", "statement": "other", "_scope": scope})
        store.put("evidence", "foreign", {"id": "foreign", "claim_id": "base", "_scope": scope})
        store.put("evidence", "paper", {"id": "paper", "title": "shared"})
        store.put("claim", "child", {"id": "child", "statement": "uses base", "dependencies": ["base"],
                                     "_scope": {"run_id": "current", "problem_id": "problem"}})
        snapshot = snapshot_from_store(store, project_id="p", problem_id="problem", run_id="current")
        assert [row.statement for row in snapshot.claims] == ["current", "uses base"]
        assert [row.id for row in snapshot.evidence] == ["paper"]
        assert [row.certificate for row in snapshot.verifications] == ["current"]
        assert snapshot.dependency_edges == [("base", "child")]
        view = object_rows(store, "claim", run_id="current")
        assert (view[0]["version"], view[0]["_storage_revision"]) == (4, 1)
        service = VerificationService(store=store, problem_id="problem", run_id="current")
        assert service.closure(snapshot.claims[1])["base"] == 4


def test_actual_verification_and_commit_produce_a_bounded_result(tmp_path, monkeypatch):
    pytest.importorskip("z3")
    from src.agents.protocol import AgentTask, ContextPack, ObjectRef, UsageRecord
    from src.agents.reasoning import ReasoningAgent
    from src.agents.runtime import AgentRuntime
    from src.research.commit import ResearchCommitService
    from src.verification.runner import VerificationRunner

    with ResearchStore("p", tmp_path / "check.sqlite") as store:
        runtime = AgentRuntime()
        runtime.research_store = store
        service = VerificationService(store=store, runner=VerificationRunner(inproc=True))
        monkeypatch.setattr(runtime, "verification_service", lambda **_: service)
        claim = Claim(id="target", statement="当 x 大于 2 时，2x 大于 3", strategy="derivation",
                      claim_type="descriptive", study={"design": "theory"}, question_ids=["q"],
                      formal_spec={"premises": ["x > 2"], "conclusion": "2*x > 3", "variables": {"x": "Real"}})
        task = AgentTask(agent="reasoning", objective="证明条件推论", project_id="p", problem_id="problem",
                         run_id="r", input_refs=[ObjectRef(id=claim.id)])
        context = ContextPack(objects={"claim": [claim.model_dump(mode="json")]})
        result = ReasoningAgent().formal_closure(task, context, runtime, UsageRecord())
        committed = ResearchCommitService(store).commit(task, result, current_versions={})
        assert not committed.rejected
        snapshot = snapshot_from_store(store, project_id="p", problem_id="problem", run_id="r")
    report = assess_contributions(snapshot)
    assert report["ready"], report["gaps"]
    row, = report["results"]
    assert row["premises"] == ["x > 2"] and row["checked_formula"] == "2*x > 3"
    assert row["verification_ids"] and row["question_ids"] == ["q"]
    assert json.loads(json.dumps(report)) == report


def test_verified_contradiction_reopens_matching_statement_after_status_writes(tmp_path):
    from src.agents.protocol import AgentResult, AgentTask, ChangeProposal
    from src.research.commit import ResearchCommitService

    scope = {"project_id": "p", "problem_id": "problem", "run_id": "r"}
    with ResearchStore("p", tmp_path / "reopen.sqlite") as store:
        service = ResearchCommitService(store, **scope)
        claim, record = verified("target", version=2)
        for n in range(3):
            store.put("claim", "target", {**claim.model_dump(mode="json"), "notes": str(n), "_scope": scope})
        assert store.latest_version("claim", "target") == 3
        store.put("evidence", "doc", {"id": "doc", "location": "p. 2", "_scope": scope})
        for key, version in (("current", 2), ("historical", 1)):
            store.put("verification", key, {**record.model_dump(mode="json"), "id": key,
                                           "claim_version": version, "_scope": scope})

        def submit(version):
            task = AgentTask(agent="evidence", objective="发现相反证据", **scope)
            proposal = ChangeProposal(kind="evidence_link", object_id=f"link-{version}", payload={
                "claim_ref": {"id": "target", "version": version}, "source_ref": {"id": "doc"},
                "relation": "contradicts", "support_scope": "claim", "review_status": "verified",
                "locator": "p. 2", "excerpt": "固定窗口内均未超过阈值"})
            result = AgentResult(task_id=task.task_id, agent="evidence", proposed_changes=[proposal])
            assert service.commit(task, result, current_versions={}).committed

        submit(1)
        assert store.get("claim", "target")["status"] == "supported"
        submit(2)
        assert store.get("claim", "target")["status"] == "in_progress"
        assert store.get("verification", "current")["stale"]
        assert not store.get("verification", "historical")["stale"]


def test_coverage_refuses_definitions_repeated_premises_and_stale_records():
    premise = {"variables": {"x": "Real"}, "premises": ["x >= 0"], "conclusion": "x>=0"}
    definition, first = verified("notation", statement_role="definition")
    copied, second = verified("copied", formal_spec=premise)
    identity, third = verified("identity", lhs="x", rhs="x", relation="==")
    stale, fourth = verified("stale")
    fourth.stale = True
    report = assess_contributions(ResearchSnapshot(project_id="p", claims=[definition, copied, identity, stale],
                                                  verifications=[first, second, third, fourth]))
    assert not report["ready"] and len(report["gaps"]) == 4
    assert not assess_contributions(ResearchSnapshot(project_id="p"))["ready"]


def test_textual_claim_requires_on_version_whole_support():
    claim, record = verified(claim_type="descriptive", scope_conditions="抽样观察期内")
    claim.support_kind = record.support_kind = SupportKind.informal_argument
    quote = "The published primary measurement shows a delay above the threshold."
    source = SourceEvidence(id="ev", title="Measured delays", claim_id=claim.id, page=2, reviewer="human",
                            excerpt=quote, support_evidence=quote, support="supports", claim_version=2)
    snapshot = ResearchSnapshot(project_id="p", claims=[claim], verifications=[record], evidence=[source])
    assert not assess_contributions(snapshot)["ready"]
    source.claim_version = 1
    source.support_scope = "mechanism_link"
    assert not assess_contributions(snapshot)["ready"]
    source.support_scope = "claim"
    assert assess_contributions(snapshot)["results"][0]["evidence_ids"] == ["ev"]


def test_defeated_or_changed_premise_cannot_support_downstream_even_with_certificate():
    spec = {"variables": {"x": "Real"}, "premises": ["x >= 1"], "conclusion": "x > 0"}
    base, record = verified("base", formal_spec=spec)
    child, other = verified("child", dependencies=["base"], formal_spec=spec)
    snapshot = ResearchSnapshot(project_id="p", claims=[child, base], verifications=[record, other])
    other.verification_closure = {"base": 1}
    assert [x["claim_id"] for x in assess_contributions(snapshot)["results"]] == ["base", "child"]
    other.verification_closure = {"base": 2}
    assert [x["claim_id"] for x in assess_contributions(snapshot)["results"]] == ["base"]
    other.verification_closure = {"base": 1}
    base.dependencies = ["child"]
    assert not assess_contributions(snapshot)["ready"]
    base.dependencies = []
    base.formal_spec.conclusion = record.arguments["conclusion"] = "x > 1"
    base.status = ClaimStatus.refuted
    base.validation_status = record.validation_status = ValidationStatus.counterexample_found
    record.status = "failed"
    assert not assess_contributions(snapshot)["ready"]
    record.counterexample = {"x": 1}
    result, = assess_contributions(snapshot)["results"]
    assert result["claim_id"] == "base" and result["counterexample"] == {"x": 1}
