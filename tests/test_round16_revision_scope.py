from types import SimpleNamespace

from src.agents.protocol import AgentTask, ReviewIssueRef, UsageRecord
from src.agents.writing import WritingAgent
from src.graph.research_graph import _review_before_delivery
from src.publication.schemas import Block, Manuscript, Section, WritingPacket


def test_incomplete_review_with_certified_findings_keeps_the_same_draft():
    verdict = {"semantic_reviewed": False, "checkpoint_repair_stalled": True,
               "partial_finding_ids": ["issue-1"], "decision": "unreviewed",
               "score": None, "threshold": 80,
               "review_coverage": {"status": "incomplete", "completed": 18, "total": 19}}
    issue = ReviewIssueRef(issue_id="issue-1", category="readability", severity="major",
                           summary="段落结构不清", suggested_owner="writing")
    result = SimpleNamespace(agent="review", payload=verdict, issues=[issue])
    state = SimpleNamespace(results={"review": result}, plan=SimpleNamespace(tasks=[]),
                            review_revisions=0, rounds=15)
    task, reason = _review_before_delivery(state, ["review"], 1, 30)
    assert task is None and "18/19" in reason


def test_writer_receives_only_the_issues_applicable_to_each_batch(monkeypatch):
    blocks = [Block(block_id=f"blk-{i:02}", text=f"原稿第{i}段。") for i in range(13)]
    issues = [{"issue_id": f"issue-{i}", "category": "citation", "locator": block.block_id,
               "affected_refs": [{"id": block.block_id}], "summary": f"修订第{i}段的引证",
               "acceptance": [f"核查材料 {i}"]} for i, block in enumerate(blocks)]
    prior = Manuscript(sections=[Section(heading="结果", blocks=blocks)])
    packet = WritingPacket(prior_manuscript=prior.to_dict(), review_issues=issues)
    task = AgentTask(agent="writing", objective="按独立审阅修订",
                     hints={"review_cycle": True, "review_issue_ids": [i["issue_id"] for i in issues]},
                     acceptance_criteria=[*(i["summary"] + ": " + i["acceptance"][0] for i in issues),
                                          "保持单位一致"])
    captured = []
    agent = WritingAgent()

    def patch(task, runtime, usage, packet, *, target_ids, check_abstract):
        captured.append((target_ids, packet.review_issues, task.acceptance_criteria))
        draft = Manuscript.model_validate(packet.prior_manuscript)
        draft.revision_log.append({"changed_blocks": target_ids})
        return draft, ""

    monkeypatch.setattr(agent, "_patch_batch_with_llm", patch)
    draft, _ = agent._patch_body_with_llm(task, None, UsageRecord(), packet)
    assert draft and len(captured) == 2
    for ids, subset, criteria in captured:
        assert {issue["locator"] for issue in subset} == set(ids)
        assert set(criteria) == {"保持单位一致"} | {c for issue in subset for c in issue["acceptance"]}
