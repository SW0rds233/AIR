import json
from types import SimpleNamespace

from src.agents.modeling import ModelingAgent, _checked_premises, validate_model_payload
from src.agents.protocol import AgentTask, ContextPack, UsageRecord
from src.agents.writing import _section_material, _section_overview, build_packet_from_context
from src.research.modeling import framework_decisions


QUESTION = {"subquestion_id": "q", "kind": "model_construction", "statement": "构建采用门槛模型"}
CLAIM = {"id": "c", "version": 3, "statement": "设备接入提高企业收益", "question_ids": ["background"],
         "mechanism_links": ["接入 → 延迟降低"]}
SOURCE = {"id": "a", "source_id": "doc", "claim_id": "c", "claim_version": 3, "reviewer": "llm",
          "support": "partially_supports", "support_scope": "mechanism_link", "scope_relation": "supports",
          "supported_link": "接入 → 延迟降低", "support_evidence": "Access reduced latency.",
          "excerpt": "Access reduced latency.", "location": "p. 6", "content_level": "fulltext"}
MODEL = {"name": "门槛", "mechanism": "可用率超过阈值时考虑采用", "formal_encoding": "A=1[p>0.9]",
         "variables": [{"symbol": "p", "meaning": "可用率", "domain": "[0,1]", "unit": "比例"}],
         "assumptions": [{"origin": "proposed", "statement": "假设阈值为0.9，待观测"}],
         "applicability": "同一市场同一时期", "why_chosen": "区分设备可用与企业采用",
         "rejected": [{"name": "线性外推", "reason": "不含最低服务要求"}], "open_conditions": ["实测阈值"]}


def test_partial_premise_is_bound_to_the_checked_target_not_the_whole_document():
    premises = _checked_premises([SOURCE], [CLAIM])
    assert premises["doc"] == ["接入 → 延迟降低"]
    for change in ({"scope_relation": "partially_supports"}, {"claim_version": 2},
                   {"supported_link": "无关目标"}, {"stale": True}):
        assert not _checked_premises([{**SOURCE, **change}], [CLAIM])
    assumption = {"origin": "external", "statement": CLAIM["statement"], "source_ids": ["doc"]}
    model = {**MODEL, "assumptions": [assumption]}
    assert any("缺少支持关系" in s for s in validate_model_payload(model, premises=premises))
    assumption["statement"] = SOURCE["supported_link"]
    assert not validate_model_payload(model, premises=premises)
    assumption["source_ids"].append("background")
    assert any("缺少支持关系" in s for s in validate_model_payload(model, premises=premises))


def _construction(*responses):
    task = AgentTask(agent="modeling", objective=QUESTION["statement"], subquestion="q", source_policy="both")
    ctx = ContextPack(request="采用条件", objects={"brief": [{"subquestions": [QUESTION], "objects": ["企业"]}],
        "claim": [CLAIM], "evidence": [SOURCE, {**SOURCE, "claim_version": 2}, {**SOURCE, "stale": True}]})
    replies = iter(responses)
    calls = []

    def invoke(messages):
        calls.append(messages[-1].content)
        return SimpleNamespace(content=next(replies))

    runtime = SimpleNamespace(llm_available=lambda *_: True, emit=lambda *_: None,
                              llm=lambda *_a, **_kw: SimpleNamespace(invoke=invoke))
    result = ModelingAgent()._run(task, ctx, runtime, UsageRecord(), [])
    return result, calls, ctx


def test_mismatched_claim_is_not_a_model_target_and_writer_sees_the_actual_comparison():
    wrong = {**MODEL, "claim_id": "c", "assumptions": [
        {"origin": "external", "statement": CLAIM["statement"], "source_ids": ["doc"]}]}
    result, calls, ctx = _construction(json.dumps({"models": [wrong]}),
        json.dumps({"repairs": [{"index": 0, "model": MODEL}]}))
    assert len(calls) == 2 and "缺少支持关系" in calls[1]
    model = result.proposed_changes[0].payload
    assert not model["claim_id"] and not model["selected"]
    assert result.payload["conditional_frameworks"] == {"q": model["id"]}
    ctx.objects["model"] = [model]
    packet = build_packet_from_context(AgentTask(agent="writing", objective="起草"), ctx)
    assert len(packet.sources) == 1 and packet.sources[0]["claim_version"] == 3
    material = _section_material(packet, "method", [])
    assert '"conditional_for": ["q"]' in material and "不含最低服务要求" in material
    choices, pending = framework_decisions([{**model, "assumptions": wrong["assumptions"]}], packet.research_questions)
    assert not choices and "外部事实" in pending["q"]


def test_malformed_construction_retries_once_without_registering_a_placeholder():
    result, calls, _ = _construction("bad JSON", "bad JSON")
    assert len(calls) == 2 and not result.proposed_changes


def test_unrelated_claim_cannot_supply_a_conditional_framework():
    result, _, _ = _construction(json.dumps({"models": [{**MODEL, "claim_id": "c"}]}))
    model = result.proposed_changes[0].payload
    assert not model["claim_id"] and model["validation_problems"]
    assert not result.payload["conditional_frameworks"] and "q" in result.payload["pending_frameworks"]


def test_later_sections_receive_the_actual_comparison_and_focus_evidence():
    data = {"header": ["业务", "必要条件"], "rows": [["甲", "容量约束"], ["乙", "时效约束"]]}
    overview = _section_overview({"heading": "方法", "blocks": [{"role": "table", "data": data}]})
    assert "乙 | 时效约束" in overview["tables"][0]["comparisons"]
    _, _, ctx = _construction(json.dumps({"models": [MODEL]}))
    packet = build_packet_from_context(AgentTask(agent="writing", objective="起草"), ctx)
    rows = [{"source_id": f"other-{i}"} for i in range(12)] + [SOURCE]
    prompt = _section_material(packet, "result", rows, question_ids=["background"])
    material, _ = json.JSONDecoder().raw_decode(prompt.split("来源: ", 1)[1])
    assert material[0]["ref_id"] == "doc" and material[0]["relation"] == "partially_supports"
