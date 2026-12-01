from src.agents.protocol import AgentTask, ContextPack
from src.agents.writer_plan import build_paper_outline, refine_outline
from src.agents.writing import build_packet_from_context
from src.publication.schemas import WritingPacket


def test_refined_outline_discards_unknown_questions_and_restores_registered_ones():
    questions = [{"question_id": "rq-real", "statement": "实际机制", "kind": "mechanism", "needs": []}]
    baseline = build_paper_outline(WritingPacket(research_questions=questions))
    raw = {"sections": [{**plan, "question_ids": ["rq-invented"]} for plan in baseline]}
    refined = refine_outline(raw, baseline)
    assert {key for row in refined for key in row["question_ids"]} == {"rq-real"}


def test_packet_preserves_prior_scope_when_brief_is_absent():
    questions = [{"question_id": "rq-real", "statement": "实际机制", "kind": "mechanism", "needs": ["反事实"]}]
    packet = build_packet_from_context(AgentTask(agent="writing", objective="局部修订"),
        ContextPack(objects={"manuscript": [{"manuscript_id": "paper", "research_questions": questions}]}))
    assert packet.research_questions == questions
