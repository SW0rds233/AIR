"""Reproduce seventh-run failures at their actual writing and source interfaces."""
import json
import re
from types import SimpleNamespace

import pytest

from src.agents.protocol import AgentTask, ContextPack, UsageRecord
from src.agents.writing import WritingAgent, build_packet_from_context
from src.kb.bridge import _paper_evidence
from src.kb.text_quality import source_text_issues, text_quality_issues
from src.publication.research_coverage import research_questions_from_brief
from src.publication.schemas import WritingPacket
from src.publication.writing_checkpoints import DraftInterrupted, WritingCheckpointService


def test_workflow_is_not_a_scientific_question_even_in_old_brief():
    brief = {"subquestions": [
        {"subquestion_id": "science", "kind": "literature_synthesis", "owner": "evidence", "statement": "比较卫星通信与岸基网络的覆盖证据"},
        {"subquestion_id": "writing", "kind": "mechanism", "owner": "writing", "statement": "把结论与依据写成连贯稿件"},
        {"subquestion_id": "review", "kind": "literature_synthesis", "owner": "review", "statement": "从原始任务与证据独立审阅稿件与图表"},
        {"subquestion_id": "search", "kind": "literature_synthesis", "owner": "evidence", "statement": "收集支撑或反驳候选结论的可定位来源"},
        {"subquestion_id": "custom", "kind": "mechanism", "owner": "evidence", "statement": "流程工作", "purpose": "workflow"},
    ]}
    assert [q["question_id"] for q in research_questions_from_brief(brief)] == ["science"]


def test_unreadable_abstract_is_quarantined_with_identity_not_repaired_or_cited():
    corrupted = "中国海洋渔业发展".encode("utf-8").decode("latin1")
    paper = {"title": "渔业研究", "doi": "10.1/example", "abstract": corrupted}
    evidence = _paper_evidence(paper).model_dump(mode="json")
    assert evidence["doi"] == paper["doi"] and evidence["unreadable_text_hash"]
    assert evidence["excerpt"] == "" and evidence["content_level"] == "metadata"
    assert evidence["support"] == "insufficient" and source_text_issues(evidence)
    task = AgentTask(agent="writing", objective="写论文")
    packet = build_packet_from_context(task, ContextPack(objects={"evidence": [{**evidence, "excerpt": corrupted}]}))
    manuscript, _ = WritingAgent().deterministic_manuscript(task, packet)
    assert manuscript.document_kind == "research_memo"
    assert not any(text_quality_issues(b.text) for b in manuscript.all_blocks())
    assert any(need.kind.value == "reader_source" for need in WritingAgent()._needs_from(manuscript, packet, []))


def test_multilingual_text_and_math_are_not_encoding_failures():
    assert not text_quality_issues("Économie côtière; α ≤ β; 中文海洋渔业\nΔR − ΔC > 0")


def test_interrupted_draft_resumes_from_completed_chapter_and_invalidates_changed_inputs():
    checkpoints = WritingCheckpointService()
    calls, fail = [], {"once": True}
    class LLM:
        def invoke(self, messages):
            prompt = messages[-1].content
            match = re.search(r"只写第 (\d+) 个章节", prompt)
            if match:
                index = int(match.group(1))
                calls.append(index)
                if index == 3 and fail["once"]:
                    fail["once"] = False
                    raise TimeoutError("task deadline")
                return SimpleNamespace(content=json.dumps({"blocks": [{"role": "reasoning", "text": f"第{index}节的已登记研究论证"}]}))
            if "据实际正文生成准确" in prompt:
                return SimpleNamespace(content=json.dumps({"title": "条件性分析", "abstract": "摘要"}))
            return SimpleNamespace(content="{}")
    runtime = SimpleNamespace(llm=lambda *a, **kw: LLM(), writing_checkpoint_service=lambda **kw: checkpoints)
    packet = WritingPacket(main_question="通信如何影响渔业", models=[{"id": "m", "version": 1}])
    task = AgentTask(agent="writing", objective="写论文", project_id="p", problem_id="q", run_id="r")
    with pytest.raises(DraftInterrupted) as exc:
        WritingAgent()._draft_with_llm(task, runtime, UsageRecord(), packet)
    assert exc.value.progress["completed"] == 2
    manuscript, _ = WritingAgent()._draft_with_llm(task, runtime, UsageRecord(), packet)
    assert manuscript and len(manuscript.sections) == 7
    assert calls == [1, 2, 3, 3, 4, 5, 6, 7]
    WritingAgent()._draft_with_llm(task, runtime, UsageRecord(), packet.model_copy(update={"models": [{"id": "m", "version": 2}]}))
    assert calls[-7:] == list(range(1, 8))


def test_failed_model_call_does_not_turn_into_a_completed_fallback(monkeypatch):
    task = AgentTask(agent="writing", objective="写论文")
    runtime = SimpleNamespace(llm_available=lambda role: True)
    def interrupted(*args, **kwargs):
        raise DraftInterrupted("timeout", {"signature": "s", "completed": 4, "total": 7})
    monkeypatch.setattr(WritingAgent, "_draft_with_llm", interrupted)
    result = WritingAgent()._run(task, ContextPack(), runtime, UsageRecord(), [])
    assert result.pending_resume and result.payload["checkpoint_progress"]["completed"] == 4
    assert not result.proposed_changes and "manuscript" not in result.payload


def test_draft_checkpoint_survives_store_reopen(tmp_path):
    from src.research.store import ResearchStore
    path = tmp_path / "research.sqlite"
    store = ResearchStore("project", db_path=path)
    WritingCheckpointService(store, problem_id="q", run_id="r").save("signature", {
        "outline": [{"heading": "模型"}], "sections": [{"blocks": [{"text": "已有推导"}]}]})
    store.close()
    reopened = ResearchStore("project", db_path=path)
    try:
        assert WritingCheckpointService(reopened, problem_id="q", run_id="r").load("signature")["sections"][0]["blocks"][0]["text"] == "已有推导"
        assert not WritingCheckpointService(reopened, problem_id="q", run_id="another").load("signature")
    finally:
        reopened.close()


def test_completed_writer_replaces_old_pending_progress(tmp_path, monkeypatch):
    from src.research import progress
    from src.agents.protocol import AgentResult
    monkeypatch.setattr(progress, "progress_dir", lambda *a: tmp_path)
    monkeypatch.setattr(progress, "object_rows", lambda *a, **kw: [])
    (tmp_path / "writing-progress.json").write_text('{"state":"incomplete","completed":2,"total":7}', encoding="utf-8")
    manuscript = {"manuscript_id": "m", "version": 1, "sections": [{"role": "result", "blocks": [{"text": "已组装稿件"}]}]}
    progress.write_run_progress(None, project_id="p", problem_id="q", run_id="r",
        task=AgentTask(agent="writing", objective="写作"),
        result=AgentResult(task_id="writing-task", agent="writing", payload={"manuscript": manuscript}))
    row = json.loads((tmp_path / "writing-progress.json").read_text("utf-8"))
    assert row["state"] == "completed" and row["completed"] == row["total"] == 1
    assert row["semantic_reviewed"] is False
