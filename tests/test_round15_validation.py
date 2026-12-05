import json
from types import SimpleNamespace

from src.agents.protocol import AgentResult, AgentTask, ChangeProposal, ContextPack, UsageRecord
from src.agents.validation_planning import ValidationPlanningAgent
from src.graph.research_graph import context_read_versions
from src.research.commit import ResearchCommitService
from src.research.inspection import RunInspectionStore
from src.research.projection import latest_versions, object_rows
from src.research.snapshot import snapshot_from_store
from src.research.store import ResearchStore


def test_validation_can_compare_related_candidate_models_without_claims():
    models = [{"id": key, "version": 2, "name": key, "question_ids": [question],
               "mechanism": mechanism, "variables": ["delivery_rate"], "open_conditions": ["覆盖要达标"]}
              for key, question, mechanism in (("m1", "q1", "连通直接改善送达率"),
                  ("m2", "q1", "只有采用终端的船舶改善送达率"), ("other", "q2", "其他研究的模型"))]
    ctx = ContextPack(objects={"model": models, "brief": [{"subquestions": [
        {"subquestion_id": "v", "kind": "validation_plan", "depends_on": ["q1"]}]}]})
    task = AgentTask(agent="validation", objective="比较候选机制", subquestion="v",
                     hints={"question_purpose": "research", "question_kind": "validation_plan"})
    plan = {"competing": ["m1", "m2"], "design": {"treatment": "信号开通", "outcome": "报文送达率", "units": "船日"},
            "metrics": [{"name": "未安装组送达率的变化", "criterion": "比较开通前后同一时段，置信区间下限是否大于零",
                         "predictions": {"m1": "未安装组也上升", "m2": "仅安装组上升"}}],
            "budget": {"data": "按船日匹配开通日志、终端安装清单和收发报文计数"}}
    prompts = []
    def invoke(messages):
        prompts.append(messages[-1].content)
        return SimpleNamespace(content=json.dumps(plan))
    runtime = SimpleNamespace(llm_available=lambda *a: True,
                              llm=lambda *a, **kw: SimpleNamespace(invoke=invoke))
    agent = ValidationPlanningAgent()
    def run():
        return agent._run(task, ctx, runtime, UsageRecord(), [])
    result = run()
    assert result.outcome == "completed" and not result.payload["executed"]
    assert "其他研究的模型" not in prompts[-1] and models[1]["mechanism"] in prompts[-1]
    proposal, = result.proposed_changes
    assert proposal.input_versions == {"m1": 2, "m2": 2}
    assert proposal.payload["model_refs"] == [{"id": "m1", "version": 2}, {"id": "m2", "version": 2}]
    task.hints.update(claim_id="clm-missing", claim_version=3)
    assert not run().proposed_changes and len(prompts) == 1
    del task.hints["claim_id"]
    del task.hints["claim_version"]
    plan["metrics"][0]["predictions"]["m2"] = plan["metrics"][0]["predictions"]["m1"]
    assert not run().proposed_changes
    plan.update(metrics=1, parameters=1)
    assert not run().proposed_changes
    runtime.llm_available = lambda *a: False
    assert not run().proposed_changes  # Rule fallback has no discriminating measurements.


def test_model_public_ref_survives_commit_projection_and_legacy_update(tmp_path):
    store = ResearchStore("p", tmp_path / "store.sqlite")
    try:
        task = AgentTask(agent="modeling", objective="建模", project_id="p", run_id="r")
        public_id = "mdl-old"
        legacy = {"id": public_id, "name": "legacy", "mechanism": "M", "_scope": {"run_id": "r"}}
        store.put("model", "modobj-old", legacy)
        def commit(payload):
            change = ChangeProposal(kind="model", payload=payload)
            result = AgentResult(task_id=task.task_id, agent_run_id=change.proposal_id, agent="modeling",
                                 proposed_changes=[change])
            return ResearchCommitService(store).commit(task, result)

        rows = object_rows(store, "model", run_id="r")
        assert rows[0]["version"] == 1
        old_context = ContextPack(objects={"model": rows})
        assert context_read_versions(old_context) == {public_id: 1}
        assert commit({**legacy, "mechanism": "M2"}).versions[public_id] == 2
        assert len(store.list_latest("model")) == 1
        assert [v["version"] for v in store.list_versions("model", public_id)] == [1, 2]
        assert store.get("model", public_id, 1)["mechanism"] == "M"
        assert store.get("model", public_id)["mechanism"] == "M2"
        assert latest_versions(store)[public_id] == 2
        assert RunInspectionStore(store, "r").version_index("model")[public_id] == 2
        assert RunInspectionStore(store, "r").get("model", public_id)["mechanism"] == "M2"
        snapshot = snapshot_from_store(store, project_id="p", problem_id="", run_id="r")
        assert snapshot.models[0].version == 2
        assert commit({"id": "mdl-new", "name": "new", "mechanism": "N"}).versions["mdl-new"] == 1
        assert {r["__obj_id__"] for r in store.list_latest("model", strip_meta=False)} == {"modobj-old", "mdl-new"}
    finally:
        store.close()
