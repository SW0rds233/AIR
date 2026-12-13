import json
from types import SimpleNamespace

import pytest

from src.agents.protocol import AgentResult, AgentTask, ContextPack, UsageRecord
from src.agents.review import ReviewAgent, _issue_from, _merge_issues
from src.graph.research_graph import TeamRun
from src.publication.manuscript_state import manuscript_identity


@pytest.mark.parametrize("label", ["IS-001", "SCI-001", "ISS-2026-1203-001",
                                   "R1-sci-definitional-as-finding", "R4-CIT-01", "p2-cit-1",
                                   "iss-te-decomp", "fid-object-indeterminate"])
def test_grounded_page_finding_referenced_in_unresolved_is_still_an_open_finding(label):
    quote = "这一结果尚未通过独立样本验证。"
    ctx = ContextPack(objects={"manuscript": [{"sections": [{"blocks": [{"block_id": "blk", "text": quote}]}]}]})
    item = {"issue_id": label, "category": "science", "summary": "需说明外推的适用范围",
            "severity": "major", "block_id": "blk", "quoted_text": quote}
    data = {"issues": [item], "category_scores": dict.fromkeys(
        ["science", "fidelity", "readability", "completeness", "citation"], 83), "unresolved": [label]}
    agent = ReviewAgent()
    def examine(payload):
        captured = {}
        receipt = agent._run_single(AgentTask(agent="review", objective="审阅"), ctx,
            SimpleNamespace(llm_available=lambda *_: False), UsageRecord(), [], _batch=True,
            _prepared_payload=payload, _capture=captured)
        return receipt, captured["unresolved"]
    verdict, remaining = examine(data)
    assert remaining == [] and verdict.issues[0].severity.value == "major"
    assert verdict.payload["semantic_reviewed"] and not verdict.payload["accepted"]
    assert examine({**data, "issues": [item, item]})[1] == [label]
    assert examine({**data, "issues": [{**item, "quoted_text": "不存在的原句"}]})[1] == [label]
    assert examine({**data, "issues": [{**item, "block_id": "", "quoted_text": ""}]})[1] == [label]
    assert examine({**data, "unresolved": [label, label.swapcase(), f"仍待核实 {label}"]})[1] == [
        label.swapcase(), f"仍待核实 {label}"]
    assert examine({**data, "unresolved": ["缺少观测数据"]})[1] == ["缺少观测数据"]
    another = _issue_from({**item, "summary": "成本计算没有考虑设备安装"})
    assert len(_merge_issues([_issue_from(item), another], [])) == 2


def test_partial_findings_cannot_change_their_own_review_materials():
    team = TeamRun.__new__(TeamRun)
    paper = {"manuscript_id": "m", "sections": [{"blocks": [{"block_id": "b", "text": "正文"}]}]}
    rows = {"evidence": [{"id": f"source-{i}"} for i in range(70)], "manuscript": [paper]}
    team._cached_default_builder = None
    team.projection = SimpleNamespace(rows=lambda kind: rows.get(kind, []))
    team._source_set_rows, team.attachments, team.request, team.outcome = [], [], "研究", SimpleNamespace(brief=None)
    task = AgentTask(agent="review", objective="初审", task_id="review")
    build = team._default_context_builder()
    def evidence(job):
        return [r["id"] for r in build(job, {}).objects["evidence"]]
    original = evidence(task)
    rows["review_issue"] = [{"issue_id": "i", "status": "open", "dedupe_key": "i", "_task_id": "review",
        "review_scope": "partial", "reviewed_manuscript": manuscript_identity(paper),
        "affected_refs": [{"id": "source-69"}]}]
    assert evidence(task) == original
    assert evidence(AgentTask(agent="writing", objective="修订"))[0] == "source-69"
    rows["review_issue"][0]["history_before_partial"] = {"affected_refs": [{"id": "source-65"}]}
    assert evidence(task)[0] == "source-65"


def test_new_certified_pages_count_when_a_changed_plan_has_a_lower_completed_total():
    from src.agents.runtime import CancelToken
    from src.agents.supervisor import ResearchBrief, SupervisorAgent
    from src.graph.research_graph import TeamLoopState
    brief = ResearchBrief(project_id="p", problem_id="q")
    task = AgentTask(agent="review", objective="独立审阅")
    plan = SupervisorAgent().plan(brief)
    plan.add_task(task)
    state = TeamLoopState(brief=brief, plan=plan, rounds=3)
    team = TeamRun.__new__(TeamRun)
    team.cancel, team.max_rounds = CancelToken(), 20
    team.runtime = SimpleNamespace(run_budget=None, emit=lambda *args: None)
    team.save_state = lambda: True
    def recover(signature, count, hashes, repairs=()):
        result = AgentResult(task_id=task.task_id, agent="review", outcome="partial",
            payload={"review_coverage": {"signature": signature, "completed": count, "total": 29,
                "newly_verified_page_hashes": hashes, "advanced_draft_hashes": list(repairs)}})
        return team._recover_checkpoint_task(task, result, state)
    assert recover("first", 12, ["a"])
    assert recover("second", 9, ["b"])
    assert recover("third", 8, ["c"])
    assert recover("fourth", 8, ["b", "c"])
    assert recover("fifth", 8, [], ["paid-draft"])
    assert recover("sixth", 8, [], ["paid-draft"])
    assert not recover("seventh", 8, [], ["paid-draft"])


@pytest.mark.parametrize("ids,dimension", [(["doc-a", "doc-b"], "material_ids"), (["doc-a"], "segment_ids")])
def test_timed_out_material_review_reuses_completed_parts_and_preserves_context(tmp_path, monkeypatch, ids, dimension):
    # The injected timeout is keyed to the ordinal child request.
    monkeypatch.setattr("src.config.REVIEW_PARALLELISM", 1)
    from src.publication.review_batches import ReviewBatch, ReviewCheckpointService
    from src.research.store import ResearchStore
    from src.utils.network_budget import ModelCallTimeout

    segments = [{"segment_id": f"b{i}:0:11", "block_id": f"b{i}", "offset": 0,
                 "text": f"第{i}项约束须用样本复核。", "refs": [], "ref_kinds": []} for i in (1, 2)]
    batch = ReviewBatch("material", segments=segments, material_page=2, material_ids=ids)
    original = "材料共同上下文和真实引文"
    context = ContextPack(objects={"manuscript": [{"sections": [{"heading": "结果", "blocks": segments}]}]})
    monkeypatch.setattr("src.agents.review._content_review_pages", lambda *a, **kw: [
        (ReviewBatch("content", segments=segments), "正文核查"), (batch, original)])
    agent = ReviewAgent()
    prompts, events = [], []
    scores = dict.fromkeys(["science", "fidelity", "citation", "readability", "completeness"], 90)
    def review(*args, **kwargs):
        prompt = args[4][-1].content
        digests = []
        if original in prompt:
            prompts.append(prompt)
            if len(prompts) in (1, 3):
                raise ModelCallTimeout("材料调用超时")
        elif prompt == "正文核查":
            digests = [{**s, "quoted_text": s["text"], "statement": f"需独立检验{s['block_id']}对应的约束。"}
                       for s in segments]
        return json.dumps({"category_scores": scores, "issues": [], "unresolved": [], "consistency_digest": digests}), []
    monkeypatch.setattr(agent, "tool_loop", review)
    with ResearchStore("p", tmp_path / "review.sqlite") as store:
        runtime = SimpleNamespace(llm_available=lambda *_: True, emit=lambda kind, data: events.append((kind, data)),
            review_checkpoint_service=lambda **kw: ReviewCheckpointService(store=store, **kw))
        def run():
            return agent._run_batched(AgentTask(task_id="r", agent="review", objective="审阅"), context,
                                      runtime, UsageRecord(), [], limit=6000).payload
        first = run()
        second = run()
        assert first["score"] is None and second["score"] is None
        assert second["review_coverage"]["by_kind"]["material"] == {"completed": 1, "total": 2}
        last = run()
        assert last["review_coverage"]["by_kind"]["material"] == {"completed": 2, "total": 2}
        assert last["semantic_reviewed"] and last["review_coverage"]["status"] == "complete"
        assert any(key.startswith("material-") for key in last["review_coverage"]["reused_batch_ids"])
    assert prompts.count(original) == 1 and len(prompts) == 4
    assert all(original in prompt for prompt in prompts)
    focuses = [json.loads(prompt.split("# 本次核查范围\n")[1]) for prompt in prompts[1:3]]
    required = ids if dimension == "material_ids" else [s["segment_id"] for s in segments]
    assert [unit for focus in focuses for unit in focus[dimension]] == required
