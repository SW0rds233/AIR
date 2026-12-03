import json
from types import SimpleNamespace

from src.agents.protocol import AgentResult, AgentTask
from src.publication.writing_checkpoints import WritingCheckpointService
from src.research.schemas import ResearchSnapshot
from src.research.store import ResearchStore


def test_checkpoint_files_and_preview_are_separate_from_the_manuscript(tmp_path, monkeypatch):
    from src.graph.team_session import TeamSession
    from src.research.progress import write_run_progress

    monkeypatch.setattr("src.config.OUTPUT_DIR", tmp_path)
    scope = dict(project_id="p", problem_id="q", run_id="r")
    task = AgentTask(agent="writing", task_id="w", objective="写作", **scope)
    result = AgentResult(agent="writing", task_id="w", outcome="partial", payload={
        "checkpoint_progress": {"completed": 1, "total": 2, "signature": "sig"}, "pending_resume": True})
    draft = {"outline": [{"heading": "引言"}, {"heading": "结论"}], "sections": [
        {"heading": "引言", "blocks": [{"role": "reasoning", "text": "已写入检查点的推导。", "math": "a=b"}]}]}
    with ResearchStore("p", tmp_path / "research.sqlite") as store:
        WritingCheckpointService(store, problem_id="q", run_id="r").save("sig", draft)
        files = []
        root = write_run_progress(store, **scope, task=task, result=result, written_files=files)
        assert set(files) == {"progress.json", "writing-progress.json", "writing-sections.json", "writing-preview.md"}
        assert all((root / name).is_file() for name in files)
        assert not (root / "manuscript-draft.md").exists()
        assert "1/2" in (root / "writing-preview.md").read_text("utf-8")
        assert "已写入检查点的推导" in (root / "writing-preview.md").read_text("utf-8")
        assert not store.list_latest("manuscript")
        session = TeamSession.__new__(TeamSession)
        session.team = SimpleNamespace(problem_id="q", run_id="r", outcome=SimpleNamespace(task_order=["w"]),
            loop=SimpleNamespace(results={"w": result}), task_store=SimpleNamespace(store=store))
        monkeypatch.setattr(session, "_compile_package", lambda *args, **kw: ("unavailable", "未安装编译器"))
        package = tmp_path / "snap"
        package.mkdir()
        receipt = session._export_writing_checkpoint(package)
        assert receipt["signature"] == "sig" and receipt["compilation_status"] == "unavailable"
        assert "pdf" not in receipt and not (package / "manuscript.pdf").exists()
        assert json.loads((package / "writing-sections.json").read_text("utf-8"))["sections"] == draft["sections"]
        session.team.loop.results.clear()  # stop after saving the section, before recording its receipt
        assert session._export_writing_checkpoint(package)["signature"] == "sig"


def test_empty_manuscript_remains_a_memo_with_research_objects(tmp_path):
    from src.research.delivery import assess_delivery
    from src.research.package import export_package
    from src.research.schemas import Claim

    snapshot = ResearchSnapshot(project_id="p", problem_id="q",
        claims=[Claim(statement="示例推论", status="supported", coverage="target",
                      validation_status="verified", support_kind="constraint_solve")])
    store = SimpleNamespace(list_latest=lambda kind: [])
    result = assess_delivery(store, project_id="p", problem_id="q", run_id="r", snapshot=snapshot, manuscript_md="  ")
    assert result.level == "研究备忘录" and not result.accepted
    (tmp_path / "manuscript.pdf").write_bytes(b"obsolete PDF")
    package = export_package(snapshot, None, [], "", base_dir=tmp_path)
    assert not (package / "manuscript.md").exists() and not (package / "manuscript.pdf").exists()


def test_run_with_only_a_checkpoint_does_not_export_another_runs_manuscript(tmp_path):
    from src.publication.quality import quality_from_store
    from src.research.snapshot import latest_manuscript_row, manuscript_markdown

    with ResearchStore("p", tmp_path / "scope.sqlite") as store:
        for run in ("first", "second"):
            store.put("manuscript", "shared", {"title": run, "_scope": {"problem_id": "q", "run_id": run}})
        store.put("team_run", "third", {"problem_id": "q", "run_id": "third", "status": "partial"})
        assert latest_manuscript_row(store, problem_id="q", run_id="first")["title"] == "first"
        assert manuscript_markdown(store, problem_id="q", run_id="third") == ""
        assert quality_from_store(store, problem_id="q")["manuscript"]["title"] == ""


def test_run_progress_counts_all_sources_and_separately_counts_links(tmp_path, monkeypatch):
    from src.research.progress import write_run_progress

    monkeypatch.setattr("src.config.OUTPUT_DIR", tmp_path)
    scope = dict(project_id="p", problem_id="q", run_id="r")
    task = AgentTask(agent="evidence", task_id="e", objective="登记文献", **scope)
    result = AgentResult(agent="evidence", task_id="e")
    with ResearchStore("p", tmp_path / "ledger.sqlite") as store:
        for index in range(120):
            store.put("evidence", str(index), {"id": str(index), "_scope": scope})
        store.put("evidence_link", "link", {"id": "link", "_scope": scope})
        root = write_run_progress(store, **scope, task=task, result=result)
    counts = json.loads((root / "progress.json").read_text("utf-8"))["counts"]
    assert counts["evidence"] == len(json.loads((root / "evidence.json").read_text("utf-8"))) == 120
    assert counts["evidence_link"] == len(json.loads((root / "evidence_link.json").read_text("utf-8"))) == 1
