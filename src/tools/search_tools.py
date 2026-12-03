from __future__ import annotations

import os
import re as _re
import xml.etree.ElementTree as ET
from html import unescape

from langchain_core.tools import tool

from src.config import ARXIV_MAX_RESULTS, SEMANTIC_SCHOLAR_MAX_RESULTS
from src.utils.http_client import get_with_retry

ARXIV_API_URL = "https://export.arxiv.org/api/query"
SEMANTIC_SCHOLAR_SEARCH_URL = "https://api.semanticscholar.org/graph/v1/paper/search"
OPENALEX_API_KEY = os.getenv("OPENALEX_API_KEY", "")

MAX_QUERY_LEN = 100


def _index_error(name: str, exc: Exception) -> dict:
    status = getattr(getattr(exc, "response", None), "status_code", None)
    reason = f"HTTP {status}" if isinstance(status, int) else type(exc).__name__
    return {"source": name, "error": f"{name} 检索失败 ({reason})"}


def _clean_query(query: str) -> str:
    """清洗检索查询：截断超长文本、去 markdown 标记。

    下划线替换为空格（arXiv/S2/OpenAlex 按词索引）。
    """
    if not query:
        return ""
    # 去除 markdown 标记 (* # ` >), 保留词内容
    cleaned = _re.sub(r"[*#`>]", "", query)
    # 下划线 → 空格 (技术关键词 RF_fingerprinting → RF fingerprinting)
    cleaned = cleaned.replace("_", " ")
    cleaned = " ".join(cleaned.split())
    return cleaned[:MAX_QUERY_LEN]


def _clean_title(title: str) -> str:
    """去除 arXiv 预印本版标题的 "Pre-print:"/"Preprint:" 前缀

    该前缀导致预印本版与正式版被当成两篇不同论文 (审稿人判"重复引用")。
    """
    t = (title or "").strip()
    return _re.sub(r"^[Pp]re-?print\s*[:：]\s*", "", t)


def _norm_title(title: str) -> str:
    """标题归一化: 小写 + 去所有非字母数字，用于去重与匹配

    额外去除 "Pre-print:"/"Preprint:" 等前缀 (arXiv 预印本版与正式版
    常仅相差该前缀, 是同一工作, 必须合并去重)。
    """
    t = (title or "").lower()
    t = _re.sub(r"^\s*pre-?print\s*[:：]\s*", "", t)
    return _re.sub(r"[^a-z0-9\u4e00-\u9fff]", "", t)


def _dedup_key(paper: dict) -> str:
    """论文去重键: 优先 DOI，否则归一化标题"""
    doi = (paper.get("doi") or "").strip().lower()
    if doi:
        return f"doi:{doi}"
    norm = _norm_title(paper.get("title", ""))
    if norm:
        return f"title:{norm}"
    return f"url:{paper.get('url', '')}"


def merge_papers(existing: list[dict], found: list[dict]) -> list[dict]:
    """合并论文列表，按 DOI **或** 归一化标题去重。

    关键: 同一篇论文的 arXiv 版(无 DOI, 以标题为键)与正式版(有 DOI, 以 DOI 为键)
    会被旧逻辑判为两篇。这里同时维护 DOI 集合与标题集合, 任一命中即去重。
    """
    from src.publication.references import normalize_doi
    for p in found:
        if "error" in p or not p.get("title"):
            continue
        p = {**p, "title": _clean_title(p.get("title", ""))}
        doi = normalize_doi(p.get("doi", "")).lower()
        norm = _norm_title(p.get("title", ""))
        duplicate = next((old for old in existing if
                          (doi and normalize_doi(old.get("doi", "")).lower() == doi)
                          or (norm and (not doi or not old.get("doi"))
                              and _norm_title(old.get("title", "")) == norm)), None)
        if duplicate is not None:
            if p.get("api_source") == "Crossref" and p.get("abstract") and not duplicate.get("abstract"):
                duplicate["abstract_provider"] = "Crossref"
            # Prefer a publication candidate, but keep the real excerpt and preprint link.
            formal = bool(p.get("published") and "arxiv" not in str(p.get("venue", "")).lower()
                          and not doi.startswith("10.48550/arxiv"))
            if "arxiv" in str(duplicate.get("url", "")):
                duplicate.setdefault("preprint_url", duplicate["url"])
            try:
                duplicate["citations"] = max(int(duplicate.get("citations") or 0),
                                             int(p.get("citations") or 0))
            except (TypeError, ValueError):
                pass
            for key, value in p.items():
                if value and (not duplicate.get(key) or (formal and key in {
                        "doi", "url", "venue", "year", "authors", "published", "publication_type",
                        "volume", "issue", "pages", "publisher", "pdf_url"})):
                    duplicate[key] = value
            continue
        existing.append(p)
    return existing


def dedup_papers(papers: list[dict]) -> list[dict]:
    """对已有论文列表去重 (按 DOI 或归一化标题), 保持原相对顺序。

    用于最终可信清单组装前的兜底去重: 检索/补录多路径合并后,
    同一篇文献可能以不同编号重复出现 (如 [38]/[51])。
    """
    from src.kb.identity import normalize_doi

    seen_dois: set[str] = set()
    title_indexes: dict[str, int] = {}
    out: list[dict] = []
    for p in papers:
        doi = normalize_doi(p.get("doi") or "")
        norm = _norm_title(p.get("title", ""))
        if doi and doi in seen_dois:
            continue
        if norm in title_indexes:
            index = title_indexes[norm]
            if not doi:
                continue
            if not out[index].get("doi"):
                out[index] = p
                seen_dois.add(doi)
                continue
        if doi:
            seen_dois.add(doi)
        if norm:
            title_indexes[norm] = len(out)
        out.append(p)
    return out


@tool
def arxiv_search(query: str, max_results: int = 20) -> list[dict]:
    """Search arXiv for papers matching a query string.

    服务或响应解析失败时返回带来源的错误条目。
    """
    query = _clean_query(query)
    from src.kb.publication import tokens
    parts = sorted(tokens(query))[:6] + _re.findall(r"\b\d{2,4}\b", query)[:2]
    params = {
        "search_query": " AND ".join(f'all:"{part}"' for part in parts) if parts else f'all:"{query}"',
        "start": 0,
        "max_results": min(max_results, ARXIV_MAX_RESULTS),
        "sortBy": "relevance",
        "sortOrder": "descending",
    }

    try:
        response = get_with_retry(ARXIV_API_URL, params=params, read_timeout=30)
    except Exception as exc:
        return [_index_error("arXiv", exc)]

    try:
        ns = {
            "atom": "http://www.w3.org/2005/Atom",
            "arxiv": "http://arxiv.org/schemas/atom",
        }
        root = ET.fromstring(response.text)
    except ET.ParseError:
        return [{"source": "arXiv", "error": "arXiv 返回的响应无法解析"}]
    papers = []
    for entry in root.findall("atom:entry", ns):
        title_el = entry.find("atom:title", ns)
        title = " ".join(title_el.text.split()) if title_el is not None and title_el.text else ""

        authors = []
        for author in entry.findall("atom:author", ns):
            name_el = author.find("atom:name", ns)
            if name_el is not None and name_el.text:
                authors.append(name_el.text)

        summary_el = entry.find("atom:summary", ns)
        abstract = " ".join(summary_el.text.split()) if summary_el is not None and summary_el.text else ""

        link_el = entry.find("atom:id", ns)
        url = link_el.text.strip() if link_el is not None and link_el.text else ""

        published_el = entry.find("atom:published", ns)
        year = published_el.text[:4] if published_el is not None and published_el.text else ""

        papers.append({
            "title": title,
            "authors": ", ".join(authors),
            "year": year,
            "source": "arXiv",
            "api_source": "arXiv",
            "abstract": abstract[:1000],
            "citations": 0,
            "url": url,
            "doi": (entry.findtext("arxiv:doi", default="", namespaces=ns) or ""),
            "publication_doi": (entry.findtext("arxiv:doi", default="", namespaces=ns) or ""),
            "journal_ref": (entry.findtext("arxiv:journal_ref", default="", namespaces=ns) or ""),
            "bibtex": _to_bibtex(title, authors, year, url),
            "published": False,  # arXiv 记录不含发表信息, precheck 阶段解析
        })

    return papers


@tool
def semantic_scholar_search(query: str, max_results: int = 20) -> list[dict]:
    """Search Semantic Scholar for papers matching a query."""
    query = _clean_query(query)
    params = {
        "query": query,
        "limit": min(max_results, SEMANTIC_SCHOLAR_MAX_RESULTS),
        "fields": "title,authors,year,abstract,citationCount,externalIds,url,publicationVenue,citationStyles",
    }
    headers = {"Accept": "application/json"}
    if key := os.getenv("SEMANTIC_SCHOLAR_API_KEY"):
        headers["x-api-key"] = key

    try:
        response = get_with_retry(
            SEMANTIC_SCHOLAR_SEARCH_URL, params=params, headers=headers, read_timeout=30
        )
        data = response.json()
    except Exception as exc:
        return [_index_error("Semantic Scholar", exc)]

    papers = []
    for item in data.get("data", []):
        authors_list = item.get("authors") or []
        authors = ", ".join(a.get("name", "") for a in authors_list[:5])
        year = str(item.get("year") or "")
        url = item.get("url", "")
        external_ids = item.get("externalIds") or {}
        arxiv_id = external_ids.get("ArXiv") or ""
        bibtex = ((item.get("citationStyles") or {}).get("bibtex", "") or "").strip()
        venue = (item.get("publicationVenue") or {}).get("name", "") or ""

        papers.append({
            "title": item.get("title", ""),
            "authors": authors,
            "year": year,
            "source": venue or "Semantic Scholar",
            "venue": venue,
            "api_source": "Semantic Scholar",
            "abstract": (item.get("abstract") or "")[:1000],
            "citations": item.get("citationCount", 0),
            "url": url or (f"https://arxiv.org/abs/{arxiv_id}" if arxiv_id else ""),
            "arxiv_id": arxiv_id,  # 独立保存, 供 PDF 下载节点构造 arXiv 链接
            "doi": external_ids.get("DOI") or "",
            "bibtex": bibtex,
            "published": bool(venue),
        })

    return papers


def _openalex_abstract(inverted_index) -> str:
    r"""OpenAlex 的摘要倒排索引 -> 可读文本。

    形态是 `{"word": [位置, …], …}` (OpenAlex 出于版权只给倒排形式)。
    还原方式: 把 (位置, 词) 全部摊平后按位置排序拼回。
    拿不到就返回空串 —— 调用方据此判断"命中只有标题"。
    """
    if not isinstance(inverted_index, dict) or not inverted_index:
        return ""
    positions: dict[int, str] = {}
    for word, index_list in inverted_index.items():
        for index in (index_list or []):
            if isinstance(index, int):
                positions[index] = word
    if not positions:
        return ""
    return " ".join(positions[key] for key in sorted(positions))


@tool
def openalex_search(query: str, max_results: int = 20) -> list[dict]:
    """Search OpenAlex for papers. 支持中英文查询，覆盖部分中文期刊文献。

    OpenAlex 2025 起按用量计费, 免费层日预算耗尽返回 429。
    配置 OPENALEX_API_KEY 可获礼貌池更高额度。
    """
    query = _clean_query(query)
    params = {
        "search": query,
        "per-page": min(max_results, 50),
        # `abstract_inverted_index`: OpenAlex 的摘要以"词 -> 位置列表"倒排形式给出。
        # 必须取它, 否则命中只有标题 —— 而引用守门要求"可定位引文"
        # (`quote_is_locatable`), 没有摘要就永远判不成可引用 (实测: 检索到了却一条
        # 也引不了)。摘要里通常就写着定理名与定理陈述, 是核对该定理最直接的依据。
        "select": ("id,title,authorships,publication_year,doi,primary_location,"
                   "cited_by_count,abstract_inverted_index,type,locations,biblio,is_retracted"),
    }
    if OPENALEX_API_KEY:
        params["api_key"] = OPENALEX_API_KEY
    try:
        resp = get_with_retry(
            "https://api.openalex.org/works",
            params=params,
            headers={"User-Agent": "AIR-AIResearch/0.1 (mailto:contact@example.com)"},
            read_timeout=30,
        )
        data = resp.json()
    except Exception as exc:
        return [_index_error("OpenAlex", exc)]

    papers = []
    for item in data.get("results", []):
        authors = ", ".join(
            a.get("author", {}).get("display_name", "")
            for a in item.get("authorships", [])
            if a.get("author", {}).get("display_name")
        )
        loc = next((location for location in item.get("locations") or []
                    if location.get("is_published")
                    and (location.get("source") or {}).get("type") != "repository"),
                   item.get("primary_location") or {})
        source = loc.get("source") or {}
        venue = source.get("display_name", "") or ""
        # 预印本时 primary_location 可能是 arXiv, 从 landing_page_url 提取 arXiv ID
        from src.tools.pdf_fetcher import extract_arxiv_id

        arxiv_id = extract_arxiv_id(loc.get("landing_page_url", "") or "")
        # OpenAlex work ID (`https://openalex.org/W123` -> `W123`): 与 DOI 并列的稳定
        # 身份。此前没写这个字段, 而 `src/kb/identity.py` 把 OpenAlex ID 当作去重键之一
        # (DOI > hash > OpenAlex ID > 标题+首作者+年份), 于是 S2 限流时去重能力打折。
        openalex_id = (item.get("id", "") or "").rstrip("/").rsplit("/", 1)[-1]
        papers.append({
            "title": item.get("title", ""),
            "authors": authors,
            "year": str(item.get("publication_year", "")),
            "source": venue or "OpenAlex",
            "venue": venue,
            "api_source": "OpenAlex",
            "abstract": _openalex_abstract(item.get("abstract_inverted_index")),
            "citations": item.get("cited_by_count", 0),
            "retracted": bool(item.get("is_retracted")),
            "url": item.get("doi", "") or f"https://openalex.org/works/{openalex_id}",
            "arxiv_id": arxiv_id,  # 独立保存, 供 PDF 下载节点构造 arXiv 链接
            "doi": item.get("doi", "") or "",
            "openalex_id": openalex_id,
            "bibtex": "",
            "published": bool(loc.get("is_published") and source.get("type") != "repository"
                              and not item.get("is_retracted")),
            "publication_type": {"article": "journal-article"}.get(item.get("type"), item.get("type", "")),
            "volume": (item.get("biblio") or {}).get("volume") or "",
            "issue": (item.get("biblio") or {}).get("issue") or "",
            "pages": "-".join(str((item.get("biblio") or {})[k]) for k in ("first_page", "last_page")
                              if (item.get("biblio") or {}).get(k)),
            "pdf_url": loc.get("pdf_url") or "",
        })

    return papers


def _crossref_search(query: str, max_results: int) -> list[dict]:
    """Discover records in a separate index; publication and claim checks run after selection."""
    from src.kb.publication import _crossref
    response = get_with_retry("https://api.crossref.org/works", params={
        "query": _clean_query(query), "rows": min(max_results, 30)}, read_timeout=15, max_retries=1)
    papers = []
    for item in response.json()["message"]["items"]:
        if not item.get("DOI") or not item.get("title"):
            continue
        record = _crossref(item)
        # A search hit still has to pass our publication verification. Only keep discovery fields.
        paper = {key: record[key] for key in (
            "title", "authors", "year", "venue", "doi", "url", "publication_type", "volume", "issue", "pages")}
        abstract = _re.sub(r"</?(?:[\w.-]+:)?[a-zA-Z][\w.-]*(?:\s+[^<>]*)?/?>", " ", item.get("abstract") or "")
        papers.append({**paper, "api_source": "Crossref", "source": record["venue"] or "Crossref",
                       "abstract": " ".join(unescape(abstract).split()),
                       "citations": item.get("is-referenced-by-count", 0)})
    return papers


@tool
def search_all_sources(query: str, max_results: int = 20) -> list[dict]:
    """Search arXiv, Semantic Scholar and OpenAlex; try Crossref if index failures leave no abstract.

    OpenAlex 支持中文关键词，可补充中文期刊文献。
    注意: 本函数为原始实现, 由 @tool 包装的 search_all_sources_tool 对外暴露。
    代码内部调用请使用本函数 (或 .func 属性)。
    """
    # @tool 装饰后这些函数变成 StructuredTool, 需通过 .func 访问原始实现
    arxiv_fn = arxiv_search.func if hasattr(arxiv_search, "func") else arxiv_search
    ss_fn = semantic_scholar_search.func if hasattr(semantic_scholar_search, "func") else semantic_scholar_search
    oa_fn = openalex_search.func if hasattr(openalex_search, "func") else openalex_search

    merged: list[dict] = []
    errors = []
    completed = 0
    for name, search in (("arXiv", arxiv_fn), ("Semantic Scholar", ss_fn), ("OpenAlex", oa_fn)):
        try:
            rows = search(query, max_results)
        except Exception as exc:
            rows = [_index_error(name, exc)]
        failures = [row for row in rows if row.get("error")]
        errors.extend(failures)
        if not failures or any(row.get("title") for row in rows):
            completed += 1
        merge_papers(merged, rows)
    if errors and max_results > 0 and not any(row.get("abstract") and not row.get("retracted") for row in merged):
        from src.utils.network_budget import network_allowed
        if network_allowed():
            try:
                merge_papers(merged, _crossref_search(query, max_results))
                completed += 1
            except Exception as exc:
                errors.append(_index_error("Crossref", exc))
    if not completed:
        raise RuntimeError("；".join(str(row["error"]) for row in errors))
    return [*merged, *errors]


def _to_bibtex(title: str, authors: list[str], year: str, url: str) -> str:
    key = f"arxiv{year}_{authors[0].split()[-1] if authors else 'unknown'}"
    author_str = " and ".join(authors)
    arxiv_id = url.split("/")[-1] if "/" in url else url
    return (
        f"@misc{{{key},\n"
        f"  title = {{{title}}},\n"
        f"  author = {{{author_str}}},\n"
        f"  year = {{{year}}},\n"
        f"  eprint = {{{arxiv_id}}},\n"
        f"  archivePrefix = {{arXiv}},\n"
        f"}}"
    )
