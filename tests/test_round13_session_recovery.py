from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from src import server
from src.agents.protocol import AgentResult, AgentTask, TaskOutcome
from src.agents.supervisor import ResearchBrief, TeamPlan
from src.research.store import ResearchStore
from src.utils.conversation_store import save_conversation


def test_continue_only_never_starts_research(monkeypatch):
    calls = []
    monkeypatch.setattr(server, "_ensure_problem_spec", lambda *a, **k: calls.append(1))
    client = TestClient(server.app)
    for command in ["继续", "请继续。", "接着", "resume"]:
        resp = client.post("/api/sessions", json={"request": command, "resume": True})
        assert resp.status_code == 422 and "历史会话" in resp.json()["detail"]["question"]
    from src.agents.supervisor import SupervisorAgent
    supervisor = SupervisorAgent()
    with pytest.raises(ValueError, match="历史会话"):
        supervisor.brief("继续")
    assert supervisor.brief("熵增？").main_question == "熵增？"
    assert "问题" in supervisor.brief("继续", attachment_text="问题是熵怎样变化？").main_question
    assert not calls


def test_historical_partial_uses_exact_run_and_preserves_identity(tmp_path, monkeypatch):
    monkeypatch.setattr("src.config.DATA_DIR", tmp_path)
    monkeypatch.setattr("src.config.OUTPUT_DIR", tmp_path / "outputs")
    monkeypatch.setattr(server, "SESSIONS", {})
    client = TestClient(server.app)
    task = AgentTask(agent="writing", objective="完成论文")
    result = AgentResult(task_id=task.task_id, agent="writing", outcome=TaskOutcome.partial,
                         payload={"pending_resume": True, "checkpoint_progress": {"completed": 4, "total": 6}})
    plan = TeamPlan()
    plan.add_task(task)
    payload = {"project_id": "p", "problem_id": "q", "run_id": "r", "rounds": 11, "max_rounds": 24,
               "finished": True, "status": "partial", "brief": ResearchBrief(main_question="渔业").to_dict(),
               "plan": plan.to_dict(), "results": {task.task_id: result.to_dict()}}
    request = {"project_id": "p", "problem_id": "q", "run_id": "r", "request": "星网与渔业",
               "source_policy": "user_kb", "source_set_id": "library-A"}
    def save(sid, run_id, status="partial"):
        save_conversation(sid, {"thread_id": sid+"-thread", "run_id": run_id, "status": "done",
            "request": {**request, "run_id": run_id}, "summary": {"summary": {"status": status}}})
    store = ResearchStore("p")
    try:
        for run, changes in [("r", {}), ("final", {"results": {}}), ("limit", {"max_rounds": 11}),
                             ("other", {"problem_id": "another"}), ("scope", {"source_set_ids": ["library-B"]}),
                             ("foreign", {"session_id": "other-session"}), ("cost", {
                                 "run_budget": {"total": {"max_cost_usd": 1}, "allocated_cost_usd": 1}})]:
            store.put("team_run", run, {**payload, "run_id": run, **changes})
            save(run, run)
    finally:
        store.close()
    records = {x["session_id"]: x for x in client.get("/api/conversations").json()["conversations"]}
    assert records["r"]["status"] == "partial" and records["r"]["resumable"]
    for sid in ("other", "scope", "foreign", "limit", "cost", "final"):
        assert not records[sid]["resumable"]
        assert client.post(f"/api/sessions/{sid}/resume").status_code == 409
    from src.graph.research_graph import TeamRun
    from src.graph.team_session import TeamSession

    continued = []
    def step(team):
        continued.append((team.run_id, team.loop.rounds, team.loop.plan.tasks[0]["task_id"],
                          team.loop.plan.tasks[0]["attempt"], team.source_set_ids, team.source_policy))
        team.loop.finished = True
        team.outcome.status = "partial"
        team.save_state(status="partial")
        return False

    monkeypatch.setattr(TeamRun, "step", step)
    monkeypatch.setattr(TeamSession, "export", lambda self: None)
    monkeypatch.setattr(server, "_team_llm_factory", None)
    monkeypatch.setattr(server, "_make_checkpointer", lambda _: (None, None))
    workers = []
    class Worker:
        def __init__(self, **kw):
            self.args = kw["args"]
            self.target = kw["target"]
        def start(self): workers.append(self)
        def is_alive(self): return True
    monkeypatch.setattr(server, "threading", SimpleNamespace(Thread=Worker))
    for _ in range(2):
        assert client.post("/api/sessions/r/resume").json()["thread_id"] == "r-thread"
    assert len(workers) == 1
    session, inputs = workers[0].args
    try:
        assert inputs is None and session.request == request and session.session_id == "r"
        workers[0].target(session, inputs)
        assert continued == [("r", 11, task.task_id, 2, ["library-A"], "user_kb")]
        history = client.get("/api/conversations/r").json()
        assert (history["status"], history["resumable"]) == ("partial", True)
        assert history["messages"][-1]["text"] == "本轮部分完成，可从历史会话继续。"
    finally:
        session.app.session.team.close()
