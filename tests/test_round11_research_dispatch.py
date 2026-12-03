from src.agents.protocol import AgentResult, AgentTask, ContextPack, ResearchNeed
from src.agents.supervisor import ResearchBrief, SupervisorAgent, TeamPlan
from src.agents.validation_planning import ValidationPlanningAgent


def _result(task, **payload):
    return AgentResult(task_id=task.task_id, agent=task.agent, outcome="partial", payload=payload)


def test_citation_request_cannot_skip_scientific_dependencies_and_retry_is_bounded():
    # Archived round 7: a literature task requested a writer with no depends_on.
    citation = ResearchNeed(kind="manuscript_revision", owner="writing",
                            statement="将已审查的来源接入论文论证与参考文献")
    evidence = AgentTask(agent="evidence", objective="渔船链路证据", subquestion="source")
    reasoning = AgentTask(agent="reasoning", objective="船岸通信机制", subquestion="q1",
                          depends_on=[evidence.task_id])
    model = AgentTask(agent="modeling", objective="覆盖可用率模型", subquestion="q2",
                      depends_on=[reasoning.task_id])
    validation = AgentTask(agent="validation", objective="方案", subquestion="q3", depends_on=[model.task_id])
    writer = AgentTask(agent="writing", objective="论文", depends_on=[validation.task_id])
    supervisor, plan, results = SupervisorAgent(), TeamPlan(), {}
    for task in (evidence, reasoning, model, validation, writer):
        plan.add_task(task)

    def next_task():
        decision = supervisor.decide(brief=ResearchBrief(main_question="星网与渔业"), plan=plan,
                                     results=results, open_needs=[citation])
        return decision.tasks[0]

    for task in (evidence, reasoning, model):
        dispatch = next_task()
        assert dispatch.task_id == task.task_id and dispatch.hints["planned_science"]
        results[task.task_id] = _result(task, registered_science_artifact=False)
    results[model.task_id].unresolved.append("变量单位缺失")
    retry = next_task()
    assert retry.hints["science_recovery_of"] == model.task_id
    assert "变量单位缺失" in retry.expected_gain
    plan.add_task(retry)
    results[retry.task_id] = _result(retry, registered_science_artifact=False)
    assert next_task().task_id == validation.task_id
    results[validation.task_id] = _result(validation, registered_science_artifact=True)
    assert next_task().task_id == writer.task_id


def test_validation_uses_only_target_version_and_registered_observation_requirements():
    target = {"id": "clm-fish", "version": 2, "statement": "船岸连接可改善报位及时性",
              "claim_type": "causal", "mechanism_links": ["链路可用时及时回传报位"],
              "evidence_requirements": ["需要试点船队覆盖可用率与报位及时率的前后观测"]}
    other = {"id": "clm-other", "statement": "另一条命题"}
    context = ContextPack(objects={"claim": [other, target], "model": [
        {"id": "mdl-old", "claim_id": target["id"], "claim_version": 1, "selected": True}],
        "obligation": [{"claim_id": other["id"], "status": "open"}]})
    task = AgentTask(agent="validation", objective="验证报位影响",
                     hints={"claim_id": target["id"], "claim_version": 2})
    result = ValidationPlanningAgent().plan_via_kernel(task, context)
    spec = result.payload["spec"]
    assert spec["claim_id"] == target["id"] and spec["claim_version"] == 2
    assert spec["kind"] == "observational" and not spec["model_ref"]
    assert spec["measurement"] == target["evidence_requirements"][0]
    assert spec["execution_status"] == "proposed" and not result.payload["executed"]
    assert spec["missing_elements"] and not spec["data_sources"]
    context.objects["claim"][1] = {**target, "evidence_requirements": []}
    context.objects["obligation"].append({"claim_id": target["id"], "claim_version": 2, "status": "closed"})
    assert ValidationPlanningAgent().plan_via_kernel(task, context).payload["refused"]
    task.hints["claim_version"] = 3
    assert ValidationPlanningAgent().plan_via_kernel(task, context).payload["reason"] == "missing_validation_target"


def test_closing_round_registers_scoped_model_before_writing(tmp_path):
    from src.agents.base import build_proposal
    from src.graph.research_graph import TeamLoopState, TeamRun
    from src.research.task_store import TaskStore

    with TaskStore("test-fish", db_path=str(tmp_path / "run.db")) as store:
        run = TeamRun(project_id="test-fish", run_id="run-fish", max_rounds=10, task_store=store)
        model = AgentTask(agent="modeling", objective="船岸连接机制", subquestion="q1",
                          project_id="test-fish", run_id=run.run_id)
        writer = AgentTask(agent="writing", objective="综合已有成果", depends_on=[model.task_id])
        plan = TeamPlan()
        for task in (model, writer):
            plan.add_task(task)
        run.loop = TeamLoopState(brief=ResearchBrief(main_question="星网与渔业"), plan=plan, rounds=6)
        run.prepare = lambda: None
        run.save_state = lambda **_: True
        run._execute_one = lambda task, _: _result(task)
        assert run.step()
        assert run.outcome.task_order == [model.task_id]

        comparison = {"kind": "observation", "statement": "比较覆盖差异与资费差异的影响",
                      "discriminates": ["链路覆盖", "终端资费"]}
        row = {"id": "mdl-fish", "name": "覆盖机制", "claim_id": "clm-fish", "claim_version": 2,
               "selected": True, "distinguishing": [comparison]}
        result = run.loop.results[model.task_id]
        result.proposed_changes.append(build_proposal("model", object_id=row["id"], payload=row,
                                                     rationale="提出竞争机制"))
        run._persist_result(model, result)
        assert result.payload["registered_science_artifact"]
        registered = store.store.list_latest("model", run_id=run.run_id)
        context = ContextPack(objects={"claim": [{"id": "clm-fish", "version": 2, "statement": "覆盖影响渔船连接"}],
                                       "model": registered})
        validation = AgentTask(agent="validation", objective="制定未执行的观测方案",
                               hints={"claim_id": "clm-fish", "claim_version": 2})
        spec = ValidationPlanningAgent().plan_via_kernel(validation, context).payload["spec"]
        assert spec["model_ref"]["id"] == row["id"]
        assert spec["alternative_explanations"] == comparison["discriminates"]
