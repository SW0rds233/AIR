from __future__ import annotations

"""ValidationPlanningAgent 验证方案。"""

import json
from typing import Any

from src.agents.base import (
    AgentBase,
    build_proposal,
    clip,
    context_summary,
    extract_json,
    task_intent,
)
from src.agents.protocol import (
    AgentResult,
    AgentTask,
    ContextPack,
    NeedKind,
    ResearchNeed,
    UsageRecord,
)
from src.agents.runtime import AgentRuntime, ToolSpec
from src.agents.tools import readonly_data_tools, stats_tools

__all__ = ["ValidationPlanningAgent", "validate_plan_payload"]


class ValidationPlanningAgent(AgentBase):
    """验证方案角色。"""

    role = "validation"
    prompt_version = "validation/v1"
    kinds = ("validation_plan",)

    SYSTEM = """你是"验证方案"智能体。

你的任务: 针对未决义务或竞争解释, 设计**能区分它们**的验证方案, 并写成可执行的建议。

方案必须包含:
1. 要区分的假设/解释 (至少两个, 否则不需要验证);
2. 自变量/干预、因变量/观测、单位;
3. 参数取值与**来源** (资料实测 / 文献 / 假设, 逐项标注);
4. 对照组与混杂控制;
5. 指标、判据 (什么结果支持哪种解释) 与阈值;
6. 所需数据、工具与预算、停止条件;
7. 该方案的局限与什么情况下它无法区分。

纪律:
- 只给**建议**: 你不执行仿真或实验, 也不把查询到的数据说成新的实验结果;
- 参数没有来源就标"假设"并列出核查需求, 不得编造数值;
- 方案无法区分竞争解释时如实说明。

最终输出 JSON:
{"competing": [""], "design": {"treatment": "", "outcome": "", "units": "", "controls": [""], "confounders": [""]},
 "parameters": [{"name": "", "value": "", "unit": "", "source": "measured|literature|assumption", "note": ""}],
 "metrics": [{"name": "", "criterion": "", "supports": ""}],
 "budget": {"compute": "", "data": "", "time": ""}, "stop_conditions": [""],
 "limitations": [""], "needs": [{"kind": "more_sources|empirical_support|model_condition", "statement": "", "why": ""}]}
"""

    def tools(self, task: AgentTask, context: ContextPack,
              runtime: AgentRuntime) -> list[ToolSpec]:
        return [*readonly_data_tools(), *stats_tools()]

    def _run(self, task: AgentTask, context: ContextPack, runtime: AgentRuntime,
             usage: UsageRecord, tools: list[ToolSpec]) -> AgentResult:
        plan: dict[str, Any] = {}
        parse_note = ""
        # 先把内核生成的规格 (若有) 作为草稿交给模型/规则细化。
        # 规格构造与拒绝判据由 reasoning_kernel.validation_plan_for 负责。
        kernel_outcome = self.plan_via_kernel(task, context)
        candidates = []
        if kernel_outcome is not None and not kernel_outcome.ok \
                and kernel_outcome.payload.get("refused"):
            candidates = _comparison_candidates(task, context)
            if len(candidates) < 2:
                return self.partial(task, kernel_outcome.summary,
                                    unresolved=[kernel_outcome.summary], usage=usage,
                                    payload={"schema": "ValidationPlan/v1", "refused": True,
                                             "reason": kernel_outcome.payload.get("reason", "")})
        if kernel_outcome is not None and kernel_outcome.ok:
            # 内核已经给出规格: 它是 `ExperimentSpec` 的结构, 不能当自由文本方案再走
            # `validate_plan_payload` (那套字段是"自然语言方案"的契约, 会误判为缺判据)。
            return self.completed(
                task, kernel_outcome.summary,
                changes=[build_proposal(
                    "validation_plan",
                    payload={**kernel_outcome.payload["spec"],
                             "subquestion": task.subquestion, "executed": False,
                             "kernel": True},
                    rationale="按竞争预测/未闭义务给出实验实施建议 (**未执行**)",
                    input_versions={kernel_outcome.payload["spec"]["claim_id"]:
                                    kernel_outcome.payload["spec"]["claim_version"]})],
                unresolved=list(kernel_outcome.notes), usage=usage,
                payload={"schema": "ValidationPlan/v1", "kernel": True,
                         "spec": kernel_outcome.payload["spec"],
                         "executed": False})

        if runtime.llm_available("validation") and not task.budget.exceeded_by(usage):
            from langchain_core.messages import HumanMessage, SystemMessage

            if candidates:
                material = json.dumps([{k: row.get(k) for k in (
                    "id", "version", "question_ids", "name", "mechanism", "variables", "formal_encoding",
                    "distinguishing", "open_conditions", "source_refs")}
                    for row in candidates], ensure_ascii=False)
                instructions = ("从下列登记候选中选至少两个进行同一观测下的比较。competing 填模型 id；"
                    "每个 metrics 项写出可测的 name、判别规则 criterion 和 predictions 对象，"
                    "将模型 id 映射为其对这个指标的具体预测。design 给出处理、观测和分析单位，"
                    "budget.data 说明需从何处取得或怎样采集测量数据。若无法形成可区分设计，如实说明。\n")
                context_text = instructions + material
            else:
                context_text = context_summary(context)
            prompt = (
                f"# 验证需求\n{task_intent(task)}\n"
                f"# 预期收益\n{task.expected_gain or '(未声明)'}\n"
                f"# 上下文\n{context_text}"
            )
            llm = runtime.llm(task, usage, stage="validation")
            try:
                result = llm.invoke([SystemMessage(content=self.SYSTEM),
                                     HumanMessage(content=prompt)])
                payload, parse_note = extract_json(getattr(result, "content", ""))
            except Exception as e:  # noqa: BLE001
                payload, parse_note = None, f"验证方案调用失败: {e}"
            if isinstance(payload, dict):
                plan = payload

        if not plan and not candidates:
            plan = self.fallback_plan(task, context)
            if parse_note:
                plan.setdefault("limitations", []).append(
                    f"模型输出不可用 ({parse_note}), 本方案由规则模板生成")

        problems = validate_plan_payload(plan)
        if candidates:
            problems.extend(_check_model_comparison(plan, candidates))
            if parse_note:
                problems.append(parse_note)
        if problems:
            return self.blocked(
                task, "验证方案缺少可执行内容: " + "; ".join(problems[:3]),
                needs=[ResearchNeed(
                    kind=NeedKind.empirical_support,
                    statement="补齐验证方案的具体缺口：" + "；".join(problems[:3]),
                    why="没有变量/数据约束就无法给出可区分检验",
                    acceptance=["补充模型变量与可用数据范围"],
                )],
                usage=usage, payload={"schema": "ValidationPlan/v1", "plan": plan})

        plan["executed"] = False          # 明确标注: 建议, 未执行
        model_versions = {row["id"]: row["version"] for row in candidates if row["id"] in plan["competing"]}
        if model_versions:
            plan["execution_status"] = "proposed"
            plan["model_refs"] = [{"id": key, "version": version} for key, version in model_versions.items()]
        plan["validation_problems"] = problems
        change = build_proposal(
            "validation_plan",
            payload={**plan, "subquestion": task.subquestion, "executed": False},
            rationale="按竞争解释与可用数据给出验证实施建议 (未执行)",
            input_versions=model_versions,
        )
        summary = ("给出验证方案 (未执行): "
                   f"{len(plan.get('competing') or [])} 个竞争解释, "
                   f"{len(plan.get('metrics') or [])} 个判据")
        return self.completed(task, summary, changes=[change],
                              unresolved=problems[:5], usage=usage,
                              payload={"schema": "ValidationPlan/v1", "plan": plan,
                                       "executed": False})

    # ---- 验证方案内核 (M2) ----
    def plan_via_kernel(self, task: AgentTask, context: ContextPack):
        """走 `reasoning_kernel.validation_plan_for`: 生成**未执行**的实验/仿真规格。

        返回 `None` 表示上下文里没有可规划的对象; 返回 `ok=False` 表示内核**明确拒绝**
        (没有竞争预测也没有未闭义务) —— 那时不得用规则模板顶上, 否则就是"套模板充数"。
        """
        from src.research.reasoning_kernel import ReasoningOutcome, validation_plan_for
        from src.research.schemas import Claim

        claims = [claim for row in _rows(context, "claim") if row.get("id")
                  and (claim := _parse_row(Claim, row)) and claim.statement]
        requested = task.hints.get("claim_id")
        refs = {ref.id: ref.version for ref in task.input_refs
                if ref.id.startswith("clm-") or any(c.id == ref.id for c in claims)}
        if requested:
            refs = {requested: task.hints.get("claim_version", refs.get(requested))}
        if refs:
            claims = [c for c in claims if c.id in refs and refs[c.id] in (None, c.version)]
        elif task.hints.get("question_purpose") == "research":
            brief = next(iter(_rows(context, "brief")), {})
            question = next((q for q in brief.get("subquestions") or []
                             if q.get("subquestion_id") == task.subquestion), {})
            related = {task.subquestion, *(question.get("depends_on") or [])}
            matches = [c for c in claims if related.intersection(c.question_ids)]
            # A standalone validation question can target an upstream proposition
            # without being the scientific question that originally produced it.
            if matches or question.get("depends_on") or task.hints.get("question_kind") != "validation_plan":
                claims = matches
        if not claims:
            # Standalone design using user-supplied observations may use the
            # free-form planner, but a missing versioned target must stay missing.
            if not refs and context.attachments and not task.subquestion:
                return None
            return ReasoningOutcome(ok=False, summary="没有找到本次验证所针对的已登记命题版本",
                                    payload={"refused": True, "reason": "missing_validation_target"})
        from src.research.classification import is_applied_assertion
        if task.hints.get("question_kind") == "validation_plan":
            claims.sort(key=lambda c: not (is_applied_assertion(c) and c.evidence_requirements))
        for claim in claims:
            models = [m for m in _rows(context, "model") if m.get("claim_id") == claim.id
                      and (m.get("claim_version") or 1) == claim.version]
            model = next((m for m in models if m.get("selected") or m.get("why_chosen") is True),
                         models[0] if models else {})
            distinguishing = next((d for d in model.get("distinguishing") or []
                                   if isinstance(d, dict) and d.get("statement")
                                   and len(d.get("discriminates") or []) >= 2), None)
            open_obligation = any(row.get("claim_id") == claim.id and
                                  row.get("claim_version", 1) == claim.version and
                                  row.get("status", "open") in {"open", "blocked"} and row.get("required", True)
                                  for row in _rows(context, "obligation"))
            empirical = bool(is_applied_assertion(claim)
                             and claim.evidence_requirements and (claim.mechanism_links or
                             (claim.study.treatment and claim.study.outcome)))
            if distinguishing or open_obligation or empirical:
                evidence = [e for e in _evidence_rows(context)
                            if e.claim_id == claim.id and e.claim_version == claim.version]
                return validation_plan_for(claim, distinguishing=distinguishing,
                    open_obligation=open_obligation, empirical_design=empirical,
                    gaps=_rows(context, "gap"), evidence=evidence, model=model)
        return validation_plan_for(claims[0])

    # ---- 规则模板 ----
    def fallback_plan(self, task: AgentTask, context: ContextPack) -> dict[str, Any]:
        """规则模板: 从模型与数据卡里取真实变量, 未知项标为假设。

        它**不发明**参数值: 参数只来自上下文里已登记的数据卡/模型, 其余进
        `needs` 由主控派检索或建模。
        """
        models = context.objects.get("model") or []
        variables: list[dict[str, str]] = []
        for model in models:
            for variable in model.get("variables") or []:
                if isinstance(variable, dict):
                    variables.append({
                        "name": str(variable.get("symbol", "") or ""),
                        "unit": str(variable.get("unit", "") or ""),
                        "domain": str(variable.get("domain", "") or ""),
                    })
        datasets = context.objects.get("dataset") or []
        competing = [
            clip(str(model.get("name", "") or ""), 120) for model in models[:4]
        ] or ["当前结论成立", "当前结论不成立 (存在反例或替代解释)"]
        parameters = [{
            "name": str(item.get("name", "") or ""),
            "value": "",
            "unit": str(item.get("unit", "") or ""),
            "source": "assumption",
            "note": "规则模板未取得该参数取值: 需检索或实测",
        } for item in datasets[:5]]
        return {
            "competing": competing,
            "design": {
                "treatment": str(_first(context, "brief", "variables") or ""),
                "outcome": clip(task_intent(task), 160),
                "units": "",
                "controls": [],
                "confounders": [],
            },
            "parameters": parameters,
            "metrics": [{
                "name": "与竞争解释的可区分性",
                "criterion": "需要给出定量判据; 规则模板未指定阈值",
                "supports": "",
            }],
            "budget": {"compute": "未估算", "data": "见资料范围", "time": "未估算"},
            "stop_conditions": ["达到判据阈值", "预算上限", "无法取得必需数据时停止"],
            "limitations": [
                "本方案由规则模板生成, 未按具体竞争解释细化",
                *(["上下文里没有候选模型, 竞争解释由通用二分法代替"] if not models else []),
            ],
            "needs": ([{
                "kind": "empirical_support",
                "statement": "缺少参数实测值/文献值",
                "why": "没有参数来源时方案只能停在建议层面",
            }] if not datasets else []),
        }


def validate_plan_payload(plan: dict[str, Any]) -> list[str]:
    """确定性检查: 方案是否**可区分**且**未越权**。

    只查可判定项: 竞争解释数量、参数来源标注、判据是否有阈值、是否误标已执行。
    """
    problems: list[str] = []
    competing = plan.get("competing") or []
    if not isinstance(competing, list) or len(competing) < 2:
        problems.append("验证方案没有列出至少两个竞争解释 (无法区分则不需要该验证)")
    metrics = plan.get("metrics") or []
    if not isinstance(metrics, list) or not metrics:
        problems.append("验证方案没有给出判据指标")
    else:
        for index, metric in enumerate(metrics, 1):
            if not isinstance(metric, dict):
                problems.append(f"第 {index} 个判据不是对象")
                continue
            criterion = str(metric.get("criterion", "") or "")
            if not criterion.strip():
                problems.append(f"第 {index} 个判据没有给出判据内容")
            elif "未指定阈值" in criterion or "未给出" in criterion:
                problems.append(f"第 {index} 个判据缺少可执行的阈值")
    parameters = plan.get("parameters", [])
    if not isinstance(parameters, list):
        problems.append("参数必须按项列出")
        parameters = []
    for index, parameter in enumerate(parameters, 1):
        if not isinstance(parameter, dict):
            problems.append(f"第 {index} 个参数不是对象")
            continue
        source = str(parameter.get("source", "") or "")
        if source not in ("measured", "literature", "assumption"):
            problems.append(
                f"参数 {parameter.get('name', index)} 的来源未标注 "
                f"(measured/literature/assumption)")
    if plan.get("executed") is True:
        problems.append("本轮范围内验证方案不得标记为已执行")
    return problems


def _comparison_candidates(task: AgentTask, context: ContextPack) -> list[dict]:
    """A failed claim-specific task must never substitute a different model comparison."""
    claim_ids = {row.get("id") for row in _rows(context, "claim")}
    if (task.hints.get("claim_id") or task.hints.get("claim_version") is not None
            or any(ref.id.startswith("clm-") or ref.id in claim_ids for ref in task.input_refs)):
        return []
    models = _rows(context, "model")
    model_ids = {row.get("id") for row in models}
    versions = {ref.id: ref.version for ref in task.input_refs
                if ref.id in model_ids or ref.id.startswith(("mdl-", "modobj-"))}
    if versions:
        models = [row for row in models if row.get("id") in versions and versions[row["id"]] == row.get("version")]
        if {row["id"] for row in models} != set(versions):
            return []
    else:
        brief = next(iter(_rows(context, "brief")), {})
        question = next((row for row in brief.get("subquestions") or []
                         if row.get("subquestion_id") == task.subquestion and row.get("kind") == "validation_plan"), None)
        if not question:
            return []
        related = {task.subquestion, *(question.get("depends_on") or [])}
        models = [row for row in models if related.intersection(row.get("question_ids") or [])
                  or row.get("_task_id") in task.depends_on]
    return [row for row in models if row.get("id") and isinstance(row.get("version"), int) and row["version"] > 0
            and (row.get("mechanism") or row.get("formal_encoding") or row.get("distinguishing"))]


def _check_model_comparison(plan: dict, candidates: list[dict]) -> list[str]:
    problems = []
    ids = {row["id"] for row in candidates}
    competing = plan.get("competing")
    if not isinstance(competing, list) or not all(isinstance(key, str) and key in ids for key in competing):
        return ["competing 应仅列出本次比较的已登记模型 id"]
    compared = set(competing)
    if len(compared) < 2:
        return ["方案至少须比较两个不同的已登记候选模型"]
    design, budget = plan.get("design"), plan.get("budget")
    if not isinstance(design, dict) or not all(_specified(design.get(k)) for k in ("treatment", "outcome", "units")):
        problems.append("请给出处理或分组、可测结果与观测单位")
    if not isinstance(budget, dict) or not _specified(budget.get("data")):
        problems.append("请说明测量数据来源或采集方法")
    covered = set()
    metrics = plan.get("metrics")
    for metric in metrics if isinstance(metrics, list) else []:
        if not isinstance(metric, dict):
            continue
        predictions = metric.get("predictions")
        if (not _specified(metric.get("name")) or not _specified(metric.get("criterion"))
                or not isinstance(predictions, dict) or not predictions.keys() <= compared
                or not all(_specified(value) for value in predictions.values())
                or len({"".join(value.split()).casefold() for value in predictions.values()}) < 2):
            problems.append("每个判据须写明测量指标及至少两个已登记模型针对此指标的不同预测")
        else:
            covered.update(predictions)
    if compared - covered:
        problems.append("有候选模型缺少可区分的观测预测")
    return problems


def _specified(value: Any) -> bool:
    return isinstance(value, str) and value.strip().lower() not in {
        "", "tbd", "n/a", "unknown", "待定", "待补", "未知", "见资料范围",
    }


def _rows(context: ContextPack, kind: str) -> list[dict[str, Any]]:
    return [row for row in (context.objects.get(kind) or []) if isinstance(row, dict)]


def _evidence_rows(context: ContextPack) -> list[Any]:
    from src.research.schemas import SourceEvidence

    return [item for item in (_parse_row(SourceEvidence, row)
                              for row in _rows(context, "evidence"))
            if item is not None]


def _parse_row(model: Any, row: dict[str, Any]) -> Any:
    """快照行 → 领域对象; 字段不全返回 None (不猜)。"""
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
