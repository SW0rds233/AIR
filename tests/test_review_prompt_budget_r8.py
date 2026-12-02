"""Regression for round-eight review failing before its first model call."""
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from src.agents.protocol import AgentTask, ContextPack, UsageRecord
from src.agents.review import ReviewAgent


def _snapshot_context():
    project = Path(__file__).resolve().parents[1] / "outputs/research/proj-mx4rwv5fxczf"
    progress = next(project.glob("*/progress/manuscript.json"), None)
    if progress is None:
        pytest.skip("round-eight read-only fixture is not present")
    objects = {}
    for kind in ("manuscript", "brief", "claim", "model", "evidence", "verification", "obligation"):
        value = json.loads((progress.parent / f"{kind}.json").read_text(encoding="utf-8"))
        objects[kind] = value if isinstance(value, list) else [value]
    return ContextPack(objects=objects)


def _review_with_stub(monkeypatch, context):
    agent, prompts = ReviewAgent(), []

    def call(*args, **kwargs):
        prompt = args[4][-1].content
        prompts.append(prompt)
        assert len(prompt) <= 28000
        scope = json.loads(prompt.split("# 本批范围 JSON\n", 1)[1].split("\n#", 1)[0])
        return json.dumps({
            "issues": [],
            "category_scores": dict.fromkeys(
                ["science", "fidelity", "citation", "readability", "completeness"], 90),
            "consistency_digest": [
                {"segment_id": row["segment_id"], "block_id": row["block_id"],
                 "quoted_text": row["text"][:30], "statement": "按本批原文核对条件。"}
                for row in scope.get("segments", [])],
        }, ensure_ascii=False), []

    monkeypatch.setattr(agent, "tool_loop", call)
    runtime = SimpleNamespace(llm_available=lambda *_: True, emit=lambda *_: None)
    result = agent._run(AgentTask(agent="review", objective="审阅"), context, runtime, UsageRecord(), [])
    return result, prompts


def test_round_eight_closure_reaches_model_and_finishes_coverage(monkeypatch):
    result, prompts = _review_with_stub(monkeypatch, _snapshot_context())
    assert prompts, result.payload["review_coverage"]
    coverage = result.payload["review_coverage"]
    assert coverage["status"] == "complete", coverage
    assert coverage["completed"] == coverage["total"]
    assert result.payload["semantic_reviewed"]
