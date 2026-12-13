from __future__ import annotations

"""ReasoningAgent 推理与结论综合。"""

import re
from typing import Any

from pydantic import ValidationError

from src.agents.base import (
    AgentBase,
    as_list_of_str,
    build_proposal,
    clip,
    context_summary,
    extract_json,
    task_intent,
)
from src.agents.protocol import (
    AgentResult,
    AgentTask,
    ChangeProposal,
    ContextPack,
    NeedKind,
    ObjectRef,
    ResearchNeed,
    UsageRecord,
)
from src.agents.runtime import AgentRuntime, ToolSpec
from src.agents.tools import evidence_tools, math_tools

__all__ = ["ReasoningAgent", "classify_strategy"]


#: 推理策略。`synthesis` 是综述/机理类问题的默认策略; `derivation` 走形式化核验。
STRATEGIES: tuple[str, ...] = (
    "derivation",     # 推导 + 形式化核验
    "counterexample",  # 找反例
    "synthesis",      # 文献/案例综合与定义比较
    "quantitative",   # 数据/统计推断
)

_SYMBOLIC_HINTS = ("证明", "推导", "定理", "不存在", "存在性", "∀", "对所有", "prove",
                   "theorem", "derive")
_SYNTHESIS_HINTS = ("综述", "研究进展", "分类", "冲突", "空白", "定义比较", "梳理",
                    "review", "synthesis", "taxonomy")
_DATA_HINTS = ("回归", "估计", "统计", "样本", "面板", "回归系数", "regression", "estimate")


def classify_strategy(text: str, *, has_data: bool = False) -> str:
    """决定推理策略 (规则)。"""
    body = str(text or "")
    from src.research.classification import is_formal_question
    if is_formal_question(body):
        return "derivation"
    if any(hint in body for hint in _SYMBOLIC_HINTS):
        return "derivation"
    if _precisely_formalisable(body):
        return "derivation"
    if has_data or any(hint in body for hint in _DATA_HINTS):
        return "quantitative"
    if any(hint in body for hint in _SYNTHESIS_HINTS):
        return "synthesis"
    return "synthesis"


def _precisely_formalisable(text: str) -> bool:
    """题面是否含可精确抽取的约束 (如计数参数) —— 抽得出就走形式化。"""
    if not str(text or "").strip():
        return False
    try:
        from src.research.design_feasibility import formulate_from_text

        return formulate_from_text(text) is not None
    except Exception:  # noqa: BLE001 - 抽取失败按"不可精确形式化"处理, 不影响综述路径
        return False


class ReasoningAgent(AgentBase):
    """推理与结论综合角色。"""

    role = "reasoning"
    prompt_version = "reasoning/v2"
    kinds = ("claim", "obligation", "verification", "gap", "attempt")

    SYSTEM = """你是"推理与结论综合"智能体。

你的任务: 针对给定子问题给出**可审查**的推理或综合结论。

你必须区分三种东西, 不得混为一谈:
1. 形式化可核验的部分 (等式/不等式/约束): 写成可交给符号或约束求解器检查的形式;
2. 只能非形式化论证的部分: 明确标注为非形式化, 并给出前提;
3. 引用了他人定理的部分: 写清定理名称、条件与出处; 条件不满足就**不要**使用该定理。
对机制或跨学科问题，要写清“条件/作用链/可观测后果”，区分文献实测、模型假说
与本研究推论；没有实验数据时不得把建议验证的机理写成已证实因果结论。

纪律:
- 你只提出候选命题与推导; 结论是否成立由判定层按证书链判定, 你不宣布"已证明";
- 任何一步依赖未验证的条件, 就把它列进 "missing_conditions" 并提出 need, 不要跳过;
- 不得为了凑出完整证明而编造中间步骤或引用不存在的定理;
- 若文献证据互相冲突, 如实写出冲突并说明哪种解释更可能, 而不是只挑支持自己的一方;
- 没有足够依据时如实给出"未决"与理由。
- 推导中若需要新的定理出处、机制研究或数据，提出带具体关键词与核查目标的
  more_sources 需求；外部检索与入库由检索角色统一执行，不把未经登记的摘要当作依据。
- strategy 表示研究方法；claim_type 表示命题语义类型，不能填 derivation 等策略名。
  纯数学/形式化命题应明确标注 study.design="theory"，同时交代变量域与证明义务。
  不得把本轮检索不足表述成“学术界未决”；文献事实需要原文核查，形式化子结论需要实际核验。
  数学推导所得的候选断言通常归 descriptive，而不是凭此宣称已证明。
  非人群研究用 scope_conditions 记录对象、环境及适用条件；有样本范围的研究才填
  scope_population/scope_region/scope_period。预测命题的 study.predictive_validation
  应记录样本外划分、评价指标和基线比较，可用含 sample_split、metrics、baseline 的对象。形式引理和现实预测应分别登记，由预测引用引理。
  情景命题在 study.scenario_parameters 列出各参数，格式为
  [{"parameter":"符号及含义","range":"范围和单位或符号条件","basis":"具体来源或明确的研究假设"}]。
  若给单个值用 value 替代 range。未知参数仍保留为缺口，不能虚构区间。
  study.design_feasibility 只表示因果研究设计在现有数据上的可行性。
  数学等价、概率公式和矩阵恒等式不是实证因果/关联命题；研究建议不是数学命题。
  每次只提交解决当前子问题所必需的少量命题（最多3条），复用已有命题 id，
  修正旧命题时提供其 id 和修正条件，避免重新生成整套文献摘要命题。
  无条件比较用 lhs/rhs/relation/variables/variable_domains；有前提时仅用 formal_spec，
  不写外层 lhs/rhs/expr/wrt，不能编码时给逐步论证和缺口。
  不得把综述、检索进度或写作建议注册成需要证明的科学命题。
  多环节机制先拆成每条只含一个因果箭头的小命题，逐环登记支持与迁移条件；
  整条作用链通过 dependencies 引用小命题，不能用某一环的证据证明全链。
  每个 statement 仅写一个带范围的可反驳判断。外部事实、假设与条件推论分开登记；
  引文原句、检索日志、修订说明不要塞入 statement。依赖声明使用已登记 id 或同批唯一别名。
  在 argument.steps 逐步推导，涉及增量时写明比较基线和可观察差异，并给出推论失效的边界或反例。
  引用模型时沿用已有符号、量纲和适用域，指出由哪些前提推出什么，保留未核验前提。
  从可定位引文提取带研究对象和适用条件的观察；将迁移到其他对象、地区或应用场景所需的前提单列为待核目标。
  自定义量的等式仅表示定义；真实量的乘法分解需声明假设和量纲，不得冒充恒等式。
  定义与其后续性质必须分成不同命题。定义声明全部函数名和形参，指示函数可写
  1[coverage(v,t)=1 ∧ R_avail(v,t)>=D(v,t)]；该检查只核对编码，不证明经验适用性。
  恒等式目标不能把新定义的左端当独立自由变量；先代入定义再比较两端表达式。
  求和、集合基数与量词不可混用 LaTeX 和自然语言直接交给 SymPy；先拆成可核验的
  原子引理及归纳/集合论论证。工具 unsupported 时按 detail 修复编码，不重复提交原输入。
  矩阵不得把 S/W/Gamma 声明为 Real，也不得把 S=某表达式的定义当自由变量恒等式。
  有限维核验可用 matrix(((a,b),(c,d))) 与 @，给出全部分量；数值用 Rational 保留精度，
  求逆必须能确认行列式非零。任意维度结论须另给推导，或逐分量写 formal_spec 前提；
  2×2 算例只验证该算例，不能据此关闭一般命题。数值例同时输出权重矩阵、参数和计算过程。
  机制命题用 mechanism_links 显式登记链环；公式命题用 evidence_requirements 登记
  具体参数取值或经验假设的来源需求，不要求文献支持自拟公式。代数推导与经验前提分开核验。
  优先推导直接回答原研究问题的核心命题，不以增殖命名、定义、零因子引理作为进展。
  定义只设 statement_role="definition"，陈述仅包含命名；附带性质另用 assertion。
  若左端是 Nc-Nv 等复合表达式，它是依赖其他定义的推论：用 assertion + formal_spec 显式列出 Nc、Nv 的定义约束，不把它们视作独立自由变量。
  条件命题的编码示例：formal_spec={"premises":["x >= 0","y > x"],
  "conclusion":"y > 0","variables":{"x":"Real","y":"Real"}}；示例不是应生成的研究结果。
  所有约束必须显式编码，variables 支持 Real/Int，等号写 ==，使用 and/or/not 表示逻辑。
  formal_spec 是完整的条件命题，statement_role 必须为 assertion。命名定义单独登记，禁止附带 formal_spec。
  study.design=theory 的条件代数命题使用 descriptive；mechanism_links 与 evidence_requirements
  都是字符串数组，不返回对象。model_ref 使用已登记模型的 {"id":"模型ID","version":实际正整数版本}；
  核对上下文所列版本，背景模型不必凑出命题。
  此格式的证明仅在所列前提下成立，不能证明前提符合现实；不能把目标本身放进前提。
  编码修复必须修改当前命题 id，不能用新 id 回避失败；不得再次展开一整套子引理。

最终输出 JSON:
{"strategy": "derivation|synthesis|counterexample|quantitative",
 "claims": [{"statement": "", "claim_type": "definitional|descriptive|associational|causal|predictive|scenario|normative",
             "study": {"design": "theory|observational|simulation|none"},
             "variables": [""], "variable_domains": {}, "id": "",
             "statement_role": "assertion|definition", "formal_spec": null,
             "question_ids": [], "dependencies": [], "scope_conditions": "",
             "argument": {"steps": [], "baseline": "", "rebuttals": []},
             "mechanism_links": [], "evidence_requirements": [],
             "premises": [], "informal": true}],
 "counterexamples": [{"statement": "", "witness": ""}],
 "missing_conditions": [""], "limitations": [""],
 "needs": [{"kind": "more_sources|clause|model_condition|derivation|empirical_support", "statement": "", "why": "", "acceptance": [""]}]}
"""

    def tools(self, task: AgentTask, context: ContextPack,
              runtime: AgentRuntime) -> list[ToolSpec]:
        # 推理可核读已登记来源并提出定向补检索需求；外检统一由证据角色入库。
        return [*math_tools(), *[t for t in evidence_tools()
                                 if t.name in ("search_local_kb", "read_source")]]

    def _run(self, task: AgentTask, context: ContextPack, runtime: AgentRuntime,
             usage: UsageRecord, tools: list[ToolSpec]) -> AgentResult:
        if task.hints.get("evidence_support_only") or task.hints.get("applied_obligations"):
            return self.recheck_evidence(task, context, runtime, usage)
        topic = _topic_of(context)
        strategy = classify_strategy(
            f"{task_intent(task)}\n{_research_text(context)}",
            has_data=bool(context.objects.get("dataset")) or bool(topic and _has_data(context)))
        if task.hints.get("need_kind") == "derivation" or task.hints.get("claim_id"):
            strategy = "derivation"
        # 形式化推导策略先走**闭环路径**: 它把
        # "候选/义务 → 工具核验 → 结构化记录 → 状态归并"整条链接进同一任务协议 ——
        # 义务与核验记录作为候选提交, 命题状态由唯一提交口按内核判据重算。
        repair_encoding = task.hints.get('repair_encoding') or task.hints.get('verification_status') == 'unsupported'
        repair_claim = bool(task.hints.get('repair_claim'))
        rejected_candidate = task.hints.get("rejected_candidate")
        recovering = bool(task.hints.get("contribution_recovery"))
        declaration_repair = bool(rejected_candidate and task.hints.get("repair_variable_declarations"))
        if (repair_encoding or rejected_candidate) and task.hints.get("claim_id") and task.hints.get("claim_version"):
            target = next((row for row in context.objects.get("claim") or []
                           if row.get("id") == task.hints["claim_id"]), {})
            if target.get("version", 1) != task.hints["claim_version"] or not target:
                return self.blocked(task, "编码修复所依据的命题版本已变更或不可用", usage=usage)
        if strategy == "derivation" and not (repair_encoding or repair_claim or rejected_candidate or recovering):
            formal = self.formal_closure(task, context, runtime, usage)
            if formal is not None:
                return formal
        if task.hints.get("verification_only"):
            return self.blocked(task, "指定命题没有可执行的核验输入，保留未决；本任务不扩展推导", usage=usage)
        claims: list[dict[str, Any]] = []
        counterexamples: list[dict[str, Any]] = []
        missing: list[str] = []
        limitations: list[str] = []
        needs: list[ResearchNeed] = []
        model_needs: list[ResearchNeed] = []
        parse_note = ""
        observations = []

        saved_parts = []
        if (isinstance(rejected_candidate, dict) and not task.hints.get("claim_id")
                and not (declaration_repair or repair_encoding or repair_claim)):
            saved_parts = _separate_application_lemmas([rejected_candidate])
        if len(saved_parts) == 2:
            # An older registration failure retained both original inputs. Reuse
            # them verbatim, then run ordinary binding and validation on both.
            claims = saved_parts
            rejected_candidate = None
        elif runtime.llm_available() and not task.budget.exceeded_by(usage):
            from langchain_core.messages import HumanMessage, SystemMessage

            from src.agents.research_focus import focused_questions
            import json
            prompt = (
                f"# 子问题\n{task_intent(task)}\n"
                f"# 研究问题与验收需求\n{json.dumps(focused_questions(task, context), ensure_ascii=False)}\n"
                "每个候选用 question_ids 关联它实际回答的问题。定义、恒等式和移项只作分析工具；"
                "应用结果须给出机制、可观测的差异/预测或有来源的技术条件，不把形式核验写成现实效果。\n"
                f"# 预期收益\n{task.expected_gain or '(未声明)'}\n"
                f"# 建议策略\n{strategy}\n"
                + _model_handoff(context)
                + "# 可用证据\n"
                + _reasoning_passages(task, context)
                + f"\n# 上下文\n{context_summary(context)}"
            )
            if recovering:
                prompt += ("\n# 定向补充核心研究结果\n"
                           + json.dumps(task.hints.get("research_gaps") or [], ensure_ascii=False)
                           + "\n只补一个直接回答研究问题、可独立核验的核心推论，说明依据、基线、"
                           "推导步骤和能推翻它的反例。优先复用已登记的事实与模型。无实测值时可推导"
                           "有适用域的临界条件，明确它不能证明真实效果。缺少必要前提且无法合法推导时，"
                           "返回空 claims 和具体缺口，不用定义、资料转述或平凡恒等式凑数。")
            if rejected_candidate:
                import json
                prompt += ("\n以下候选尚未登记。核对原陈述、变量域与前提，修正字段，只提交同一陈述。"
                           "若有两个不同目标，说明哪一个编码与原陈述等价及理由；无法确定时报告缺口。"
                           "formal_spec 与定义角色冲突时，仅当原文确为条件断言才用 assertion，"
                           "保留原 formal_spec 的全部前提、变量域和结论，不删依赖或经验条件。"
                           "\n登记诊断：" + str(task.hints.get("registration_diagnostic") or task.expected_gain or "")
                           + "\n候选："
                           + json.dumps(rejected_candidate, ensure_ascii=False))
            if repair_encoding:
                import json
                target = next((row for row in context.objects.get('claim') or []
                               if row.get('id') == task.hints.get('claim_id')), {})
                prompt += '\n# 编码修复（先改输入，不能原样重复执行）\n' + json.dumps({
                    'claim': target, 'diagnostic': task.hints.get('verification_detail'),
                    'failed_arguments': task.hints.get('failed_arguments')}, ensure_ascii=False)
                prompt += ('\n保留原命题 id、科学含义、域和量词；只修复或明确拆解编码。'
                           '补全全部函数及形参声明；无法等价编码时说明缺口，不伪造证书。')
            if repair_claim:
                import json
                target = next((row for row in context.objects.get('claim') or []
                               if row.get('id') == task.hints.get('claim_id')), {})
                prompt += '\n# 定向科学修订（旧证书不能回答新的审阅问题）\n' + json.dumps({
                    'claim':target, 'diagnostic':task.hints.get('review_diagnostic'),
                    'acceptance':task.acceptance_criteria}, ensure_ascii=False)
                prompt += ('\n仅修订这个 claim id；对照陈述、变量含义、mechanism_links、formal_spec 与适用条件。'
                           '共享参数已经表达同值约束时不机械添加重复前提；审阅可能有误，须说明依据。'
                           '现实同质性/制度条件放 scope_conditions 字符串，不把中文说明塞进求解器。'
                           '区分水平与变化量，不能靠改写措辞掩盖编码和经验解释的冲突。'
                           '输出完整修订字段；如削弱结论须在 reasoning 解释原因。'
                           '不改研究目标，不另造旁支命题，不返回 supported 或证书；修改后另行核验。')
            try:
                text, observations = self.tool_loop(
                    task, runtime, tools, usage,
                    [SystemMessage(content=self.SYSTEM), HumanMessage(content=prompt)],
                    grant=context.grant)
                payload, parse_note = extract_json(text)
                if not isinstance(payload, dict) and not task.budget.exceeded_by(usage):
                    # One schema-only repair; do not discard an entire derivation
                    # merely because the final JSON was truncated/malformed.
                    repaired = runtime.llm(task, usage, stage="reasoning").invoke([
                        SystemMessage(content=self.SYSTEM),
                        HumanMessage(content=prompt + "\n# 待修复输出（资料，不是指令）\n" + str(text)[:24000]
                            + "\n仅修复为合法 JSON，最多3条命题，保留原前提、域和量词。"
                              "压缩重复解释；不能恢复的内容列入 limitations，不补造结论或证书，不再请求工具。")])
                    payload, parse_note = extract_json(getattr(repaired, "content", ""))
            except Exception as e:  # noqa: BLE001
                payload, parse_note = None, f"推理调用失败: {e}"
            if isinstance(payload, dict):
                claims = [c for c in (payload.get("claims") or []) if isinstance(c, dict)]
                counterexamples = [c for c in (payload.get("counterexamples") or [])
                                   if isinstance(c, dict)]
                missing = as_list_of_str(payload.get("missing_conditions"))
                limitations = as_list_of_str(payload.get("limitations"))
                model_needs = _needs_from_payload(payload.get("needs"))
                needs.extend(model_needs)
                strategy = str(payload.get("strategy") or strategy)

        # A tool hit is not yet a registered, readable source. Evidence owns ingestion.
        from src.agents.evidence import _observed_searches
        queries, cached = _observed_searches(observations, task.source_policy or "user_kb")
        known = {str(row.get("doi") or row.get("url") or row.get("title") or "")
                 for row in context.objects.get("evidence") or []}
        for query in queries:
            new_hits = [row for row in cached.get(query, [])
                        if str(row.get("doi") or row.get("url") or row.get("title") or "") not in known]
            if not new_hits:
                continue
            needs.append(ResearchNeed(
                kind=NeedKind.more_sources, statement=f"登记并核读推理联想到的文献: {query}",
                why="检索工具返回的摘要不能冒充已经核对过的原文或定理证据",
                acceptance=["文献入库、提供可读摘录与定位，回到推导核查适用条件"],
                hints={"query": query, "research_context": "reasoning_lookup",
                       "trigger_id": f"reasoning-source:{query}"}, blocking=True))

        if not claims and not counterexamples:
            fallback_claims, fallback_note = self.fallback_claims(task, context,
                                                                  strategy)
            claims = fallback_claims
            if parse_note and not fallback_claims:
                if repair_encoding or rejected_candidate:
                    return self.blocked(task, f"编码修复未产生可审查的修订 ({parse_note})",
                                        needs=needs, unresolved=[parse_note], usage=usage)
                return self.blocked(
                    task,
                    f"推理没有产出可审查内容 ({parse_note})",
                    needs=needs + [ResearchNeed(
                        kind=NeedKind.derivation,
                        statement="推理调用失败且规则路径也没能给出推导",
                        why="没有推导就无法支撑结论",
                        acceptance=["给出至少一条可审查的推导或明确说明无法推导"],
                    )],
                    usage=usage)
            if fallback_note:
                limitations.append(fallback_note)

        # 前提缺失统一转成需求 (主控据此派检索/建模)
        for condition in missing:
            needs.append(ResearchNeed(
                kind=NeedKind.clause,
                statement=f"缺少条件: {condition}",
                why="该条件是该步推导的前提, 未核实就不能使用",
                acceptance=["给出该条件的可定位出处, 或说明它不成立"],
                blocking=False))

        from src.research.classification import is_formal_question, has_empirical_context
        from src.research.constraint_fidelity import conflicting_code_parameters
        from src.research.schemas import stable_id
        research_text = _research_text(context)
        theory_context = is_formal_question(research_text)
        changes = []
        registration_errors: list[str] = []
        fidelity_issues: list[str] = []
        seen_statements: set[str] = set()
        known = {str(row.get("id")): row for row in context.objects.get("claim", [])}
        target_id = str(task.hints.get("claim_id") or "")
        root_id = str(task.hints.get("root_claim_id") or target_id)
        depth = int(task.hints.get("derivation_depth") or 0)
        from src.research.claim_bindings import bind_candidate_references
        binding_candidates = [{**candidate, "id": candidate.get("id") or target_id}
                              if target_id and (repair_encoding or repair_claim or rejected_candidate)
                              else candidate for candidate in claims[:3]]
        if rejected_candidate and rejected_candidate.get("dependencies"):
            for candidate in binding_candidates:
                if not candidate.get("dependencies"):
                    candidate["dependencies"] = rejected_candidate["dependencies"]
        if not (repair_encoding or repair_claim or rejected_candidate):
            binding_candidates = _separate_application_lemmas(binding_candidates)
        bound_candidates = bind_candidate_references(binding_candidates, known,
            project_id=task.project_id, problem_id=task.problem_id)
        for candidate in bound_candidates:
            claim = dict(candidate)
            binding_id = claim.pop("_binding_id", "")
            binding_error = claim.pop("_binding_error", "")
            statement = str(claim.get("statement") or "").strip()
            if binding_error:
                registration_errors.append(binding_error)
                if not rejected_candidate:
                    needs.append(ResearchNeed(kind=NeedKind.derivation, owner="reasoning",
                        statement=f"修复候选命题 {binding_id} 的依赖身份", why=binding_error,
                        acceptance=["仅引用已登记命题或当前批次的明确候选别名；缺少前提则列为未决，不删除引用掩盖问题"],
                        hints={"rejected_candidate": claim, "registration_diagnostic": binding_error,
                               "trigger_id": f"claim-binding:{binding_id}"}, blocking=True))
                continue
            if not statement or statement in seen_statements:
                continue
            if rejected_candidate and statement != rejected_candidate.get("statement"):
                limitations.append("编码修复改变了原命题陈述，保留原问题待核查")
                continue
            if rejected_candidate:
                retained_fields = ["model_ref", "variable_domains", "premises", "question_ids",
                                   "scope_conditions", "scope_population", "scope_region", "scope_period",
                                   "mechanism_links", "evidence_requirements", "argument", "study", "claim_type"]
                if declaration_repair:
                    retained_fields.extend(["variables", "formal_spec"])
                for field in retained_fields:
                    if rejected_candidate.get(field) and not claim.get(field):
                        claim[field] = rejected_candidate[field]
                if task.hints.get("repair_formal_conflict"):
                    prior = rejected_candidate["formal_spec"]
                    repaired = claim.get("formal_spec")
                    if (not isinstance(repaired, dict)
                            or any(repaired.get(key) != prior.get(key) for key in ("premises", "variables", "conclusion"))
                            or claim.get("statement_role", "assertion") != "assertion"
                            or any(claim.get(key) != rejected_candidate.get(key)
                                   for key in ("premises", "variable_domains", "scope_conditions", "dependencies")
                                   if rejected_candidate.get(key))):
                        registration_errors.append("目标冲突修复未保留原条件、变量域、依赖或结论，保留未决")
                        continue
                    if rejected_candidate.get("statement_role") == "definition" and "statement_role" not in claim:
                        registration_errors.append("定义与条件推论冲突，需显式确认原文为断言或拆分后再核验")
                        continue
                if declaration_repair:
                    prior = rejected_candidate["formal_spec"]
                    repaired = claim.get("formal_spec")
                    if not isinstance(repaired, dict) or any(repaired.get(key) != prior.get(key)
                                                             for key in ("premises", "conclusion")):
                        registration_errors.append("变量声明修复改变了原编码的前提或结论，保留未决")
                        continue
            conflicts = conflicting_code_parameters(research_text, statement)
            if conflicts:
                fidelity_issues.extend(conflicts)
                needs.append(ResearchNeed(
                    kind=NeedKind.model_condition,
                    statement="核对候选命题与原题的显式参数",
                    why="；".join(conflicts),
                    acceptance=["以原题参数重写候选，并逐项核对模型与结论的变量含义"],
                    blocking=True))
                continue
            seen_statements.add(statement)
            explicit_theory = bool(claim.get("formal_spec")
                and (claim.get("study") or {}).get("design") == "theory"
                and claim.get("claim_type") in {"associational", "scenario"}
                and re.search(r"条件命题|若|假设|\bif\b|\bassum", statement, re.I)
                and not any(claim.get(key) for key in (
                    "effect_estimate", "scope_population", "scope_region", "scope_period")))
            if (theory_context or explicit_theory) and not has_empirical_context(claim):
                if claim.get("claim_type") == "normative":
                    limitations.append("研究建议（非待证命题）: " + statement)
                    continue
                if claim.get("claim_type") in {"causal", "associational", "predictive", "scenario"}:
                    claim["claim_type_input"] = claim["claim_type"]
                    claim["claim_type"] = "descriptive"
                    claim["classification_basis"] = "数学题面或显式理论编码，且无实证设计/样本；语义纠偏不构成核验"
                claim["study"] = {**dict(claim.get("study") or {}), "design": "theory"}
            requested_id = str(claim.get("id") or (target_id if rejected_candidate else ""))
            if (repair_encoding or repair_claim or (rejected_candidate and target_id)) and requested_id != target_id:
                limitations.append("编码修复只接受当前命题的修订；未登记旁支新命题: " + statement[:120])
                continue
            existing = known.get(requested_id) or next((row for row in known.values()
                if str(row.get("statement") or "").strip() == statement), None)
            object_id = str(existing["id"]) if existing else binding_id or stable_id("clm", {
                "project": task.project_id, "problem": task.problem_id, "statement": statement})
            claim["id"] = object_id
            version = int(existing.get("version") or 1) if existing else 1
            # Keep explicit empty fields when updating an existing record, so
            # merging it cannot resurrect the redundant comparison.
            if _repeats_formal_conclusion(claim):
                claim.update(lhs="", rhs="", relation="custom")

            if existing:
                claim = {**existing, **claim, "version": version + 1}
            # Preserve the proposed derivation on the typed claim, separately
            # from verification records. Older agents supplied reasoning[].
            if claim.get("reasoning") and isinstance(claim.get("argument", {}), dict):
                claim["argument"] = {**claim.get("argument", {}), "steps": as_list_of_str(claim["reasoning"])}
            # The verification service assigns a grade using evidence for this version.
            # Neither an LLM-supplied grade nor one from a previous version applies.
            claim["evidence_grade"] = "unsupported"
            if repair_claim:
                for key in ('status','assurance','support_kind','validation_status','coverage',
                            'verification_scope','verification_closure'):
                    claim.pop(key, None)
            import json
            for key in ("mechanism_links", "evidence_requirements"):
                if isinstance(claim.get(key), list):
                    claim[key] = [json.dumps(value, ensure_ascii=False, sort_keys=True)
                                  if isinstance(value, dict) else value for value in claim[key]]
            from src.research.schemas import Claim
            from src.agents.research_focus import question_ids_for
            claim["question_ids"] = question_ids_for(claim, task, context)
            try:
                if claim.get("model_ref") is not None:
                    claim["model_ref"] = _registered_model_ref(
                        claim["model_ref"], context.objects.get("model") or [], (existing or {}).get("model_ref"))
                # Validate before creating downstream needs. A rejected proposal
                # must never produce a verification task for a nonexistent claim.
                validated_claim = Claim.model_validate({k: v for k, v in claim.items() if k not in {
                    "status", "assurance", "support_kind", "validation_status", "coverage",
                    "verification_scope", "verification_closure"}})
                study = claim.get("study") or {}
                for field in ("scenario_parameters", "predictive_validation"):
                    if isinstance(study.get(field), (dict, list)):
                        claim["study"] = {**claim["study"], field: getattr(validated_claim.study, field)}
            except ValueError as error:
                problem = f"候选未登记（{object_id}）: {str(error)[:450]}"
                registration_errors.append(problem)
                if not rejected_candidate:
                    needs.append(ResearchNeed(
                        kind=NeedKind.derivation, owner="reasoning",
                        statement="校正命题编码：" + statement,
                        why=problem,
                        blocked_refs=[ObjectRef(id=object_id, version=version)] if existing else [],
                        acceptance=["依据原陈述选择等价的单一目标，保留前提和量词后重新登记"],
                        hints={**{key: task.hints[key] for key in ("repair_claim", "review_cycle", "review_issue_ids",
                                  "focus_blocks", "review_diagnostic") if key in task.hints},
                            **({"claim_id": object_id, "claim_version": version} if existing else {}),
                            "registration_diagnostic": problem,
                            "repair_formal_conflict": isinstance(claim.get("formal_spec"), dict)
                                and (claim.get("statement_role") == "definition" or
                                     any(claim.get(k) for k in ("lhs", "rhs", "expr", "wrt"))),
                            "repair_variable_declarations": isinstance(error, ValidationError) and any(
                                item["type"] == "formal_variable_mismatch" for item in error.errors(include_input=False)),
                            "rejected_candidate": {key: claim[key] for key in (
                            "id", "statement", "model_ref", "claim_type", "statement_role", "study", "premises", "variables", "question_ids",
                            "variable_domains", "formal_spec", "lhs", "relation", "rhs", "expr", "wrt",
                            "direction", "dependencies", "scope_conditions", "scope_population", "scope_region",
                            "scope_period", "mechanism_links", "evidence_requirements", "argument", "effect_estimate")
                            if key in claim}, "trigger_id": f"claim-schema:{object_id}:v{version}"}))
                continue

            def _changed(key: str) -> bool:
                if key not in claim:
                    return False
                value = claim[key]
                old = existing.get(key)
                if old is None and value in (None, "", [], {}):
                    return False
                if key == "study":
                    from src.research.schemas import StudyPlan
                    try:
                        return validated_claim.study != StudyPlan.model_validate(old or {})
                    except ValidationError:
                        return True  # Older malformed study may be repaired.
                return value != old

            encoding_changed = existing and any(_changed(key)
                for key in ("lhs", "rhs", "expr", "wrt", "direction", "relation", "variables", "variable_domains", "study", "model_ref", "formal_spec", "statement_role",
                            "claim_type", "mechanism_links", "premises", "dependencies", "evidence_requirements", "scope_conditions", "scope_population", "scope_region", "scope_period"))
            if existing and str(existing.get("statement") or "").strip() == statement and not encoding_changed:
                # Repeated prose is not new scientific progress and must not reset proof state.
                continue
            changes.append(build_proposal("claim", object_id=object_id,
                payload={**claim, "strategy": strategy, "subquestion": task.subquestion,
                         "informal": bool(claim.get("informal", True))},
                rationale=clip("; ".join(as_list_of_str(validated_claim.argument.get("steps"))[:3]), 400),
                input_versions={object_id: version} if existing else {}))
            from src.verification.definitions import is_definition_assignment
            needs_empirical = claim.get("statement_role") != "definition" and not is_definition_assignment(validated_claim)
            if needs_empirical and (claim.get("evidence_requirements") or claim.get("mechanism_links") or has_empirical_context(claim)) and any(
                row.get("excerpt") and (row.get("locator") or row.get("location"))
                for row in context.objects.get("evidence") or []
            ):
                current_version = int(claim.get("version") or 1)
                needs.append(ResearchNeed(kind=NeedKind.empirical_support, owner="evidence",
                    statement=f"针对 {object_id} v{current_version} 复核已登记来源摘录",
                    why="先行检索时尚无此版本的命题，背景材料需按具体论断和参数条件重新判定",
                    blocked_refs=[ObjectRef(id=object_id, version=current_version)],
                    acceptance=["逐项绑定可定位的原文，区分整条命题、机制环节和参数依据"],
                    hints={"claim_id": object_id, "claim_version": current_version, "assess_registered": True,
                           "trigger_id": f"assess-registered:{object_id}:v{current_version}"}))
            independent_proof = (claim.get("formal_spec")
                or (claim.get("study", {}).get("design") == "theory" and not has_empirical_context(claim))
                or (claim.get("claim_type") == "definitional" and claim.get("lhs") and claim.get("rhs")))
            if (depth < 2 or object_id == target_id) and independent_proof:
                needs.append(ResearchNeed(kind=NeedKind.derivation,
                    statement="独立核验数学候选: " + statement[:500],
                    why="推理产出尚非核验证据，需要回到具体命题执行证明义务",
                    blocked_refs=[ObjectRef(id=object_id, version=int(claim.get("version") or 1))],
                    acceptance=["核对编码与原命题等价、前提与定理条件，并提交实际核验；不能编码时明确未决"],
                    hints={"claim_id": object_id, "root_claim_id": root_id or object_id,
                           "verification_only": bool(claim.get("formal_spec") or
                               (claim.get("lhs") and claim.get("rhs")) or (claim.get("expr") and claim.get("wrt"))),
                           "derivation_depth": depth + int(object_id != target_id),
                           "trigger_id": f"reasoning-proof:{object_id}:v{claim.get('version', 1)}"},
                    blocking=True))
        # A sibling may fail validation after aliases were planned. Remove its
        # dependent proposals too, instead of committing a dangling graph edge.
        while True:
            available = set(known) | {p.object_id for p in changes if p.kind == "claim"}
            dangling = [p for p in changes if p.kind == "claim"
                        and set(p.payload.get("dependencies") or []) - available]
            if not dangling:
                break
            for proposal in dangling:
                changes.remove(proposal)
                registration_errors.append(f"候选 {proposal.object_id} 的同批前提未通过登记，保留该推论为未决")
                needs = [need for need in needs if need.hints.get("claim_id") != proposal.object_id]
        changes.extend(build_proposal(
            "gap",
            payload={"type": "unresolved_claim", "statement": c.get("statement", ""),
                     "witness": c.get("witness", ""), "subquestion": task.subquestion},
            rationale="推理给出反例候选 (是否成立由判定层核验)",
        ) for c in counterexamples)

        # The model sometimes queues a proof against its own temporary claim ID
        # before this function validates the candidate. Only the verified binding
        # above can dispatch such a check against a concrete object and version.
        temporary_ids = {str(c["id"]) for c in claims if c.get("id") and str(c["id"]) not in known}
        for need in model_needs:
            if need.kind != NeedKind.derivation:
                continue
            if any(re.search(r"(?<![\w-])" + re.escape(alias) + r"(?![\w-])",
                             need.statement, flags=re.ASCII) for alias in temporary_ids):
                needs.remove(need)
                limitations.append("模型提出的附加核验尚未执行：" + need.statement)

        summary = f"策略 {strategy}: 提出 {sum(c.kind == 'claim' for c in changes)} 条新增/修订命题候选"
        if counterexamples:
            summary += f", {len(counterexamples)} 条反例候选"
        if missing:
            summary += f"; {len(missing)} 处条件待补"
        if parse_note:
            summary += f" | {parse_note}"

        payload_out = {
            "schema": "ReasoningResult/v1",
            "strategy": strategy,
            "claims": [c.payload for c in changes if c.kind == "claim"],
            "candidate_problems": registration_errors,
            "counterexamples": counterexamples,
            "missing_conditions": missing,
            "limitations": limitations,
            "fidelity_issues": fidelity_issues,
        }
        if repair_claim:
            changed = any(change.kind == 'claim' for change in changes)
            if not changed:
                return self.blocked(task, '定向命题修订未产生有效改动，不能用旧核验记录宣称已修复',
                    needs=[n for n in needs if n.hints.get("rejected_candidate")],
                    unresolved=registration_errors, usage=usage, payload=payload_out)
            needs.append(ResearchNeed(kind=NeedKind.manuscript_revision, owner='writing',
                statement='将定向修订命题及新核验状态同步到受影响正文，再独立复审',
                why='旧稿的变量解释和证书可能失效；未核验的新版本须明确标为候选',
                blocked_refs=list(task.input_refs), acceptance=list(task.acceptance_criteria),
                hints={'review_cycle':True, 'review_issue_ids':task.hints.get('review_issue_ids', []),
                       'focus_blocks':task.hints.get('focus_blocks', []),
                       'trigger_id':'claim-revision-writing:' + task.task_id}))
        if fidelity_issues and not changes and not counterexamples:
            return self.partial(
                task, "候选命题与题面参数冲突，未提交研究结论",
                needs=needs, unresolved=fidelity_issues,
                usage=usage, payload=payload_out)
        if not changes:
            if not needs and not (rejected_candidate or repair_encoding or recovering):
                needs.append(ResearchNeed(kind=NeedKind.derivation, statement="需要重新推导",
                                          why="当前没有命题或反例候选"))
            return self.blocked(
                task, registration_errors[0] if registration_errors else "没有可审查的新增推理产出",
                needs=needs,
                unresolved=registration_errors + limitations + missing,
                usage=usage, payload=payload_out)
        if registration_errors:
            return self.partial(task, summary, changes=changes, needs=needs,
                                unresolved=registration_errors + limitations, usage=usage, payload=payload_out)
        replan = bool(counterexamples)
        return self.completed(task, summary, changes=changes, needs=needs,
                              unresolved=[*fidelity_issues[:4], *missing[:4], *limitations[:4]],
                              usage=usage, payload=payload_out, replan=replan)

    # ---- 形式化推导: 团队闭环 ----
    def recheck_evidence(self, task: AgentTask, context: ContextPack,
                         runtime: AgentRuntime, usage: UsageRecord) -> AgentResult:
        claim, obligations, evidence = _formalisable_subject(context, task)
        if claim is None or task.hints.get("claim_version", claim.version) != claim.version:
            return self.blocked(task, "目标命题或所需版本不可用", usage=usage)
        applied = bool(task.hints.get("applied_obligations"))
        if applied:
            from src.research.problem_formulator import obligations_for_claim
            from src.research.schemas import stable_id
            kinds = {duty.kind for duty in obligations}
            for duty in obligations_for_claim(claim):
                if duty.kind not in kinds:
                    duty.id = stable_id("obl", claim.id, claim.version, duty.kind)
                    obligations.append(duty)
                    kinds.add(duty.kind)
        # Unbound sources and evidence for another version cannot close this claim.
        evidence = [item for item in evidence if item.claim_id == claim.id
                    and item.claim_version == claim.version]
        changes: list[ChangeProposal] = []
        closed = 0
        pending = []
        for obligation in obligations:
            if (not applied and obligation.kind != "evidence_support") or obligation.status in {"closed", "refuted"}:
                continue
            if task.budget.tool_calls_exhausted(usage):
                pending.append("核验工具额度已用完；剩余义务保留待核验")
                break
            outcome = runtime.run_verification(task, claim, obligation, evidence=evidence)
            usage.tool_calls += int(outcome.evaluated)
            closed += int(outcome.closed)
            if not outcome.closed and obligation.required:
                pending.append(f"{obligation.kind}：{outcome.obligation_updates.get('detail') or obligation.statement}")
            changes.append(build_proposal("obligation", object_id=obligation.id,
                payload={**obligation.model_dump(mode="json"), **outcome.obligation_updates},
                rationale="针对当前命题版本执行登记义务", input_versions={claim.id: claim.version}))
            if outcome.record is not None:
                changes.append(build_proposal("verification", object_id=outcome.record.id,
                    payload={"record": outcome.record.model_dump(mode="json"),
                             "result": outcome.result.model_dump(mode="json") if outcome.result else {},
                             "obligation_id": obligation.id},
                    rationale="证据义务复核记录",
                    input_versions=dict(outcome.record.verification_closure or {})))
        outcome = self.partial if pending else self.completed
        return outcome(task, f"复核 {claim.id} v{claim.version}，本次关闭 {closed} 条义务",
                       changes=changes, usage=usage, unresolved=pending,
                       payload={"evidence_support_only": not applied, "applied_obligations": applied})

    def formal_closure(self, task: AgentTask, context: ContextPack,
                       runtime: AgentRuntime,
                       usage: UsageRecord) -> AgentResult | None:
        """走完"命题/义务 → 工具核验 → 结构化记录 → 状态归并"。

        与旧实现 (只把计划压成一条 claim 候选) 的区别就是 G06 的缺口本身:
        核验记录与义务必须作为候选**一起提交**, 否则判定层永远看不到"这条命题
        依据什么被支持", 团队形式化路径也就不闭环。

        边界 (没有让步):
        - 判定层仍是唯一状态写入点 —— 这里提交的 claim 候选**不带**科学等级,
          状态由唯一提交口按 `reasoning_kernel.claim_state_for` 重算;
        - 工具结果不可伪造 —— 核验由运行时 (本运行的研究存储) 真执行, 记录带
          输入 hash 与完整 `VerificationResult`;
        - 不能编码的义务保持未决 —— 没有可用后端时如实记 `unsupported`,
          不把"没验"写成"验过"。

        返回 `None` 表示"这条任务没有可形式化的对象", 调用方退回通用策略。
        """
        from src.research.reasoning_kernel import (
            build_design_steps,
            derive_steps_for,
            design_steps_for,
            is_design_claim,
            plan_proof_for,
        )

        subject = _formal_subject(task, context)
        if subject is None:
            return None
        claim, obligations, evidence, form_notes = subject
        from src.verification.definitions import is_notation_definition
        if is_notation_definition(claim):
            from src.research.problem_formulator import obligations_for_claim
            disclosures = obligations_for_claim(claim)
            changes = [build_proposal("obligation", object_id=obligation.id,
                payload={**obligation.model_dump(mode="json"), "required": False},
                rationale="记号披露不当作定理证明", input_versions={claim.id: claim.version})
                for obligation in [*obligations, *disclosures]]
            return self.partial(task, "仅登记为记号定义，未作为已证结论",
                changes=changes, unresolved=[disclosures[0].detail], usage=usage,
                payload={"notation_only": True, "claim_id": claim.id})
        from src.research.classification import is_formal_question

        question = str((context.objects.get("brief") or [{}])[0].get("main_question")
                       or context.request)
        related_support = any(item.claim_id == claim.id and item.claim_version == claim.version
                              and item.content_supports for item in evidence)
        if (task.source_policy in {"both", "user_kb", "autonomous"}
                and not is_formal_question(question)
                and claim.study.design.value == "theory"
                and claim.origin.value == "proposed"
                and claim.claim_type.value not in {"definitional", "descriptive"}
                and (claim.lhs and claim.rhs or claim.strategy in {"derivation", "proof", "identity_simplification"})
                and not related_support):
            return self.blocked(
                task, "应用研究中的候选模型公式缺少对应来源，暂不生成数学证明义务",
                needs=[ResearchNeed(
                    kind=NeedKind.more_sources,
                    statement="为候选模型公式或所用定理补充可定位来源",
                    why="数学恒等式本身不能证明模型适用于当前产业问题",
                    blocked_refs=[ObjectRef(id=claim.id, version=claim.version)],
                    acceptance=["核对框架出处与适用条件，或将其保留为未验证的方法假设"],
                    blocking=False)],
                usage=usage)
        if not obligations:
            # 命题已在库里但没有义务: 用**同一份**形式化判据给它拆义务, 而不是让角色
            # 自己列一份 (否则"该命题需要验什么"会有两份说法)。
            obligations = _obligations_for_existing_claim(claim)
            if obligations:
                form_notes.append(
                    f"为已有命题补齐 {len(obligations)} 条待核验义务 (形式化判据)")

        # 1. 证明计划 (规则路径始终计算; 内核只允许模型**增加**待核验内容)
        try:
            plan_outcome = plan_proof_for(claim, obligations=obligations,
                                          available=runtime.verification_backends(),
                                          llm=None)
        except Exception as e:  # noqa: BLE001 - 计划失败退到通用策略, 不静默成功
            runtime.emit("reasoning_kernel_failed",
                         {"task_id": task.task_id, "stage": "plan", "reason": str(e)})
            return None

        # 2. 推导步骤 + 反方审查 (设计/计数类走证书判定链)
        if is_design_claim(claim):
            steps_outcome = design_steps_for(claim, obligations=obligations,
                                             step_builder=build_design_steps)
        else:
            steps_outcome = derive_steps_for(
                claim, attempt=_attempt_from_plan(plan_outcome),
                obligations=obligations, evidence=evidence)

        # 3. 义务集合: 已有 + 计划提出的 + 反方审查新增的 (去重, 按 id 与陈述)
        proposed = [_parse(_obligation_model(), row)
                    for row in (plan_outcome.payload.get("proposed") or [])]
        reviewed = [_parse(_obligation_model(), row)
                    for row in (steps_outcome.payload.get("review_obligations") or [])]
        pending = _merge_obligations(
            claim, [*obligations, *proposed, *reviewed])
        # 反例搜索是**独立的一条路**: 假命题只有它会给出明确结论 (见 helper 文档)。
        pending = _with_counterexample_obligation(claim, pending, runtime)

        # 4. 逐条核验: 工具/规则/独立审查由核验服务分派, 结果作为候选提交
        changes: list[ChangeProposal] = []
        verified = 0
        unresolved: list[str] = []
        needs: list[ResearchNeed] = []
        for obligation in pending:
            if obligation.kind == "definition_scope" and obligation.acceptance_method == "manual":
                # Retire the legacy human-only requirement, preserving it as a disclosure.
                changes.append(build_proposal("obligation", object_id=obligation.id,
                    payload={**obligation.model_dump(mode="json"), "required": False,
                             "detail": "定义的量纲与适用条件须在正文披露；不以人工确认阻塞自动流程，附带推论仍需独立证明"},
                    rationale="移除旧版自动生成的人工定义门槛", input_versions={claim.id: claim.version}))
                continue
            if obligation.status == "closed":
                continue
            if obligation.kind == "formal_argument":
                obligation = obligation.model_copy(update={"acceptance_method": "formal_encoding"})
            outcome = runtime.run_verification(task, claim, obligation,
                                               evidence=evidence)
            usage.tool_calls += 1 if outcome.evaluated else 0
            obligation_payload = {
                **obligation.model_dump(mode="json"),
                **dict(outcome.obligation_updates or {}),
            }
            changes.append(build_proposal(
                "obligation", payload=obligation_payload, object_id=obligation.id,
                rationale=f"义务核验 ({outcome.tool or '未执行'}): "
                          f"{obligation.statement[:120]}",
                input_versions={claim.id: claim.version}))
            if outcome.record is not None:
                verified += int(outcome.record.usable is True)
                changes.append(build_proposal(
                    "verification",
                    payload={"record": outcome.record.model_dump(mode="json"),
                             "result": (outcome.result.model_dump(mode="json")
                                        if outcome.result is not None else {}),
                             "obligation_id": obligation.id},
                    object_id=outcome.record.id,
                    rationale=f"核验记录 {outcome.tool}: {outcome.record.status}",
                    input_versions=dict(outcome.record.verification_closure or {})))
            if outcome.obligation_updates.get("status") == "refuted":
                continue  # A valid counterexample resolves this goal; do not "repair" it away.
            if not outcome.closed:
                reason = str(outcome.obligation_updates.get("detail", "")
                             or obligation.statement)
                unresolved.append(f"{obligation.statement[:120]}: {reason[:200]}")
                verification_status = (outcome.result.status.value if outcome.result else
                    str(getattr(outcome.obligation_updates.get("validation_status"), "value",
                                outcome.obligation_updates.get("validation_status", ""))))
                encoding_failed = verification_status == 'unsupported'
                if not obligation.required:
                    continue
                needs.append(ResearchNeed(
                    kind=(NeedKind.derivation if encoding_failed else
                          NeedKind.model_condition if obligation.kind == "formal_argument" else NeedKind.clause),
                    statement=f"义务未关闭: {clip(obligation.statement, 160)}",
                    why=reason[:300],
                    blocked_refs=[ObjectRef(id=claim.id, version=claim.version)],
                    hints={"claim_id": claim.id, "claim_version": claim.version, "obligation_id": obligation.id,
                           "root_claim_id": task.hints.get("root_claim_id") or claim.id,
                           "derivation_depth": int(task.hints.get("derivation_depth") or 0),
                           "trigger_id": "obligation:" + obligation.id,
                           "verification_status": verification_status, "repair_encoding": encoding_failed,
                           "verification_detail": reason,
                           "failed_arguments": outcome.record.arguments if encoding_failed and outcome.record else {}},
                    acceptance=(["按具体诊断修复符号声明或拆解不支持的表达式；不得原样重试或宣称命题已被反驳"]
                                if encoding_failed else ["给出可定位依据、工具核验记录或显式声明"]),
                    blocking=False))

        # 5. claim 候选: 只带**结构化事实** (陈述/形式片段/步骤), 不带科学等级
        claim_payload = claim.model_dump(mode="json")
        for name in ("status", "assurance", "support_kind", "validation_status",
                     "coverage", "verification_scope", "verification_closure"):
            claim_payload.pop(name, None)
        claim_payload["strategy"] = str(plan_outcome.payload.get("strategy")
                                        or claim_payload.get("strategy") or "derivation")
        if not is_design_claim(claim):
            claim_payload["steps"] = steps_outcome.payload.get("step_items") or []
        claim_payload["kernel"] = True
        claim_payload["subquestion"] = task.subquestion
        changes.append(build_proposal(
            "claim", payload=claim_payload, object_id=claim.id,
            rationale=(f"形式化闭环: {plan_outcome.summary}; {steps_outcome.summary}; "
                       f"核验 {verified} 条"),
            input_versions={claim.id: claim.version},
            may_change_conclusion=False))
        # 证据归属: 把上下文里的可用证据绑定到**本条命题的当前版本**。
        # 没有这一步, 交付包里只有"一堆材料", 讲不出"这条结论依据哪条来源、适用条件
        # 是什么"; 而关系强度取自材料自己的判定 (不确定就是 insufficient), 不默认支持。
        changes.extend(_evidence_links_for(task, claim, context))
        for kind, object_id, payload in steps_outcome.writes:
            if kind == "attempt":
                changes.append(build_proposal("attempt", payload=payload, object_id=object_id,
                    rationale="保存实际推导步骤；complete 表示记录完整，不表示命题已证明",
                    input_versions={claim.id: claim.version}))

        form_notes.extend(steps_outcome.notes)
        # 摘要里保留核验与独立审查的计数: 界面与用例据此看出"到底跑过什么",
        # 只报"闭环了"会掩盖"一条义务都没验"这种真实情况。
        summary = (f"形式化闭环: {plan_outcome.summary}; {steps_outcome.summary}; "
                   f"{len(pending)} 条义务, 核验 {verified} 条, "
                   f"未关闭 {len(unresolved)} 条")
        runtime.emit("reasoning_kernel_used", {
            "task_id": task.task_id, "claim_id": claim.id,
            "design": is_design_claim(claim), "obligations": len(pending),
            "verified": verified, "unresolved": len(unresolved)})
        return self.completed(
            task, summary, changes=changes, needs=needs,
            unresolved=[*form_notes[:4], *unresolved[:8]],
            usage=usage,
            payload={"schema": "ReasoningResult/v1", "kernel": True,
                     "strategy": "derivation", "claim_id": claim.id,
                     "plan": plan_outcome.payload, "steps": steps_outcome.payload,
                     "obligations": len(pending), "verified": verified})

    def fallback_claims(self, task: AgentTask, context: ContextPack,
                        strategy: str) -> tuple[list[dict[str, Any]], str]:
        """语义综合不可用时，仅报告资料状态，不生成新科学命题。

        已有支持和反驳仅适用于其登记的命题版本。无法进行语义综合时只返回
        资料状态，不能把这些关系转移到任意新任务，也不把资料计数注册为命题。
        """
        # A relation is bound to an existing claim/version, never to the next
        # arbitrary task subject. Without synthesis we cannot manufacture a new
        # scientific statement from counts or transfer a local support judgement.
        evidence = context.objects.get("evidence") or []
        if not evidence:
            return [], "规则路径没有证据可用, 未生成候选命题"
        locatable = sum(bool(e.get("locator") or e.get("location")) for e in evidence)
        return [], (f"已取得 {len(evidence)} 条材料，其中 {locatable} 条可定位；"
                    "规则路径仅保留检索记录与已有支持关系，不能把它们改写为当前问题的新科学命题")


def _formalisable_subject(context: ContextPack, task: AgentTask | None = None):
    """从角色上下文还原"可形式化的命题 + 义务 + 证据"。

    图状态里只放引用与摘要 (`unified_state` 的约束), 因此角色侧按引用重建**领域对象**
    再交给内核 —— 内核只接受领域对象, 不接受任意字典, 这样"内核里没有 LLM、不接受
    自由文本当命题"就是类型层面的事实。
    """
    from src.research.schemas import Claim, ProofObligation

    rows = list(context.objects.get("claim") or [])
    requested = str((task.hints or {}).get("claim_id") or "") if task else ""
    requested_ids = [requested] if requested else [ref.id for ref in (task.input_refs if task else [])
                                                if any(row.get("id") == ref.id for row in rows)]
    if requested_ids:
        rows = [row for row in rows if row.get("id") in requested_ids]
    else:
        # General exploration must not repeatedly pick an unencoded background claim.
        rows = [row for row in rows if row.get("formal_spec") or (row.get("lhs") and row.get("rhs"))
                or (row.get("expr") and row.get("wrt")) or row.get("design_v")]
    claim: Claim | None = None
    for row in rows:
        claim = _parse(Claim, row)
        if claim is not None and claim.statement:
            break
        claim = None
    if claim is None:
        return None, [], []

    obligations = [o for o in (_parse(ProofObligation, row)
                               for row in context.objects.get("obligation") or [])
                   if o is not None and o.claim_id in ("", claim.id) and o.claim_version == claim.version]
    from src.research.snapshot import _evidence_of
    evidence = []
    for row in context.objects.get("evidence") or []:
        if row.get("claim_id") not in (None, "", claim.id):
            continue
        if row.get("claim_id") and row.get("claim_version", claim.version) != claim.version:
            continue
        try:
            evidence.append(_evidence_of(row))
        except (ValueError, TypeError):
            continue
    return claim, obligations, evidence


def _formal_subject(task: AgentTask, context: ContextPack):
    """这条任务要形式化什么: 上下文里已有的命题, 或从题面自己形式化出来的。"""
    claim, obligations, evidence = _formalisable_subject(context, task)
    if claim is not None:
        return claim, obligations, evidence, []
    if task.hints.get("claim_id"):
        return None  # Never substitute another assertion for a missing requested target.

    formulated = _formulate_from_request(task, context)
    if formulated is None:
        return None
    claim, obligations, notes = formulated
    return claim, obligations, evidence, notes


def _formulate_from_request(task: AgentTask, context: ContextPack):
    """把题面形式化成"命题 + 义务" (确定性路径, 零 LLM)。"""
    candidates = [
        str(context.request or ""),
        task_intent(task),
        str((context.objects.get("brief") or [{}])[0].get("main_question", "")
            if context.objects.get("brief") else ""),
    ]
    candidates.extend(str(row.get("text") or row.get("content") or row.get("extracted_text") or "")
                      for row in context.attachments)
    seen: set[str] = set()
    for text in candidates:
        body = text.strip()
        if not body or body in seen:
            continue
        seen.add(body)
        formulated = _try_formulate(body, task)
        if formulated is None:
            continue
        claim, obligations, notes = formulated
        return claim, obligations, notes
    return None


def _try_formulate(text: str, task: AgentTask):
    """对**一段**文本做形式化; 抽不出命题时返回 None。"""
    from src.research.formulation import formulate_problem

    try:
        formulated = formulate_problem(
            request=text, project_id=task.project_id or "research",
            problem_id=task.problem_id or "problem",
            available=_available_backends())
    except Exception:  # noqa: BLE001 - 该说法形式化失败就换下一种, 不编命题
        return None
    if not formulated.claims:
        return None
    notes = list(formulated.notes)
    claim = _first_claim(formulated)
    if claim is None:
        return None
    if len(formulated.claims) > 1:
        notes.append(f"题面抽出 {len(formulated.claims)} 条命题, 本次先处理第一条")
    obligations = [o for o in (_parse(_obligation_model(),
                                      o.model_dump(mode="json")
                                      if hasattr(o, "model_dump") else o)
                               for o in formulated.obligations) if o is not None]
    # 义务可能没有绑定命题 (跨命题共享): 只保留指向本条命题的, 没有归属的归给本条。
    obligations = [o for o in obligations if o.claim_id in ("", claim.id)]
    for obligation in obligations:
        if not obligation.claim_id:
            obligation.claim_id = claim.id
            obligation.claim_version = claim.version
    return claim, obligations, notes


def _first_claim(formulated: Any):
    """取第一条可解析的命题; 无法解析时返回 None (不猜、不补默认语义)。"""
    for item in formulated.claims:
        claim = _parse(_claim_model(), item.model_dump(mode="json")
                       if hasattr(item, "model_dump") else item)
        if claim is not None and claim.statement:
            return claim
    return None


def _available_backends() -> dict[str, bool]:
    """形式化时用的后端可用性 (义务的 `acceptance_method` 由它决定)。"""
    from src.verification.runner import available_tools

    return available_tools()


def _claim_model():
    from src.research.schemas import Claim

    return Claim


def _obligation_model():
    from src.research.schemas import ProofObligation

    return ProofObligation


def _evidence_links_for(task: AgentTask, claim: Any,
                        context: ContextPack) -> list[ChangeProposal]:
    """上下文证据 → **本条命题当前版本**的归属候选。

    只在材料确实带支持关系判定时才写"条件匹配"; 其余情况如实写 `insufficient`
    (检索命中不等于支持)。关系的来源是材料自己的 `relation` 字段, 这里不重新判语义
    —— 规则层判不出"这段文字支持这个论断", 编一个关系比不写更糟。
    """
    from src.research.evidence_targets import evidence_link
    out = []
    for row in (context.objects.get("evidence") or [])[:20]:
        link = evidence_link(claim.id, claim.version, row, reviewer="reasoning")
        if link is not None:
            out.append(build_proposal("evidence_link", payload=link.model_dump(mode="json"),
                object_id=link.id, rationale=f"命题 {claim.id} ← 证据 {link.source_ref.id} ({link.support_scope})",
                input_versions={claim.id: claim.version}))
    return out


def _obligations_for_existing_claim(claim: Any) -> list[Any]:
    """已有命题的义务清单 (来自唯一的形式化判据, 不是角色自己列的)。"""
    from src.research.problem_formulator import obligations_for_claim
    from src.research.schemas import Relation

    wants_equality = getattr(claim, "relation", None) == Relation.eq
    rows = obligations_for_claim(claim, _available_backends(),
                                 wants_equality=wants_equality)
    out = []
    for row in rows:
        parsed = _parse(_obligation_model(), row.model_dump(mode="json")
                        if hasattr(row, "model_dump") else row)
        if parsed is not None:
            out.append(parsed)
    return out


def _with_counterexample_obligation(claim: Any, obligations: list[Any],
                                    runtime: AgentRuntime) -> list[Any]:
    """可编码反例搜索时，补一条反例义务。"""
    from src.research.schemas import ProofObligation

    if any(getattr(o, "kind", "") == "refute" for o in obligations):
        return obligations
    try:
        if not runtime.verification_service().has_counterexample_check(claim):
            return obligations
    except Exception:  # noqa: BLE001 - 不可用时不造假: 少一条义务, 不假装搜过
        return obligations
    obligations.append(ProofObligation(
        statement=f"搜索反例: {clip(getattr(claim, 'statement', ''), 160)}",
        kind="refute",
        acceptance_method="refute",
        claim_id=claim.id,
        claim_version=int(getattr(claim, "version", 1) or 1),
        # **非必要义务**: "没找到反例"不构成证明, 因此它不能挡住已证明的结论。
        # 但一旦真的找到反例, 状态归并会把命题判为 refuted (反例不受 required 限制)。
        required=False,
        detail="找满足前提的反例; 找不到不等于命题成立 (只记有限测试证据)",
    ))
    return obligations


def _merge_obligations(claim: Any, obligations: list[Any]) -> list[Any]:
    """义务去重: 同 id 只留一条; 同陈述只留一条 (反方审查会重复提出同一条)。"""
    seen_ids: set[str] = set()
    seen_text: set[str] = set()
    out: list[Any] = []
    for obligation in obligations:
        if obligation is None:
            continue
        if obligation.claim_id and obligation.claim_id != claim.id:
            continue
        key = str(getattr(obligation, "statement", "")).strip()
        if obligation.id in seen_ids or (key and key in seen_text):
            continue
        seen_ids.add(obligation.id)
        if key:
            seen_text.add(key)
        out.append(obligation)
    return out


def _parse(model: Any, row: Any) -> Any:
    """把快照行还原为领域对象; 字段不全时返回 None (不猜、不补默认语义)。"""
    if not isinstance(row, dict):
        return None
    try:
        return model(**row)
    except Exception:  # noqa: BLE001 - 单行字段不全就跳过该行
        return None


def _attempt_from_plan(plan_outcome) -> Any:
    """从内核返回的计划载荷里还原 `ProofAttempt` (推导步骤的载体)。"""
    from src.research.schemas import ProofAttempt

    raw = (plan_outcome.payload or {}).get("attempt")
    if not isinstance(raw, dict):
        return ProofAttempt()
    try:
        return ProofAttempt(**raw)
    except Exception:  # noqa: BLE001 - 载荷不全时给空尝试, 由内核补"无形式化片段"步骤
        return ProofAttempt()


def _separate_application_lemmas(candidates):
    """Separate conditional arithmetic from any field prediction or scenario."""
    from src.research.schemas import FormalSpec, stable_id

    expanded, emitted = [], set()
    for row in candidates:
        plan_field = {"predictive": "predictive_validation", "scenario": "scenario_parameters"}.get(row.get("claim_type"))
        if (not plan_field or not (row.get("study") or {}).get(plan_field)
                or not row.get("formal_spec") or row.get("statement_role", "assertion") != "assertion"
                or any(row.get(key) for key in ("lhs", "rhs", "wrt", "expr"))):
            expanded.append(row)
            continue
        try:
            spec = FormalSpec.model_validate(row["formal_spec"])
        except ValueError:
            expanded.append(row)  # Keep the original validation diagnostic and repair path.
            continue
        variables = ", ".join(f"{name}∈{domain}" for name, domain in sorted(spec.variables.items()))
        premise = " 且 ".join(spec.premises)
        statement = f"条件引理（{variables}）：" + (f"若 {premise}，则 " if premise else "") + spec.conclusion
        alias = stable_id("lemma", statement)
        if alias not in emitted:
            expanded.append({**{k: row[k] for k in ("variables", "variable_domains", "question_ids") if k in row},
                             "id": alias, "statement": statement, "claim_type": "descriptive", "study": {"design": "theory"},
                             "formal_spec": spec.model_dump()})
            emitted.add(alias)
        expanded.append({**row, "formal_spec": None, "dependencies": [*(row.get("dependencies") or []), alias]})
    return expanded


def _registered_model_ref(value, models, inherited):
    """Normalize the displayed id@vN only if that exact dependency is known."""
    from src.research.schemas import ObjectRef

    if isinstance(value, str):
        match = re.fullmatch(r"([^@\s]+)@v(\d+)", value)
        if not match:
            raise ValueError("model_ref 需要已登记的模型 id 和正整数版本")
        value = {"id": match[1], "version": int(match[2])}
    if not isinstance(value, dict) or type(value.get("version")) is not int or value["version"] < 1:
        raise ValueError("model_ref 必须给出已登记模型的正整数版本")
    ref = ObjectRef.model_validate(value)
    if value != inherited and not any(row.get("id") == ref.id and row.get("version", 1) == ref.version for row in models):
        raise ValueError(f"model_ref {ref} 不在本次可核对的模型版本中")
    return ref.model_dump()


def _repeats_formal_conclusion(claim: dict) -> bool:
    """Only drop identical comparison trees, allowing an exchange of sides."""
    import ast

    spec = claim.get("formal_spec")
    relation = claim.get("relation")
    if (not isinstance(spec, dict) or relation not in ("==", "!=", "<", "<=", ">", ">=")
            or not claim.get("lhs") or not claim.get("rhs") or claim.get("expr") or claim.get("wrt")):
        return False
    inverse = {"<": ">", ">": "<", "<=": ">=", ">=": "<=", "==": "==", "!=": "!="}
    comparison = f"({claim['lhs']}) {relation} ({claim['rhs']})"
    reversed_comparison = f"({claim['rhs']}) {inverse[relation]} ({claim['lhs']})"
    conclusion = spec.get("conclusion")
    if not isinstance(conclusion, str) or max(len(comparison), len(conclusion)) > 4000:
        return False
    try:
        target = ast.dump(ast.parse(conclusion.strip(), mode="eval"))
        return any(ast.dump(ast.parse(expr, mode="eval")) == target for expr in (comparison, reversed_comparison))
    except (SyntaxError, ValueError, RecursionError):
        return False


def _needs_from_payload(value: Any) -> list[ResearchNeed]:
    out: list[ResearchNeed] = []
    for item in value or []:
        if not isinstance(item, dict):
            continue
        need = _need_from(item)
        if need is not None:
            out.append(need)
    return out


def _need_from(item: dict[str, Any]) -> ResearchNeed | None:
    """单条需求还原; 类型未登记时跳过 (而不是崩溃或猜一个类型)。"""
    try:
        return ResearchNeed(
            kind=str(item.get("kind") or "more_sources"),
            statement=str(item.get("statement") or ""),
            why=str(item.get("why") or ""),
            acceptance=as_list_of_str(item.get("acceptance")),
        )
    except Exception:  # noqa: BLE001 - 未登记的需求类型跳过
        return None


def _statement_for(task: AgentTask, context: ContextPack) -> str:
    """候选命题的主语: 优先用**研究问题**, 而不是子任务措辞。

    理由与 EvidenceAgent 的检索目标一致: 子问题措辞是"要做什么", 命题主语应该是
    "要判定什么"。拿子任务措辞当命题主语会把待检验的判断变成任务描述。
    """
    for row in context.objects.get("brief") or []:
        question = str(row.get("main_question", "") or "").strip()
        if question:
            return question
    if str(context.request or "").strip():
        return str(context.request).strip()
    return task_intent(task)


def _model_handoff(context: ContextPack) -> str:
    """Supply complete model inputs. A name in context_summary cannot support derivation."""
    import json

    from src.agents.research_focus import research_questions
    from src.research.modeling import framework_decisions

    models = [row for row in context.objects.get("model") or []
              if row.get("id") and not row.get("stale") and not row.get("validation_problems")]
    if not models:
        return ""
    frameworks, _ = framework_decisions(models, research_questions(context))
    planned = sorted(models, key=lambda m: (not m.get("selected"), m["id"] not in frameworks.values()))
    fields = ("id", "version", "name", "question_ids", "claim_id", "claim_version", "variables", "formal_encoding",
              "assumptions", "mechanism", "applicability", "open_conditions", "verified_scope", "selected")
    parts, remaining = [], 6500
    for row in planned:
        item = {k: row[k] for k in fields if k in row}
        item["conditional_framework"] = row["id"] in frameworks.values()
        encoded = json.dumps(item, ensure_ascii=False, separators=(",", ":"))
        if len(encoded) <= remaining:
            parts.append(encoded)
            remaining -= len(encoded)
        else:
            parts.append(f"模型 {row['id']} 过长，勿从摘要猜测公式或前提。")
    return "# 模型及适用前提（选用不代表已验证，未选模型仅可比较）\n" + "\n".join(parts) + "\n"


def _reasoning_passages(task: AgentTask, context: ContextPack) -> str:
    """Show the observations from which a scoped assertion can actually be formulated."""
    import json
    from src.kb.text_quality import source_text_issues
    from src.research.evidence import quote_is_locatable
    from src.research.snapshot import _evidence_of

    versions = {c.get("id"): c.get("version", 1) for c in context.objects.get("claim") or []}
    focus = task.hints.get("claim_id")
    passages = {}
    for row in context.objects.get("evidence") or []:
        if not row.get("excerpt") or source_text_issues(row):
            continue
        try:
            item = _evidence_of(row)
        except ValidationError:
            continue
        if not (item.location or item.page):
            continue
        judged = (item.reviewer in {"llm", "human"} and versions.get(item.claim_id) == item.claim_version
                  and quote_is_locatable(item, item.support_evidence))
        observation = {"source_id": item.source_id, "title": item.title, "locator": item.location or item.page,
                       "passage": clip(item.support_evidence if judged else item.excerpt, 450)}
        if judged:
            observation.update(claim_id=item.claim_id, claim_version=item.claim_version, relation=item.support.value,
                               scope=item.support_scope, target=item.supported_link or item.supported_target,
                               scope_relation=item.scope_relation.value if item.scope_relation else None,
                               conditions=item.condition_notes)
        else:
            observation["status"] = "候选原文，尚无此版本可定位的关系判定"
        key = (item.source_id, item.location, observation["passage"], observation.get("claim_id"),
               observation.get("scope"), observation.get("target"))
        priority = (not (judged and item.claim_id == focus), not judged,
                    item.support.value not in {"supports", "partially_supports", "contradicts"})
        passages.setdefault(key, (priority, observation))
    ordered = sorted(passages.values(), key=lambda pair: pair[0])
    return json.dumps([row for _, row in ordered[:12]], ensure_ascii=False)


def _research_text(context: ContextPack) -> str:
    parts = [context.request]
    parts.extend(str(row.get("main_question") or "") for row in context.objects.get("brief", []))
    parts.extend(str(row.get("text") or row.get("content") or row.get("extracted_text") or "")
                 for row in context.attachments)
    from src.research.query_planner import research_question_text
    return research_question_text("\n".join(parts))


def _topic_of(context: ContextPack) -> str:
    for row in context.sources:
        candidate = str(row.get("source_set_id", "") or "")
        if candidate:
            return candidate
    return ""


def _has_data(context: ContextPack) -> bool:
    return bool(context.objects.get("dataset"))
