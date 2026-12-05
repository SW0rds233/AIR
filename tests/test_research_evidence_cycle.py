"""Regression cases from the seventh run's background-only evidence loop."""
import json
from types import SimpleNamespace

from src.agents.evidence import EvidenceAgent
from src.agents.protocol import AgentTask, ContextPack, UsageRecord
from src.agents.reasoning import ReasoningAgent
from src.research.schemas import Claim


TARGET = "fuel price information changes vessel search time"
QUOTE = "Timely price information reduced search time for the observed vessels."


def setup_case():
    claim = Claim(id="claim", statement="Satellite information changes search time under adoption conditions.",
                  mechanism_links=[TARGET])
    source = {"id": "doc", "source_id": "doc", "title": "Vessel information study",
              "excerpt": QUOTE, "locator": "Table 2", "content_level": "fulltext"}
    context = ContextPack(request="How does satellite information affect fisheries?",
                          objects={"claim": [claim.model_dump(mode="json")], "evidence": [source]})
    task = AgentTask(agent="evidence", objective="Review registered material", source_policy="both",
                     hints={"assess_registered": True, "claim_id": "claim", "claim_version": 1})
    return task, context


def runtime(response):
    return SimpleNamespace(llm_available=lambda *_: True, emit=lambda *a: None,
        llm=lambda *a, **k: SimpleNamespace(invoke=lambda _: SimpleNamespace(content=json.dumps(response))))


def test_partial_support_retains_target_scope_without_whole_claim_upgrade():
    task, context = setup_case()
    response = {"relation": "supports", "quote": QUOTE, "reason": "An observed information mechanism",
                "support_scope": "mechanism_link", "supported_link": TARGET,
                "condition_notes": ["Observed vessels only; satellite transfer and adoption remain untested."]}
    result = EvidenceAgent()._run(task, context, runtime(response), UsageRecord(), [])
    link = next(p.payload for p in result.proposed_changes if p.kind == "evidence_link")
    assert link["relation"] == "partially_supports"
    assert link["support_scope"] == "mechanism_link" and link["supported_link"] == TARGET
    assert link["condition_match"] is False
    assert result.payload["target_coverage"]["supported"] == 1


def test_background_assessment_requests_a_bounded_targeted_search():
    task, context = setup_case()
    result = EvidenceAgent()._run(task, context, runtime({"relation": "background", "reason": "General satellite description"}), UsageRecord(), [])
    assert result.outcome.value == "partial"
    followup = next(n for n in result.followup_needs if n.hints.get("evidence_followup"))
    assert followup.hints["target_statement"] == TARGET
    assert followup.hints["evidence_pass"] == 1
    assert followup.hints["source_material_fingerprint"]
    assert result.payload["target_coverage"]["missing"] == 1


def test_new_excerpt_of_previously_reviewed_source_is_not_skipped():
    task, context = setup_case()
    old = {**context.objects["evidence"][0], "id": "old-assessment", "excerpt": "Only a general summary.",
           "locator": "abstract", "content_level": "abstract", "claim_id": "claim", "claim_version": 1,
           "reviewer": "llm", "relation": "background"}
    context.objects["evidence"].append(old)
    result = EvidenceAgent()._run(task, context, runtime({"relation": "background", "reason": "Still only background"}), UsageRecord(), [])
    assessments = [p.payload for p in result.proposed_changes if p.kind == "evidence"]
    assert len(assessments) == 1 and assessments[0]["excerpt"] == QUOTE
    assert assessments[0]["source_material_fingerprint"]


def test_unbound_sources_do_not_create_cartesian_claim_links_or_fallback_claims():
    task, context = setup_case()
    source = context.objects["evidence"][0]
    source.update(relation="partially_supports", support_scope="mechanism_link", supported_link=TARGET,
                  claim_id="other-claim", claim_version=1, reviewer="llm")
    claims, _ = ReasoningAgent().fallback_claims(AgentTask(agent="reasoning", objective="A different question"), context, "synthesis")
    assert claims == []
    source.update(claim_id="", relation="background")
    assert EvidenceAgent()._evidence_links(task, [source], context) == []


def test_lexical_candidate_cannot_pass_evidence_obligation():
    from src.research.evidence import grade_evidence
    from src.research.schemas import SourceEvidence, ProofObligation, SupportKindOfEvidence
    from src.research.verification_service import _rule_verdict
    claim = Claim(id="claim", statement="information reduces search time")
    source = SourceEvidence(title="Observed vessel study", claim_id="claim", source_id="doc",
        support="partially_supports", reviewer="rule", excerpt=QUOTE, location="Table 2")
    duty = ProofObligation(kind="evidence_support", claim_id=claim.id, statement="Support the assertion")
    assert grade_evidence([source]).value == "unsupported"
    assert not source.content_supports
    assert not _rule_verdict(claim, duty, [source])[0]
    source.reviewer, source.support_evidence = "human", QUOTE
    assert not source.content_supports
    assert not _rule_verdict(claim, duty, [source])[0]
    source.support = SupportKindOfEvidence.supports
    assert source.content_supports
    assert _rule_verdict(claim, duty, [source])[0]


def test_original_abstract_does_not_hide_new_fulltext_material():
    task, context = setup_case()
    original = context.objects["evidence"][0]
    original.update(excerpt="Only a general summary.", locator="abstract", content_level="abstract")
    reviewed = {**original, "id": "old-assessment", "claim_id": "claim", "claim_version": 1,
                "reviewer": "llm", "relation": "background"}
    fulltext = {**original, "id": "new-material", "excerpt": QUOTE, "locator": "Table 2", "content_level": "fulltext"}
    context.objects["evidence"] += [reviewed, fulltext]
    result = EvidenceAgent()._run(task, context, runtime({"relation": "background", "reason": "Still background"}), UsageRecord(), [])
    assessments = [p.payload for p in result.proposed_changes if p.kind == "evidence"]
    assert len(assessments) == 1 and assessments[0]["excerpt"] == QUOTE


def test_unreadable_material_requests_rereading_without_semantic_judgement():
    task, context = setup_case()
    context.objects["evidence"][0].update(content_quality="unreadable", content_quality_notes=["Encoding failure"])
    forbidden = SimpleNamespace(llm_available=lambda *a: False, emit=lambda *a: None)
    result = EvidenceAgent()._run(task, context, forbidden, UsageRecord(), [])
    assert not result.proposed_changes
    assert any(need.kind.value == "reader_source" for need in result.followup_needs)
    task.hints["evidence_pass"] = 1
    result = EvidenceAgent()._run(task, context, forbidden, UsageRecord(), [])
    assert not any(need.hints.get("evidence_followup") for need in result.followup_needs)
