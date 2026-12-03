import json
from types import SimpleNamespace
import pytest

from src.agents.protocol import AgentTask, ContextPack, UsageRecord
from src.agents.review import ReviewAgent
from src.publication.review_batches import ReviewCheckpointService
from src.research.store import ResearchStore


def test_unparseable_page_advances_and_scoped_checkpoints_follow_real_inputs(tmp_path, monkeypatch):
    task = AgentTask(agent="review", objective="审阅")
    blocks = [{"block_id": key, "text": key * 800, "refs": [{"id": key + "-src"}],
               "ref_kinds": ["source"]} for key in ("甲", "乙", "丙")]
    ctx = ContextPack(objects={"manuscript": [{"manuscript_id": "m", "sections": [{"blocks": blocks}]}],
        "evidence": [{"id": key + "-src", "excerpt": key + "的实测资料"} for key in ("甲", "乙", "丙")]})
    store = ResearchStore("p", str(tmp_path / "pages.db"))
    events, calls = [], []
    malformed = True
    def call(task, runtime, tools, usage, messages, **kwargs):
        scope = json.loads(messages[-1].content.split("# 本批范围 JSON\n")[1].split("\n#", 1)[0])
        ids = [s["block_id"] for s in scope["segments"]]
        calls.append(ids)
        usage.llm_calls += 1
        if ids == ["甲"] and malformed:
            return '{"issues": [', []
        return json.dumps({"issues": [], "category_scores": dict.fromkeys(
            ["science", "fidelity", "citation", "readability", "completeness"], 90),
            "consistency_digest": [{"window": i, "passage": 1, "statement": "条件性结果"}
                                   for i in range(1, len(ids) + 1)]}), []
    agent = ReviewAgent()
    monkeypatch.setattr(agent, "tool_loop", call)
    rt = SimpleNamespace(llm_available=lambda *_: True, emit=lambda k,p: events.append((k,p)),
        review_checkpoint_service=lambda **kw: ReviewCheckpointService(store=store, **kw))
    def run():
        return agent._run_batched(task, ctx, rt, UsageRecord(), [], limit=1000)
    try:
        first = run()
        assert first.payload["review_coverage"]["completed"] == 2
        assert any(k == "review_batch_failed" and p.get("error_code") == "invalid_json" for k,p in events)
        # Only the evidence for 乙 changes, while 丙's prompt and authority stay identical.
        malformed = False
        ctx.objects["evidence"][1]["excerpt"] = "更正的实际观测"
        second = run()
        assert second.payload["semantic_reviewed"]
        assert calls.count(["丙"]) == 1 and calls.count(["乙"]) == 2
    finally:
        store.close()


def test_review_after_tools_can_recover_separately_labeled_json_without_inventing_omitted_fields():
    from src.publication.review_repair import parse_review_output
    sample = ('根据已读取的原文进行审阅。\n### 一致性摘要 (consistency_digest)\n```json\n'
              '[{"window":1,"passage":1,"statement":"条件性结论"}]\n```\n'
              '### 问题清单\n```json\n[]\n```\n')
    partial, _ = parse_review_output(sample)
    assert set(partial) == {"issues", "consistency_digest"}
    assert partial["issues"] == [] and partial["consistency_digest"][0]["window"] == 1
    parsed, _ = parse_review_output(sample + '### 分项评分\n```json\n{"science":80}\n```')
    assert parsed["category_scores"] == {"science": 80}
    assert parse_review_output(sample + '### 分项评分\n```json\n{"sci')[0] is None
    assert parse_review_output(sample + '### 问题清单\n```json\n[{"summary":"另一条"}]\n```')[0] is None


def test_identical_digest_copies_are_collapsed_but_conflicting_summaries_need_reading():
    from src.publication.review_batches import ReviewBatch, normalize_batch_digests
    from src.publication.review_repair import apply_repair, repair_inputs
    seg = {"segment_id":"seg", "block_id":"a", "text":"航次资料。"}
    batch = ReviewBatch("content", segments=[seg])
    answer = {"window":1,"passage":1,"statement":"原假说。"}
    for other, ambiguous in [(answer, False), ({**answer,"statement":"相反解释。"}, True)]:
        payload = normalize_batch_digests(batch, {"consistency_digest":[answer, other]})
        prepared = repair_inputs(batch, payload, {"a":seg["text"]}, {})
        assert bool(prepared[1]["windows"]) == ambiguous
        if not ambiguous:
            assert len(apply_repair(payload, {}, prepared)["consistency_digest"]) == 1


@pytest.mark.parametrize("note", ["另有历史问题", {"topic":"其他政策","reason":"涉及另一时期"}, ["甲", {"topic":"乙"}]])
def test_scope_notes_survive_both_json_formats_and_do_not_absorb_blockers(note):
    from src.publication.review_batches import aggregate_responses
    from src.publication.review_repair import parse_review_output
    payload = {"issues": [], "scope_notes": note, "review_blockers": ["跨章前提无法核对"],
               "unresolved": ["待定位正文"]}
    for wrapped in (False, True):
        text = json.dumps(payload, ensure_ascii=False)
        parsed, error = parse_review_output("```json\n" + text + "\n```" if wrapped else text)
        assert not error
        assert parsed["review_blockers"] == payload["review_blockers"]
        assert parsed["unresolved"] == payload["unresolved"]
        assert aggregate_responses([parsed])["scope_notes"] == (note if isinstance(note, list) else [note])


@pytest.mark.parametrize("key,value", [("unresolved", False), ("review_blockers", {}), ("issues", {}),
                                       ("category_scores", []), ("previous_issue_checks", "")])
def test_bare_and_fenced_json_reject_the_same_malformed_fields(key, value):
    from src.publication.review_repair import parse_review_output
    text = json.dumps({"issues": [], "category_scores": {}, key:value})
    assert parse_review_output(text) == parse_review_output("```json\n" + text + "\n```")
    parsed, reason = parse_review_output(text)
    assert parsed is None and key in reason


def test_saved_live_review_recovers_only_unambiguous_note_key_and_keeps_auxiliary_owner():
    from src.agents.review import _recover_category_note_keys
    scores = dict.fromkeys(["science","fidelity","citation","readability","completeness"], 90)
    scores["completeness"] = 75
    note = "关键变量的分母与适用边界未充分说明。"
    original = {"issues":[{"severity":"minor","category":"science","summary":"分母需解释",
                 "suggested_owner":"author","block_id":"b","quoted_text":"提出估计值。","acceptance":["写明分母"]}],
                "category_scores":scores,"category_notes":{"complepleteness":note}}
    ctx = ContextPack(objects={"manuscript":[{"sections":[{"blocks":[{"block_id":"b","text":"提出估计值。"}]}]}]})
    capture = {}
    agent = ReviewAgent()
    result = agent._run_single(AgentTask(agent="review", objective="审稿"), ctx,
        SimpleNamespace(llm_available=lambda *_: False), UsageRecord(), [], _prepared_payload=original, _batch=True,
        _capture=capture)
    assert result.payload["semantic_reviewed"] and capture["category_notes"]["completeness"] == note
    assert result.issues[0].suggested_owner == "writing" and capture["issues"][0]["reported_suggested_owner"] == "author"
    for wrong in ({"complepleteness":note,"completenessess":note}, {"completness":note}):
        assert "completeness" not in _recover_category_note_keys(wrong, scores)[0]
    assert "completeness" not in _recover_category_note_keys({"complepleteness":note}, {"science":75})[0]


def test_short_manuscript_with_explicit_blocker_has_no_quality_score(monkeypatch):
    scores = dict.fromkeys(["science","fidelity","citation","readability","completeness"], 90)
    agent = ReviewAgent()
    reply = {"issues":[], "category_scores":scores, "review_blockers":["无法核对关键公式的单位。"]}
    monkeypatch.setattr(agent, "tool_loop", lambda *args, **kwargs: (json.dumps(reply), []))
    result = agent._run(AgentTask(agent="review",objective="审稿"), ContextPack(),
                        SimpleNamespace(llm_available=lambda *_: True), UsageRecord(), [])
    assert not result.payload["semantic_reviewed"] and not result.payload["accepted"]
    assert result.payload["score"] is None and reply["review_blockers"][0] in result.unresolved


def test_digest_anchor_cannot_overwrite_incompatible_evidence():
    from src.publication.review_batches import ReviewBatch
    from src.publication.review_repair import bind_digest_anchors
    digest = {"segment_id":"s","block_id":"b","quoted_text":"海区A的实测可用率为0.8。"}
    page = ReviewBatch("global", digests=[digest])
    result = bind_digest_anchors({"issues":[{"anchor_id":"D1"}, {"anchor_id":"D1","quoted_text":"0.7"},
                                {"anchor_id":"D2"}, {"anchor_id":"D1","block_id":"other"}]}, page)
    assert result["issues"][0]["quoted_text"] == digest["quoted_text"]
    assert all(row.get("_digest_anchor_mismatch") for row in result["issues"][1:])


def test_independent_finding_does_not_clear_unrelated_unresolved_on_content_page(monkeypatch):
    body = "原稿只给出了合计值。"
    ctx = ContextPack(objects={"manuscript":[{"sections":[{"blocks":[{"block_id":"b","text":body}]}]}]})
    scores = dict.fromkeys(["science","fidelity","citation","readability","completeness"], 88)
    reply = {"issues":[{"summary":"应说明计数区间","category":"readability","severity":"minor","block_id":"b",
                        "quoted_text":body}], "category_scores":scores,
             "consistency_digest":[{"window":1,"passage":1,"statement":"仅报告合计值"}],
             "unresolved":["另一个问题缺少能定位的分母定义"]}
    events = []
    agent = ReviewAgent()
    monkeypatch.setattr(agent, "tool_loop", lambda *args, **kwargs: (json.dumps(reply), []))
    runtime = SimpleNamespace(llm_available=lambda *_: True, emit=lambda k,p: events.append((k,p)))
    result = agent._run_batched(AgentTask(agent="review", objective="审阅"), ctx, runtime, UsageRecord(), [], limit=6000)
    assert result.payload["review_coverage"]["completed"] == 0 and result.payload["score"] is None
    assert any(k == "review_batch_failed" and p["error_code"] == "validation_failed" for k,p in events)


def test_live_scenario_unresolved_feedback_requires_an_individual_grounded_decision():
    from src.publication.review_batches import ReviewBatch
    from src.publication.review_repair import apply_global_note_review, global_note_review
    title = "海上报送成功率的情景估算"
    body = "同一航次报送十次，两种假设的按时送达概率分别为0.6和0.8，期望相差两次。"
    # From the fourth live smoke response (no external source or user data).
    notes = [
        {"description":"术语一致性：'报送成功率'（标题）与'按时送达概率'（正文D3）是否为同一指标？",
         "location":"标题D1 vs 正文D3","acceptance":"统一指标定义"},
        {"description":"独立性假设未声明：二项分布要求各次报告相互独立，但同一航次内十次报告可能受共同因素影响。",
         "location":"D3计算前提","acceptance":"说明相关性对期望计算无影响"}]
    texts = {"title":title,"abstract":"情景估算。","body":body}
    page = ReviewBatch("global", digests=[
        {"block_id":k,"segment_id":f"{k}:0:{len(t)}","quoted_text":t} for k,t in texts.items()])
    original = {"issues":[{"summary":"既有意见"}], "unresolved":notes, "review_blockers":[]}
    context = global_note_review(page, original, texts, 28000)
    assert title in context[0] and body in context[0]
    finding = {"index":1,"decision":"finding","anchor_ids":["D1","D3"],"reason":"标题成功率与正文的按时送达概率可能使用不同分母。",
               "summary":"统一报送与按时送达的指标定义","category":"readability","severity":"minor"}
    dismissed = {"index":2,"decision":"dismissed","anchor_ids":["D3"],"reason":"原句仅计算报告次数的期望差，按期望线性性无需假设各次报告相互独立。"}
    result = apply_global_note_review(original, {"decisions":[finding, dismissed]}, context)
    assert result["unresolved"] == [] and result["review_blockers"] == []
    assert len(result["issues"]) == 2 and result["issues"][1]["quoted_text"] == title
    assert [x["original"] for x in result["unresolved_decisions"]] == notes
    assert result["unresolved_decisions"][1]["passages"][0]["quoted_text"] == body
    missing = apply_global_note_review(original, {"decisions":[finding, {**dismissed,"anchor_ids":["D2"]}]}, context)
    assert missing["unresolved"] == notes[1:] and len(missing["issues"]) == 2
    blocked = apply_global_note_review(original, {"decisions":[finding, {**dismissed,"decision":"blocked"}]}, context)
    assert blocked["review_blockers"][0]["original"] == notes[1]


@pytest.mark.parametrize("all_changed", [True, False])
def test_tool_backed_page_depends_on_the_library_and_access_policy(tmp_path, monkeypatch, all_changed):
    from src.publication import review_batches
    revision = ["kb-1"]
    monkeypatch.setattr(review_batches, "library_revision", lambda topics: revision[0])
    task = AgentTask(agent="review", objective="审阅", source_set_ids=["allowed"])
    c = ContextPack(objects={"manuscript": [{"sections":[{"blocks":[{"block_id":"a","text":"甲"*800},
        {"block_id":"b","text":"乙"*800}]}]}]})
    score = dict.fromkeys(["science","fidelity","citation","readability","completeness"],90)
    calls = []
    def call(task, runtime, tools, usage, messages, **kwargs):
        scope = json.loads(messages[-1].content.split("# 本批范围 JSON\n")[1].split("\n#",1)[0])
        ids = [s["block_id"] for s in scope["segments"]]
        calls.append(ids)
        return json.dumps({"issues":[], "category_scores":score, "consistency_digest":[
            {"window":i,"passage":1,"statement":"受条件约束"} for i in range(1,len(ids)+1)]}), (
            [SimpleNamespace(name="read_source")] if ids == ["a"] else [])
    store = ResearchStore("p", str(tmp_path / "tools.db"))
    try:
        agent = ReviewAgent()
        monkeypatch.setattr(agent,"tool_loop",call)
        rt = SimpleNamespace(llm_available=lambda *_: True, emit=lambda *args: None,
            review_checkpoint_service=lambda **kw: ReviewCheckpointService(store=store, **kw))
        def run():
            return agent._run_batched(task,c,rt,UsageRecord(),[SimpleNamespace(name="read_source")],limit=1000)
        assert run().payload["semantic_reviewed"]
        if all_changed:
            task.source_set_ids = ["different"]
        else:
            revision[0] = "kb-2"
        assert run().payload["semantic_reviewed"]
        assert calls.count(["a"]) == 2
        assert calls.count(["b"]) == (2 if all_changed else 1)
    finally:
        store.close()
