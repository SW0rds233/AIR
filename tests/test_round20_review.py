"""Regression cases for the review receipt and the paid page repair loop."""
import json
from types import SimpleNamespace

import pytest

from src.agents.protocol import AgentTask, ContextPack, UsageRecord
from src.agents.review import ReviewAgent
from src.publication.review_batches import ReviewBatch, ReviewCheckpointService
from src.publication.review_repair import (
    apply_global_note_review, global_note_review, parse_review_output,
)
from src.research.store import ResearchStore


def test_rendered_table_review_keeps_cells_once_and_preserves_math_and_unrendered_data():
    from src.agents.review import _review_block_texts, _review_view
    from src.publication.review_batches import plan_content_batches
    from src.publication.schemas import Block, Manuscript, Section

    table = Block(block_id="table", role="table", heading="测量", text="同一航段。",
                  data={"header": ["指标", "时长"], "rows": [["延时", "77 ms"]]})
    formula = Block(block_id="formula", text="比较", math=r"x=1\\y=2")
    other = Block(block_id="other", role="table", text="", data={"rows": [["仅有未渲染值"]]})
    paper = Manuscript(sections=[Section(heading="方法", blocks=[table, formula, other])]).to_dict()
    ctx = ContextPack(objects={"manuscript": [paper]})
    view = _review_view(ctx)
    windows = _review_block_texts(ctx)
    assert windows == {s["block_id"]: s["text"] for b in plan_content_batches(view) for s in b.segments}
    assert windows["table"].count("77 ms") == 1 and "结构化数据" not in windows["table"]
    assert "| 延时 | 77 ms |" in windows["table"] and "仅有未渲染值" in windows["other"]
    assert windows["formula"] == "比较\n" + formula.math
    assert view["sections"][0]["blocks"][1]["math"] == formula.math
    assert paper["sections"][0]["blocks"][0]["data"] == table.data


@pytest.mark.parametrize("fenced", [False, True])
def test_review_recovers_only_local_json_syntax_and_preserves_math(fenced):
    raw = r'{"issues":[{"detail":"$x\ge\theta$ 与 $\\beta$，符号 ,} 不变\n见 \"原文\"。",},],"unresolved":["待核验",],}'
    fence = chr(96) * 3
    parsed, error = parse_review_output(f"{fence}json\n{raw}\n{fence}" if fenced else raw)
    assert not error and parsed["issues"][0]["detail"] == '$x\\ge\\theta$ 与 $\\beta$，符号 ,} 不变\n见 "原文"。'
    assert parsed["unresolved"] == ["待核验"]
    math = r"$\uniq_i\ge\theta_i$"
    assert parse_review_output('{"issues":[],"scope_notes":["' + math + '"]}')[0]["scope_notes"] == [math]
    original = {"issues": [], "scope_notes": ["换行\ntext\t分隔，\\theta"]}
    assert parse_review_output(json.dumps(original))[0] == original
    for invalid in [raw[:-1], '{"issues":[,]}', '{"issues":[], "unresolved": ["残缺"',
                    '{"issues":[], "issues":[1],}', r'{"issues":[],"unresolved":["\u01"]}']:
        assert parse_review_output(invalid)[0] is None


def test_free_text_notes_must_be_decided_individually_using_real_windows():
    texts = {"a": "技术条件包含带宽和时延。这里共有两个分量。", "b": "表内列出三个分量。"}
    page = ReviewBatch("global", digests=[
        {"segment_id": f"{k}:0:{len(t)}", "block_id": k, "quoted_text": t.split("。")[0] + "。"}
        for k, t in texts.items()])
    notes = ["D1 与 D2 的维度是否一致？需查正文。", "还缺少终端的实测成本。"]
    original = {"issues": [], "unresolved": notes}
    prepared = global_note_review(page, original, texts, 28000)
    assert prepared and texts["a"] in prepared[0]
    finding = {"index": 1, "decision": "finding", "anchor_ids": ["D1", "D2"],
               "quoted_text": "这里共有两个分量。", "reason": "前一段是两个分量，后一处表内有三个。",
               "severity": "major", "category": "science", "summary": "维度不一致", "acceptance": ["逐项对齐"]}
    for bad in ({"anchor_ids": ["D1"]}, {"quoted_text": "这里共有四个分量。"}):
        assert apply_global_note_review(original, {"decisions": [{**finding, **bad}]}, prepared)["unresolved"] == notes
    result = apply_global_note_review(original, {"decisions": [finding]}, prepared)
    assert result["issues"][0]["quoted_text"] == finding["quoted_text"]
    assert result["unresolved"] == notes[1:] and result["unresolved_decisions"][0]["original"] == notes[0]
    assert global_note_review(page, {"unresolved": ["RV-041-C1"]}, texts, 28000) is None
    assert global_note_review(page, {**original, "review_blockers": ["缺少核查材料"]}, texts, 28000) is None


def test_content_note_repair_keeps_paid_findings_and_does_not_approve(tmp_path, monkeypatch):
    text = "终端资费没有同口径的船队统计。"
    ctx = ContextPack(objects={"manuscript": [{"manuscript_id": "paper", "sections": [
        {"blocks": [{"block_id": "a", "text": text}]}]}]})
    note = "目前没有终端资费的船队统计，无法确认是否已披露。"
    scores = dict.fromkeys(["science", "fidelity", "readability", "completeness", "citation"], 90)
    calls, patches = [], []
    def examine(task, runtime, tools, usage, messages, **kwargs):
        kind = json.loads(messages[-1].content.split("# 本批范围 JSON\n")[1].split("\n#")[0])["kind"]
        calls.append(kind)
        if kind == "global":
            return json.dumps({"issues": [], "category_scores": scores}), []
        finding = {"summary": "样本范围不明确", "block_id": "a", "quoted_text": text,
                   "severity": "major", "category": "science"}
        return json.dumps({"issues": [finding], "category_scores": scores, "unresolved": [note],
                           "consistency_digest": [{"window": 1, "passage": 1, "statement": "资费数据缺失"}]}), []
    def decide(messages):
        patches.append(messages[0].content)
        decisions = [] if len(patches) == 1 else [
            {"index": 1, "decision": "dismissed", "reason": "原文明确指出没有同口径统计，已披露限制。",
             "anchor_ids": ["D1"], "quoted_text": text}]
        return SimpleNamespace(content=json.dumps({"decisions": decisions}))
    agent = ReviewAgent()
    monkeypatch.setattr(agent, "tool_loop", examine)
    with ResearchStore("p", tmp_path / "checkpoint.db") as store:
        runtime = SimpleNamespace(llm_available=lambda *_: True, emit=lambda *_: None,
            llm=lambda *a, **kw: SimpleNamespace(invoke=decide),
            review_checkpoint_service=lambda **kw: ReviewCheckpointService(store=store, **kw))
        def run():
            return agent._run_batched(AgentTask(agent="review", objective="审阅"), ctx, runtime, UsageRecord(), [], limit=6000)
        first = run()
        assert first.payload["score"] is None and first.payload["review_coverage"]["completed"] == 0
        done = run()
        assert calls == ["content", "global"] and len(patches) == 2
        assert done.payload["semantic_reviewed"] and not done.payload["accepted"]
        assert done.payload["unresolved_decisions"][0]["original"] == note
        assert done.issues[0].summary == "样本范围不明确"
        reused = run().payload["review_coverage"]
        assert len(calls) == 2 and len(patches) == 2 and len(reused["reused_batch_ids"]) == 2


def test_parse_failure_does_not_exhaust_next_repair_or_count_as_anchor_progress(tmp_path):
    page = ReviewBatch("content")
    with ResearchStore("p", tmp_path / "fail.db") as store:
        svc = ReviewCheckpointService(store=store)
        def fail(fields, saved=False):
            return svc.record_failure("s", page, 0, ["失败"], fields, saved_draft=saved)
        assert fail(["receipt"])["count"] == 1
        first_draft = fail(["quote", "unresolved:0"], True)
        assert first_draft["count"] == 1 and first_draft["draft_advanced"]
        assert fail(["quote"], True)["draft_advanced"]
        assert fail(["quote"], True)["count"] == 2
        assert not fail(["receipt"])["draft_advanced"]


def test_old_publication_metadata_is_not_a_scientific_judgement():
    from src.agents.review import deterministic_issues
    old = {"id": "doc", "source_id": "doc", "version": 3, "claim_id": "c", "claim_version": 1,
           "title": "Paper", "authors": "A Author", "year": "2025", "venue": "Journal",
           "publication_type": "journal-article", "publication_status": "published",
           "publication_verified_by": "crossref", "locator": "p1", "relation": "background"}
    block = {"block_id": "a", "text": "作业情况。", "ref_kinds": ["source", "claim"],
             "refs": [{"id": "doc", "version": 3}, {"id": "c", "version": 2}]}
    ctx = ContextPack(objects={"manuscript": [{"sections": [{"blocks": [block]}]}],
                               "claim": [{"id": "c", "version": 2}], "evidence": [old]})
    def unsupported():
        return any("支持关系不足" in issue.summary for issue in deterministic_issues(ctx))
    assert unsupported()
    ctx.objects["evidence"].append({**old, "id": "judgement", "claim_version": 2, "stale": True})
    assert unsupported()
    ctx.objects["evidence"][-1]["stale"] = False
    assert not unsupported()


def test_misplaced_marker_can_only_be_located_as_an_open_citation_dispute():
    from src.agents.review import _normalize_review_anchors
    phrase = "该摘录只定性描述了终端成本约束"
    item = {"block_id": "b", "quoted_text": phrase + "[1]", "category": "citation",
            "severity": "major", "summary": "引用用途需要核实"}
    def locate(text):
        block = {"block_id": "b", "text": text}
        ctx = ContextPack(objects={"manuscript": [{"sections": [{"blocks": [block]}]}]})
        return _normalize_review_anchors({"issues": [item]}, ctx,
            page=ReviewBatch("material", segments=[block]))["issues"][0]
    body = phrase + "。目前没有船队统计[1]。"
    found = locate(body)
    assert found["quoted_text"] == body[:-1] and found["severity"] == "major"
    assert "须核对" in found["detail"] and found["summary"] == item["summary"]
    for ambiguous in (body + body, body.replace("[1]", "[2]"), body.replace("。", "。\n"),
                      body.replace("目前", "还有一段话。目前")):
        assert not locate(ambiguous).get("anchor_recovered")


def test_truncated_material_retries_once_as_two_scopes_without_rebuying_other_pages(tmp_path, monkeypatch):
    segment = {"segment_id": "a:0:4", "block_id": "a", "offset": 0, "text": "有条件。"}
    context = ContextPack(objects={"manuscript": [{"sections": [{"blocks": [segment]}]}]})
    content = ReviewBatch("content", segments=[segment])
    material = ReviewBatch("material", segments=[segment], material_ids=["X", "Y", "Z"])
    monkeypatch.setattr("src.agents.review._content_review_pages",
                        lambda *a, **k: [(content, "正文"), (material, "全部材料 XYZ")])
    scores = dict.fromkeys(["science", "fidelity", "readability", "completeness", "citation"], 88)
    targets = []
    def read(task, runtime, tools, usage, messages, **kwargs):
        usage.llm_calls += 1
        text = messages[-1].content
        if text == "全部材料 XYZ":
            return '{"issues":[{"summary":"未写完', []
        if text.startswith("全部材料 XYZ"):
            targets.extend(json.loads(text.split("# 本次核查范围\n")[1])["material_ids"])
        digest = [{"window": 1, "passage": 1, "statement": "有条件"}] if text == "正文" else []
        return json.dumps({"issues": [], "category_scores": scores, "consistency_digest": digest}), []
    agent = ReviewAgent()
    monkeypatch.setattr(agent, "tool_loop", read)
    with ResearchStore("p", tmp_path / "split.db") as store:
        runtime = SimpleNamespace(llm_available=lambda *_: True, emit=lambda *_: None,
            review_checkpoint_service=lambda **kw: ReviewCheckpointService(store=store, **kw))
        def run():
            return agent._run_batched(AgentTask(agent="review", objective="审阅"), context,
                                      runtime, UsageRecord(), [], limit=6000)
        first = run().payload["review_coverage"]
        assert first["failed_batch_ids"] == [material.key] and first["completed"] == 2
        final = run().payload["review_coverage"]
        assert sorted(targets) == ["X", "Y", "Z"] and final["status"] == "complete"
        assert final["attempt"] == {"newly_verified": 2, "reused": 2, "model_calls": 2}
        assert set(final["reused_batch_ids"]) == set(first["completed_batch_ids"])
