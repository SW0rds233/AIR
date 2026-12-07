import json
from types import SimpleNamespace

from src.agents.evidence import EvidenceAgent
from src.agents.protocol import AgentTask, ContextPack, UsageRecord
from src.research.schemas import Claim


def test_each_paid_claim_read_is_retained_and_links_after_candidate_previews():
    claims = [Claim(id="c1", statement="Connectivity improves reporting"),
              Claim(id="c2", statement="Low fees improve adoption")]
    rows = [{"source_id": "doc", "location": "p3", "excerpt": "Connectivity improves reporting. Low fees improve adoption.",
             "content_level": "fulltext"}]
    ctx = ContextPack(objects={"claim": [c.model_dump(mode="json") for c in claims]})
    def invoke(messages):
        claim = next(c for c in claims if c.statement in messages[-1].content.split("命题: ")[1].splitlines()[0])
        return SimpleNamespace(content=json.dumps({"relation": "supports", "reason": "direct",
                                                  "quote": claim.statement}))
    rt = SimpleNamespace(llm_available=lambda *_: True, llm=lambda *a, **k: SimpleNamespace(invoke=invoke),
                         emit=lambda *args: None)
    task = AgentTask(agent="evidence", objective="judge", budget={"max_llm_calls": 2})
    agent = EvidenceAgent()
    coverage = {}
    judged = agent.assess_sources(task, ctx, rt, UsageRecord(), rows, coverage=coverage)
    assert {(r["claim_id"], r["support"]) for r in judged} == {("c1", "supports"), ("c2", "supports")}
    assert coverage["reviewed"] == 1 and coverage["judgements"] == 2
    links = agent._evidence_links(task, [{}] * 12 + judged, ctx)
    assert {link.payload["claim_ref"]["id"] for link in links} == {"c1", "c2"}
    # A resumed task reads exact cached verdicts at zero model cost.
    ctx.objects["evidence"] = judged
    rt.llm = lambda *_a, **_kw: (_ for _ in ()).throw(AssertionError("duplicate model call"))
    assert len(agent.assess_sources(task, ctx, rt, UsageRecord(), rows)) == 2


def test_first_reads_reach_different_passages_before_second_claim_for_one_passage():
    claims = [Claim(id="c1", statement="Connectivity improves reporting"),
              Claim(id="c2", statement="Low fees improve adoption")]
    ctx = ContextPack(objects={"claim": [c.model_dump(mode="json") for c in claims]})
    rows = [{"source_id": c.id + "-doc", "location": "p3", "excerpt": c.statement,
             "content_level": "fulltext"} for c in claims]
    rt = SimpleNamespace(llm_available=lambda *_: True, llm=lambda *a, **k: SimpleNamespace(
        invoke=lambda m: SimpleNamespace(content='{"relation":"background"}')), emit=lambda *args: None)
    task = AgentTask(agent="evidence", objective="judge", budget={"max_llm_calls": 2})
    results = EvidenceAgent().assess_sources(task, ctx, rt, UsageRecord(), rows)
    assert {(r.get("claim_id"), r["source_id"]) for r in results} == {("c1", "c1-doc"), ("c2", "c2-doc")}


def test_indexed_judgement_resolves_only_the_selected_source_span_and_registered_target():
    from src.research.evidence import build_support_judge
    from src.research.schemas import SourceEvidence

    link = "船载卫星链路提供通信服务（行业部署案例，不能反映全体船舶）"
    claim = Claim(statement="在采用这些条件的船舶上可运营通信服务", mechanism_links=[link])
    source = SourceEvidence(source_id="s", location="p. 13",
        excerpt="该试验包括两艘船。天基通信系统支持船—船和船—地话音调度。未测量对照组的渔获收入。")
    response = {"relation": "supports", "scope_target_index": 1, "quote_span": [2, 2],
                "support_scope": "mechanism_link", "condition_notes": ["限于样本船型"], "reason": "对应部署能力"}
    model = SimpleNamespace(invoke=lambda _: SimpleNamespace(content=json.dumps(response)))
    judge = build_support_judge(model, target_statement=link)
    judged = judge(claim, source.model_copy())
    assert judged.support.value == "partially_supports" and judged.supported_link == link
    assert judged.scope_relation.value == "supports"
    assert judged.support_evidence == "天基通信系统支持船—船和船—地话音调度。"
    response["quote_span"] = [2, 17]
    assert judge(claim, source.model_copy()).support.value == "insufficient"
    response.update(quote_span=[2, 2], scope_target_index=7)
    assert judge(claim, source.model_copy()).support.value == "insufficient"
    response.update(relation="background", reason="Only a description of the equipment")
    unmatched = judge(claim, source.model_copy())
    assert unmatched.reviewer == "llm" and unmatched.support.value == "insufficient"
    assert response["reason"] in unmatched.support_reason and not unmatched.supported_link


def test_negative_readings_of_different_requested_targets_do_not_overwrite_one_another():
    from src.research.evidence_targets import evidence_link

    row = {"source_id": "s", "claim_id": "c", "claim_version": 3, "location": "p2",
           "excerpt": "The passage has no measurements.", "reviewer": "llm", "relation": "insufficient"}
    links = [evidence_link("c", 3, {**row, "assessment_target": target}, reviewer="evidence")
             for target in ("adoption costs", "report latency")]
    assert links[0].id != links[1].id
    assert all(link.review_status.value == "unchecked" and not link.condition_match for link in links)


def test_same_passage_keeps_versioned_target_verdicts_in_argument_and_writer():
    from src.agents.writer_plan import rank_sources
    from src.agents.writing import _section_material
    from src.publication.schemas import WritingPacket
    from src.research.argument import build_argument
    from src.research.evidence_targets import evidence_link
    from src.research.schemas import ResearchSnapshot, SourceEvidence

    source = {"source_id": "doc", "title": "Study", "authors": "A Author", "year": "2025", "venue": "Journal",
              "publication_type": "journal-article", "publication_status": "published", "publication_verified_by": "crossref",
              "support": "partially_supports", "content_level": "abstract", "excerpt": "Reporting increased. Costs were estimated.",
              "location": "abstract", "claim_id": "c", "claim_version": 2, "source_material_fingerprint": "f",
              "reviewer": "llm", "support_scope": "mechanism_link", "condition_notes": ["sample only"]}
    rows = [{**source, "id": "a", "supported_link": "reporting", "scope_relation": "supports",
             "support_evidence": "Reporting increased."},
            {**source, "id": "b", "supported_link": "cost", "scope_relation": "partially_supports",
             "support_evidence": "Costs were estimated."}]
    link = evidence_link("c", 2, rows[0], reviewer="evidence")
    snapshot = ResearchSnapshot(project_id="p", evidence=[SourceEvidence(**r) for r in rows], evidence_links=[link])
    claim = Claim(id="c", version=2, statement="Combined effects under conditions")
    refs = build_argument(snapshot, claim).evidence_refs
    assert {(r["supported_target"], r["scope_relation"], r["claim_version"], r["quote"]) for r in refs} == {
        ("reporting", "supports", 2, "Reporting increased."), ("cost", "partially_supports", 2, "Costs were estimated.")}
    material = _section_material(WritingPacket(), "method", rank_sources(rows))
    prompt_rows, _ = json.JSONDecoder().raw_decode(material.split("来源: ", 1)[1])
    assert len(prompt_rows) == 1
    assert {(a["scope_relation"], a["quote"], a["claim_version"]) for a in prompt_rows[0]["support_assessments"]} == {
        ("supports", "Reporting increased.", 2), ("partially_supports", "Costs were estimated.", 2)}
