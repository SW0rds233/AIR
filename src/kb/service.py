from __future__ import annotations

"""KnowledgeService: 统一检索—读取—解析接口。"""

from dataclasses import dataclass, field

from src.kb.store import KBStore


@dataclass
class SourceRef:
    """可定位的来源引用: 所有检索分支统一返回该结构。"""

    source_id: str = ""          # KB doc_id
    chunk_id: str = ""           # 段落/分块稳定 ID
    title: str = ""
    excerpt: str = ""
    locator: str = ""            # 人可读定位 (p3 / 定理 2 / chars 120-240)
    page: int = 0
    char_start: int = -1
    char_end: int = -1
    kind: str = "doc"            # doc / card / chunk
    card_type: str = ""
    score: float = 0.0
    retrieved_at: str = ""
    topic: str = ""
    # 召回该引用的通道 (keyword / card / vector): 供融合排序与审计区分
    channel: str = ""
    # RRF 融合分 (按通道内名次计算); 0 表示未参与融合 (单通道直接命中)
    fusion_score: float = 0.0
    # 引用方可据此判断适用范围
    year: str = ""
    doi: str = ""
    doc_type: str = ""
    credibility: str = ""
    peer_reviewed: bool = False
    existence_verified: bool = False

    def is_locatable(self) -> bool:
        """是否具备可回到原文的定位信息。"""
        if self.kind == "card":
            return bool(self.source_id and (self.locator or self.page))
        if self.char_start >= 0:
            return True
        return bool(self.source_id and self.locator)


@dataclass
class RetrievalRequest:
    """定向检索请求规格: 不只传字符串 query。

    字段的生效情况 (避免"看起来支持但实际被忽略"):
    - `query` / `card_types` / `manual_only` / `language` / `time_range` /
      `max_results`: 在 `KnowledgeService.search()` 里**实际参与过滤与限流**;
    - `scope`: `topic` (默认, 仅本主题底座) 与 `project` 之外的值会被拒绝;
    - `conditions` / `variables`: 仅用于拼装查询词与记录检索意图 (不做硬过滤,
      因为"条件是否满足"要由证据判定而不是字符串匹配);
    - `stop_condition`: 由调用方 (研究循环) 据信息增益判断, 检索层不自行迭代。
    """

    query: str
    claim_id: str = ""
    gap_type: str = ""
    evidence_category: str = ""     # theorem / counterexample / prior_result / background / data
    variables: list[str] = field(default_factory=list)
    conditions: list[str] = field(default_factory=list)
    card_types: list[str] = field(default_factory=list)
    scope: str = "topic"            # topic / project
    manual_only: bool = False
    language: str = ""
    time_range: str = ""
    max_results: int = 8
    stop_condition: str = "证据足以判定该缺口或达到预算上限"

    def describe(self) -> str:
        bits = [f"query={self.query!r}", f"category={self.evidence_category or 'any'}"]
        if self.gap_type:
            bits.append(f"gap={self.gap_type}")
        if self.variables:
            bits.append("vars=" + ",".join(self.variables))
        if self.conditions:
            bits.append("conds=" + ";".join(self.conditions))
        if self.language:
            bits.append(f"lang={self.language}")
        if self.time_range:
            bits.append(f"years={self.time_range}")
        if self.manual_only:
            bits.append("manual_only")
        return " | ".join(bits)

    def effective_query(self) -> str:
        """把变量/条件并入查询词, 使检索意图真正影响召回。"""
        extra = [t for t in (self.conditions or []) if t]
        if not extra:
            return self.query
        return f"{self.query} " + " ".join(extra)


# RRF 融合常数 (与经典实现一致: 60 使名次差异平滑)
RRF_K = 60


def rrf_fuse(ranked_lists: list[list]) -> dict[int, float]:
    """Reciprocal Rank Fusion: 按**通道内名次**融合多路召回。

    为什么必须按名次而不是原始分数: 关键词 BM25-ish 分数与向量余弦相似度
    量纲不同, 直接比较会把某一路整体压低。返回 {id(对象): 融合分}。

    这里只做融合, 不做截断与去重 —— 排序与去重由调用方在同一处完成,
    避免"两条召回路径各自截断"造成结果不一致。
    """
    fused: dict[int, float] = {}
    for ranked in ranked_lists:
        for rank, item in enumerate(ranked):
            key = item if isinstance(item, dict) else id(item)
            fused[key] = fused.get(key, 0.0) + 1.0 / (RRF_K + rank + 1)
    return fused


@dataclass
class SearchOutcome:
    refs: list[SourceRef] = field(default_factory=list)
    failures: list[str] = field(default_factory=list)
    covered: list[str] = field(default_factory=list)
    request: RetrievalRequest | None = None
    # 因范围/权限/语言/年份约束被剔除的召回条数 (便于区分"没搜到"与"被范围挡掉")
    dropped_out_of_scope: int = 0
    # 各召回通道是否真的运行过 (检索失败与"无相关文献"必须分开)
    recall_channels: list[str] = field(default_factory=list)
    # 每条通道实际返回的条数, 供预算/调试观测
    channel_counts: dict[str, int] = field(default_factory=dict)

    @property
    def empty(self) -> bool:
        return not self.refs

    @property
    def searched(self) -> bool:
        """是否真的完成了检索 (区分"检索失败"与"无相关文献")。"""
        return not self.failures


class KnowledgeService:
    """主题文献知识底座的统一入口。"""

    def __init__(self, topic: str, store: KBStore | None = None,
                 create_if_missing: bool = True):
        """构造服务。

        `create_if_missing=False` 时不创建空知识底座 —— 研究开始时为每条命题
        构造服务只是判断"有没有可用资料", 不应在 `data/kb/` 留下空库。
        """
        self.topic = topic or ""
        self._store = store
        self._store_error = ""
        if self._store is None and topic:
            try:
                self._store = KBStore(topic, create_if_missing=create_if_missing)
            except Exception as e:  # noqa: BLE001
                self._store_error = str(e)

    @property
    def store(self) -> KBStore | None:
        return self._store

    @property
    def available(self) -> bool:
        return self._store is not None

    @property
    def has_content(self) -> bool:
        """底座是否真的有可检索资料。

        只有可用的底座还不够: 空底座会让"定向检索/读取原文"这类动作被选中却
        永远失败；不可用的底座应从可用动作集合中排除。
        """
        if not self._store:
            return False
        try:
            if self._store.count_documents():
                return True
            return bool(self._store.get_cards())
        except Exception:  # noqa: BLE001
            return False

    @property
    def usable(self) -> bool:
        """可用于研究动作: 底座可用且非空。"""
        return self.available and self.has_content

    def stats(self) -> dict:
        if not self._store:
            return {"topic": self.topic, "documents": 0, "cards": 0, "available": False}
        out = self._store.stats()
        out["available"] = True
        return out

    def retrieval_debug(self) -> dict:
        """检索能力自述。

        明确区分"通道不可用"与"通道可用但没命中": 前者是能力缺失,
        后者才是"无相关文献"。调用方据此决定是否记录检索失败。
        """
        embedding = False
        vector_error = ""
        try:
            from src.rag.vector_store import embedding_available

            embedding = bool(embedding_available())
        except Exception as e:  # noqa: BLE001 - 向量能力缺失不影响服务可用
            vector_error = f"{type(e).__name__}: {e}"
        stats = self.stats()
        return {
            "topic": self.topic,
            "store_available": self.available,
            "store_error": self._store_error,
            "documents": stats.get("documents", 0),
            "cards": stats.get("cards", 0),
            "has_content": self.has_content,
            "channels": {
                "keyword": self.available,
                "card": self.available,
                "vector": embedding,
            },
            "fusion": "rrf",
            "rrf_k": RRF_K,
            "vector_error": vector_error,
            "note": "向量通道不可用时自动退化为关键词+卡片, 不影响可用性",
        }

    # 检索
    def search(self, request: RetrievalRequest | str, limit: int = 8,
               card_types: list[str] | None = None,
               manual_only: bool = False) -> SearchOutcome:
        if isinstance(request, str):
            request = RetrievalRequest(query=request, max_results=limit)
        outcome = SearchOutcome(request=request)
        if not self._store:
            outcome.failures.append(f"知识底座不可用: {self._store_error or '未配置主题'}")
            return outcome
        if request.scope not in ("topic", "project"):
            outcome.failures.append(f"不支持的检索范围 scope={request.scope!r}")
            return outcome
        # 条件并入查询词: 检索意图必须真的影响召回, 而不是只写在请求描述里
        query = request.effective_query()
        limit = request.max_results or limit
        types = request.card_types or card_types
        manual_only = request.manual_only or manual_only

        try:
            cards = self._store.search_cards(query, limit=limit * 2, card_types=types or None)
        except Exception as e:  # noqa: BLE001
            outcome.failures.append(f"卡片检索失败: {e}")
            cards = []
        try:
            docs = self._store.search_keyword(query, limit=limit * 2, manual_only=manual_only,
                                             language=request.language,
                                             year_range=request.time_range)
        except Exception as e:  # noqa: BLE001
            outcome.failures.append(f"关键词检索失败: {e}")
            docs = []
        vectors = self._vector_hits(query, limit)

        refs: list[SourceRef] = []
        doc_cache: dict[str, dict] = {}
        # 每条召回通道的**排序结果**分开保存: 融合排序必须知道通道内名次,
        # 否则 RRF/加权都无从计算 (原始分数在不同通道间不可比)。
        channel_ranks: dict[str, list[SourceRef]] = {"card": [], "keyword": [], "vector": []}

        def _doc(doc_id: str) -> dict:
            if doc_id and doc_id not in doc_cache:
                doc_cache[doc_id] = self._store.get_document(doc_id) or {}
            return doc_cache.get(doc_id, {})

        def _allowed(doc: dict) -> bool:
            # 范围/权限/语言/年份过滤: **每条召回路径**都必须经过这里
            return self._in_scope(doc, manual_only, language=request.language,
                                 year_range=request.time_range)

        for item in cards:
            doc = _doc(item.get("doc_id", ""))
            if not _allowed(doc):
                continue
            ref = self._card_ref(item, doc)
            ref.channel = "card"
            channel_ranks["card"].append(ref)
            refs.append(ref)

        for item in docs:
            doc = _doc(item.get("doc_id", ""))
            if not _allowed(doc):
                continue
            ref = self._doc_ref(item, doc)
            ref.channel = "keyword"
            channel_ranks["keyword"].append(ref)
            refs.append(ref)

        # 向量命中必须与关键词/卡片走同一套过滤:
        # 否则 manual_only=True 时仍会返回非人工资料 (范围约束被绕过)
        for ref in vectors:
            doc = _doc(ref.source_id)
            if not _allowed(doc):
                outcome.dropped_out_of_scope += 1
                continue
            ref.channel = "vector"
            channel_ranks["vector"].append(ref)
            refs.append(ref)

        outcome.recall_channels = [name for name, items in channel_ranks.items() if items]
        outcome.channel_counts = {name: len(items) for name, items in channel_ranks.items()}

        fused = rrf_fuse([items for items in channel_ranks.values() if items])
        for ref in refs:
            ref.fusion_score = round(float(fused.get(id(ref), 0.0)), 6)
        refs.sort(key=lambda r: -(r.fusion_score or r.score))
        outcome.refs = self._dedup(refs)[:limit]
        outcome.covered = [r.source_id for r in outcome.refs if r.source_id]
        if not outcome.empty:
            outcome.covered = list(dict.fromkeys(outcome.covered))
        return outcome

    def _in_scope(self, doc: dict, manual_only: bool,
                  language: str = "", year_range: str = "") -> bool:
        """范围/权限过滤: 所有召回分支都必须经过这里。

        - `manual_only`: 只允许人工确认存在的资料 (最严格的权限约束);
        - `language` / `year_range`: 请求里声明的资料范围;
        - **doc 为空 (拿不到权威记录) 时按越范围处理**: 不可引用的资料不得进入结果,
          否则范围过滤会被"回查失败"绕过。
        """
        if not doc:
            return False
        if manual_only and not doc.get("manual_asserted"):
            return False
        if language:
            from src.kb.store import _language_matches

            if not _language_matches(str(doc.get("language") or ""), language):
                return False
        if year_range:
            from src.kb.store import _year_in_range

            if not _year_in_range(doc.get("year"), year_range):
                return False
        return True

    def _vector_hits(self, query: str, limit: int) -> list[SourceRef]:
        try:
            from src.rag.vector_store import (
                embedding_available,
                kb_collection_name,
                search_fulltext,
            )
            from src.utils.file_utils import get_timestamp

            if not embedding_available():
                return []
            hits = search_fulltext(query, k=limit,
                                   collection_name=kb_collection_name(self.topic))
        except Exception:  # noqa: BLE001
            return []
        refs: list[SourceRef] = []
        for hit in hits or []:
            title = hit.get("title", "")
            doc_id = ""
            if self._store:
                # 通过标题回查权威 doc_id: 向量层不带 ID, 必须补上才能被引用
                matches = [d for d in self._store.list_documents() if d.get("title") == title]
                if matches:
                    doc_id = matches[0].get("doc_id", "")
            chunk_index = hit.get("chunk_index", "")
            # chunk_id 用 "<doc_id>#<idx>": read() 据此精确回查入库时记录的字符范围与起止页
            chunk_id = f"{doc_id}#{chunk_index}" if doc_id else f"{title}#{chunk_index}"
            refs.append(SourceRef(
                source_id=doc_id, chunk_id=chunk_id,
                title=title, excerpt=(hit.get("text") or "")[:600],
                locator="向量召回片段 (需 read 回原文核对)", kind="chunk",
                score=float(hit.get("score") or 0.0), topic=self.topic,
                retrieved_at=get_timestamp(), channel="vector",
            ))
        return refs

    def _card_ref(self, item: dict, doc: dict) -> SourceRef:
        from src.utils.file_utils import get_timestamp

        return SourceRef(
            source_id=item.get("doc_id", ""), chunk_id=item.get("card_id", ""),
            title=item.get("title") or doc.get("title", ""),
            excerpt=(item.get("text") or "")[:600],
            locator=item.get("locator", ""), page=int(item.get("page") or 0),
            char_start=int(item.get("char_start", -1)), char_end=int(item.get("char_end", -1)),
            kind="card", card_type=item.get("card_type", ""),
            score=float(item.get("score") or 0.0), retrieved_at=get_timestamp(), topic=self.topic,
            year=str(doc.get("year", "")), doi=doc.get("doi", ""),
            doc_type=str(doc.get("doc_type", "")), credibility=str(doc.get("credibility", "")),
            peer_reviewed=bool(doc.get("peer_reviewed")),
            existence_verified=bool(doc.get("existence_verified")),
        )

    def document_ref(self, doc_id: str, *, query: str = "") -> SourceRef | None:
        """Open a known document, or locate the requested topic inside that document."""
        doc = self._store.get_document(doc_id) if self._store else None
        if not doc:
            return None
        from src.kb.passages import abstract_offset, passage_rank, passage_terms

        terms = passage_terms(query)
        abstract = str(doc.get("abstract") or "")
        offset = abstract_offset(abstract, terms)
        excerpt = abstract[offset:offset + 600]
        chunks = self._store.get_chunks(doc_id, limit=0 if query else 1)
        if chunks and query:
            best = max(chunks, key=lambda row: passage_rank(row["text"], terms, row.get("heading", "")))
            rank = passage_rank(best["text"], terms, best.get("heading", ""))
            chunks = [best] if rank[1] > 0 and rank >= passage_rank(excerpt, terms) else []
        if chunks:
            chunk = chunks[0]
            start, end = int(chunk.get("char_start", -1)), int(chunk.get("char_end", -1))
            page = int(chunk.get("page") or 0)
            return SourceRef(source_id=doc_id, chunk_id=f"{doc_id}#{chunk['idx']}",
                             title=doc.get("title", ""), excerpt=chunk.get("text", "")[:600],
                             locator=f"p{page} chars {start}-{end}" if page else f"chars {start}-{end}",
                             page=page, char_start=start, char_end=end, kind="chunk", topic=self.topic,
                             doi=doc.get("doi", ""), year=str(doc.get("year", "")))
        locator = (f"abstract chars {offset}-{offset + len(excerpt)}" if excerpt else
                   f"metadata: {doc.get('doi') or doc.get('url') or doc_id}")
        return self._doc_ref({"doc_id": doc_id, "text": excerpt, "locator": locator,
                              "char_start": offset if excerpt else -1,
                              "char_end": offset + len(excerpt) if excerpt else -1}, doc)

    def _doc_ref(self, item: dict, doc: dict) -> SourceRef:
        from src.utils.file_utils import get_timestamp

        return SourceRef(
            source_id=item.get("doc_id", ""), chunk_id="",
            title=item.get("title") or doc.get("title", ""),
            excerpt=(item.get("text") or "")[:600],
            locator=item.get("locator", ""), page=int(item.get("page") or 0),
            char_start=int(item.get("char_start", -1)), char_end=int(item.get("char_end", -1)),
            kind="doc", score=float(item.get("score") or 0.0),
            retrieved_at=get_timestamp(), topic=self.topic,
            year=str(doc.get("year", "")), doi=doc.get("doi", ""),
            doc_type=str(doc.get("doc_type", "")), credibility=str(doc.get("credibility", "")),
            peer_reviewed=bool(doc.get("peer_reviewed")),
            existence_verified=bool(doc.get("existence_verified")),
        )

    @staticmethod
    def _dedup(refs: list[SourceRef]) -> list[SourceRef]:
        seen: set[str] = set()
        out: list[SourceRef] = []
        for ref in refs:
            key = ref.chunk_id or f"{ref.source_id}|{ref.locator}|{ref.excerpt[:40]}"
            if key in seen:
                continue
            seen.add(key)
            out.append(ref)
        return out

    # 读取原文
    def _locate_by_chunk(self, doc_id: str, ref: SourceRef,
                         context_chars: int) -> dict | None:
        """按 `chunk_id` 的编号精确回查入库片段; 无编号或查不到时返回 None。"""
        chunk_id = ref.chunk_id or ""
        tail = chunk_id.rsplit("#", 1)[-1] if "#" in chunk_id else ""
        if not tail.isdigit():
            return None
        idx = int(tail)
        stored = self._store.get_chunk(doc_id, idx)
        if not stored:
            return None
        from src.kb.schema import Chunk
        chunk = Chunk(doc_id=doc_id, index=idx, **stored)
        window = chunk.text[:context_chars]
        # Chunk ranges are relative to their section. A locator for this chunk
        # cannot vouch for text from a neighbouring page or overlapping chunk.
        if chunk.char_start >= 0:
            chunk.char_end = chunk.char_start + len(window)
        return {"text": window, "page": chunk.page, "locator": chunk.locator() or f"chunk {idx}",
                "source_id": doc_id, "section_heading": "", "char_start": chunk.char_start,
                "char_end": chunk.char_end, "truncated": len(window) < len(chunk.text), "failure": ""}

    def read(self, ref: SourceRef, context_chars: int = 1200) -> dict:
        """Read one verifiable passage. Offsets describe exactly the returned text."""
        if not self._store:
            return {"text": "", "failure": "知识底座不可用", "source_id": ref.source_id}
        doc_id = ref.source_id
        if not doc_id:
            return {"text": "", "failure": "缺少 source_id, 无法回到原文", "locator": ref.locator}

        limit = max(1, context_chars)
        if ref.chunk_id.startswith(f"{doc_id}#"):
            exact = self._locate_by_chunk(doc_id, ref, limit)
            if exact is not None:
                return exact

        needle = (ref.excerpt or "").strip()
        abstract_ref = ref.locator.startswith("abstract chars ")
        located = self._store.locate(doc_id, needle) if needle and not abstract_ref else {}
        if located.get("match_scope") == "section":
            section = next((s for s in self._store.get_sections(doc_id)
                            if s["idx"] == located["section_index"]), None)
            if section:
                text = section["text"]
                start = max(0, located["char_start"] - max(0, min(limit // 3, limit - len(needle))))
                window = text[start:start + limit]
                end = start + len(window)
                page = section.get("page") or 0
                heading = section.get("heading") or ""
                locator = f"section {section['idx']} {heading} chars {start}-{end}".strip()
                return {"text": window, "page": page, "locator": f"p{page} / {locator}" if page else locator,
                        "source_id": doc_id, "section_heading": heading, "char_start": start, "char_end": end,
                        "truncated": start > 0 or end < len(text), "failure": ""}
        if located.get("match_scope") == "chunk":
            return self._locate_by_chunk(doc_id, SourceRef(chunk_id=f"{doc_id}#{located['chunk_index']}"), limit)

        # The keyword index concatenates title, authors, abstract and body. Its
        # offsets and lowercased search snippets are not source quotations.
        doc = self._store.get_document(doc_id) or {}
        abstract = str(doc.get("abstract") or "")
        start = ref.char_start if abstract_ref and ref.char_start >= 0 and ref.excerpt and (
            abstract.startswith(ref.excerpt, ref.char_start)) else 0
        excerpt = abstract[start:start + limit]
        return {"text": excerpt, "page": 0,
                "locator": f"abstract chars {start}-{start+len(excerpt)}" if excerpt else f"metadata: {doc_id}",
                "source_id": doc_id, "section_heading": "", "char_start": start if excerpt else -1,
                "char_end": start + len(excerpt) if excerpt else -1, "truncated": len(excerpt) < len(abstract),
                "failure": "未定位到匹配的全文；仅可核对已登记摘要" if excerpt else "仅检索到书目信息，未定位到可读原文"}

    # 解析来源真实性
    def resolve(self, ref: SourceRef) -> dict:
        """来源真实性/版本解析。不推断内容支持。"""
        if not self._store:
            return {"found": False, "failure": "知识底座不可用"}
        doc = self._store.get_document(ref.source_id) if ref.source_id else None
        if not doc:
            return {"found": False, "source_id": ref.source_id,
                    "failure": "权威库中无该来源记录"}
        from src.publication.references import BIBLIO_FIELDS
        return {
            **{key: doc.get(key, "") for key in BIBLIO_FIELDS},
            "found": True,
            "source_id": ref.source_id,
            "title": doc.get("title", ""),
            "authors": doc.get("authors", ""),
            "venue": doc.get("venue", ""),
            "url": doc.get("url", ""),
            "year": doc.get("year", ""),
            "doi": doc.get("doi", ""),
            "doc_type": doc.get("doc_type", ""),
            "credibility": doc.get("credibility", ""),
            "peer_reviewed": bool(doc.get("peer_reviewed")),
            "existence_verified": bool(doc.get("existence_verified")),
            "manual_asserted": bool(doc.get("manual_asserted")),
            "file_hash": (doc.get("identity") or {}).get("file_hash", ""),
            "parse_quality": doc.get("parse_quality", ""),
            "has_fulltext": bool(doc.get("has_fulltext")),
            # 该文档里"人阅读时不易察觉"的片段 (保留原文但需核对)
            "visibility_flags": list(doc.get("visibility_flags") or []),
            "version": doc.get("updated_at", ""),
            # 存在性 ≠ 内容支持 ≠ 当前适用性
            "note": "仅确认来源存在与版本; 是否支持当前命题须另行判定",
        }
