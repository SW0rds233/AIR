from __future__ import annotations

"""子智能体的受控工具集。"""

from typing import Any

from src.agents.runtime import SourceReading, ToolSpec, tool_spec

__all__ = [
    "evidence_tools",
    "figure_tools",
    "latex_tool",
    "math_tools",
    "readonly_data_tools",
    "stats_tools",
]


def _single_index_search(tool, query: str, limit: int) -> list[dict]:
    search = getattr(tool, "func", tool)
    rows = list(search(query, limit) or [])
    if rows and all(row.get("error") for row in rows):
        raise RuntimeError("；".join(str(row["error"]) for row in rows))
    return rows


def _arxiv(query: str, max_results: int = 10) -> list[dict]:
    from src.tools.search_tools import arxiv_search

    return _single_index_search(arxiv_search, query, max_results)


def _openalex(query: str, max_results: int = 10) -> list[dict]:
    from src.tools.search_tools import openalex_search

    return _single_index_search(openalex_search, query, max_results)


def _semantic_scholar(query: str, max_results: int = 10) -> list[dict]:
    from src.tools.search_tools import semantic_scholar_search

    return _single_index_search(semantic_scholar_search, query, max_results)


def _search_all(query: str, max_results: int = 10) -> list[dict]:
    from src.tools.search_tools import search_all_sources

    fn = getattr(search_all_sources, "func", search_all_sources)
    return list(fn(query, max_results) or [])


def _format_papers(papers: Any) -> str:
    rows = [paper for paper in (papers or []) if not paper.get("error") and paper.get("title")]
    failures = [str(paper["error"]) for paper in (papers or []) if paper.get("error")]
    lines = [f"检索到 {len(rows)} 条:"]
    lines.extend(f"检索通道失败: {error}" for error in failures)
    for index, paper in enumerate(rows[:25], 1):
        abstract = str(paper.get("abstract") or "")[:240]
        lines.append(
            f"{index}. {paper.get('title', '')} | {paper.get('year', '')} | "
            f"{paper.get('venue') or paper.get('source', '')} | 被引 {paper.get('citations', 0)}")
        identifier = paper.get("doi") or paper.get("url") or paper.get("arxiv_id")
        if identifier:
            lines.append(f"   标识: {identifier}")
        if abstract:
            lines.append(f"   摘要: {abstract}")
    return "\n".join(lines)


def evidence_tools() -> list[ToolSpec]:
    """检索与资料接入类工具 (EvidenceAgent)。

    检索后端不设固定年份或最低篇数；角色按研究缺口决定查询与停止条件。
    """
    return [
        tool_spec("search_all_sources", _search_all,
                  description="同时检索 arXiv / Semantic Scholar / OpenAlex",
                  read_scope="tools:search", evidential=True, formatter=_format_papers),
        tool_spec("arxiv_search", _arxiv, description="按关键词检索 arXiv 预印本",
                  read_scope="tools:search", evidential=True, formatter=_format_papers),
        tool_spec("openalex_search", _openalex,
                  description="按关键词检索 OpenAlex (支持中文关键词)",
                  read_scope="tools:search", evidential=True, formatter=_format_papers),
        tool_spec("semantic_scholar_search", _semantic_scholar,
                  description="按关键词检索 Semantic Scholar",
                  read_scope="tools:search", evidential=True, formatter=_format_papers),
        tool_spec("search_local_kb", _search_local_kb,
                  description="在已授权资料库内检索可定位片段 (返回来源 id/定位/片段)",
                  read_scope="sources", evidential=True),
        tool_spec("read_source", _read_source_material,
                  description="按来源 id 回原文取上下文 (返回定位与片段)",
                  read_scope="fulltext", evidential=True),
    ]


def bind_library_tools(tools: list[ToolSpec], topics: list[str]) -> list[ToolSpec]:
    """Search/read across the task's authorized libraries when no topic is given."""
    from dataclasses import replace
    from functools import wraps
    allowed = tuple(dict.fromkeys(topic for topic in topics if topic))

    def scoped(fn):
        @wraps(fn)
        def call(*args, **kwargs):
            requested = str(kwargs.get("topic") or "")
            if requested and requested not in allowed:
                raise PermissionError(f"资料库 {requested!r} 未授权给当前任务")
            selected = (requested,) if requested else allowed
            if not selected:
                raise PermissionError("当前任务没有已授权资料库")
            outputs = []
            failures = []
            materials = []
            for topic in selected:
                try:
                    result = fn(*args, **{**kwargs, "topic": topic})
                except Exception as error:
                    failures.append(f"资料库 {topic} 读取失败: {error}")
                    continue
                if isinstance(result, SourceReading):
                    materials.extend(result.materials)
                    result = result.text
                outputs.append(f"资料库 {topic}\n{result}" if len(allowed) > 1 else str(result))
            if not outputs:
                raise LookupError("；".join(failures))
            text = "\n\n".join([*outputs, *failures])
            return SourceReading(text, materials) if materials else text
        return call

    return [replace(spec, fn=scoped(spec.fn),
                    default_arguments={**spec.default_arguments, "topic": "" if len(allowed) != 1 else allowed[0]},
                    description=spec.description + "；省略 topic 时检索/读取所有已授权库，结果标明来源库")
            if spec.name in {"search_local_kb", "read_source"} else spec for spec in tools]


def _search_local_kb(query: str, topic: str = "", limit: int = 8) -> str:
    from src.kb.service import KnowledgeService, RetrievalRequest

    service = KnowledgeService(topic, create_if_missing=False)
    try:
        if not service.usable:
            raise LookupError(f"资料库 {topic!r} 不可用或为空: 没有可检索的已登记资料")
        outcome = service.search(RetrievalRequest(query=query, max_results=limit))
        if outcome.failures and not outcome.refs:
            raise LookupError("检索未取得可定位来源：" + "；".join(map(str, outcome.failures)))
        result = _format_refs(outcome.refs)
        if outcome.failures:
            result += "\n部分检索通道失败: " + "; ".join(str(f) for f in outcome.failures)
        return result
    finally:
        if service.store is not None:
            service.store.close()


def _format_refs(refs: Any) -> str:
    rows = list(refs or [])
    if not rows:
        return "没有命中可定位来源 (这不等于该结论不成立)"
    lines = [f"命中 {len(rows)} 条可定位来源:"]
    for index, ref in enumerate(rows, 1):
        locatable = "可定位" if getattr(ref, "is_locatable", lambda: False)() else "无定位"
        lines.append(
            f"{index}. [{ref.kind}] {ref.title} @ {ref.locator or '(无定位)'} "
            f"({locatable}) id={ref.source_id} topic={getattr(ref, 'topic', '')}")
        excerpt = str(getattr(ref, "excerpt", "") or "")[:240]
        if excerpt:
            lines.append(f"   片段: {excerpt}")
    return "\n".join(lines)


def _read_source(source_id: str, topic: str = "", context_chars: int = 1200,
                 query: str = "") -> str:
    return _read_source_material(source_id, topic, context_chars, query).text


def _read_source_material(source_id: str, topic: str = "", context_chars: int = 1200,
                          query: str = "") -> SourceReading:
    from src.kb.bridge import ref_to_evidence
    from src.kb.service import KnowledgeService, RetrievalRequest

    service = KnowledgeService(topic, create_if_missing=False)
    try:
        if not service.usable:
            raise LookupError(f"资料库 {topic!r} 不可用，无法回原文")
        from src.kb.passages import passage_rank, passage_terms
        context_chars = max(200, min(int(context_chars), 12000))
        ref = service.document_ref(source_id, query=query)
        resolved = None
        if query and ref and ref.kind != "chunk" and not passage_rank(
                ref.excerpt, passage_terms(query), ref.locator)[1]:
            # Preserve semantic recall for paraphrases across languages. A
            # library-wide title hit alone cannot locate a passage in this source.
            outcome = service.search(RetrievalRequest(query=query, max_results=20))
            for item in outcome.refs:
                if item.source_id != source_id or item.kind not in {"chunk", "card"}:
                    continue
                candidate = service.read(item, context_chars=context_chars)
                if passage_rank(candidate.get("text", ""), set(), candidate.get("locator", ""))[0] > 0:
                    ref, resolved = item, candidate
                    break
        if ref is None:
            raise LookupError(f"来源 {source_id} 未登记，无法读取")
        if resolved is None:
            resolved = service.read(ref, context_chars=context_chars)
        locator = resolved.get("locator", "")
        text = str(resolved.get("text") or "")
        if not text.strip():
            raise LookupError(f"来源 {source_id} 缺少可读取的原文或摘要")
        from src.kb.text_quality import text_quality_issues
        quality = text_quality_issues(text)
        if quality:
            raise ValueError(f"来源 {source_id} @ {locator} 原文不可读：" + "；".join(quality))
        limitation = str(resolved.get("failure") or "")
        display = f"来源 {source_id} @ {locator}\n{text[:context_chars]}\n核读限制: {limitation or '当前仅展示原文片段，请核对结论的条件和适用范围'}"
        item = ref_to_evidence(service, ref, read=resolved)
        if query:
            item.retrieval_queries = [query]
        return SourceReading(display, [item])
    finally:
        if service.store is not None:
            service.store.close()


def readonly_data_tools() -> list[ToolSpec]:
    """只读数据源工具 (检索的数据任务 / 验证方案)。"""
    return [
        tool_spec("describe_dataset", _describe_source,
                  description="描述只读数据源的结构 (表/列/单位/缺失/快照 hash)",
                  read_scope="tools:readonly_data", evidential=True),
        tool_spec("load_dataset_rows", _load_rows,
                  description="按行读取只读数据源 (受行列上限与授权根限制)",
                  read_scope="tools:readonly_data", evidential=True),
    ]


def _describe_source(data_ref: str) -> str:
    from src.kb.adapters.readonly_data import describe_source

    schema = describe_source(data_ref)
    return schema.describe()


def _load_rows(data_ref: str, limit: int = 20) -> str:
    from src.kb.adapters.readonly_data import load_rows

    rows, reason, meta = load_rows(data_ref, limit=limit)
    if reason:
        return f"读取失败: {reason}"
    return (f"快照 {meta.get('snapshot_hash', '')[:12]} | 行 {len(rows)}\n"
            + "\n".join(str(row) for row in rows[:limit]))


#: 每个核验工具的**操作契约**: 工具名 -> (适配器, 操作, 参数映射)。
#: 为什么把操作名写死成契约而不是让调用方随便传: 审计复现过 G10 —— 工具用
#: `operation="check"` 调 SymPy/Z3, 而两个适配器的 `OPERATIONS` 表里**没有** `check`,
#: 于是每次调用都返回 `unsupported`, 却又看起来像"执行过了"。参数名同样错过:
#: 统计工具传 `column`, 适配器读的是 `outcome_col`, 于是报"缺少 outcome_col"。
#: 这张表在**导入时**与适配器的真实 `OPERATIONS` 对照 (见 `_assert_operation_supported`),
#: 因此适配器改名会让这里立刻失败, 而不是等运行到才静默返回 unsupported。
VERIFICATION_TOOLS: dict[str, tuple[str, str]] = {
    "check_symbolic": ("sympy", "prove_identity"),
    "solve_constraints": ("z3", "check_satisfiable"),
    "describe_statistics": ("stats", "describe"),
}


def _assert_operation_supported(tool: str) -> str:
    """核对工具声明的操作确实被适配器支持; 返回操作名。

    失败即抛 —— 这是**装配期**错误 (代码与适配器不一致), 不该拖到用户任务里变成一句
    "unsupported"。
    """
    import importlib

    adapter_name, operation = VERIFICATION_TOOLS[tool]
    module = importlib.import_module(f"src.verification.{adapter_name}_adapter")
    operations = getattr(module, "OPERATIONS", {})
    if operation not in operations:
        raise RuntimeError(
            f"核验工具 {tool} 声明的操作 {operation!r} 不被 {adapter_name} 适配器支持"
            f" (可用: {', '.join(sorted(operations))})")
    return operation


def _format_verification(tool: str, result: Any) -> str:
    """把 `VerificationResult` 呈现给模型时**保留**状态、证书与输入 hash。

    返回输入 hash 与证书摘要，供角色引用；完整结果由判定层保存。
    """
    status = getattr(result, "status", None)
    status_value = getattr(status, "value", None) or str(status or "")
    parts = [f"{status_value}: {getattr(result, 'detail', '') or ''}"]
    certificate = getattr(result, "certificate", None)
    if certificate:
        parts.append(f"证书: {str(certificate)[:400]}")
    input_hash = getattr(result, "input_hash", "") or getattr(result, "request_hash", "")
    if input_hash:
        parts.append(f"输入 hash: {input_hash}")
    parts.append(f"工具: {tool}")
    # 明确区分"不可用"与"证伪": 前者是环境问题, 不能当成结论
    if status_value == "unavailable":
        parts.append("提示: 该工具当前不可用, 这条结果不能作为结论依据")
    elif status_value == "unsupported":
        parts.append("提示: 该操作不被支持, 这条结果不能作为结论依据")
    return "\n".join(part for part in parts if part)


def _split_relation(expression: str, relation: str) -> tuple[str, str, str]:
    """把 `"lhs == rhs"` / `"lhs >= rhs"` 拆成适配器要的 `(lhs, rhs, relation)`。

    适配器读的是 `lhs` / `rhs` 两个字段 (见 `sympy_adapter.op_prove_identity`), 而模型
    自然会说"证明 (x+1)^2 = x^2+2x+1"。工具层负责这层翻译, 否则传 `expression` 进去
    会得到 `KeyError: 'lhs'`。
    """
    text = str(expression or "").strip()
    wanted = str(relation or "").strip() or "=="
    # 关系符按长度降序匹配, 避免 `>=` 被 `>` 抢先切开
    for symbol in ("==", ">=", "<=", "!=", "=", ">", "<"):
        index = text.find(symbol)
        if index > 0:
            lhs = text[:index].strip()
            rhs = text[index + len(symbol):].strip()
            if not lhs or not rhs:
                break
            resolved = wanted
            if symbol == "=":
                resolved = "=="
            elif symbol == "!=":
                # 适配器没有"不等"操作: 明确不支持, 不猜成别的
                raise ValueError("不支持的关系 != (可选用 == / >= / > / <= / <)")
            if resolved == "==" and symbol in (">=", ">", "<=", "<"):
                resolved = symbol
            return lhs, rhs, resolved
    # 没有关系符: 按"求值为 0"处理 (例如传进来一个差式)
    return text, "0", wanted


def _declared_variables(names: list[str], explicit: str = "") -> dict[str, str]:
    """构造 Z3 适配器要的变量声明 (`{"x": "Real"}`)。

    适配器读的是**映射**而不是列表: 传列表会得到"未声明变量 x"。
    """
    declared: dict[str, str] = {}
    for name in [*names, *_names_in(explicit)]:
        if name and name not in declared:
            declared[name] = "Real"
    return declared


def _names_in(text: str) -> list[str]:
    """从表达式/变量串里挑出变量名 (排除纯数字与已知函数名)。"""
    import re

    reserved = {"True", "False", "None", "Int", "Real", "Bool"}
    found = re.findall(r"[A-Za-z_][A-Za-z_0-9]*", str(text or ""))
    return [name for name in found if name not in reserved and not name.isdigit()]


def math_tools() -> list[ToolSpec]:
    """符号/约束核验工具 (推理角色请求, 由判定层执行)。"""
    return [
        tool_spec("check_symbolic", _check_symbolic,
                  description="用 SymPy 核验一条符号等式/不等式 (返回证书或反例)",
                  read_scope="tools:math", evidential=True),
        tool_spec("solve_constraints", _solve_constraints,
                  description="用 Z3 判定约束可满足性 (返回模型或不可满足)",
                  read_scope="tools:math", evidential=True),
    ]


def _check_symbolic(expression: str, variables: str = "",
                    relation: str = "==") -> str:
    """核验一条符号命题。

    关系符决定用哪个**真实支持**的操作: `==` 走 `prove_identity`,
    `>=`/`>`/`<=`/`<` 走 `prove_inequality`。
    """
    from src.verification.runner import run_request

    try:
        lhs, rhs, resolved = _split_relation(expression, relation)
    except ValueError as exc:
        return f"unsupported: {exc}"
    operation = ("prove_inequality"
                 if resolved in (">=", ">", "<=", "<") else "prove_identity")
    if operation not in _adapter_operations("sympy"):
        raise RuntimeError(f"sympy 适配器不支持 {operation}")
    result = run_request("sympy", operation, {
        "lhs": lhs,
        "rhs": rhs,
        "relation": resolved,
        # 适配器读 `assumptions` (符号域声明); 不传会拿到 None 并在内部报错
        "assumptions": {},
        "variables": [v.strip() for v in str(variables).split(",") if v.strip()]
                     or _names_in(f"{lhs} {rhs}"),
    })
    return _format_verification("check_symbolic", result)


def _adapter_operations(adapter: str) -> dict:
    import importlib

    return dict(getattr(importlib.import_module(f"src.verification.{adapter}_adapter"),
                        "OPERATIONS", {}))


def _solve_constraints(constraints: str, variables: str = "") -> str:
    """判定约束是否可满足 (Z3 的真实操作是 `check_satisfiable`)。

    `variables` 可留空 —— 留空时从约束文本里推断变量名并按实数域声明。
    """
    from src.verification.runner import run_request

    lines = [c.strip() for c in str(constraints).splitlines() if c.strip()]
    operation = _assert_operation_supported("solve_constraints")
    result = run_request("z3", operation, {
        "constraints": lines,
        "variables": _declared_variables([], str(variables) or " ".join(lines)),
    })
    return _format_verification("solve_constraints", result)


def stats_tools() -> list[ToolSpec]:
    return [
        tool_spec("describe_statistics", _stats,
                  description="对只读数据列做描述统计 (不产生因果结论)",
                  read_scope="tools:stats", evidential=True),
    ]


def _stats(data_ref: str, column: str) -> str:
    """描述统计。

    参数名必须是适配器读的那个 (`outcome_col`), 不是 `column` —— 传错会得到
    "缺少 outcome_col" 这种**看起来像数据问题**的错误。
    """
    from src.verification.runner import run_request

    operation = _assert_operation_supported("describe_statistics")
    result = run_request("stats", operation,
                         {"data_ref": data_ref, "outcome_col": column})
    return _format_verification("describe_statistics", result)


def figure_tools(grant: Any = None, sources: dict[str, int] | None = None) -> list[ToolSpec]:
    """绘图工具 (声明式 FigureSpec)。

    `grant` / `sources` 由调用方 (FigureAgent) 注入: 工具与服务必须用**同一套**
    来源登记表与权限令牌, 否则模型可以通过工具绕开"来源/单位/权限先校验"
。工具自身的 `read_scope`/`capability` 仍由 ToolLoop 独立检查。
    """
    def _render(spec: dict) -> str:
        from src.agents.figures import render_figure_spec

        outcome = render_figure_spec(dict(spec or {}), sources=sources, grant=grant)
        return outcome.get("message", "") or str(outcome)

    return [
        tool_spec("render_figure", _render,
                  description="按声明式 FigureSpec 渲染一张图 (受任务产物目录限制)",
                  read_scope="tools:figure", capability="propose_figure"),
    ]


def latex_tool() -> ToolSpec:
    return tool_spec("compile_latex", _compile_latex,
                     description="在任务产物目录内编译 .tex 为 PDF",
                     read_scope="tools:latex")


def _compile_latex(tex_path: str, workdir: str = "") -> str:
    from src.publication.compiler import compile_latex

    ok, log = compile_latex(tex_path, workdir or None)
    return f"{'编译成功' if ok else '编译失败'}: {log[:800]}"
