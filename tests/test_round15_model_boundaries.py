from types import SimpleNamespace

from src.agents.modeling import ModelingAgent
from src.agents.protocol import AgentTask, ContextPack, UsageRecord
from src.agents.writer_plan import build_paper_outline, claim_basis
from src.agents.writing import _abstract_of, _section_material
from src.publication.schemas import WritingPacket
from src.research.schemas import Claim


def test_checked_formula_preserves_its_empirical_questions_in_the_writing_packet():
    claim = {"id": "c", "version": 1, "status": "supported", "support_kind": "constraint_solve",
             "claim_type": "descriptive", "evidence_grade": "unsupported", "statement": "断环判据",
             "formal_spec": {"premises": ["a > 0", "b > 0"], "conclusion": "a*b > 0"},
             "mechanism_links": ["覆盖变化 → 采纳变化"], "evidence_requirements": ["采纳率的实测值"]}
    record = {"id": "v", "claim_id": "c", "claim_version": 1, "validation_status": "verified",
              "scope": "target", "arguments": claim["formal_spec"]}
    candidate = {"id": "candidate", "name": "主模型", "selected": False, "source_refs": []}
    packet = WritingPacket(claims=[claim], verifications=[record], models=[candidate])
    result = next(section for section in build_paper_outline(packet) if section["role"] == "result")
    assert result["heading"] == "形式推导与待检验命题"
    basis, = claim_basis(packet)
    assert basis["checked"][0]["target"] == "a*b > 0"
    assert basis["evidence_grade"] == "unsupported"
    assert basis["empirical_targets"]["parameter_assumption"] == ["采纳率的实测值"]
    assert "形式" in _abstract_of(packet)
    for role in ("result", "conclusion", "discussion"):
        material = _section_material(packet, role, [])
        assert '"selected": false' in material and '"source_refs": []' in material


def test_partial_support_for_a_whole_claim_does_not_select_a_model():
    claim = Claim(id="c", statement="消息到达增加收入", claim_type="causal")
    quote = "The receivers obtained the price messages. Revenue was not measured."
    row = {"id": "s", "source_id": "s", "claim_id": "c", "claim_version": 1,
           "support": "partially_supports", "support_scope": "claim", "reviewer": "llm",
           "support_evidence": quote, "excerpt": quote, "location": "p. 1", "content_level": "fulltext"}
    ctx = ContextPack(objects={"claim": [claim.model_dump(mode="json")], "evidence": [row]})
    task = AgentTask(agent="modeling", objective="比较候选解释", hints={"claim_id": "c"})
    agent = ModelingAgent()
    runtime = SimpleNamespace(emit=lambda *args: None)
    assert agent.propose_via_kernel(task, ctx, runtime, UsageRecord()) is None
    whole = "The intervention increased receiver income compared with the control group."
    ctx.objects["evidence"] = [{**row, "excerpt": whole, "support_evidence": whole, "support": "supports"}]
    comparison = agent.propose_via_kernel(task, ctx, runtime, UsageRecord())
    assert comparison is not None and comparison.payload["claim_id"] == claim.id
    assert comparison.payload["chosen_id"]


def test_no_kernel_selection_without_an_eligible_mechanism():
    from src.research.reasoning_kernel import model_proposal_for
    from src.research.schemas import SourceEvidence

    # A readable excerpt without a locator cannot be an anchor for selection.
    result = model_proposal_for(Claim(statement="连接提升收益"),
                                evidence=[SourceEvidence(excerpt="on average income rose")])
    assert result.ok and result.payload["models"]
    assert not result.payload["chosen_id"]
    assert not any(model["selected"] for model in result.payload["models"])
    assert result.payload["updated_claim"]["model_ref"] is None
