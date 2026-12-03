import json
from types import SimpleNamespace

import pytest

from src.agents.protocol import AgentTask, ContextPack, UsageRecord
from src.agents.review import ReviewAgent
from src.publication.review_batches import ReviewCheckpointService
from src.research.store import ResearchStore


def test_resume_repairs_only_unverified_passages_without_repeating_science_review(tmp_path, monkeypatch):
    first_text = "所有渔船均获益。"
    second_text = "无需核实覆盖时段。"
    context = ContextPack(objects={"manuscript": [{"manuscript_id": "paper", "version": 1,
        "sections": [{"heading": "结果", "blocks": [{"block_id": "blk-first", "text": first_text},
                                                   {"block_id": "blk-second", "text": second_text}]}]}]})
    store = ResearchStore("project", str(tmp_path / "review.db"))
    task = AgentTask(agent="review", objective="独立审阅")
    tools = [SimpleNamespace(name="search_local_kb"), SimpleNamespace(name="read_source")]
    scores = dict.fromkeys(["science", "fidelity", "citation", "readability", "completeness"], 86)
    calls, repairs, events = [], [], []

    def review_call(self, task, runtime, page_tools, usage, messages, **kwargs):
        scope = json.loads(messages[-1].content.split("# 本批范围 JSON\n", 1)[1].split("\n#", 1)[0])
        calls.append((scope["kind"], [tool.name for tool in page_tools]))
        usage.llm_calls += 1
        issues = []
        unresolved = []
        if scope["kind"] == "content":
            issues = [{"issue_id": f"ISS-00{i}", "severity": "major", "category": "science",
                       "summary": summary, "block_id": key, "quoted_text": quote, "suggested_owner": "writing"}
                      for i, (key, summary, quote) in enumerate([
                          ("blk-first", "适用群体过宽", first_text),
                          ("blk-second", "忽略时段条件", "模型误抄的句子")], 1)]
            unresolved = ["ISS-002"]
        # One valid compact digest. The second window is deliberately absent.
        return json.dumps({"issues": issues, "category_scores": scores, "unresolved": unresolved,
            "consistency_digest": [{"window": 1, "passage": 1, "statement": "稿件覆盖所有渔船。"}]
                                  if scope["kind"] == "content" else []}), []

    def repair_model(task, usage, **kwargs):
        def invoke(messages):
            request = json.loads(messages[0].content.split("\n", 1)[1])
            repairs.append(request)
            usage.llm_calls += 1
            # First process fixes only its missing digest. After restart the
            # remaining quote is repaired without rerunning either content task.
            patch = {"anchors": [], "consistency_digest": [
                {"segment_id": row["segment_id"], "block_id": row["block_id"],
                 "quoted_text": second_text, "statement": "稿件假定无需核实时段。"} for row in request["windows"]]}
            if len(repairs) == 2:
                patch["anchors"] = [{"index": 1, "block_id": "blk-second", "quoted_text": second_text}]
            return SimpleNamespace(content=json.dumps(patch))
        return SimpleNamespace(invoke=invoke)

    monkeypatch.setattr(ReviewAgent, "tool_loop", review_call)
    runtime = SimpleNamespace(llm_available=lambda *_: True, llm=repair_model,
        emit=lambda name, payload: events.append((name, payload)),
        review_checkpoint_service=lambda **kw: ReviewCheckpointService(store=store, **kw))
    partial = ReviewAgent()._run_batched(task, context, runtime, UsageRecord(), tools, limit=6000)
    assert not partial.payload["semantic_reviewed"] and not partial.proposed_changes
    assert "已核准 0/1" in partial.summary
    assert [row["block_id"] for row in repairs[0]["windows"]] == ["blk-second"]
    assert [row["index"] for row in repairs[0]["issues"]] == [1]
    failed, = [payload for name, payload in events if name == "review_batch_failed"]
    assert failed["llm_calls"] == 2 and failed["tool_calls"] == 0
    assert failed["elapsed_seconds"] >= 0 and "quoted_text" in failed["reason"]

    result = ReviewAgent()._run_batched(task, context, runtime, UsageRecord(), tools, limit=6000)
    assert result.payload["semantic_reviewed"] and result.payload["review_coverage"]["status"] == "complete"
    assert result.payload["reported_category_scores"] == scores
    assert {row["quoted_text"] for row in result.payload["issues"]} == {first_text, second_text}
    assert all("ISS-002" not in note for note in result.unresolved)
    assert repairs[1]["windows"] == [] and list(repairs[1]["passages"]) == ["blk-second"]
    assert calls == [("content", ["read_source"]), ("global", ["search_local_kb", "read_source"])]
    assert [payload["resuming_draft"] for name, payload in events if name == "review_batch_started"] == [
        False, True, False]


@pytest.mark.parametrize("retry_times_out", [True, False])
def test_timeout_splits_required_outputs_and_does_not_repeat_same_request(tmp_path, monkeypatch, retry_times_out):
    from src.utils.network_budget import ModelCallTimeout

    text = "覆盖时段限制数据传输。"
    context = ContextPack(objects={"manuscript": [{"manuscript_id": "paper",
        "sections": [{"heading": "结果", "blocks": [{"block_id": "blk", "text": text}]}]}]})
    store = ResearchStore("project", str(tmp_path / "timeouts.db"))
    scores = dict.fromkeys(["science", "fidelity", "citation", "readability", "completeness"], 92)
    task = AgentTask(agent="review", objective="独立审阅")
    prompts = []

    def examine(*args, **kwargs):
        prompt = args[4][-1].content
        prompts.append(prompt)
        if len(prompts) == 1 or retry_times_out:
            raise ModelCallTimeout("deadline")
        return json.dumps({"category_scores": scores, "issues": [], "consistency_digest": []}), []

    agent = ReviewAgent()
    monkeypatch.setattr(agent, "tool_loop", examine)
    repairs = []

    def patch_anchors(messages):
        request = json.loads(messages[0].content.split("\n", 1)[1])
        repairs.append(request)
        # Leaving the digest unfilled must still block review after successful
        # findings-only output. A later resume supplies the one missing passage.
        rows = [] if len(repairs) == 1 else [{**row, "quoted_text": row["text"], "statement": "受覆盖时段限制。"}
                                              for row in request["windows"]]
        return SimpleNamespace(content=json.dumps({"consistency_digest": rows}))

    runtime = SimpleNamespace(llm_available=lambda *_: True, emit=lambda *_: None,
        llm=lambda *a, **kw: SimpleNamespace(invoke=patch_anchors),
        review_checkpoint_service=lambda **kw: ReviewCheckpointService(store=store, **kw))
    def run():
        return agent._run_batched(task, context, runtime, UsageRecord(), [], limit=6000)

    initial = run()
    assert initial.payload["pending_resume"] and initial.payload["score"] is None
    retry = run()
    assert text in prompts[0] and text in prompts[1]
    assert prompts[0] != prompts[1] and "上次调用超时" in prompts[1]
    assert not retry.payload["semantic_reviewed"] and retry.payload["score"] is None
    assert retry.proposed_changes == [] and retry.payload["review_coverage"]["completed"] == 0
    if retry_times_out:
        assert retry.payload["recovery_blocked"] and not retry.payload["pending_resume"] and not repairs
    else:
        assert len(repairs) == 1 and retry.payload["pending_resume"]
        completed = run()
        assert len(repairs) == 2 and len(prompts) == 3  # global pass only after both components passed
        assert completed.payload["semantic_reviewed"] and completed.payload["accepted"]


def test_repaired_digest_does_not_freeze_an_unexplained_issue_reference(tmp_path, monkeypatch):
    text = "存在适用边界。"
    context = ContextPack(objects={"manuscript": [{"manuscript_id": "paper",
        "sections": [{"blocks": [{"block_id": "blk", "text": text}]}]}]})
    store = ResearchStore("project", str(tmp_path / "orphan.db"))
    task = AgentTask(agent="review", objective="审阅")
    scores = dict.fromkeys(["science", "fidelity", "citation", "readability", "completeness"], 90)
    calls = []

    def review(*args, **kwargs):
        calls.append(args[4][-1].content)
        return json.dumps({"issues": [], "category_scores": scores,
            "unresolved": ["ISS-999"] if len(calls) == 1 else [],
            "consistency_digest": [] if len(calls) == 1 else [{"window": 1, "passage": 1, "statement": "有边界"}]}), []

    def fill(messages):
        window, = json.loads(messages[0].content.split("\n", 1)[1])["windows"]
        return SimpleNamespace(content=json.dumps({"consistency_digest": [
            {**window, "quoted_text": text, "statement": "有边界"}]}))

    runtime = SimpleNamespace(llm_available=lambda *_: True, emit=lambda *_: None,
        llm=lambda *a, **kw: SimpleNamespace(invoke=fill),
        review_checkpoint_service=lambda **kw: ReviewCheckpointService(store=store, **kw))
    agent = ReviewAgent()
    monkeypatch.setattr(agent, "tool_loop", review)
    failed = agent._run_batched(task, context, runtime, UsageRecord(), [], limit=6000)
    assert not failed.payload["semantic_reviewed"] and not failed.proposed_changes
    assert any("ISS-999" in note and note != "ISS-999" for note in failed.unresolved)
    done = agent._run_batched(task, context, runtime, UsageRecord(), [], limit=6000)
    assert len(calls) == 3 and done.payload["semantic_reviewed"]


def test_same_local_number_on_two_pages_preserves_distinct_findings_in_one_block():
    from src.agents.review import _issue_from, _merge_issues
    raw = {"issue_id": "ISS-001", "severity": "major", "category": "science", "block_id": "blk"}
    one = _issue_from({**raw, "summary": "适用范围过宽", "quoted_text": "全部船舶"})
    two = _issue_from({**raw, "summary": "成本收益方向相反", "quoted_text": "成本增加"})
    assert len(_merge_issues([one, two, one], [])) == 2
