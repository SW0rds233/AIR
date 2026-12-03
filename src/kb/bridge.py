from __future__ import annotations

"""把知识库召回结果转为候选证据与新颖性对照。

召回只产生候选证据；支持关系由独立判定步骤写入。`converging` 需要至少
两个独立的支持来源。
"""

from collections.abc import Callable
import re

from src.kb.schema import CardType, DocType
from src.kb.service import KnowledgeService, RetrievalRequest, SourceRef
from src.research.evidence import assess_support, detect_contradictions
from src.research.query_planner import choose_queries, plan_queries
from src.research.schemas import (
    Claim,
    Credibility,
    NoveltyComparisonRow,
    ProblemContract,
    ReferenceStatus,
    RetrievalCoverage,
    SourceEvidence,
    SourceKind,
    SourcePolicy,
    StudyDesign,
    SupportKindOfEvidence,
    stable_id,
    utcnow,
)

# 外部检索默认覆盖的库 (与 tools/search_tools.search_all_sources 一致)
_EXTERNAL_ENGINES = ("arXiv", "Semantic Scholar", "OpenAlex")

_DOC_TYPE_TO_SOURCE = {
    DocType.journal: SourceKind.journal,
    DocType.conference: SourceKind.conference,
    DocType.thesis: SourceKind.other,
    DocType.preprint: SourceKind.preprint,
    DocType.report: SourceKind.report,
    DocType.standard: SourceKind.standard,
    DocType.patent: SourceKind.patent,
    DocType.book: SourceKind.textbook,
    DocType.other: SourceKind.other,
}

# 与具体研究命题无关的卡片类型: 只作背景, 不作为支持证据
_BACKGROUND_CARDS = {CardType.method, CardType.dataset, CardType.other}


class SearchBudgetExhausted(Exception):
    """The agent could not dispatch an external search within its task budget."""


def _credibility(value: str) -> Credibility:
    try:
        return Credibility(value)
    except ValueError:
        return Credibility.low


def ref_to_evidence(service: KnowledgeService, ref: SourceRef,
                    claim: Claim | None = None, *, read: dict | None = None) -> SourceEvidence:
    """把可定位的检索引用转成候选证据 (不改写支持关系)。"""
    resolved = service.resolve(ref) if service.available else {}
    from src.publication.references import BIBLIO_FIELDS
    doc_type = str(resolved.get("doc_type") or ref.doc_type or "other")
    try:
        source_kind = _DOC_TYPE_TO_SOURCE.get(DocType(doc_type), SourceKind.other)
    except ValueError:
        source_kind = SourceKind.other

    # 回到原文取完整上下文: 摘要不能替代完整条件
    if read is None:
        read = service.read(ref) if service.available else {}
    excerpt = read.get("text") or ""
    locator = read.get("locator") or ref.locator

    item = SourceEvidence(
        **{key: resolved.get(key, "") for key in BIBLIO_FIELDS},
        # 确定性 ID: 同一来源 + 同一片段永远得到同一证据对象
        id=stable_id("ev", ref.source_id or ref.title, ref.chunk_id, (ref.excerpt or "")[:200]),
        literature_id=ref.source_id or ref.doi or ref.title,
        title=ref.title or str(resolved.get("title", "")),
        authors=str(resolved.get("authors", "")),
        venue=str(resolved.get("venue", "")),
        doi=ref.doi or str(resolved.get("doi", "")),
        url=str(resolved.get("url", "")),
        content_level=("fulltext" if resolved.get("has_fulltext") and read.get("text") and not read.get("failure") else
                       "abstract" if excerpt else "metadata"),
        source_set_id=service.topic,
        source_kind=source_kind,
        credibility=_credibility(str(resolved.get("credibility") or ref.credibility or "low")),
        peer_reviewed=bool(resolved.get("peer_reviewed", ref.peer_reviewed)),
        existence_verified=bool(resolved.get("existence_verified", ref.existence_verified)),
        study_design=StudyDesign.observational,
        year=str(resolved.get("year") or ref.year or ""),
        excerpt=excerpt,
        file_hash=str(resolved.get("file_hash", "")),
        # 定位与版本: 检索结果必须可回到原文
        source_id=ref.source_id,
        chunk_id=ref.chunk_id,
        location=locator,
        page=int(read.get("page", 0) or 0),
        char_start=int(read.get("char_start", ref.char_start if ref.char_start is not None else -1)),
        char_end=int(read.get("char_end", -1)),
        original_record_hash=_record_key(ref, resolved),
        retrieved_at=ref.retrieved_at,
        # 三件事分开: 召回 ≠ 支持
        support=SupportKindOfEvidence.background if ref.card_type in {c.value for c in _BACKGROUND_CARDS}
        else SupportKindOfEvidence.insufficient,
        support_reason="知识底座召回候选材料, 支持关系尚未判定",
        reviewer="rule",
        reference_status=ReferenceStatus.unchecked,
        # 该来源含视觉异常片段时, 证据必须带上"需核对"标记
        notes=("该来源含视觉异常片段 (需核对, 不作为强证据): " + "; ".join(
            str(f.get("locator", "")) for f in (resolved.get("visibility_flags") or [])[:3])
            if resolved.get("visibility_flags") else ""),
    )
    if item.support == SupportKindOfEvidence.background:
        item.support_reason = "对象型卡片 (方法/数据/其他), 只作背景"
    if item.page:
        item.location = item.location or f"p{item.page}"
    if read.get("failure"):
        item.notes = (item.notes + " " + str(read["failure"])).strip()
    if item.content_level == "abstract" and not item.location.lower().startswith("abstract"):
        item.location = "abstract " + item.location
    from src.kb.report_metadata import recover_report_metadata
    recovered = recover_report_metadata(item.model_dump(mode='json'))
    from src.kb.text_quality import quarantine_source_text
    item = SourceEvidence.model_validate(quarantine_source_text(recovered))
    return item


def _record_key(ref: SourceRef, resolved: dict) -> str:
    """同一原始记录的键: 保证多篇转引同一来源不被算成独立支持。"""
    doi = (ref.doi or str(resolved.get("doi", ""))).lower()
    if doi:
        return f"doi:{doi}"
    file_hash = str(resolved.get("file_hash", ""))
    if file_hash:
        return f"hash:{file_hash}"
    if ref.source_id:
        return f"doc:{ref.source_id}"
    return f"title:{(ref.title or '').strip().lower()}"


def _navigation_excerpt(text: str) -> bool:
    """Dot-leader TOCs are navigation, not the cited substantive passage."""
    return len(re.findall(r'(?:\.{4,}|…{2,}|·{4,})\s*\d+', text or '')) >= 2


def build_retrieval_request(claim: Claim, gap_type: str = "",
                            category: str = "", max_results: int = 5) -> RetrievalRequest:
    """按命题构造定向检索请求: 检索请求绑定缺口而不是裸字符串。"""
    query = claim.statement or ""
    if claim.study.treatment:
        query = f"{claim.study.treatment} {claim.study.outcome or claim.statement}"
    card_types: list[str] = []
    if category == "theorem":
        card_types = [CardType.theorem.value, CardType.lemma.value,
                      CardType.proposition.value, CardType.corollary.value]
    elif category == "definition":
        card_types = [CardType.definition.value]
    elif category == "assumption":
        card_types = [CardType.assumption.value]
    elif category == "counterexample":
        card_types = [CardType.result.value, CardType.limitation.value]
    conditions = []
    for var, domain in (claim.variable_domains or {}).items():
        conditions.append(f"{var} ∈ {domain}")
    return RetrievalRequest(
        query=query, claim_id=claim.id, gap_type=gap_type, evidence_category=category,
        variables=list(claim.variables or []), conditions=conditions,
        card_types=card_types, max_results=max_results,
        # 研究循环里明确不要人工资料时才收紧范围; 默认不限语言/年份
        stop_condition="取得可定位原文并显式判定支持关系, 或达到工具/动作预算",
    )


def retrieve_evidence(service: KnowledgeService, claim: Claim, gap_type: str = "",
                      category: str = "", k: int = 5,
                      judge_support: bool = False) -> list[SourceEvidence]:
    """按缺口定向检索并返回候选证据 (可选做规则层支持判定)。"""
    request = build_retrieval_request(claim, gap_type=gap_type, category=category, max_results=k)
    outcome = service.search(request)
    items = [ref_to_evidence(service, ref, claim) for ref in outcome.refs]
    if judge_support:
        items = [assess_support(claim, item) for item in items]
    return detect_contradictions(items)


def retrieve_evidence_detailed(service: KnowledgeService, claim: Claim, gap_type: str = "",
                               category: str = "", k: int = 5,
                               judge_support: bool = False) -> tuple[list[SourceEvidence], dict]:
    """返回 (候选证据, 检索元信息)。检索失败与"无相关文献"分开记录。"""
    request = build_retrieval_request(claim, gap_type=gap_type, category=category, max_results=k)
    outcome = service.search(request)
    items = [ref_to_evidence(service, ref, claim) for ref in outcome.refs]
    if judge_support:
        items = [assess_support(claim, item) for item in items]
    items = detect_contradictions(items)
    meta = {
        "query": request.query,
        "request": request.describe(),
        "refs": len(outcome.refs),
        "failures": list(outcome.failures),
        "searched": outcome.searched,
        "covered_sources": list(outcome.covered),
        # 可观测性: 哪条召回通道真的跑了、多少条被范围挡掉
        "recall_channels": list(outcome.recall_channels),
        "channel_counts": dict(outcome.channel_counts),
        "dropped_out_of_scope": outcome.dropped_out_of_scope,
    }
    return items, meta


def _paper_key(paper: dict) -> str:
    """外部检索命中的同一原始记录键 (与 KB 侧的记录键保持同一口径)。"""
    from src.kb.identity import build_identity, normalize_doi

    doi = normalize_doi(paper.get("doi") or "")
    if doi:
        return f"doi:{doi}"
    identity = build_identity(paper)
    if identity.title_norm:
        return (f"title:{identity.title_norm}|{identity.first_author_norm}|"
                f"{identity.year}")
    return ""


def _default_search_fn() -> Callable[[str, int], list[dict]] | None:
    try:
        from src.tools.search_tools import search_all_sources

        return getattr(search_all_sources, "func", search_all_sources)
    except Exception:  # noqa: BLE001 - 检索能力缺失时如实记失败, 不静默降级
        return None


def _embedding_enabled() -> bool:
    from src.utils.network_budget import network_allowed
    if not network_allowed():
        return False
    try:
        from src.rag.vector_store import embedding_available

        return bool(embedding_available())
    except Exception:
        return False


def _paper_evidence(paper: dict, *, topic: str = "") -> SourceEvidence:
    """保留真正返回的摘要和书目信息，不把元数据当作已读全文。"""
    from src.publication.references import BIBLIO_FIELDS
    excerpt = str(paper.get("abstract") or "")[:2000]
    source_id = stable_id("lit", _paper_key(paper))
    item = SourceEvidence(
        id=source_id, source_id=source_id, literature_id=_paper_key(paper),
        title=str(paper.get("title") or ""), authors=str(paper.get("authors") or ""),
        year=str(paper.get("year") or ""), venue=str(paper.get("venue") or ""),
        doi=str(paper.get("doi") or ""), url=str(paper.get("url") or ""),
        **{key: paper.get(key, "") for key in BIBLIO_FIELDS},
        excerpt=excerpt, location=(f"abstract chars 0-{len(excerpt)}" if excerpt else
                                  f"metadata: {paper.get('doi') or paper.get('url') or source_id}"),
        char_start=0 if excerpt else -1, char_end=len(excerpt) if excerpt else -1,
        content_level="abstract" if excerpt else "metadata", source_set_id=topic,
        retrieved_at=utcnow(), retrieval_queries=list(paper.get("_retrieval_queries") or []),
        support_reason="外部检索候选材料，支持关系尚未判定",
        notes="未入库；只读到摘要/书目信息，不能核对完整定理条件")
    from src.kb.text_quality import quarantine_source_text
    return SourceEvidence.model_validate(quarantine_source_text(item.model_dump(mode="json")))


def _harvest_external(queries: list[str], policy: SourcePolicy, coverage: RetrievalCoverage,
                      *, topic: str, search_fn, per_query: int, ingest: bool) -> list[SourceEvidence]:
    """按规划的多条检索式自主检索, 命中入库, 并把覆盖情况写进 coverage。"""
    import os

    # 显式离线运行不触网；测试仍可注入 search_fn 验证自主检索逻辑。
    if search_fn is None and os.getenv("THEORY_LLM", "").strip().lower() in {"0", "false", "off"}:
        coverage.failures.append("显式离线运行: 未执行外部文献检索")
        coverage.uncovered.append("外部文献未核查")
        return []
    fn = search_fn if search_fn is not None else _default_search_fn()
    if fn is None:
        coverage.failures.append("外部检索能力不可用 (工具未安装或配置缺失)")
        return []
    fetched: dict[str, dict] = {}
    from src.kb.store import KBStore, default_db_path

    from src.utils.conversation_layout import session_id_from_topic

    cached_store = KBStore(topic, create_if_missing=False) if default_db_path(topic).exists() else None
    successful_queries: dict[str, int] = {}
    for query in queries:
        from src.utils.network_budget import network_allowed, phase_event
        if not network_allowed():
            coverage.failures.append("网络预算已耗尽，外检延后；继续使用本地资料与已有摘要")
            break
        phase_event("harvest_search", query=query[:160])
        if session_id_from_topic(topic) is None and cached_store is not None and cached_store.query_recently_searched(query) \
                and cached_store.search_keyword(query, limit=1):
            coverage.executed = True
            coverage.uncovered.append(f"查询「{query}」复用同领域已入库结果；7 天后可刷新外检")
            continue
        try:
            # Fetch a wider candidate pool, then rank locally before the
            # per-query ingestion and full-text budget is applied.
            papers = fn(query, min(max(int(per_query) * 3, int(per_query)), 30)) or []
        except SearchBudgetExhausted:
            coverage.uncovered.append(f"查询「{query}」未执行外检：任务工具调用额度已用完")
            continue
        except Exception as e:  # noqa: BLE001 - 单条检索式失败不影响其余
            coverage.failures.append(f"检索式「{query}」失败: {type(e).__name__}: {e}")
            continue
        # 只要有一条检索式跑完, 就算"检索执行过": 之后的零命中是"无命中"而不是"失败"
        coverage.executed = True
        from src.kb.publication import candidate_priority, relevance_score
        # The semantic selector returns rejected rows for audit; they must never
        # proceed to PDF download or ingestion.
        usable = [paper for paper in papers if isinstance(paper, dict)
                  and paper.get("title") and not paper.get("_semantic_rejected")
                  and not paper.get("retracted")]
        query_errors = [str(paper.get("error")) for paper in papers
                        if isinstance(paper, dict) and paper.get("error")]
        failed_engines = {paper.get("source") for paper in papers if isinstance(paper, dict) and paper.get("error")}
        if "Crossref" not in coverage.engines and any(
                "Crossref" in (p.get("api_source"), p.get("abstract_provider")) for p in usable):
            coverage.engines.append("Crossref")
        for name in _EXTERNAL_ENGINES:
            if name not in failed_engines and name not in coverage.engines:
                coverage.engines.append(name)
        if not query_errors and network_allowed():
            successful_queries[query] = len(usable)
        coverage.failures.extend(query_errors)
        coverage.hits += len(usable)
        ranked = sorted(usable, key=lambda paper: candidate_priority(paper, query), reverse=True)
        papers = [paper for paper in ranked if relevance_score(paper, query) >= .1][:per_query]
        if len(papers) < len(usable):
            coverage.uncovered.append(f"查询 {query}: {len(usable) - len(papers)} 条低相关候选未纳入研究材料")
        for paper in papers:
            key = _paper_key(paper)
            if key:
                # Search-result metadata is untrusted: only our PDF cache/downloader
                # may introduce a local file path for full-text parsing.
                metadata = {field: value for field, value in paper.items()
                            if field not in {"pdf_path", "_semantic_rejected"}}
                record = fetched.setdefault(key, {**metadata, "_retrieval_queries": []})
                if query not in record["_retrieval_queries"]:
                    record["_retrieval_queries"].append(query)
    if not fetched:
        if cached_store is not None:
            cached_store.close()
        if successful_queries:
            coverage.uncovered.append("本次外检无新增可用记录；继续检查已入库资料")
        return []
    if not ingest:
        if cached_store is not None:
            cached_store.close()
        coverage.uncovered.append(f"{len(fetched)} 条命中未入库 (调用方关闭入库)，保留摘要候选")
        return [_paper_evidence(paper) for paper in fetched.values()]
    # 先取全文并落盘, 再入库 —— 顺序不能反: 入库时 `pdf_path` 必须已存在, 否则只会写入
    # 元数据 (无 sections/chunks/定理卡片), 后续拿不到可定位的原文引文。
    # 这一步与综述模式的 `pdf_ingestion` 节点**复用同一套下载工具**
    # (`download_pdfs_for_papers`), 只按本轮规模上限控制。
    from src.kb.publication import verify_publication
    publications = [verify_publication(paper) for paper in fetched.values()]
    for paper in publications:
        if paper.get("publication_status") != "published":
            coverage.uncovered.append(f"未确认正式出版: {paper.get('title')}；{paper.get('publication_note')}")
    papers = _download_fulltext_for(publications, topic=topic, per_query=per_query,
                                   coverage=coverage)
    from src.kb.ingest import ingest_machine

    from src.kb.store import KBStore

    store = None
    try:
        store = KBStore(topic)
        report = ingest_machine(topic, papers, embed=_embedding_enabled(), store=store)
        for query, count in successful_queries.items():
            store.mark_query_searched(query, count)
        coverage.ingested += len(report["ingested"])
        coverage.duplicates += len(report["merged"])
        coverage.failures.extend(str(e) for e in report.get("errors", []))
        from src.kb.identity import build_identity, candidate_keys
        service = KnowledgeService(topic, store=store)
        items = []
        for paper in papers:
            doc_id = store.find_by_identity(candidate_keys(build_identity(paper)))
            ref = service.document_ref(doc_id) if doc_id else None
            item = ref_to_evidence(service, ref) if ref else _paper_evidence(paper)
            item.retrieval_queries = list(paper.get("_retrieval_queries") or [])
            items.append(item)
        return items
    except Exception as e:
        coverage.failures.append(f"命中资料入库失败: {type(e).__name__}: {e}")
        coverage.uncovered.append("已保留外部命中的摘要/元数据，入库与全文核对尚未完成")
        return [_paper_evidence(paper) for paper in papers]
    finally:
        if cached_store is not None:
            cached_store.close()
        if store is not None:
            store.close()


def _download_fulltext_for(papers, *, topic: str, per_query: int,
                           coverage: RetrievalCoverage) -> list[dict]:
    """给命中论文下载全文 PDF 并回填 `pdf_path` (失败不阻断入库)。

    为什么值得做: 只有元数据时, 引用守门拿不到可核对的引文片段
    (`quote_is_locatable` 需要原文), 于是"检索到了却一条也引不了"; 有全文后入库会写出
    sections/chunks 与**定理卡片** (`kb/cards.py`, 定位形如 `p3 / 定理 2`),
    "引用某个具名定理"才有真正可核对的出处。

    规模控制: 上限取 `per_query` 与 `PDF_DOWNLOAD_LIMIT` 的较小值 —— 下载是逐篇限流的
    重活, 不能因为一次检索命中很多就无限下载。
    """
    candidates = list(papers)
    from src.utils.network_budget import network_allowed, phase_event
    if not network_allowed():
        coverage.uncovered.append("网络暂不可用，全文下载延后；已保留摘要候选")
        return candidates
    phase_event("harvest_download", candidates=len(candidates))
    if not candidates:
        return candidates
    try:
        from src.config import PDF_DOWNLOAD_LIMIT
        from src.tools.pdf_fetcher import download_pdfs_for_papers
        from src.utils.conversation_layout import pdf_dir, session_id_from_topic
    except Exception as e:  # noqa: BLE001 - 工具不可用时退回元数据入库
        coverage.failures.append(f"全文下载工具不可用: {type(e).__name__}: {e}")
        return candidates

    limit = max(1, min(int(per_query or 1), int(PDF_DOWNLOAD_LIMIT)))
    from src.kb.identity import build_identity, candidate_keys
    from src.kb.store import KBStore, default_db_path

    existing_store = KBStore(topic, create_if_missing=False) if default_db_path(topic).exists() else None
    missing: list[dict] = []
    for paper in candidates:
        if existing_store is not None:
            pdf = existing_store.cached_pdf_for(candidate_keys(build_identity(paper)))
            if pdf:
                paper["pdf_path"] = pdf
                continue
        missing.append(paper)
    if existing_store is not None:
        existing_store.close()
    try:
        session_id = session_id_from_topic(topic)
        destination = pdf_dir(session_id) if session_id else None
        if destination and missing:
            destination.mkdir(parents=True, exist_ok=True)
        with_pdf = (download_pdfs_for_papers(missing[:limit], limit=limit,
                                            save_dir=destination)
                    if missing else [])
    except Exception as e:  # noqa: BLE001 - 下载失败不得中断研究
        coverage.failures.append(f"全文下载失败: {type(e).__name__}: {e}")
        return candidates

    downloaded = [p for p in candidates if p.get("pdf_path")]
    coverage.fulltext_available = len(downloaded)
    if not downloaded:
        coverage.uncovered.append(
            f"命中 {len(candidates)} 条但未取得全文 (无开放获取链接或下载失败), "
            "相关结论只能按摘要核对")
        return candidates
    # 用**带 pdf_path 的版本**替换原记录, 否则入库时拿不到全文
    by_key = {_paper_key(p): p for p in with_pdf}
    return [by_key.get(_paper_key(p), p) for p in candidates]


def _open_service(topic: str) -> KnowledgeService | None:
    """打开已存在的资料库 (不存在就返回 None, 不建空库)。"""
    if not topic:
        return None
    try:
        service = KnowledgeService(topic, create_if_missing=False)
    except Exception:  # noqa: BLE001 - 装配失败按"无可用资料"处理
        return None
    return service if service.available else None


def _claim_goal(claim: Claim | None) -> str:
    """没有问题契约时的检索目标 (沿用"处理+结果"的旧口径)。"""
    if claim is None:
        return ""
    if claim.study.treatment:
        return f"{claim.study.treatment} {claim.study.outcome or claim.statement}"
    return claim.statement or ""


def _record_library_search(coverage, service, query, outcome):
    executed = outcome.searched or bool(outcome.refs)
    coverage.executed = coverage.executed or executed
    coverage.library_searches.append({"source_set_id": service.topic, "query": query,
        "executed": executed, "hits": len(outcome.refs),
        "recall_channels": list(outcome.recall_channels), "channel_counts": dict(outcome.channel_counts),
        "failures": list(outcome.failures)})


def gather_sources(
    service: KnowledgeService | None,
    contract: ProblemContract | None,
    *,
    topic: str = "",
    external_topic: str = "",
    policy: SourcePolicy = SourcePolicy.user_kb,
    claim: Claim | None = None,
    gap_type: str = "",
    k: int = 6,
    max_queries: int = 4,
    per_query: int = 4,
    terminology: dict[str, list[str]] | None = None,
    extra_queries: list[str] | None = None,
    additional_topics: list[str] | None = None,
    search_fn: Callable[[str, int], list[dict]] | None = None,
    ingest: bool = True,
) -> tuple[list[SourceEvidence], RetrievalCoverage]:
    """按授权策略采集研究资料，并留下可审查的覆盖记录。

    - `user_kb`: 只在用户授权的资料库内检索 (不越权外搜);
    - `autonomous`: 自主设计检索式外搜并入库 (允许没有预建资料库);
    - `both`: 先外搜入库, 再连同用户资料库一起检索, 按 DOI/hash/标题去重合并。

    返回值中的证据只是**候选材料**: 支持/反对关系仍须独立判定。
    """
    coverage = RetrievalCoverage(policy=policy, started_at=utcnow())
    query_limit = max(int(max_queries), 1)
    # 检索式只规划一次: 外部检索与资料库检索用同一组式子, 覆盖记录才能对上
    planned = plan_queries(contract, goal=_claim_goal(claim), terminology=terminology,
                           limit=query_limit)
    # 检索智能体通过工具循环提出的查询优先进入同一条入库/覆盖路径；
    # 不另起一套"模型搜到了但结果没登记"的隐形检索。
    from src.research.query_planner import research_question_text
    selected = [research_question_text(str(q))[:300] for q in (extra_queries or []) if str(q).strip()]
    queries = choose_queries(planned, selected, query_limit)
    coverage.queries = list(queries)
    if any(re.search(r"[\u4e00-\u9fff]", query) for query in queries) and not any(
            re.search(r"[A-Za-z]{3}", query)
            and not re.search(r"[\u4e00-\u9fff]", query) for query in queries):
        coverage.uncovered.append("未取得可信的英文术语对照；英文文献检索覆盖不足")
    external_items: list[SourceEvidence] = []
    if policy in (SourcePolicy.autonomous, SourcePolicy.both):
        topic = topic or stable_id("research-kb", _claim_goal(claim), contract.goal if contract else "")
        external_items = _harvest_external(queries, policy, coverage,
                                          topic=external_topic or topic, search_fn=search_fn,
                                          per_query=per_query, ingest=ingest)

    from src.rag.relevance_filter import is_off_domain, mentions, resolve_domain
    from src.utils.conversation_layout import session_id_from_topic

    field_terms = resolve_domain(_claim_goal(claim) or (contract.goal if contract else topic))
    topics = [topic]
    if policy is SourcePolicy.autonomous:
        topics = [key for key in (external_topic or topic,) if key.startswith(("shared-", "research-"))
                  or session_id_from_topic(key)]
    else:
        topics.extend(additional_topics or [])
        if policy is SourcePolicy.both:
            topics.append(external_topic)
    # Callers may supply an already-open library without a separate topic argument.
    if service is not None and not topic and policy is not SourcePolicy.autonomous:
        topics.insert(0, service.topic)

    def reading_quality(item):
        return (bool(item.excerpt) and not _navigation_excerpt(item.excerpt),
                {"fulltext": 2, "abstract": 1}.get(item.content_level, 0))

    def collect_library(library):
        refs = []
        provenance: dict[str, list[str]] = {}
        for query in queries:
            outcome = library.search(RetrievalRequest(query=query, claim_id=claim.id if claim else "",
                                                       gap_type=gap_type, max_results=k))
            _record_library_search(coverage, library, query, outcome)
            coverage.failures.extend(str(f) for f in outcome.failures)
            kept = outcome.refs
            if not field_terms.is_empty():
                kept = [ref for ref in kept if mentions(field_terms.in_domain, f"{ref.title} {ref.excerpt}")
                        and not is_off_domain(ref.title, field_terms)]
                if len(kept) < len(outcome.refs):
                    coverage.uncovered.append(f"查询「{query}」排除 {len(outcome.refs) - len(kept)} 条跨领域已入库资料")
            refs.extend(kept)
            for doc_id in dict.fromkeys(ref.source_id for ref in kept):
                provenance.setdefault(doc_id, []).append(query)
        best = {}
        seen = set()
        for ref in refs:
            key = (ref.source_id, ref.chunk_id, ref.locator, ref.excerpt)
            if key in seen:
                continue
            seen.add(key)
            item = ref_to_evidence(library, ref, claim)
            previous = best.get(ref.source_id)
            if previous is None or reading_quality(item) > reading_quality(previous):
                item.retrieval_queries = provenance[ref.source_id]
                best[ref.source_id] = item
        coverage.duplicates += len(refs) - len(best)
        return list(best.values())

    items = []
    for key in dict.fromkeys(key for key in topics if key):
        library = service if service is not None and key == service.topic else _open_service(key)
        if library is None:
            coverage.uncovered.append(f"资料库「{key}」不可用")
            continue
        try:
            items.extend(collect_library(library))
        finally:
            if library is not service and library.store is not None:
                library.store.close()
    unique: dict[str, SourceEvidence] = {}
    for item in [*items, *external_items]:
        key = f"doi:{item.doi.lower()}" if item.doi else item.source_id or item.literature_id
        previous = unique.get(key)
        if previous is None:
            unique[key] = item
            continue
        provenance = list(dict.fromkeys([*previous.retrieval_queries, *item.retrieval_queries]))
        if reading_quality(item) > reading_quality(previous):
            unique[key] = item
        unique[key].retrieval_queries = provenance
    if not unique and coverage.executed:
        coverage.uncovered.append("在本次所检索的资料范围内没有命中")
    items = list(unique.values())
    coverage.fulltext_available = sum(item.content_level == "fulltext" for item in items)
    coverage.abstract_only = sum(item.content_level == "abstract" for item in items)
    coverage.scope_note = (
        f"策略 {policy.value}: 检索式 {len(queries)} 条, "
        f"外部命中 {coverage.hits} 条 (入库 {coverage.ingested}, 重复 {coverage.duplicates}), "
        f"可用来源去重后 {len(items)} 条 (全文 {coverage.fulltext_available}, "
        f"仅摘要 {coverage.abstract_only})")
    coverage.finished_at = utcnow()
    return detect_contradictions(items), coverage


def novelty_lookup(service: KnowledgeService, k: int = 5) -> Callable[[Claim], list[NoveltyComparisonRow]]:
    """构造新颖性对照查询: 返回可比对的结构化行, 但**不**自行判定等价。"""

    def _lookup(claim: Claim) -> list[NoveltyComparisonRow]:
        query = claim.statement
        if claim.study.treatment:
            query = f"{claim.study.treatment} {claim.study.outcome or claim.statement}"
        outcome = service.search(RetrievalRequest(query=query, claim_id=claim.id,
                                                  evidence_category="prior_result",
                                                  max_results=k))
        rows: list[NoveltyComparisonRow] = []
        for ref in outcome.refs:
            if ref.kind == "card":
                rows.append(NoveltyComparisonRow(
                    result=ref.title or ref.locator or ref.card_type,
                    premises="(需人工比对)",
                    conclusion=(ref.excerpt or "")[:300],
                    applicability=ref.year,
                    method=ref.card_type,
                    difference="",   # 差异未分析 → 保持待比较
                ))
            else:
                rows.append(NoveltyComparisonRow(
                    result=ref.title,
                    premises="(需人工比对)",
                    conclusion=(ref.excerpt or "")[:300],
                    applicability=ref.year,
                    difference="",
                ))
        return rows

    # 供 NoveltyRecord 记录检索边界 (本地知识底座)
    _lookup.covered_sources = [service.topic or "local-kb"]  # type: ignore[attr-defined]
    _lookup.kind = "local_kb"  # type: ignore[attr-defined]
    return _lookup
