from src.agents.protocol import AgentTask, ResearchNeed
from src.agents.supervisor import ResearchBrief, SupervisorAgent, TeamPlan


def test_missing_target_and_existing_material_get_time_before_another_broad_search():
    broad = ResearchNeed(kind="more_sources", owner="evidence", statement="再检索同主题资料")
    def need(claim, target=""):
        return ResearchNeed(kind="empirical_support", owner="evidence", statement=claim + target,
                            hints={"claim_id": claim, "claim_version": 1, "trigger_id": claim + target,
                                   **({"evidence_followup": True, "evidence_pass": 1, "target_statement": target}
                                      if target else {"assess_registered": True})})
    plan = TeamPlan()
    decision = SupervisorAgent().decide(brief=ResearchBrief(main_question="渔船通信"),
                                        plan=plan, open_needs=[broad, need("A", "费用"), need("A", "时延"), need("B")])
    assert [task.objective for task in decision.tasks] == ["A费用", "B"]


def test_reasoner_receives_the_actual_judged_passage_and_its_boundary(monkeypatch):
    import json
    from types import SimpleNamespace
    from src.agents.reasoning import ReasoningAgent
    from src.agents.protocol import ContextPack, UsageRecord

    excerpt = "港内船舶可用无线网络传输日志。"
    row = {"source_id": "d", "title": "海上网络个案", "locator": "p.5",
           "excerpt": excerpt, "reviewer": "llm", "claim_id": "c", "claim_version": 1,
           "support_evidence": excerpt, "relation": "partially_supports", "support_scope": "mechanism_link",
           "scope_relation": "supports", "supported_link": "船岸传输", "condition_notes": ["仅港内，远海待核验"]}
    context = ContextPack(objects={"evidence": [row], "claim": [{"id": "c", "version": 1}]})
    prompt = []
    def capture(task, runtime, tools, usage, messages, **kwargs):
        prompt.append(messages[-1].content)
        return json.dumps({"claims": [], "limitations": ["需验证"]}), []
    agent = ReasoningAgent()
    monkeypatch.setattr(agent, "tool_loop", capture)
    agent._run(AgentTask(agent="reasoning", objective="核对机制", hints={"repair_claim": True, "claim_id": "c"}),
               context, SimpleNamespace(llm_available=lambda *args: True), UsageRecord(), [])
    assert all(value in prompt[0] for value in (excerpt, "船岸传输", "仅港内，远海待核验", "p.5"))
    assert '"scope_relation": "supports"' in prompt[0]


def test_target_followup_prioritizes_gaps_and_skips_directly_supported_targets():
    from src.agents.evidence import EvidenceAgent
    from src.research.evidence_targets import target_coverage
    from src.research.schemas import Claim

    claim = Claim(id="c", statement="通信条件与运作成本", mechanism_links=["传输", "采用", "成本"])
    base = {"claim_id": "c", "claim_version": 1, "reviewer": "llm", "support_scope": "mechanism_link",
            "relation": "partially_supports", "locator": "p2", "support_evidence": "样本观测"}
    rows = [{**base, "supported_link": "传输", "scope_relation": "supports"},
            {**base, "supported_link": "采用", "scope_relation": "partially_supports"}]
    task = AgentTask(agent="evidence", source_policy="both", objective="核对机制")
    agent = EvidenceAgent()
    coverage = target_coverage(claim, rows)
    needs = agent._target_followups(task, claim, rows, coverage)
    assert [need.hints["target_statement"] for need in needs] == ["成本", "采用"]
    followup = task.model_copy(update={"hints": needs[0].hints})
    assert not agent._target_followups(followup, claim, rows, coverage)
