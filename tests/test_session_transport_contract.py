"""Exercise the HTTP shapes consumed by the browser without starting a model."""
from types import SimpleNamespace

from fastapi.testclient import TestClient

from src import server
from src.graph.team_session import TeamApp
from src.sessions.events import EventLog
from src.sessions.store import final_summary


def test_truncated_stream_keeps_terminal_event_replayable(monkeypatch):
    log = EventLog(limit=2)
    for event in ({"type": "log"}, {"type": "log"}, {"type": "done", "state": {"gate_passed": False}}):
        log.append(event)
    session = SimpleNamespace(event_stream=log, event_lock=log.lock, status="done")
    monkeypatch.setitem(server.SESSIONS, "transport-test", session)
    response = TestClient(server.app).get("/api/sessions/transport-test/events")
    assert response.headers["content-type"].startswith("text/event-stream")
    frames = response.text.strip().split("\n\n")
    assert "event_log_truncated" in frames[0] and not frames[0].startswith("id:")
    assert [frame.splitlines()[0] for frame in frames[1:]] == ["id: 2", "id: 3"]
    assert '"type": "done"' in frames[-1]


def test_reply_retry_is_idempotent_across_worker_transition(monkeypatch):
    from queue import Queue
    from threading import RLock
    session = SimpleNamespace(status="waiting", pending_interrupt_id="confirm", answered_interrupts=[],
                              event_lock=RLock(), responses=Queue(), messages=[])
    monkeypatch.setitem(server.SESSIONS, "transport-test", session)
    monkeypatch.setattr(server, "_persist_session", lambda _: None)
    client = TestClient(server.app)
    path = "/api/sessions/transport-test/respond"
    body = {"response": "yes", "interrupt_id": "confirm"}
    assert client.post(path, json=body).json()["ok"]
    assert client.post(path, json=body).json()["duplicate"]
    session.status, session.pending_interrupt_id = "running", ""
    assert client.post(path, json=body).json()["duplicate"]
    assert session.responses.qsize() == len(session.messages) == 1


def test_team_delivery_survives_live_and_persisted_summary():
    delivery = {"accepted": True, "level": "完整论文", "gate_passed": True}
    team = SimpleNamespace(project_id="p", problem_id="q", outcome=SimpleNamespace(delivery=delivery))
    graph = TeamApp(SimpleNamespace(team=team, package_dir="snap-transport",
                                    outcome_summary=lambda: {"stop_reason": "当前稿交付通过"}))
    record = final_summary(graph.get_state().values)
    assert (record["delivery_level"], record["delivery_accepted"], record["gate_passed"],
            record["stop_reason"]) == ("完整论文", True, True, "当前稿交付通过")
    # 团队对象读不到落盘运行时只能少一个"继续"入口, 不能把终态视图抛崩。
    assert record["resumable"] is False
