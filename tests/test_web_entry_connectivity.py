from fastapi.testclient import TestClient

from src import server


def test_development_entry_uses_the_server_that_transforms_typescript(monkeypatch):
    monkeypatch.setenv("AIR_WEB_DEV", "1")
    with TestClient(server.app) as client:
        response = client.get("/", follow_redirects=False)
        assert response.status_code == 307
        assert response.headers["location"] == "http://127.0.0.1:5173/"
        assert client.get("/api/contexts").status_code == 200


def test_built_entry_and_script_come_from_the_same_build(tmp_path, monkeypatch):
    dist = tmp_path / "dist"
    assets = dist / "assets"
    assets.mkdir(parents=True)
    index = dist / "index.html"
    index.write_text('<script type="module" src="/assets/test.js"></script>', encoding="utf-8")
    (assets / "test.js").write_text("const current = true;", encoding="utf-8")
    monkeypatch.delenv("AIR_WEB_DEV", raising=False)
    monkeypatch.setattr(server, "WEB_DIST", dist)
    monkeypatch.setattr(server, "WEB_BUILT_INDEX", index)
    monkeypatch.setattr(server, "WEB_ASSETS", tmp_path / "obsolete")
    with TestClient(server.app) as client:
        assert '/assets/test.js' in client.get("/").text
        module = client.get("/assets/test.js")
        assert module.status_code == 200 and module.text == "const current = true;"
        assert "javascript" in module.headers["content-type"]
