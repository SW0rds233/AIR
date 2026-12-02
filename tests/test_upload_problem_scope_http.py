from fastapi.testclient import TestClient


def test_same_file_can_be_attached_to_two_questions_and_deleted_independently(tmp_path, monkeypatch):
    from src import config
    from src.server import app
    from src.utils import uploads

    monkeypatch.setattr(config, "DATA_DIR", tmp_path)
    client = TestClient(app)
    def upload(problem):
        response = client.post("/api/uploads", data={"kind": "problem", "project_id": "p", "problem_id": problem},
                               files={"files": ("requirements.txt", b"Use the same notes for this question.", "text/plain")})
        assert response.status_code == 200 and response.json()["ok"] == 1
        return response.json()["results"][0]

    first = upload("q1")["attachment"]["attachment_id"]
    second = upload("q2")["attachment"]["attachment_id"]
    assert first != second
    assert upload("q2")["deduplicated"]
    listing = client.get("/api/uploads", params={"kind": "problem", "project_id": "p", "problem_id": "q2"})
    assert [row["attachment_id"] for row in listing.json()["attachments"]] == [second]
    assert client.delete(f"/api/uploads/{first}", params={"project_id": "p"}).status_code == 200
    remaining, rejected = uploads.resolve_problem_attachments([second], "p", "q2")
    from pathlib import Path
    assert not rejected and Path(remaining[0]["path"]).is_file()
