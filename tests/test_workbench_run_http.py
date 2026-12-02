from urllib.parse import quote

from fastapi.testclient import TestClient

from src import config, server
from src.research.store import ResearchStore


def test_workbench_and_team_return_selected_run_versions(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "DATA_DIR", tmp_path)
    store = ResearchStore("project")
    try:
        store.put("spec", "question", {"project_id": "project", "problem_id": "question"})
        store.put("spec", "other", {"project_id": "project", "problem_id": "other"})
        for i, run_id in enumerate(("old", "new")):
            scope = {"problem_id": "question", "run_id": run_id}
            store.put("team_run", run_id, {
                **scope, "saved_at": str(i), "spec_version": 1, "request": run_id,
                "last_decision": {"round": 1, "decision": run_id},
            })
            store.put("team_task", "same", {
                "run_id": run_id, "task_id": "same", "objective": run_id, "status": "completed",
            })
            store.put("claim", "same", {"id": "same", "statement": run_id, "_scope": scope})
        for i in range(52):
            store.put("evidence", str(i), {"id": str(i), "title": "historical", "_scope": {
                "problem_id": "question", "run_id": "old"}})
    finally:
        store.close()

    client = TestClient(server.app)
    for run, size in (("old", 52), ("new", 0), ("", 0)):
        response = client.get("/api/research/project/state", params={"problem_id": "question", "run_id": run})
        assert response.status_code == 200, response.text
        state = response.json()
        assert state["run_id"] == (run or "new")
        assert state["spec"]["original_request"] == (run or "new")
        assert [claim["statement"] for claim in state["claims"]] == [run or "new"]
        assert len(state["evidence"]) == size
    assert client.get("/api/research/project/state", params={
        "problem_id": "question", "run_id": "missing"}).status_code == 404
    team = client.get("/api/team/project/old").json()
    assert team["tasks"][0]["objective"] == "old" and team["tasks"][0]["version"] == 1
    assert team["objects"]["evidence"] == 52 and "card" not in team["objects"]
    assert team["decisions"] == [{"round": 1, "decision": "old"}]
    assert client.get("/api/team/missing/old").status_code == 404
    assert not (tmp_path / "research" / "missing.sqlite").exists()


def test_state_before_the_first_checkpoint_reports_pending_not_404(tmp_path, monkeypatch):
    """会话刚建立时先有 run_id, team_run 要等首个检查点落盘; 这段窗口不是"没有这次运行"。"""
    monkeypatch.setattr(config, "DATA_DIR", tmp_path)
    store = ResearchStore("fresh")
    try:
        store.put("spec", "problem", {"project_id": "fresh", "problem_id": "problem"})
    finally:
        store.close()

    client = TestClient(server.app)
    response = client.get("/api/research/fresh/state",
                          params={"problem_id": "problem", "run_id": "run-20261202"})
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["pending"] is True
    assert body["run_id"] == "run-20261202" and body["problem_id"] == "problem"
    assert "首个检查点" in body["note"]
    # 不带 run_id 时仍按"该项目还没有运行记录"返回空视图, 不引入 pending。
    assert client.get("/api/research/fresh/state",
                      params={"problem_id": "problem"}).status_code == 200


def test_unknown_run_is_still_a_404_when_the_project_has_runs(tmp_path, monkeypatch):
    """pending 只覆盖"一条运行记录都没有"的启动窗口, 不掩盖错误的 run_id。"""
    monkeypatch.setattr(config, "DATA_DIR", tmp_path)
    store = ResearchStore("known")
    try:
        store.put("spec", "problem", {"project_id": "known", "problem_id": "problem"})
        store.put("team_run", "run-1", {"problem_id": "problem", "run_id": "run-1",
                                       "saved_at": "1", "spec_version": 1})
    finally:
        store.close()

    client = TestClient(server.app)
    response = client.get("/api/research/known/state",
                          params={"problem_id": "problem", "run_id": "run-2"})
    assert response.status_code == 404
    assert "没有这次运行" in response.json()["detail"]


def test_health_answers_external_probes():
    assert TestClient(server.app).get("/health").json() == {"ok": True}


def test_binary_descriptor_round_trips_reserved_filename(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "OUTPUT_DIR", tmp_path)
    path = tmp_path / "figures" / "图 A+#&%.png"
    path.parent.mkdir()
    path.write_bytes(b"figure-bytes")
    client = TestClient(server.app)
    descriptor = client.get("/api/artifacts/" + quote(path.relative_to(tmp_path).as_posix())).json()
    image = client.get(descriptor["url"])
    assert image.status_code == 200
    assert image.content == b"figure-bytes" and image.headers["content-type"] == "image/png"
