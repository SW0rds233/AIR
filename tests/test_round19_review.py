import json
from types import SimpleNamespace

import pytest

from src.agents.protocol import AgentTask, ContextPack, UsageRecord
from src.agents.review import ReviewAgent, _normalize_review_anchors, _review_grounding_conflicts
from src.publication.review_batches import ReviewBatch, ReviewCheckpointService, digest_errors
from src.publication.review_repair import parse_review_output
from src.research.store import ResearchStore


def test_page_local_ids_allow_global_pass_without_approving_manuscript(tmp_path, monkeypatch):
    quote = "全海域均可获得服务。"
    context = ContextPack(objects={"manuscript": [{"manuscript_id": "paper", "sections": [
        {"blocks": [{"block_id": "blk", "text": quote}]}]}]})
    scores = dict.fromkeys(["science", "fidelity", "readability", "completeness", "citation"], 85)
    calls = []
    label = "R1-sci-definitional-as-finding"
    finding = {"issue_id": label, "category": "science", "severity": "major",
               "summary": "覆盖范围缺乏支持", "block_id": "blk", "quoted_text": quote}

    def read(task, runtime, tools, usage, messages, **kwargs):
        prompt = messages[-1].content
        kind = json.loads(prompt.split("# 本批范围 JSON\n")[1].split("\n#")[0])["kind"]
        calls.append(kind)
        if len(calls) == 1:
            return '{"issues": [', []
        if kind == "content":
            assert "上次回执" in prompt and "JSON" in prompt and "unresolved" in prompt
            return json.dumps({"issues": [finding], "category_scores": scores, "unresolved": [label],
                               "consistency_digest": [{"window": 1, "passage": 1, "statement": quote}]}), []
        return json.dumps({"issues": [], "category_scores": scores, "consistency_digest": None}), []

    with ResearchStore("p", tmp_path / "review.db") as store:
        agent = ReviewAgent()
        monkeypatch.setattr(agent, "tool_loop", read)
        task = AgentTask(agent="review", objective="独立审阅")
        runtime = SimpleNamespace(llm_available=lambda *_: True, emit=lambda *_: None,
            review_checkpoint_service=lambda **kw: ReviewCheckpointService(store=store, **kw))
        def run():
            return agent._run_batched(task, context, runtime, UsageRecord(), [], limit=6000)

        first = run()
        assert first.payload["score"] is None and first.payload["review_coverage"]["completed"] == 0
        result = run()
        assert calls == ["content", "content", "global"]
        assert result.payload["review_coverage"]["status"] == "complete"
        assert result.payload["semantic_reviewed"] and not result.payload["accepted"]
        assert any(issue.summary == finding["summary"] for issue in result.issues)
        assert any(change.payload.get("status") == "open" for change in result.proposed_changes)
        assert len(run().payload["review_coverage"]["reused_batch_ids"]) == 2
        assert len(calls) == 3


@pytest.mark.parametrize("empty", [None, "", {}])
def test_empty_digest_still_needs_all_content_windows(empty):
    page = ReviewBatch("content", segments=[{"block_id": "b", "segment_id": "s", "text": "适用范围。"}])
    text = json.dumps({"issues": [], "consistency_digest": empty})
    response, error = parse_review_output(text, batch=page)
    assert not error and response["consistency_digest"] == [] and digest_errors(page, response)
    for invalid in (False, "遗漏整段正文", {"statement": "不能丢弃"}):
        assert parse_review_output(json.dumps({"consistency_digest": invalid}), batch=page)[0] is None


def test_material_page_repairs_only_unique_literal_quotes_from_supplied_windows():
    quote = "只有试点船队报告了采用率。"
    blocks = [{"block_id": "a", "text": quote}, {"block_id": "b", "text": quote},
              {"block_id": "c", "text": "本节没有其他船队的数据。"}]
    ctx = ContextPack(objects={"manuscript": [{"sections": [{"blocks": blocks}]}]})
    issue = {"issue_id": "R4-CIT-03", "block_id": "typo", "quoted_text": quote, "category": "citation",
             "severity": "major", "summary": "引用范围须限定在试点船队"}
    def check(windows, **changes):
        return _normalize_review_anchors({"issues": [{**issue, **changes}]}, ctx,
                                         page=ReviewBatch("material", segments=windows))
    corrected = check(blocks[:1])
    assert corrected["issues"][0]["block_id"] == "a" and not _review_grounding_conflicts(corrected, ctx)
    for invalid in (check(blocks), check(blocks[2:]), check(blocks[:1], block_id="c"),
                    check(blocks[:1], quoted_text="所有船队均报告了采用率。")):
        assert _review_grounding_conflicts(invalid, ctx)


def test_mixed_notes_preserve_global_adjudication_and_explicit_blockers():
    quote = "观测数据仅来自近海。"
    page = ReviewBatch("global", digests=[{"block_id": "a", "quoted_text": quote}])
    ctx = ContextPack(objects={"manuscript": [{"sections": [{"blocks": [{"block_id": "a", "text": quote}]}]}]})
    issue = {"issue_id": "R3-read", "block_id": "a", "quoted_text": quote, "category": "readability",
             "severity": "minor", "summary": "请列明观测区域"}
    note = {"description": "D1 的口径与结论是否一致？"}
    scores = dict.fromkeys(["science", "fidelity", "readability", "completeness", "citation"], 90)
    response = {"issues": [issue], "unresolved": ["R3-read", note], "category_scores": scores,
                "review_blockers": ["尚未获得原始记录"]}
    capture = {}
    ReviewAgent()._run_single(AgentTask(agent="review", objective="审稿"), ctx,
        SimpleNamespace(llm_available=lambda *_: False), UsageRecord(), [], _batch=True, _page=page,
        _prepared_payload=response, _capture=capture)
    assert capture["unresolved"] == [note] and capture["review_blockers"] == response["review_blockers"]
