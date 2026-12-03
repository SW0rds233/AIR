import json
from types import SimpleNamespace

import pytest

from src.agents.evidence import EvidenceAgent, _support_targets
from src.agents.protocol import AgentTask, ContextPack, TaskBudget, UsageRecord
from src.agents.research_focus import evidence_task_call_limit
from src.research.schemas import Claim


def test_task_share_carries_unused_quota_forward_and_keeps_explicit_caps(monkeypatch):
    from src.utils.network_budget import NetworkBudget, NetworkState, task_network_budget
    monkeypatch.setattr("src.config.EVIDENCE_MODEL_LIMIT", 150)
    task = AgentTask(agent="evidence", objective="case comparison")
    assert evidence_task_call_limit(task) == 18
    task.hints["evidence_slots_remaining"] = 2
    with task_network_budget(NetworkBudget(role="evidence", state=NetworkState(evidence_model_attempts=90))):
        assert evidence_task_call_limit(task) == 30
        task.budget = TaskBudget(max_llm_calls=7)
        assert evidence_task_call_limit(task) == 7


def test_registered_case_retrieval_prefers_its_own_question_but_never_drops_registered_claims():
    q = {"subquestion_id": "case", "statement": "案例比较", "kind": "mechanism", "needs": ["地域条件"]}
    related = Claim(id="a", statement="案例迁移条件取决于渔区制度", question_ids=["case"])
    unrelated = Claim(id="c", statement="市场决策改变交易成本", question_ids=["market"])
    ctx = ContextPack(objects={"brief": [{"main_question": "渔业", "subquestions": [q]}],
                               "claim": [unrelated.model_dump(mode="json"),
                                         related.model_dump(mode="json")]})
    task = AgentTask(agent="evidence", objective="比较", subquestion="case")
    # 本任务问题下的命题优先, 其余命题仍留在目标里(排在后面), 否则材料永远不会被判读。
    assert [claim.id for claim in _support_targets(task, ctx)] == ["a", "c"]
    task.hints["claim_id"] = unrelated.id
    assert _support_targets(task, ctx) == [unrelated]


def test_definition_only_context_reports_why_nothing_was_judged():
    claim = Claim(id="d", statement="定义 A := x + y", statement_role="definition")
    ctx = ContextPack(objects={"claim": [claim.model_dump(mode="json")]})
    events = []
    runtime = SimpleNamespace(llm_available=lambda *args: True, emit=lambda kind, data: events.append((kind, data)))
    rows = [{"source_id": "s", "excerpt": "正文", "location": "p. 1"}]
    judged = EvidenceAgent().assess_sources(AgentTask(agent="evidence", objective="判读"),
                                            ctx, runtime, UsageRecord(), rows)
    assert len(judged) == 1 and "reviewer" not in judged[0]
    kinds = [kind for kind, _ in events]
    assert "evidence_assessed" in kinds and "evidence_targets_empty" in kinds
    assessed = next(data for kind, data in events if kind == "evidence_assessed")
    assert assessed["assessed"] == 0 and assessed["reason"] == "no_targets"


def test_only_the_same_claim_version_target_and_passage_reuses_a_judgement():
    claim = Claim(id="c", statement="覆盖改变市场信息到达率", mechanism_links=["覆盖改变信息到达率"])
    passage = {"source_id": "s", "excerpt": "Connectivity increased the arrival rate of market reports.",
               "location": "p. 10", "content_level": "fulltext"}
    old = {**passage, "reviewer": "llm", "claim_id": claim.id, "claim_version": 1,
           "support": "partially_supports", "support_scope": "mechanism_link", "support_evidence": passage["excerpt"],
           "supported_link": claim.mechanism_links[0], "condition_notes": ["该地区样本"]}
    ctx = ContextPack(objects={"claim": [claim.model_dump(mode="json")], "evidence": [old]})
    task = AgentTask(agent="evidence", objective="判读")
    calls = []
    def invoke(messages):
        calls.append(messages)
        return SimpleNamespace(content=json.dumps({"relation": "insufficient"}))
    runtime = SimpleNamespace(llm_available=lambda *args: True, emit=lambda *args: None,
                              llm=lambda *args, **kwargs: SimpleNamespace(invoke=invoke))
    def assess(row):
        return EvidenceAgent().assess_sources(task, ctx, runtime, UsageRecord(), [row])[0]
    cached = assess(passage)
    assert not calls and cached["support_scope"] == "mechanism_link" and cached["evidence_grade"] == "unsupported"
    assert assess({**passage, "location": "p. 11"})["support"] == "insufficient"
    ctx.objects["claim"][0]["version"] = 2
    assert assess(passage)["support"] == "insufficient"
    ctx.objects["claim"][0]["version"] = 1
    task.hints["target_statement"] = "另一个前提"
    assert assess(passage)["support"] == "insufficient" and len(calls) == 3


@pytest.mark.parametrize("run_limit,task_allowance", [(1, 0), (4, 1)])
def test_exhausted_network_budget_keeps_exact_judgement_and_leaves_new_passage_unjudged(
        monkeypatch, run_limit, task_allowance):
    from src.agents.runtime import AgentRuntime
    from src.utils.network_budget import NetworkBudget, model_call, task_network_budget

    monkeypatch.setattr("src.config.EVIDENCE_MODEL_LIMIT", run_limit)
    resolutions = []
    runtime = AgentRuntime(llm_factory=lambda stage: resolutions.append(stage) or object())
    network = NetworkBudget(role="evidence", evidence_task_allowance=task_allowance)
    claim = Claim(id="c", statement="终端费用影响采纳", evidence_requirements=["终端采购费用"])
    passage = {"source_id": "s", "excerpt": "Each terminal cost 960 USD.", "location": "Table 1",
               "content_level": "fulltext"}
    verdict = {**passage, "reviewer": "llm", "claim_id": claim.id, "claim_version": claim.version,
               "assessment_target": "终端采购费用", "support": "partially_supports",
               "support_scope": "parameter_assumption", "supported_target": "终端采购费用",
               "support_evidence": passage["excerpt"], "condition_notes": ["该样本船型"]}
    task = AgentTask(agent="evidence", objective="判读", hints={"target_statement": "终端采购费用"})
    context = ContextPack(objects={"claim": [claim.model_dump(mode="json")], "evidence": [verdict]})
    with task_network_budget(network):
        assert model_call(lambda: "ok", timeout=2, phase="llm") == "ok"
        assert not runtime.llm_available("evidence")
        new, cached = EvidenceAgent().assess_sources(task, context, runtime, UsageRecord(),
            [{**passage, "location": "Table 2"}, passage])
    assert not new.get("reviewer") and not new.get("support_evidence")
    assert cached["support_scope"] == "parameter_assumption" and cached["support_evidence"] == passage["excerpt"]
    assert not resolutions and network.logical_model_calls == network.state.evidence_model_attempts == 1


@pytest.mark.parametrize("grade", ["unknown_grade", "expert_reviewed"])
def test_reasoner_cannot_assign_an_evidence_grade(monkeypatch, grade):
    from src.agents.reasoning import ReasoningAgent
    candidate = {"statement": "在给定费率条件下成本变化", "claim_type": "scenario", "evidence_grade": grade}
    reasoner = ReasoningAgent()
    monkeypatch.setattr(reasoner, "tool_loop", lambda *a, **k: (json.dumps({"claims": [candidate]}), []))
    result = reasoner._run(AgentTask(agent="reasoning", objective="条件命题"), ContextPack(request="渔船采纳成本"),
                           SimpleNamespace(llm_available=lambda *a: True, emit=lambda *a: None), UsageRecord(), [])
    proposal, = [p for p in result.proposed_changes if p.kind == "claim"]
    assert proposal.payload["evidence_grade"] == "unsupported"


def test_consecutive_429s_back_off_one_host_until_a_success(monkeypatch):
    from src.utils import http_client
    now = [1000.0]
    monkeypatch.setattr(http_client.time, "monotonic", lambda: now[0])
    breaker = http_client.CircuitBreaker()
    for wait in (60, 120, 240, 480, 900, 900):
        assert breaker.allow("limited")
        assert breaker.rate_limited("limited", 60) == wait
        assert not breaker.allow("limited") and breaker.allow("healthy")
        now[0] += wait
    assert breaker.rate_limited("limited", 1800) == 1800
    breaker.success("limited")
    assert breaker.rate_limited("limited", 3) == 3


def test_failed_model_call_consumes_only_its_own_task_share():
    from src.utils.network_budget import NetworkBudget, ModelBudgetExceeded, model_call, task_network_budget
    budget = NetworkBudget(role="evidence", evidence_task_allowance=1)
    def invalid_result():
        raise ValueError("bad model")
    with task_network_budget(budget):
        with pytest.raises(ValueError):
            model_call(invalid_result, timeout=2, phase="llm")
        with pytest.raises(ModelBudgetExceeded):
            model_call(lambda: "over quota", timeout=2, phase="llm")
    assert budget.state.evidence_model_attempts == 1 and not budget.deferred


def test_model_comparison_reopens_only_on_current_whole_claim_evidence():
    from src.agents.evidence import _model_reassessment_needs
    from src.agents.modeling import _modelling_subject
    claim = Claim(id="c", statement="服务降低成本", question_ids=["q"], claim_type="causal")
    quote = "The service reduced fuel costs for the surveyed boats."
    row = {"id": "s", "source_id": "s", "claim_id": "c", "claim_version": 1, "reviewer": "llm",
           "location": "Table 2", "excerpt": quote, "support_evidence": quote,
           "support": "supports", "relation": "supports"}
    other = Claim(id="other", statement="另一待检命题", claim_type="scenario")
    ctx = ContextPack(objects={"claim": [other.model_dump(mode="json"), claim.model_dump(mode="json")],
                               "model": [{"id": "m", "question_ids": ["q"]}], "evidence": [row]})
    need, = _model_reassessment_needs(ctx, [row])
    assert need.hints["claim_id"] == "c" and need.hints["claim_version"] == 1
    assert _modelling_subject(ctx, AgentTask(agent="modeling", objective="比较"))[0].id == "c"
    assert not _model_reassessment_needs(ctx, [{**row, "claim_version": 2}])
    assert not _model_reassessment_needs(ctx, [{**row, "support_scope": "parameter_assumption"}])
    assert not _model_reassessment_needs(ctx, [{**row, "support_evidence": "not in passage"}])


def test_adding_unrelated_documents_does_not_reopen_the_same_external_search():
    from src.research.evidence_targets import target_coverage
    claim = Claim(id="c", statement="信息时效改变销售成本", mechanism_links=["信息时效改变成本"])
    task = AgentTask(agent="evidence", source_policy="both", objective="判读现有资料")
    coverage = target_coverage(claim, [])
    source = {"id": "a", "excerpt": "source A"}
    old, = EvidenceAgent()._target_followups(task, claim, [source], coverage)
    new, = EvidenceAgent()._target_followups(task, claim, [source, {"id": "b", "excerpt": "unrelated"}], coverage)
    assert old.hints["source_material_fingerprint"] != new.hints["source_material_fingerprint"]
    assert old.hints["trigger_id"] == new.hints["trigger_id"]
