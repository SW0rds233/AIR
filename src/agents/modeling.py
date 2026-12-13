from __future__ import annotations

"""ModelingAgent 问题建模。"""

import json
from typing import Any

from pydantic import ValidationError

from src.agents.base import (
    AgentBase,
    as_list_of_str,
    build_proposal,
    clip,
    extract_json,
    task_intent,
)
from src.agents.protocol import (
    AgentResult,
    AgentTask,
    ChangeProposal,
    ContextPack,
    NeedKind,
    ResearchNeed,
    UsageRecord,
)
from src.agents.runtime import AgentRuntime, TaskCancelled, ToolSpec
from src.agents.tools import readonly_data_tools
from src.research.schemas import ResearchModel, stable_id
from src.agents.research_focus import focused_questions, question_ids_for

__all__ = ["ModelingAgent", "normalise_model_candidate", "validate_model_payload"]


def normalise_model_candidate(model: dict[str, Any]) -> dict[str, Any]:
    """把智能体的结构化公式草案无损转为模型契约要求的字符串。"""
    candidate = dict(model)
    encoding = candidate.get("formal_encoding")
    if isinstance(encoding, (dict, list)):
        candidate["formal_encoding"] = json.dumps(
            encoding, ensure_ascii=False, sort_keys=True)
    return candidate


class ModelingAgent(AgentBase):
    """问题建模角色。"""

    role = "modeling"
    prompt_version = "modeling/v3"
    kinds = ("model", "assumption", "definition")

    SYSTEM = """你是"问题建模"智能体。

你的任务: 按研究契约把问题落成**可检验的模型**, 并说明它为什么忠实于原题。

必须给出:
1. 变量与量纲 (每个变量: 名称、含义、单位/量纲、取值范围或域);
2. 假设 (逐条写出来源: 题目给定 / 资料支持 / 本研究引入);
3. 将机制落实为可复算的方程、判定规则或可反驳的条件关系，说明每一步的适用前提;
4. 候选模型比较: 至少说明为什么选它、舍弃了哪些、各自在什么条件下适用;
5. 待核查条件 (还没有证据支撑的部分)。

纪律:
- 不得为了适配某个求解器而偷换题意; 量词与域必须与原题一致;
- 变不出来就如实列为未知, 不要编造;
- 只提交**候选模型**, 不声明结论成立。
- 若只提出一个用于建模子问题的条件分析框架，写明适用范围、选择理由、
  一个实际考虑过的替代方案与舍弃原因，并列出尚待观测的条件；没有比较依据可保留待选。
- 每个模型用 question_ids 关联实际回答的已登记研究问题。应用研究应说明活动、
  信息或作用机制、可观测结果、反事实与适用边界；技术条件应落到可测指标及阈值来源。
  净收益定义和代数移项只是分析工具，不能代替机制、差异化预测或可检验的结果。
  涉及变化或增量时，在相同对象、时间窗和单位下列出既有基线、变化方案和可观测差异。
  在 formal_encoding 中写出推理角色可直接使用的计算步骤、临界条件或反转条件，
  在 applicability 中说明至少一种失效情形。参数未知时保留符号并说明如何测量。
  若只能定性分析，指明可区分两种解释的观测，不虚构可计算性或实测值。
- claim_id 只填写本次可绑定且模型直接解释的命题。材料所属的命题不是默认建模对象。
  若任务是构建条件框架，优先把文献背景与模型前提分开。仅将题目明确给定的条件标作
  user_assumption，作者引入的可检验假设标作 proposed。资料中的个案、类比、未观测
  参数放在适用性讨论或 open_conditions 中，不能假定主体、技术或时期可以互换。
  使用 external 时，statement 必须逐字采用本次可用的外部前提，每条来源均须支持该项。
- background 关系只说明选题或机制背景，不支持外部假设。只有背景材料时仍可提出
  条件模型：将本研究引入的假设明确标为 proposed，逐条列出可证伪的 open_conditions。
  不得把未知外部事实改名为假设以冒充事实；写清它是假设且尚待检验。
纯数学问题应保持题面的对象、整数域、量词和约束，给出等价编码与两个方向的映射。
不得套用人群、处理/对照、测量误差等实证机制；题面定义可作为输入前提，
不需要为题面自定义对象虚构外部机制来源。使用既有定理仍需核读原文与适用条件。
返工应围绕指定 claim_id 补齐编码，不重新扩写整个领域的候选模型清单。

最终输出 JSON:
{"models": [{"name": "", "claim_id": "", "question_ids": [], "formal_encoding": "用字符串写出公式、约束和量词", "mechanism": "", "variables": [{"symbol": "", "meaning": "", "unit": "", "domain": ""}],
            "assumptions": [{"statement": "", "origin": "user_assumption|proposed|external",
                             "source_ids": []}],
            "applicability": "", "why_chosen": "", "rejected": [{"name": "", "reason": ""}],
            "open_conditions": [""]}],
 "unknowns": [""]}
"""

    def tools(self, task: AgentTask, context: ContextPack,
              runtime: AgentRuntime) -> list[ToolSpec]:
        # 建模需要看数据的真实结构 (列/单位/缺失), 因此给只读数据工具
        return readonly_data_tools()

    def _run(self, task: AgentTask, context: ContextPack, runtime: AgentRuntime,
             usage: UsageRecord, tools: list[ToolSpec]) -> AgentResult:
        candidates: list[dict[str, Any]] = []
        unknowns: list[str] = []
        parse_note = ""
        from src.research.classification import is_formal_question

        target_id, version = task.hints.get("claim_id"), task.hints.get("claim_version")
        if target_id and version is not None and not any(
                row.get("id") == target_id and row.get("version", 1) == version
                for row in context.objects.get("claim") or []):
            return self.blocked(task, "建模所针对的命题版本已变化，需依据新版本的判读重新比较", usage=usage)
        question = str((context.objects.get("brief") or [{}])[0].get("main_question")
                       or context.request)
        grounded_evidence = _model_grounding_evidence(context)
        no_empirical_basis = (task.source_policy in {"both", "user_kb", "autonomous"}
                              and not is_formal_question(question) and not grounded_evidence)
        if no_empirical_basis and not _construction_requested(task, context):
            return self.blocked(
                task, "授权资料尚无可用于应用建模的已判定来源",
                needs=[ResearchNeed(
                    kind=NeedKind.more_sources,
                    statement="补充与研究问题和候选机制直接相关的原文",
                    why="现有检索命中均为 insufficient 或不可定位，不能充当模型框架依据",
                    acceptance=["登记可定位片段并判定与研究问题的支持或背景关系"],
                    blocking=False)], usage=usage)
        # 有已读原文时先走**抽取出来的**建模内核: 它从证据构造互相竞争的
        # 候选机制并显式选中一个, 与旧引擎路径共用同一份实现 (差异测试见
        # tests/test_reasoning_kernel.py)。没有可用原文时内核返回
        # `requires_evidence`, 角色据此提出补检索需求而**不编模型**。
        kernel_result = self.propose_via_kernel(task, context, runtime, usage)
        if kernel_result is not None:
            return kernel_result

        construction = _construction_requested(task, context)
        claim_rows = _modeling_claim_rows(task, context)
        premises = _checked_premises(grounded_evidence, claim_rows)
        if runtime.llm_available() and not task.budget.exceeded_by(usage):
            from langchain_core.messages import HumanMessage, SystemMessage

            brief = (context.objects.get("brief") or [{}])[0]
            source_lines = "\n".join(
                f"- ref_id={row.get('source_id') or row.get('id')} "
                f"{clip(str(row.get('title', '')), 140)} | "
                f"{clip(str(row.get('excerpt', '')), 350)} | "
                f"定位 {row.get('locator') or '无'} | relation={row.get('relation') or row.get('support')} "
                f"scope={row.get('support_scope', '')} "
                f"局部判读={row.get('scope_relation', '')} 适用限制={clip(str(row.get('condition_notes') or ''), 220)}"
                for row in grounded_evidence[:20])
            if no_empirical_basis:
                source_lines = ("当前无已判定来源。仅据题设构造条件模型，保留符号参数、量纲、"
                                "可区分的替代解释和待测条件；不要引用外部事实或填写实测值。")
            prompt = (
                f"# 原始研究问题\n{clip(str(brief.get('main_question') or context.request), 2000)}\n"
                f"# 已识别对象与边界\n"
                f"对象: {clip(str(brief.get('objects') or []), 700)}\n"
                f"变量: {clip(str(brief.get('variables') or []), 700)}\n"
                f"量词: {clip(str(brief.get('quantifiers') or '未知'), 300)}\n"
                f"约束: {clip(str(brief.get('constraints') or []), 700)}\n"
                f"# 建模目标\n{task_intent(task)}\n"
                f"# 应回答的研究问题\n{json.dumps(focused_questions(task, context), ensure_ascii=False)}\n"
                f"# 验收标准\n" + "\n".join(f"- {c}" for c in task.acceptance_criteria) + "\n"
                f"# 本次可绑定命题（没有对应命题则留空）\n"
                f"{json.dumps({r['id']: r.get('statement') for r in claim_rows}, ensure_ascii=False)}\n"
                f"# 本次可用的外部前提（按来源编号，空集时不得引入 external 前提）\n"
                f"{json.dumps(premises, ensure_ascii=False)}\n"
                f"# 已检索资料（背景参考，不扩大前提范围）\n"
                f"{source_lines or '(当前没有可定位资料)'}"
            )
            llm = runtime.llm(task, usage, stage="modeling")
            try:
                result = llm.invoke([SystemMessage(content=self.SYSTEM),
                                     HumanMessage(content=prompt)])
                payload, parse_note = extract_json(getattr(result, "content", ""))
                if (construction and not (isinstance(payload, dict) and payload.get("models"))
                        and parse_note and not task.budget.exceeded_by(usage)):
                    result = llm.invoke([SystemMessage(content=self.SYSTEM), HumanMessage(content=prompt +
                        "\n前次响应无法解析。仅输出紧凑 JSON，公式中反斜杠须转义，缺失的观测放入 open_conditions。")])
                    payload, parse_note = extract_json(getattr(result, "content", ""))
            except TaskCancelled:
                raise
            except Exception as e:  # noqa: BLE001 - 调用失败退到确定性路径
                payload, parse_note = None, f"建模调用失败: {e}"
            if isinstance(payload, dict):
                candidates = [c for c in (payload.get("models") or [])
                              if isinstance(c, dict)]
                unknowns = as_list_of_str(payload.get("unknowns"))

        if not candidates and not construction:
            candidates = self.fallback_models(task, context)
            if parse_note:
                unknowns.append(f"模型输出解析失败, 已用规则建模: {parse_note}")

        if not candidates:
            return self.blocked(
                task,
                "无法从当前契约与资料形成候选模型" + (f"：{parse_note}" if parse_note else ""),
                needs=[ResearchNeed(
                    kind=NeedKind.model_condition,
                    statement="缺少可用于建模的变量/条件说明",
                    why="没有变量与域就无法建立可检验模型",
                    acceptance=["补充变量定义与适用范围, 或明确说明题目不要求建模"],
                    blocking=False)],
                usage=usage)

        changes: list[ChangeProposal] = []
        checks: list[str] = []
        accepted_candidates: list[dict[str, Any]] = []
        rejected_models = 0
        schema_errors: list[dict[str, Any]] = []
        known_source_ids = {
            str(row.get("source_id") or row.get("id") or "")
            for row in grounded_evidence
            if row.get("source_id") or row.get("id")
        }
        known_source_ids.update(str(row.get("id")) for row in grounded_evidence
                                if row.get("id"))
        from pathlib import PureWindowsPath
        known_input_ids = {str(value) for item in context.attachments if isinstance(item, dict)
                           for key in ("id", "attachment_id", "name", "filename", "path", "uri")
                           if (value := item.get(key))}
        known_input_ids |= {PureWindowsPath(value).name for value in known_input_ids}
        input_versions = {
            str(row.get("id") or row.get("source_id")): int(row.get("version", 1) or 1)
            for kind in ("claim", "evidence")
            for row in (context.objects.get(kind) or [])
            if row.get("id") or row.get("source_id")
        }
        candidates = self.repair_schema_once(
            candidates, task, runtime, usage, known_source_ids,
            premises=premises, known_inputs=known_input_ids)
        binding_problems = []
        known_claim_ids = {str(row["id"]) for row in claim_rows}
        for index, model in enumerate(candidates):
            model = normalise_model_candidate(model)
            # This path proposes conditional models. Selection requires the independent evidence comparison above.
            model["selected"] = False
            model["question_ids"] = question_ids_for(model, task, context)
            model["id"] = stable_id("mdl", task.project_id, task.problem_id, task.run_id,
                                    task.task_id, model.get("name") or index, index)
            claim_id = str(model.get('claim_id') or '')
            binding_error = ""
            if claim_id and claim_id not in known_claim_ids:
                binding_error = f'候选模型 {index+1} 的 claim_id={claim_id} 未登记或不属于本问题；保留未绑定模型，待明确关联'
                binding_problems.append(binding_error)
                unknowns.append(binding_error)
                model['claim_id'] = ''
            elif not claim_id and len(claim_rows) == 1 and (target_id or not construction):
                model["claim_id"] = str(claim_rows[0]["id"])
            model["claim_version"] = next((row.get("version", 1) for row in claim_rows
                                           if row["id"] == model.get("claim_id")), None)
            try:
                # Persist the validated aliases too (not merely the unnormalised input).
                model = ResearchModel.model_validate(model).model_dump(mode="json")
            except ValidationError as error:
                rejected_models += 1
                details = [{"candidate": index + 1,
                            "field": ".".join(str(part) for part in item["loc"]),
                            "type": item["type"], "message": item["msg"]}
                           for item in error.errors(include_input=False)[:8]]
                schema_errors.extend(details)
                unknowns.append(
                    f"候选模型 {index + 1} 未提交：" + "; ".join(
                        f"{item['field']}: {item['message']}" for item in details))
                continue
            problems = validate_model_payload(model, known_source_ids=known_source_ids,
                                              premises=premises,
                                              known_input_ids=known_input_ids)
            if binding_error:
                problems.append(binding_error)
            if (no_empirical_basis or construction) and (not model.get("open_conditions") or
                    not model.get("formal_encoding") or not model.get("variables") or not model.get("assumptions")):
                unknowns.append(f"候选模型 {index + 1} 未提交：条件模型须写明假设、变量、表达式和待测条件")
                rejected_models += 1
                continue
            checks.extend(problems)
            if any("未登记来源" in problem or "未关联来源" in problem
                   or "缺少支持关系" in problem
                   for problem in problems):
                rejected_models += 1
                unknowns.append(f"候选模型 {index + 1} 未提交：" + '; '.join(problems))
                continue
            model["validation_problems"] = problems
            accepted_candidates.append(model)
            changes.append(build_proposal(
                "model",
                payload={**model, "index": index, "subquestion": task.subquestion},
                rationale=clip(str(model.get("why_chosen", "") or ""), 300)
                          or "候选模型 (忠实度由规则检查)",
                input_versions=input_versions,
            ))
        from src.research.modeling import framework_decisions
        current_models = {row.get("id"): row for row in [*(context.objects.get("model") or []),
                                                          *accepted_candidates] if row.get("id")}
        frameworks, pending = framework_decisions(list(current_models.values()), focused_questions(task, context))
        unknowns.extend(f"建模问题 {qid} 仍待选择：{reason}" for qid, reason in pending.items())
        payload_out = {"schema": "ModelProposal/v1", "models": accepted_candidates,
                       "conditional_frameworks": frameworks, "pending_frameworks": pending,
                       "unknowns": unknowns, "fidelity_checks": checks,
                       "schema_errors": schema_errors, "candidate_problems": binding_problems}
        summary = f"提出 {len(changes)} 个候选模型"
        if any(model["id"] in frameworks.values() for model in accepted_candidates):
            summary += "；已按适用范围选用条件分析框架，经验结论仍待核验"
        if checks:
            summary += f"; 忠实度检查发现 {len(checks)} 处需核查"
        if rejected_models:
            summary += f"; {rejected_models} 个候选未通过字段或来源校验"
        if not changes:
            return self.blocked(
                task, summary,
                needs=[ResearchNeed(
                    kind=NeedKind.model_condition,
                    statement="修复候选模型的字段或来源关系；缺乏支持的机制须明确列为待检验假设",
                    why="; ".join(unknowns[:3]) or "候选模型未通过入库校验",
                    hints={"schema_errors": schema_errors, "fidelity_checks": checks},
                    acceptance=["修复列出的具体字段或来源错误，区分外部事实与本研究假设"],
                    blocking=False)],
                usage=usage, payload=payload_out)
        if rejected_models:
            return self.partial(task, summary, changes=changes,
                                unresolved=unknowns[:6], usage=usage, payload=payload_out)
        return self.completed(task, summary, changes=changes, unresolved=list(dict.fromkeys([*unknowns,*checks]))[:10],
                              usage=usage, payload=payload_out)

    def repair_schema_once(self, candidates, task, runtime, usage, known_sources,
                           *, premises=None, known_inputs=None):
        invalid = []
        for index, candidate in enumerate(candidates):
            try:
                model = ResearchModel.model_validate(normalise_model_candidate(candidate))
                problems = validate_model_payload(model.model_dump(mode='json'),
                    known_source_ids=known_sources, premises=premises,
                    known_input_ids=known_inputs)
                source_errors = [p for p in problems if any(term in p for term in
                    ('未登记来源', '未关联来源', '缺少支持关系'))]
                if source_errors:
                    invalid.append({'index': index, 'model': candidate, 'errors': source_errors})
            except ValidationError as error:
                invalid.append({"index": index, "model": candidate,
                    "errors": [{"field": ".".join(map(str, row["loc"])), "message": row["msg"]}
                               for row in error.errors(include_input=False)[:8]]})
        if not invalid or not runtime.llm_available("modeling") or task.budget.exceeded_by(usage):
            return candidates
        from langchain_core.messages import HumanMessage, SystemMessage
        try:
            response = runtime.llm(task, usage, stage="modeling").invoke([
                SystemMessage(content=self.SYSTEM + "\n修复列出的字段与来源关系错误，不增造来源。"
                    "无证据的外部事实保持未决；允许明确提出条件模型，但不得宣称假设已被资料支持。"),
                HumanMessage(content=json.dumps({"invalid": invalid, "known_source_ids": sorted(known_sources),
                    "allowed_external_premises": premises or {}, "objective": task.objective},
                                               ensure_ascii=False)
                    + '\n只返回 {"repairs":[{"index":0,"model":{}}]}，保留原序号。来源不足须保留为未决。')])
            payload, _ = extract_json(getattr(response, "content", ""))
            repaired = list(candidates)
            allowed = {row["index"] for row in invalid}
            for row in (payload.get("repairs") or []) if isinstance(payload, dict) else []:
                if isinstance(row, dict) and row.get("index") in allowed and isinstance(row.get("model"), dict):
                    repaired[row["index"]] = row["model"]
            runtime.emit("model_schema_repair", {"task_id": task.task_id, "candidates": len(invalid), "attempt": 1})
            return repaired
        except TaskCancelled:
            raise
        except Exception as error:
            runtime.emit("model_schema_repair_failed", {"task_id": task.task_id, "error_type": type(error).__name__})
            return candidates

    # ---- 建模内核 (M2): 从证据构造竞争候选并显式选中一人 ----
    def propose_via_kernel(self, task: AgentTask, context: ContextPack,
                           runtime: AgentRuntime,
                           usage: UsageRecord) -> AgentResult | None:
        """走 `reasoning_kernel.model_proposal_for`。

        返回 `None` 表示"上下文里没有可建模的命题/原文", 调用方退回通用路径
        (LLM 提案或规则建模); 返回 `blocked` 表示"内核明确说缺原文" —— 那时必须提
        补检索需求, 而不是生成一个没有来源的模型。
        """
        from src.research.reasoning_kernel import model_proposal_for

        claim, evidence = _modelling_subject(context, task)
        if claim is None:
            return None
        from src.research.classification import is_theoretical_claim, is_formal_question, has_empirical_context
        question = str((context.objects.get("brief") or [{}])[0].get("main_question") or context.request)
        from src.rag.relevance_filter import mentions, resolve_domain

        domain_terms = resolve_domain(question)
        if not domain_terms.is_empty():
            anchors = domain_terms.strong_in_domain or domain_terms.in_domain
            evidence = [item for item in evidence
                        if mentions(anchors, f"{item.title} {item.excerpt}")]
        grounded_ids = {str(row.get("id")) for row in _model_grounding_evidence(context)
                        if _has_checked_support(row, whole_claim=True) and row.get("claim_id") == claim.id
                        and row.get("claim_version", 1) == claim.version}
        evidence = [item for item in evidence if item.id in grounded_ids]
        if is_theoretical_claim(claim) or (is_formal_question(question) and not has_empirical_context(claim)):
            return None  # Mathematical encoding must not be selected by an empirical mechanism template.
        if not evidence:
            if _model_grounding_evidence(context) or _construction_requested(task, context):
                # The empirical kernel requires effect support. Background can
                # still motivate an explicitly conditional model via the LLM.
                return None
            # 有命题但没读到原文: 内核会拒绝, 这里如实提出需求 (不调 LLM 编模型)
            needs = [ResearchNeed(
                kind=NeedKind.more_sources,
                statement="缺少与原题同领域且可用于建模的已读原文",
                why="跨领域文献不得充当当前问题的机理模型锚点",
                acceptance=["按原始问题的领域专名重新检索并读取原文"],
                blocking=False)]
            return self.blocked(task, "缺少可用于建模的已读原文", needs=needs,
                                usage=usage)
        outcome = model_proposal_for(claim, evidence=evidence,
                                     contract=None, available=None)
        if not outcome.ok:
            if outcome.payload.get("requires_evidence"):
                return self.blocked(
                    task, outcome.summary,
                    needs=[ResearchNeed(
                        kind=NeedKind.model_condition,
                        statement=outcome.summary,
                        why="建模必须基于已读原文",
                        acceptance=["补齐可定位原文后重新建模"])],
                    usage=usage)
            return None

        changes = [build_proposal(
            "model",
            payload={**model, "index": index, "claim_id": claim.id, "claim_version": claim.version,
                     "distinguishing": outcome.payload["distinguishing"] if model.get("selected") else [],
                     "question_ids": question_ids_for(model, task, context),
                     "why_chosen": bool(model.get("selected")),
                     "subquestion": task.subquestion},
            rationale=("候选机制 (由已读原文比较得出; 是否忠实仍由规则检查)"
                       if not model.get("selected")
                       else "选中机制 (比较结果见 comparison)"),
            input_versions={claim.id: claim.version},
        ) for index, model in enumerate(outcome.payload["models"])]
        runtime.emit("modeling_kernel_used", {
            "task_id": task.task_id, "claim_id": claim.id,
            "candidates": len(outcome.payload["models"]),
        })
        return self.completed(
            task, f"建模 (内核): {outcome.summary}",
            changes=changes, unresolved=outcome.notes, usage=usage,
            payload={"schema": "ModelProposal/v1", "kernel": True,
                     "claim_id": claim.id,
                     "chosen_id": outcome.payload["chosen_id"],
                     "comparison": outcome.payload["comparison"],
                     "declaration": outcome.payload["declaration"],
                     "distinguishing": outcome.payload["distinguishing"]})

    # ---- 确定性建模 ----
    def fallback_models(self, task: AgentTask,
                        context: ContextPack) -> list[dict[str, Any]]:
        """规则建模: 从上下文里已识别出的对象/变量构造一个**结构完整**的候选。

        它不发明变量: 只把已经写出来的对象、单位、约束搬到模型结构里, 未知的一律
        列进 `open_conditions`。这样"没有 LLM"时也能给出可检查的模型, 而不是空壳。
        """
        variables = as_list_of_str(_first(context, "brief", "variables"))
        objects = as_list_of_str(_first(context, "brief", "objects")
                                 or _first(context, "claim", "objects"))
        constraints = as_list_of_str(_first(context, "brief", "constraints"))
        quantifier = str(_first(context, "brief", "quantifiers") or "")
        if not variables and not objects:
            return []
        return [{
            "name": "问题原样形式化 (规则建模)",
            "mechanism": "未由模型给出机制; 只记录题目已声明的对象与约束",
            "variables": [{"symbol": name, "meaning": "", "unit": "", "domain": ""}
                          for name in (variables or objects)],
            "assumptions": [],
            "applicability": clip(task.objective, 300),
            "why_chosen": "规则建模: 保持原题的量词与对象, 不引入未声明的机制",
            "rejected": [],
            "open_conditions": ([f"量词: {quantifier}"] if quantifier else [])
                                + [f"约束: {c}" for c in constraints[:6]]
                                + ["机制与变量语义尚需确认 (无模型输出时不做假设)"],
        }]


def validate_model_payload(model: dict[str, Any], *,
                           known_source_ids: set[str] | None = None,
                           supporting_source_ids: set[str] | None = None,
                           premises: dict[str, list[str]] | None = None,
                           known_input_ids: set[str] | None = None) -> list[str]:
    """忠实度与结构检查 (零 LLM)。

    只检查**可判定**的问题: 缺名称、变量无量纲/域、假设无来源、机制为空。
    这些是"模型看起来完整但其实无法检验"的常见形式, 与科学正确性无关。
    """
    problems: list[str] = []
    name = str(model.get("name", "") or "").strip()
    if not name:
        problems.append("候选模型缺少名称")
    if not str(model.get("mechanism", "") or "").strip():
        problems.append(f"模型 {name or '(未命名)'} 没有说明机制/方程形式")
    if known_source_ids is not None:
        unknown_refs = sorted(set(as_list_of_str(model.get("source_refs")))
                              - known_source_ids - (known_input_ids or set()))
        if unknown_refs:
            problems.append(f"模型 {name} 引用了未登记来源: {unknown_refs}")
    variables = model.get("variables") or []
    if not isinstance(variables, list):
        problems.append(f"模型 {name or '(未命名)'} 的 variables 不是列表")
    else:
        for index, variable in enumerate(variables, 1):
            if not isinstance(variable, dict):
                problems.append(f"模型 {name} 的第 {index} 个变量不是对象")
                continue
            if not str(variable.get("symbol", "") or "").strip():
                problems.append(f"模型 {name} 的第 {index} 个变量缺少符号")
            if not str(variable.get("domain", "") or "").strip():
                problems.append(
                    f"模型 {name} 的变量 {variable.get('symbol', index)} 未给出域/取值范围")
    assumptions = model.get("assumptions") or []
    if isinstance(assumptions, list):
        for index, assumption in enumerate(assumptions, 1):
            if not isinstance(assumption, dict):
                problems.append(f"模型 {name} 的第 {index} 条假设不是对象")
                continue
            if not str(assumption.get("origin", "") or "").strip():
                problems.append(
                    f"模型 {name} 的第 {index} 条假设没有来源 (题目/资料/本研究)")
            source_ids = as_list_of_str(assumption.get("source_ids"))
            if assumption.get("origin") == "external":
                statement = str(assumption.get("statement") or "").strip()
                if not source_ids:
                    problems.append(f"模型 {name} 的外部假设 {index} 未关联来源")
                elif ((supporting_source_ids is not None and not set(source_ids) <= supporting_source_ids)
                      or (premises is not None and any(statement not in premises.get(sid, []) for sid in source_ids))):
                    problems.append(f"模型 {name} 的外部假设 {index} 缺少支持关系：每条引文须支持这项具体前提")
            if known_source_ids is not None:
                permitted = set(known_source_ids)
                if assumption.get("origin") == "user_assumption":
                    permitted |= known_input_ids or set()
                unknown = sorted(set(source_ids) - permitted)
                if unknown:
                    problems.append(f"模型 {name} 的假设 {index} 引用了未登记来源: {unknown}")
    return problems


def _has_checked_support(row, *, whole_claim=False):
    from src.research.evidence import judged_support
    from src.research.snapshot import _evidence_of
    try:
        item = _evidence_of(row)
        return item.content_supports if whole_claim else judged_support(item)
    except (ValueError, TypeError):
        return False


def _modeling_claim_rows(task: AgentTask, context: ContextPack) -> list[dict]:
    """A citation to a neighbouring question does not bind this model to that claim."""
    rows = [r for r in context.objects.get("claim") or [] if r.get("id") and not r.get("stale")]
    if target := task.hints.get("claim_id"):
        return [r for r in rows if r["id"] == target]
    questions = set(question_ids_for({}, task, context))
    if questions:
        rows = [r for r in rows if questions.intersection(r.get("question_ids") or [])]
    return rows


def _checked_premises(evidence: list[dict], claims: list[dict]) -> dict[str, list[str]]:
    """Bind permission to a checked statement, never to a whole document."""
    from src.research.mechanisms import evidence_targets
    current = {(c["id"], c.get("version", 1)): c for c in claims}
    premises: dict[str, list[str]] = {}
    for row in evidence:
        key = (row.get("claim_id"), row.get("claim_version", 1))
        if key not in current or row.get("stale"):
            continue
        if row.get("support_scope", "claim") == "claim" and _has_checked_support(row, whole_claim=True):
            statement = current[key].get("statement")
        elif (row.get("support_scope") in {"parameter_assumption", "mechanism_link"}
              and row.get("scope_relation") == "supports" and _has_checked_support(row)):
            scope = row["support_scope"]
            statement = row.get("supported_link" if scope == "mechanism_link" else "supported_target")
            if statement not in evidence_targets(current[key])[scope]:
                continue
        else:
            continue
        if not isinstance(statement, str) or not statement.strip():
            continue
        for sid in {row.get("id"), row.get("source_id")} - {None, ""}:
            targets = premises.setdefault(sid, [])
            if statement.strip() not in targets:
                targets.append(statement.strip())
    return premises


def _construction_requested(task: AgentTask, context: ContextPack) -> bool:
    """A registered construction question can start from explicit hypotheses."""
    requested = set(question_ids_for({}, task, context))
    return any(q["kind"] in {"mechanism", "model_construction"} and q["question_id"] in requested
               for q in focused_questions(task, context))


def _model_grounding_evidence(context: ContextPack) -> list[dict[str, Any]]:
    from src.kb.text_quality import source_text_issues
    allowed = {"supports", "partially_supports", "background"}
    versions = {row["id"]: row.get("version", 1) for row in context.objects.get("claim") or [] if row.get("id")}
    return [row for row in context.objects.get("evidence") or []
            if isinstance(row, dict)
            and not row.get("stale") and (
                (not row.get("claim_id") and (row.get("relation") or row.get("support")) == "background")
                or (row.get("claim_id") in versions and row.get("claim_version", 1) == versions[row["claim_id"]]))
            and not source_text_issues(row)
            and str(row.get("relation") or row.get("support") or "") in allowed
            and str(row.get("excerpt") or "").strip()
            and str(row.get("locator") or row.get("location") or "").strip()
            and str(row.get("content_level") or "").lower() != "metadata"]


def _modelling_subject(context: ContextPack, task: AgentTask | None = None):
    """从角色上下文还原"可建模的命题 + 已读原文"。

    与 `ReasoningAgent` 的还原口径一致: 图状态只放引用, 角色侧按引用重建领域对象,
    因此内核只接受领域对象 (类型层面保证它不会被喂进自由文本当命题)。
    """
    from src.research.schemas import Claim
    from src.research.snapshot import _evidence_of

    claim: Claim | None = None
    rows = _modeling_claim_rows(task, context) if task else list(context.objects.get("claim") or [])
    requested = str((task.hints or {}).get("claim_id") or "") if task else ""
    requested_ids = [requested] if requested else [ref.id for ref in (task.input_refs if task else [])
                                                if any(row.get("id") == ref.id for row in rows)]
    if requested_ids:
        rows = [row for row in rows if row.get("id") in requested_ids]
    else:
        supported = {(row.get("claim_id"), row.get("claim_version", 1))
                     for row in _model_grounding_evidence(context)
                     if _has_checked_support(row, whole_claim=True)}
        rows.sort(key=lambda row: (row.get("id"), row.get("version", 1)) not in supported)
    for row in rows:
        candidate = _parse(Claim, row)
        if candidate is not None and candidate.statement:
            claim = candidate
            break
    if claim is None:
        return None, []
    evidence = []
    for row in context.objects.get("evidence") or []:
        try:
            item = _evidence_of(row)
        except (TypeError, ValueError):
            continue
        if item.excerpt:
            evidence.append(item)
    return claim, evidence


def _parse(model: Any, row: Any) -> Any:
    """快照行 → 领域对象; 字段不全返回 None (不猜)。"""
    if not isinstance(row, dict):
        return None
    try:
        return model(**row)
    except Exception:  # noqa: BLE001 - 单行字段不全就跳过该行
        return None


def _first(context: ContextPack, kind: str, key: str) -> Any:
    rows = context.objects.get(kind) or []
    for row in rows:
        if row.get(key):
            return row[key]
    return []
