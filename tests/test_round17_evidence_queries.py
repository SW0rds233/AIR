import json
from types import SimpleNamespace

from src.agents.evidence import EvidenceAgent
from src.agents.protocol import AgentTask, ContextPack, UsageRecord
from src.agents.runtime import AgentRuntime
from src.kb.publication import relevance_score
from src.research.query_planner import Query, choose_queries


def test_discovery_queries_follow_the_question_and_retain_distinct_searchable_links():
    question = "卫星互联网进入渔业后已识别出哪些影响路径？"
    hits = ["远洋渔船 卫星宽带 装机", "船岸通信 渔捞日志 上传时延", "fishing vessels electronic logbook latency"]
    payload = {"queries": [{"text": q} for q in hits]}
    rt = AgentRuntime(llm_factory=lambda _: SimpleNamespace(
        invoke=lambda _: SimpleNamespace(content=json.dumps(payload, ensure_ascii=False))))
    ctx = ContextPack(objects={"brief": [{"main_question": question, "subquestions": [
        {"subquestion_id": "q", "statement": question, "kind": "mechanism",
         "needs": ["文献与案例证据清单", "影响路径归纳"]}]}]})
    agent = EvidenceAgent()
    agent.max_queries = 3
    plan = agent.plan_retrieval(AgentTask(agent="evidence", objective="检索", subquestion="q"), ctx, rt, UsageRecord())
    assert {q["text"] for q in plan["queries"]} == set(hits)
    assert plan["evidence_targets"] == [{"kind": "question", "statement": question, "question_id": "q"}]


def test_concrete_bilingual_queries_are_not_replaced_by_the_whole_user_request():
    candidates = ["渔船 卫星宽带", "satellite broadband for fishing vessels"]
    planned = [Query("请研究卫星宽带如何影响渔船的运行？", "goal"), Query("satellite broadband", "terminology")]
    assert choose_queries(planned, candidates, 2) == candidates


def test_chinese_phrase_in_continuous_source_text_is_visible_to_lexical_screening():
    hit = {"title": "基于卫星宽带的渔船电子日志传输系统", "excerpt": "记录渔船海上作业数据。"}
    unrelated = {"title": "北斗三号与北斗二号卫星导航系统的差异", "excerpt": "本文比较授时误差。"}
    assert relevance_score(hit, "渔船 卫星宽带 电子日志") > .5
    assert relevance_score(unrelated, "渔船 卫星宽带 电子日志") < .1


def test_final_queries_reach_external_and_authorized_library_in_the_same_order():
    from src.kb.bridge import gather_sources
    from src.research.schemas import Claim, SourcePolicy

    queries = ["fishing logbook upload delay", "渔船 卫星宽带 装机"]
    remote, local = [], []
    def search(request):
        local.append(request.query)
        return SimpleNamespace(refs=[], searched=True, failures=[], recall_channels=[], channel_counts={})
    service = SimpleNamespace(topic="saved", search=search)
    _, coverage = gather_sources(service, None, topic="saved", policy=SourcePolicy.both,
        final_queries=queries, max_queries=2, claim=Claim(statement="请研究卫星宽带的新业态"),
        search_fn=lambda query, limit: remote.append(query) or [], ingest=False)
    assert coverage.queries == local == remote == queries
