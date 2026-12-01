import json
from types import SimpleNamespace

from src.agents.protocol import AgentTask, ContextPack, UsageRecord
from src.agents.writing import WritingAgent
from src.publication.manuscript_state import manuscript_identity
from src.research.commit import ResearchCommitService
from src.research.progress import write_run_progress
from src.research.projection import object_rows
from src.research.store import ResearchStore


def draft(task, rows, runtime=None):
    return WritingAgent()._run(
        task, ContextPack(request="研究问题", objects={"manuscript": rows}),
        runtime or SimpleNamespace(llm_available=lambda *_: False), UsageRecord(), [])


def patched_runtime(block_id, text):
    """Stand-in writing model: one located body patch, front matter untouched.

    修订任务不再回退到确定性骨架（会覆盖已有论文），因此版本链需要可用模型。
    """
    reply = json.dumps({"blocks": [{"block_id": block_id, "text": text}]}, ensure_ascii=False)
    return SimpleNamespace(
        llm_available=lambda *_: True,
        llm=lambda *_args, **_kwargs: SimpleNamespace(
            invoke=lambda *_: SimpleNamespace(content=reply)))


def test_fresh_draft_replay_and_revision_share_one_storage_object(tmp_path, monkeypatch):
    monkeypatch.setattr("src.config.OUTPUT_DIR", tmp_path)
    store = ResearchStore("p", tmp_path / "test.sqlite")
    try:
        create = AgentTask(project_id="p", problem_id="q", run_id="r",
                           task_id="first", agent="writing", objective="写作")
        first = draft(create, [])
        object_id = first.proposed_changes[0].object_id
        assert object_id and draft(create, []).proposed_changes[0].object_id == object_id
        commit = ResearchCommitService(store)
        assert commit.commit(create, first).committed
        assert commit.commit(create, first).idempotent
        revise = create.model_copy(update={"task_id": "revise", "objective": "修订"})
        rows = object_rows(store, "manuscript", run_id="r")
        target = rows[0]["sections"][0]["blocks"][0]
        revise = revise.model_copy(update={"hints": {"focus_blocks": [target["block_id"]]}})
        second = draft(revise, rows,
                       patched_runtime(target["block_id"], target["text"] + " 修订补充一句。"))
        assert commit.commit(revise, second).committed
        root = write_run_progress(store, project_id="p", problem_id="q", run_id="r",
                                  task=revise, result=second)
        history = json.loads((root / "manuscript-history.json").read_text("utf-8"))
        assert [(row["id"], row["version"]) for row in history] == [(object_id, 1), (object_id, 2)]
        assert all(row["sections"] for row in history)
        assert [row.get("content_hash") for row in history] == [
            manuscript_identity(revision)["content_hash"] for revision in history]
        assert len(json.loads((root / "manuscript.json").read_text("utf-8"))) == 1
    finally:
        store.close()


def test_legacy_split_identity_keeps_manuscript_version_and_scope(tmp_path, monkeypatch):
    monkeypatch.setattr("src.config.OUTPUT_DIR", tmp_path)
    store = ResearchStore("p", tmp_path / "legacy.sqlite")
    try:
        for key, version, run in [("manobj-legacy", 1, "r"), ("ms-legacy", 2, "r"),
                                  ("ms-other", 1, "other-run")]:
            row = {"id": key, "manuscript_id": key if run != "r" else "ms-legacy",
                   "version": version, "_scope": {"run_id": run}}
            if key == "ms-legacy":
                row["sections"] = [{"section_id": "sec-legacy", "heading": "模型与假设",
                                    "role": "model", "blocks": [{
                                        "block_id": "blk-legacy", "role": "reasoning",
                                        "text": "旧稿正文：条件成立时网络能力改善信息传递。"}]}]
            store.put("manuscript", key, row)
        rows = object_rows(store, "manuscript", run_id="r")
        old = next(row for row in rows if row["id"] == "ms-legacy")
        assert old["version"] == 2 and old["_storage_revision"] == 1
        revise = AgentTask(project_id="p", problem_id="q", run_id="r", agent="writing",
                           objective="修订", hints={"focus_blocks": ["blk-legacy"]})
        result = draft(revise, [old], patched_runtime(
            "blk-legacy", "旧稿正文：条件成立时网络能力改善信息传递，须与其他信道联测。"))
        assert ResearchCommitService(store).commit(revise, result).committed
        root = write_run_progress(store, project_id="p", problem_id="q", run_id="r", task=revise, result=result)
        history = json.loads((root / "manuscript-history.json").read_text("utf-8"))
        assert [(row["id"], row["version"]) for row in history] == [
            ("manobj-legacy", 1), ("ms-legacy", 2), ("ms-legacy", 3)]
        assert history[-1]["content_hash"] == manuscript_identity(result.payload["manuscript"])["content_hash"]
    finally:
        store.close()
