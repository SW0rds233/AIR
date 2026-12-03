import json
from types import SimpleNamespace

from src.agents.protocol import AgentResult, AgentTask
from src.agents.runtime import CancelToken
from src.agents.supervisor import ResearchBrief, SupervisorAgent
from src.graph.research_graph import TeamLoopState, TeamRun


def test_review_signatures_cannot_reset_the_no_progress_counter():
    brief = ResearchBrief(project_id="p", problem_id="q")
    task = AgentTask(agent="review", objective="独立审阅")
    plan = SupervisorAgent().plan(brief)
    plan.add_task(task)
    state = TeamLoopState(brief=brief, plan=plan, rounds=3)
    team = TeamRun.__new__(TeamRun)
    team.cancel, team.max_rounds = CancelToken(), 20
    team.runtime = SimpleNamespace(run_budget=None, emit=lambda *args: None)
    team.save_state = lambda: True
    decisions = []
    for signature, completed in [("first", 1), ("second", 0), ("third", 1)]:
        result = AgentResult(task_id=task.task_id, agent="review", outcome="partial",
            payload={"pending_resume": True, "review_coverage": {"signature": signature,
                     "completed": completed, "total": 32}})
        decisions.append(team._recover_checkpoint_task(task, result, state))
    assert decisions == [True, True, False]
    assert result.payload["checkpoint_resume_stalled"]


def test_cancelled_attempt_preserves_last_measurement_and_full_plan(tmp_path, monkeypatch):
    from src import config
    from src.research.progress import write_review_plan, write_run_progress
    monkeypatch.setattr(config, "OUTPUT_DIR", tmp_path)
    scope = dict(project_id="p", problem_id="q", run_id="r")
    pages = [{"batch_id": f"material-{i}", "kind": "material", "segments": [], "prompt_chars": 100+i}
             for i in range(32)]
    plan = {"task_id": "rt", "signature": "sig", "pages": pages, "followup_plan_pending": True}
    path = write_review_plan(**scope, plan=plan)
    assert json.loads(path.read_text("utf8"))["pages"] == pages
    write_review_plan(**scope, plan={**plan, "pages": pages + [{"batch_id": "global", "kind": "global"}]})
    assert len(list((path.parent / "review-plans").glob("*.json"))) == 2
    task = AgentTask(task_id="rt", agent="review", objective="独立审阅")
    store = SimpleNamespace(list_latest=lambda *args, **kwargs: [])
    result = AgentResult(task_id="rt", agent="review", outcome="partial", payload={
        "reviewed_manuscript": {"manuscript_id": "ms", "content_hash": "h"},
        "review_coverage": {"signature": "sig", "completed": 3, "total": 32}})
    (path.parent / "review-report.json").write_text(json.dumps({"score": 90, "semantic_reviewed": True}), "utf8")
    write_run_progress(store, **scope, task=task, result=result)
    cancelled = AgentResult(task_id="rt", agent="review", outcome="cancelled", payload={"model_calls": 0})
    root = write_run_progress(store, **scope, task=task, result=cancelled)
    assert json.loads((root/"review-attempt.json").read_text("utf8"))["review_coverage"]["completed"] == 3
    progress = json.loads((root/"progress.json").read_text("utf8"))
    assert progress["latest_task"]["outcome"] == "cancelled"
    assert progress["review"]["review_coverage"]["completed"] == 3
    assert progress["last_completed_review"]["score"] == 90


def test_citation_gate_uses_current_open_finding_and_exact_passage():
    from src.publication.manuscript_state import manuscript_identity
    from src.publication.schemas import Block, Manuscript, Section
    from src.research.delivery import assess_delivery
    from src.research.schemas import ResearchSnapshot

    block = Block(block_id="b", text="该平台已使所有船队收益增加。")
    paper = Manuscript(sections=[Section(blocks=[block])])
    draft = paper.to_dict()
    issue = {"issue_id": "citation-1", "category": "citation", "status": "open", "severity": "major",
             "summary": "将平台说明书当作船队经营成效证据", "quoted_text": block.text,
             "repair_action": "revise_citation", "affected_refs": [{"id": "b"}],
             "reviewed_manuscript": manuscript_identity(draft), "_scope": {"run_id": "r"}}
    rows = {"manuscript": [{"problem_id": "q", "manuscript": draft}], "team_run": [], "review_issue": [issue]}
    def findings():
        gate = assess_delivery(SimpleNamespace(list_latest=lambda kind: rows[kind]), project_id="p",
            problem_id="q", run_id="r", snapshot=ResearchSnapshot(project_id="p"), manuscript_md=block.text,
            references=[], blocks=[block]).publication
        return [row for row in gate.reasons if "引文用途" in row]
    assert len(findings()) == 1
    rows["team_run"] = [{"run_id": "r", "problem_id": "q", "task_order": ["t"], "results": {
        "t": {"agent": "review", "payload": {"last_measured_review": {
            "reviewed_manuscript": manuscript_identity(draft), "review_coverage": {"signature": "new"}}}}}}]
    issue.update(review_scope="partial", review_signature="old")
    assert not findings()
    issue["review_signature"] = "new"
    assert len(findings()) == 1
    issue["quoted_text"] = "已从当前稿移除的句子"
    assert not findings()
    issue.update(quoted_text=block.text, _scope={"run_id": "earlier"})
    assert not findings()
