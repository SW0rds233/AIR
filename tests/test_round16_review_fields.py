from src.publication.review_batches import ReviewBatch, ReviewCheckpointService, digest_errors, normalize_batch_digests
from src.publication.review_repair import apply_repair, is_page_issue_label, repair_inputs
from src.research.store import ResearchStore


def test_independently_anchored_subclaims_survive_without_a_model_reread():
    segments = [{"block_id": f"b{i}", "segment_id": f"s{i}", "text": f"这是第{i}个正文窗口。"} for i in range(9)]
    segments[1]["text"] = "速率须超过阈值。研究仅适用于近海。采用成本仍未知。"
    page = ReviewBatch("content", segments=segments)
    rows = [{"window": i, "passage": 1, "statement": "原文给出了观测范围。"} for i in range(1, 10)]
    rows.extend([{"window": 2, "passage": 2, "statement": "外推限于近海。"},
                 {"window": 2, "passage": 3, "statement": "成本未验证。"}])
    raw = normalize_batch_digests(page, {"issues": [], "consistency_digest": rows})
    prepared = repair_inputs(page, raw, {}, {})
    assert prepared[1]["windows"] == []
    normalized = apply_repair(raw, {}, prepared)
    assert not digest_errors(page, normalized)
    summary = next(row for row in normalized["consistency_digest"] if row["segment_id"] == "s1")
    assert summary["quoted_text"] == segments[1]["text"]
    assert all(text in summary["statement"] for text in ("观测范围", "外推限于近海", "成本未验证"))


def test_quotation_marks_are_bound_to_original_but_changed_numbers_and_ambiguous_matches_are_not():
    text = "观测单价为11.4元。由“效率最优”转向“冗余优先”。"
    segment = {"block_id": "b", "segment_id": "s", "text": text}
    page = ReviewBatch("content", segments=[segment])
    raw = {"consistency_digest": [{"segment_id": "s", "block_id": "b", "statement": "物流目标发生变化。",
                                   "quoted_text": text.replace("“", '"').replace("”", '"')}]}
    normalized = normalize_batch_digests(page, raw)
    assert normalized["consistency_digest"][0]["quoted_text"] == text and not digest_errors(page, normalized)
    raw["consistency_digest"][0]["quoted_text"] = raw["consistency_digest"][0]["quoted_text"].replace("11.4", "14.1")
    assert digest_errors(page, raw)
    segment["text"] = '由“效率”转向“韧性”。由“效率”转向“韧性”。'
    raw["consistency_digest"][0]["quoted_text"] = '由"效率"转向"韧性"'
    assert digest_errors(page, raw)


def test_field_repair_can_select_a_passage_without_retyping_text_or_ids():
    page = ReviewBatch("content", segments=[{"segment_id": "s", "block_id": "b", "text": "近海可观测。远海尚不可外推。"}])
    response = {"consistency_digest": [], "issues": []}
    prepared = repair_inputs(page, response, {}, {})
    answer = {"consistency_digest": [{"window": 1, "passage": 2, "statement": "远海仍需验证。"}]}
    restored = apply_repair(response, answer, prepared)
    assert not digest_errors(page, restored)
    assert restored["consistency_digest"][0]["quoted_text"] == "远海尚不可外推。"
    answer["consistency_digest"][0]["passage"] = 3
    assert digest_errors(page, apply_repair(response, answer, prepared))


def test_changing_error_wording_without_field_progress_does_not_restart_retry_limit(tmp_path):
    page = ReviewBatch("content")
    with ResearchStore("p", tmp_path/"r.sqlite") as store:
        svc = ReviewCheckpointService(store=store, run_id="r", problem_id="p")
        store.put("review_page_failure", svc._id("s", page), {"epoch":0, "count":2,
                  "fingerprint":"old", "reasons":["一致性摘要重复覆盖同一正文窗口"]})
        assert not svc.failure("s", page, 0)
        assert svc.record_failure("s", page, 0, ["重复窗口"], ["s1", "s2"])["count"] == 1
        assert svc.record_failure("s", page, 0, ["未核准的窗口 s2"], ["s2"])["count"] == 1
        assert svc.record_failure("s", page, 0, ["未覆盖全部正文窗口"], ["s2"])["count"] == 2
        assert not svc.failure("s", page, 1)
    assert is_page_issue_label("issue-citation-001")
    assert not is_page_issue_label("仍须独立核对 issue-citation-001")


def test_disputed_nonuse_needs_a_reviewers_disposition_and_a_real_citation():
    from src.agents.review import _review_grounding_conflicts, _review_source_conflicts
    from src.agents.protocol import ContextPack
    from src.publication.review_repair import citation_disputes
    from src.publication.schemas import Manuscript

    body = "该来源仅描述沿岸泊位的联网情况。"
    source = {"id":"src-1", "source_id":"src-1", "title":"沿岸联网", "version":1, "excerpt":"沿岸泊位联网。"}
    ms = Manuscript(sections=[{"heading":"资料", "blocks":[{"block_id":"blk-a", "text":body,
        "refs":[{"id":"src-1","version":1}], "ref_kinds":["source"]}]}])
    ctx = ContextPack(objects={"manuscript":[ms.model_dump(mode="json")], "evidence":[source]})
    disputed = {"issue_id":"CIT-1", "category":"citation", "severity":"major", "block_id":"blk-a",
                "quoted_text":body, "summary":"来源 src-1 未被正文引用。", "affected_ids":["src-1", "blk-a"]}
    draft = {"issues":[disputed], "category_scores":{"citation":65}, "unresolved":["CIT-1"]}
    locations = {}
    conflicts = _review_source_conflicts(draft, ctx, unused_citations=locations)
    assert conflicts
    facts = citation_disputes(draft, locations, {"blk-a":body})
    assert len(facts) == 1
    page = ReviewBatch("material", segments=[{"block_id":"blk-a","text":body}])
    prepared = repair_inputs(page, draft, {"blk-a":body}, _review_grounding_conflicts(draft, ctx), facts)
    action = {"index":0,"decision":"withdraw_unused","reason":"该资料在资料段的结构化来源中被明确引用。",
              "cited_at":{"src-1":"blk-wrong"}}
    assert apply_repair(draft, {"citation_decisions":[action]}, prepared)["issues"] == [disputed]
    action["cited_at"] = {"src-1":"blk-a"}
    fixed = apply_repair(draft, {"citation_decisions":[action]}, prepared)
    assert fixed["issues"] == [] and fixed["unresolved"] == [] and fixed["category_scores"] == draft["category_scores"]
    assert fixed["unresolved_decisions"][0]["original"] == disputed
    for row in ({"source_id": "src-1", "block_id": "blk-a"}, {"source_id": "src-1", "block_ids": ["blk-a"]}):
        action["cited_at"] = [row]
        assert apply_repair(draft, {"citation_decisions": [action]}, prepared) == fixed
    for places in ([{"source_id": "src-1", "block_ids": ["blk-a", "unknown"]}],
                   [{"source_id": "src-1", "block_id": "blk-a"}] * 2):
        action["cited_at"] = places
        assert apply_repair(draft, {"citation_decisions": [action]}, prepared)["issues"] == [disputed]


def test_grounded_citation_dispute_finishes_material_page_and_prevents_acceptance(tmp_path, monkeypatch):
    import json
    from types import SimpleNamespace
    from src.agents import review
    from src.agents.protocol import AgentTask, ContextPack, UsageRecord

    text = "已有来源记录了沿岸泊位通信状态。"
    page = ReviewBatch("material", segments=[{"block_id": "blk-cited", "text": text, "segment_id": "s1",
                                             "offset": 0}], material_ids=["doc-cited"])
    ctx = ContextPack(objects={"manuscript": [{"sections": [{"blocks": [{"block_id": "blk-cited", "text": text,
        "ref_kinds": ["source"], "refs": [{"id": "doc-cited"}]}]}]}]})
    original = {"category": "citation", "severity": "major", "summary": "来源 doc-cited 在正文未引用。",
                "block_id": "blk-cited", "affected_ids": ["doc-cited"], "quoted_text": text, "issue_id": "CIT-1"}
    calls = []
    scores = dict.fromkeys(("science", "fidelity", "citation", "readability", "completeness"), 85)
    content = ReviewBatch("content", segments=page.segments)
    monkeypatch.setattr(review, "_content_review_pages", lambda *args, **opts: [(content, "正文"), (page, "首次完整核读资料")])
    def read(*args, **kwargs):
        prompt = args[4][-1].content
        calls.append(prompt)
        issues = [original, {"issue_id": "ISS-003", "category": "readability", "severity": "minor",
                  "summary": "需交代沿岸观测的日期", "block_id": "blk-cited", "quoted_text": "沿岸泊位通信状态"}] if prompt == "首次完整核读资料" else []
        return json.dumps({"issues": issues, "category_scores": scores,
                           "consistency_digest": [{"window": 1, "passage": 1, "statement": "只观测沿岸。"}] if prompt == "正文" else [],
                           "unresolved": ["CIT-1"] if issues else []}), []

    task = AgentTask(agent="review", objective="审阅")
    agent = review.ReviewAgent()
    monkeypatch.setattr(agent, "tool_loop", read)
    with ResearchStore("p", tmp_path/"review.sqlite") as store:
        runtime = SimpleNamespace(llm_available=lambda *_: True, emit=lambda *_: None,
            llm=lambda *a, **kw: SimpleNamespace(invoke=lambda *_: SimpleNamespace(content='{}')),
            review_checkpoint_service=lambda **kw: ReviewCheckpointService(store=store, **kw))
        done = agent._run_batched(task, ctx, runtime, UsageRecord(), [], limit=6000)
        assert done.payload["semantic_reviewed"] and not done.payload["accepted"]
        issue = next(issue for issue in done.issues if issue.category == "citation")
        assert any(item.summary == "需交代沿岸观测的日期" for item in done.issues)
        assert issue.issue_id in done.payload["fatal_issue_ids"]
        assert issue.quoted_text == review._review_block_texts(ctx)["blk-cited"] and issue.suggested_owner == "evidence"
        decision = next(item for item in done.payload["unresolved_decisions"] if item["decision"] == "needs_verification")
        assert decision["original"]["summary"] == original["summary"]
        assert decision["cited_by_blocks"] == {"doc-cited": ["blk-cited"]}
        assert calls.count("首次完整核读资料") == 1
