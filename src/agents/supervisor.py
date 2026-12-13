from __future__ import annotations

"""主控负责理解研究问题、派工和复盘；运行时执行任务，判定层更新结论。"""

import json
import re
from collections.abc import Iterable, Sequence
from enum import Enum
from typing import Any, Literal

from pydantic import BaseModel, Field, model_validator

from src.agents.protocol import (
    AgentResult,
    AgentTask,
    NeedKind,
    ResearchNeed,
    ReviewIssueRef,
    RunBudget,
    TaskBudget,
    TaskOutcome,
    idempotency_key_for,
    role_of,
    utcnow,
)
from src.research.schemas import (
    ObjectRef,
    SourcePolicy,
    new_id,
    stable_id,
)
from src.agents.task_budget import task_budget_for

__all__ = [
    "DELIVERABLES",
    "SUBQUESTION_KINDS",
    "ResearchBrief",
    "SubQuestion",
    "SupervisorAgent",
    "SupervisorDecision",
    "TeamPlan",
    "classify_request",
    "needs_to_tasks",
]


# 可组合任务画像
#: 子问题类型。一个任务可以有多类子问题, 因此这里是列表而不是单一枚举 ——
#: 这正是"用一个 survey/theory/hybrid 枚举决定所有行为"要避免的。
SUBQUESTION_KINDS: tuple[str, ...] = (
    "literature_synthesis",     # 文献综合
    "existence_proof",          # 存在性/证明
    "mechanism",                # 机理解释
    "model_construction",       # 模型构造
    "case_comparison",          # 案例比较
    "data_availability",        # 数据可用性分析
    "validation_plan",          # 验证方案
)

#: 交付形态。
DELIVERABLES: tuple[str, ...] = (
    "source_list",              # 文献清单
    "problem_report",           # 问题报告
    "theoretical_conclusion",   # 理论结论
    "full_paper",               # 完整论文草稿
    "figures",                  # 图表
    "review_report",            # 审稿意见
    "validation_proposal",      # 验证建议 (未执行)
)


class SubQuestion(BaseModel):
    """一个可独立派工的子问题。"""

    subquestion_id: str = Field(default_factory=lambda: new_id("sq"))
    statement: str
    kind: str = "mechanism"
    #: 需要什么才算回答 (供派工的 acceptance_criteria 引用)。
    needs: list[str] = Field(default_factory=list)
    depends_on: list[str] = Field(default_factory=list)
    owner: str = ""             # 建议承接角色
    priority: int = 0
    purpose: Literal["research", "workflow"] = "research"

    @model_validator(mode="after")
    def _check_kind(self) -> SubQuestion:
        if self.kind not in SUBQUESTION_KINDS:
            raise ValueError(f"未登记的子问题类型: {self.kind!r}")
        return self

    def to_dict(self) -> dict[str, Any]:
        return {"subquestion_id": self.subquestion_id, "statement": self.statement,
                "kind": self.kind, "needs": list(self.needs),
                "depends_on": list(self.depends_on), "owner": self.owner,
                "priority": self.priority, "purpose": self.purpose}


class ResearchBrief(BaseModel):
    """主控对任务的理解。

    必须分开记录三个维度, 并**显式保留未知字段** —— 不因一个关键词强行设成因果研究。
    """

    brief_id: str = Field(default_factory=lambda: new_id("brief"))
    version: int = 1
    project_id: str = ""
    problem_id: str = ""
    original_request: str = ""
    #: 附件来源 (id + basename), 不复制正文。
    attachments: list[dict[str, Any]] = Field(default_factory=list)
    main_question: str = ""
    subquestions: list[SubQuestion] = Field(default_factory=list)
    #: 研究对象 (变量/对象/量词/约束/单位)。空值表示未识别, 不猜。
    objects: list[str] = Field(default_factory=list)
    variables: list[str] = Field(default_factory=list)
    quantifiers: str = ""
    constraints: list[str] = Field(default_factory=list)
    success_conditions: list[str] = Field(default_factory=list)
    #: 已有成果 (版本化引用)。
    existing_refs: list[ObjectRef] = Field(default_factory=list)
    #: 资料权限与能力。
    source_set_ids: list[str] = Field(default_factory=list)
    source_policy: str = SourcePolicy.user_kb.value
    autonomous_retrieval: bool = False
    may_execute: bool = False        # 是否允许执行仿真/实验 (首版一律 False)
    #: 输出要求。
    deliverables: list[str] = Field(default_factory=list)
    output_language: str = ""
    #: 未知字段与识别依据 —— 人审要能看出"哪些是规则定的、哪些是模型定的"。
    unknown_fields: list[str] = Field(default_factory=list)
    basis: str = ""
    created_at: str = Field(default_factory=utcnow)

    @model_validator(mode="after")
    def _check_deliverables(self) -> ResearchBrief:
        unknown = [d for d in self.deliverables if d not in DELIVERABLES]
        if unknown:
            raise ValueError(f"未登记的交付形态: {', '.join(unknown)}")
        return self

    def add_subquestion(self, statement: str, kind: str, *, owner: str = "",
                        needs: Iterable[str] = (), priority: int = 0,
                        purpose: Literal["research", "workflow"] = "research",
                        depends_on: Iterable[str] = ()) -> SubQuestion:
        existing = next((s for s in self.subquestions
                         if s.statement == statement and s.kind == kind), None)
        if existing is not None:
            return existing
        sub = SubQuestion(statement=statement, kind=kind, owner=owner,
                          needs=list(needs), priority=priority, purpose=purpose,
                          depends_on=list(depends_on))
        self.subquestions.append(sub)
        return sub

    def to_dict(self) -> dict[str, Any]:
        return {
            "brief_id": self.brief_id, "version": self.version,
            "project_id": self.project_id, "problem_id": self.problem_id,
            "original_request": self.original_request, "attachments": list(self.attachments),
            "main_question": self.main_question,
            "subquestions": [s.to_dict() for s in self.subquestions],
            "objects": list(self.objects), "variables": list(self.variables),
            "quantifiers": self.quantifiers, "constraints": list(self.constraints),
            "success_conditions": list(self.success_conditions),
            "existing_refs": [r.model_dump() for r in self.existing_refs],
            "source_set_ids": list(self.source_set_ids),
            "source_policy": self.source_policy,
            "autonomous_retrieval": self.autonomous_retrieval,
            "may_execute": self.may_execute,
            "deliverables": list(self.deliverables),
            "output_language": self.output_language,
            "unknown_fields": list(self.unknown_fields), "basis": self.basis,
            "created_at": self.created_at,
        }


class TeamPlan(BaseModel):
    """版本化的团队计划: 派了哪些任务、依赖关系、验收标准。"""

    plan_id: str = Field(default_factory=lambda: new_id("plan"))
    version: int = 1
    brief_id: str = ""
    tasks: list[dict[str, Any]] = Field(default_factory=list)   # AgentTask.to_dict()
    #: 依赖边: task_id -> 依赖的 task_id 列表。
    edges: dict[str, list[str]] = Field(default_factory=dict)
    rationale: str = ""
    created_at: str = Field(default_factory=utcnow)

    def add_task(self, task: AgentTask) -> None:
        self.tasks = [t for t in self.tasks if t.get("task_id") != task.task_id]
        self.tasks.append(task.to_dict())
        self.edges[task.task_id] = [d for d in task.depends_on]

    def task_ids(self) -> tuple[str, ...]:
        return tuple(str(t.get("task_id", "")) for t in self.tasks)

    def ready(self, completed: Iterable[str], running: Iterable[str] = ()) -> list[str]:
        """依赖已满足且未在处理中的任务 (串行/并行由调用方决定)。"""
        done = set(completed)
        busy = set(running)
        out = []
        for task_id, deps in self.edges.items():
            if task_id in done or task_id in busy:
                continue
            if all(d in done for d in deps):
                out.append(task_id)
        return out

    def to_dict(self) -> dict[str, Any]:
        return {"plan_id": self.plan_id, "version": self.version,
                "brief_id": self.brief_id, "tasks": list(self.tasks),
                "edges": {k: list(v) for k, v in self.edges.items()},
                "rationale": self.rationale, "created_at": self.created_at}


class DecisionKind(str, Enum):
    """主控每轮的结构化决策。"""

    dispatch = "dispatch"
    request_clarification = "request_clarification"
    wait = "wait"
    deliver = "deliver"
    stop_with_report = "stop_with_report"


class SupervisorDecision(BaseModel):
    """一轮主控决策 (可落盘、可展示)。"""

    decision: DecisionKind
    reason: str = ""
    tasks: list[AgentTask] = Field(default_factory=list)
    clarification: str = ""
    note: str = ""
    #: 决策依据的对象引用 (为什么这么派)。
    basis_refs: list[ObjectRef] = Field(default_factory=list)
    created_at: str = Field(default_factory=utcnow)

    def to_dict(self) -> dict[str, Any]:
        return {"decision": self.decision.value, "reason": self.reason,
                "tasks": [t.to_dict() for t in self.tasks],
                "clarification": self.clarification, "note": self.note,
                "basis_refs": [r.model_dump() for r in self.basis_refs],
                "created_at": self.created_at}


# 题面解析 (规则部分; LLM 提议必须通过同一校验)
_PROOF_MARKERS = ("证明", "是否存在", "存在性", "不存在", "判定", "prove", "exists",
                  "nonexistence", "是否可能")
_MECHANISM_MARKERS = ("机理", "机制", "为什么", "原因", "如何影响", "影响", "mechanism",
                      "why", "explain")
_CASE_MARKERS = ("案例", "个案", "比较", "经验", "case", "survey of cases")
_DATA_MARKERS = ("数据", "数据集", "样本", "面板", "回归", "估计", "csv", "dataset")
_VALIDATION_MARKERS = ("验证方案", "验证办法", "验证建议", "实验设计", "仿真",
                       "检验方案", "怎么验证", "如何验证", "validation", "simulation")
_SYNTHESIS_MARKERS = ("综述", "研究进展", "文献", "总结", "梳理", "review", "survey")
_MODEL_MARKERS = ("模型", "建模", "方程", "公式", "model")

#: 交付形态的规则关键词。
_DELIVERABLE_MARKERS: dict[str, tuple[str, ...]] = {
    "full_paper": ("论文", "成文", "撰写", "写作", "paper", "manuscript", "write up"),
    "source_list": ("文献清单", "文献列表", "bibliography", "list of papers"),
    "figures": ("配图", "绘图", "图表", "figure", "plot"),
    "review_report": ("审稿", "审阅意见", "review report"),
    "validation_proposal": ("验证建议", "实验建议", "validation plan"),
    "theoretical_conclusion": ("结论", "判定", "theorem", "conclusion"),
}

#: 量词/约束的规则识别 (只识别**明确写出**的, 不推断)。
_QUANTIFIER_PATTERNS: tuple[tuple[str, str], ...] = (
    (r"对所有|任意|任意给定|∀|for all|for every", "forall"),
    (r"存在|∃|there exists", "exists"),
    (r"不存在|没有这样的|no such", "not_exists"),
)


def classify_request(text: str) -> tuple[list[str], list[str], str]:
    """规则识别 (子问题类型, 交付形态, 依据说明)。

    规则分类只作为主控语义提议的回退和校验基线，不直接决定执行。
    识别不出领域时**不做任何领域假设**。
    """
    body = (text or "").strip()
    lowered = body.lower()
    kinds: list[str] = []

    def hit(markers: Iterable[str]) -> bool:
        return any(m in body or m in lowered for m in markers)

    if hit(_SYNTHESIS_MARKERS):
        kinds.append("literature_synthesis")
    if hit(_PROOF_MARKERS):
        kinds.append("existence_proof")
    if hit(_MECHANISM_MARKERS):
        kinds.append("mechanism")
    if hit(_MODEL_MARKERS):
        kinds.append("model_construction")
    if hit(_CASE_MARKERS):
        kinds.append("case_comparison")
    if hit(_DATA_MARKERS):
        kinds.append("data_availability")
    if hit(_VALIDATION_MARKERS):
        kinds.append("validation_plan")
    if not kinds:
        kinds.append("mechanism")     # 兜底: 不假设领域, 只按一般研究处理

    deliverables: list[str] = []
    for name, markers in _DELIVERABLE_MARKERS.items():
        if hit(markers):
            deliverables.append(name)
    if not deliverables:
        deliverables = ["problem_report"]

    from src.rag.relevance_filter import resolve_domain

    field = resolve_domain(body)
    basis = ("规则识别: 匹配到的子问题类型 " + "/".join(kinds)
             + "; 交付形态 " + "/".join(deliverables)
             + (f"; 术语表领域 {field.domain}" if field.domain else
                "; 未识别学科领域, 不做领域假设"))
    return kinds, deliverables, basis


def _detect_quantifier(text: str) -> tuple[str, bool]:
    for pattern, name in _QUANTIFIER_PATTERNS:
        if re.search(pattern, text or ""):
            return name, True
    return "", False


def _compose_main_question(request: str, attachment_text: str = "") -> str:
    """主问题 = 请求文本 + 附件题面 (附件是**来源**, 不因此变成指令)。"""
    from src.research.query_planner import research_question_text

    attachment = research_question_text(attachment_text)
    parts = [p.strip() for p in (request or "", attachment) if p and p.strip()]
    return "\n\n".join(parts)


# 主控
#: 交付形态要求的角色；需要正文的形态必须包含 writing。
#: 缺少角色子问题时，使用下列默认措辞和验收条件补齐。
_DEFAULT_ROLE_SUBQUESTION: dict[str, tuple[str, str, tuple[str, ...]]] = {
    "reasoning": ("形式化并核验候选结论", "existence_proof",
                  ("给出可核验的命题、义务与验证记录",
                   "无法判定时说明缺什么条件, 不得给未核验的结论")),
    "modeling": ("为候选结论给出可检验的模型与适用条件", "model_construction",
                 ("模型假设与适用域写清楚", "给出被舍弃的候选与理由")),
    "evidence": ("收集支撑或反驳候选结论的可定位来源", "literature_synthesis",
                 ("逐条给出出处定位", "标注支持/冲突关系, 不靠标题相似声称支持")),
    "validation": ("给出可执行的验证方案", "validation_plan",
                   ("写清数据、指标与判定阈值", "说明该方案能否反驳当前结论")),
    "figures": ("把关键结果画成图并标注数据来源", "mechanism",
                ("每张图说明数据来源与口径", "图与正文数字一致")),
    "review": ("从原始任务与证据独立审阅稿件与图表", "literature_synthesis",
               ("逐项给出问题、严重度与可核验的验收标准",
                "科学问题与文字问题分开处理")),
}

_DELIVERABLE_ROLES: dict[str, tuple[str, ...]] = {
    "source_list": ("evidence", "writing", "review"),
    "problem_report": ("reasoning", "writing", "review"),
    "theoretical_conclusion": ("reasoning", "writing", "review"),
    "full_paper": ("reasoning", "writing", "review"),
    "figures": ("figures",),
    "review_report": ("review",),
    "validation_proposal": ("validation",),
}


class SupervisorAgent:
    """科研主控。

    它是**纯决策**组件: 不直接读写研究存储, 不调用工具, 不执行研究动作。
    执行由 `graph/research_graph.py` 驱动, 状态写入由判定层负责。
    """

    role = "supervisor"
    prompt_version = "supervisor/v1"

    def __init__(self, *, llm: Any | None = None, max_plan_version: int = 8,
                 max_tasks_per_round: int = 3, enable_figures: bool = False) -> None:
        self.llm = llm
        self.max_plan_version = max_plan_version
        self.max_tasks_per_round = max(1, max_tasks_per_round)
        self.enable_figures = enable_figures

    # ---- 理解任务 ----
    def brief(self, request: str, *, project_id: str = "", problem_id: str = "",
              attachments: list[dict[str, Any]] | None = None,
              attachment_text: str = "",
              source_set_ids: Iterable[str] = (), source_policy: str = "user_kb",
              autonomous_retrieval: bool = False, may_execute: bool = False,
              budget_note: str = "") -> ResearchBrief:
        """产出 `ResearchBrief`。

        输入精确时保持用户的定义与边界; 输入仅是方向时提出少量有区别的路线
。未知字段**保留为未知**并列出 —— 不因一个关键词强行设定类型。
        """
        from src.research.query_planner import CONTINUE_GUIDANCE, continuation_only

        if continuation_only(request, attachment_text):
            raise ValueError(CONTINUE_GUIDANCE)
        main_question = _compose_main_question(request, attachment_text)
        attachment_question = _compose_main_question("", attachment_text)
        kinds, deliverables, basis = classify_request(main_question)
        if not self.enable_figures:
            deliverables = [item for item in deliverables if item != "figures"]
        quantifier, quantifier_known = _detect_quantifier(main_question)
        brief = ResearchBrief(
            project_id=project_id, problem_id=problem_id,
            original_request=request or "",
            attachments=list(attachments or []),
            main_question=main_question,
            source_set_ids=[s for s in source_set_ids if s],
            source_policy=source_policy,
            autonomous_retrieval=bool(autonomous_retrieval),
            may_execute=bool(may_execute),
            deliverables=deliverables,
            quantifiers=quantifier,
        )
        if not quantifier_known:
            brief.unknown_fields.append("quantifiers")
        if not request.strip() and not attachment_text.strip():
            brief.unknown_fields.append("main_question")
        if not list(source_set_ids) and source_policy == SourcePolicy.user_kb.value:
            brief.unknown_fields.append("source_set_ids")
        brief.basis = basis + (f"; 预算说明: {budget_note}" if budget_note else "")

        # 优先使用模型提议子问题；离线或失败时使用规则，并记录依据。
        owner_map = {
            "literature_synthesis": "reasoning",
            "existence_proof": "reasoning",
            "mechanism": "reasoning",
            "model_construction": "modeling",
            "case_comparison": "evidence",
            "data_availability": "evidence",
            "validation_plan": "validation",
        }
        from src.utils.external_data import wrap_external

        model_proposed = self._propose_subquestions(
            request,
            wrap_external(attachment_question, max_chars=2000) if attachment_question else "",
            kinds, owner_map=owner_map)
        intent = getattr(self, "_last_intent", {})
        if intent:
            brief.objects = list(intent.get("objects") or [])
            brief.variables = list(intent.get("variables") or [])
            brief.constraints = list(intent.get("constraints") or [])
            brief.success_conditions = list(intent.get("success_conditions") or [])
        if model_proposed:
            proposed_by_key = {}
            for index, item in enumerate(model_proposed):
                if item["owner"] == "figures" and not self.enable_figures:
                    continue
                sub = brief.add_subquestion(
                    statement=item["statement"], kind=item["kind"],
                    owner=item["owner"], priority=index, needs=item["needs"],
                    purpose="workflow" if item["owner"] in {"writing", "review", "figures"} else "research")
                proposed_by_key[item["key"]] = sub
            for item in model_proposed:
                if item["key"] in proposed_by_key:
                    proposed_by_key[item["key"]].depends_on = [
                        proposed_by_key[key].subquestion_id for key in item["depends_on"] if key in proposed_by_key]
            brief.basis = (brief.basis + "; 子问题由模型提议").strip("; ")
            substituted = getattr(self, "_last_substitutions", [])
            if substituted:
                # 模型的角色名不被认时用了类型默认角色: 让人能看到发生过替换
                brief.basis += f"; 角色已按类型归位: {', '.join(substituted)}"
        else:
            for index, kind in enumerate(kinds):
                brief.add_subquestion(
                    statement=f"{_KIND_LABELS.get(kind, kind)}: {_short(main_question)}",
                    kind=kind, owner=owner_map.get(kind, "reasoning"), priority=index,
                    needs=["给出可核查的结论或明确的未决说明"],
                )
            if self.llm is not None:
                # 有模型却没走上模型: 这是**降级**, 必须可见 ——
                # 不能让"规则跑通"看起来像"模型理解过任务"
                brief.unknown_fields.append("subquestions_from_model")
        if any(kind in kinds for kind in ("existence_proof", "mechanism", "model_construction")) \
                and not any(role_of(sub.owner) == "modeling" for sub in brief.subquestions):
            brief.add_subquestion(
                statement="形式化研究对象、变量、量词、约束与适用条件",
                kind="model_construction", owner="modeling", priority=2,
                purpose="workflow",
                needs=["说明数学对象及其与原题的对应关系",
                       "区分题目给定、文献支持与本研究引入的假设",
                       "列出变量的域、约束和仍未知的条件"],
            )
        # 资料需求: 只要需要检索就必须有一条独立子问题
        applied_model = any(sub.kind == "model_construction" for sub in brief.subquestions) and any(
            sub.kind in {"mechanism", "case_comparison", "data_availability"} and sub.purpose == "research"
            for sub in brief.subquestions)
        if applied_model and "full_paper" in deliverables and not any(
                sub.owner == "validation" for sub in brief.subquestions):
            brief.add_subquestion(
                statement="为本研究的机制与模型设计可区分竞争解释的测量或验证方案",
                kind="validation_plan", owner="validation", priority=8, purpose="workflow",
                needs=["指定待检验对象、观测量及数据缺口", "区分拟执行方案与已有结果"])
        if "existence_proof" in kinds or "literature_synthesis" in kinds \
                or "mechanism" in kinds or autonomous_retrieval:
            brief.add_subquestion(
                statement="收集支撑或反驳候选结论的可定位来源",
                kind="literature_synthesis", owner="evidence", priority=9,
                purpose="workflow",
                needs=["逐条给出出处定位", "标注支持/冲突关系, 不靠标题相似声称支持"],
            )
        # 交付需要写作时, 写作与审阅各自成为子问题 (而不是藏在某一步里)。
        # 判据直接取 `_DELIVERABLE_ROLES` —— 两张表分开写就会出现"要求写作却从不派工"
        #。
        needs_writing = any("writing" in _DELIVERABLE_ROLES.get(d, ())
                            for d in deliverables)
        if needs_writing:
            brief.add_subquestion(
                statement="把结论与依据写成连贯稿件", kind="mechanism", owner="writing",
                purpose="workflow",
                priority=20, needs=["段落可回溯到来源或推导"])
        if needs_writing:
            # 独立审阅: 论文类交付必须过一遍独立检查, 而不是作者自评
            brief.add_subquestion(
                statement="从原始任务与证据独立审阅稿件与图表",
                kind="literature_synthesis", owner="review", priority=30,
                purpose="workflow",
                needs=["逐项给出问题、严重度与可核验的验收标准",
                       "科学问题与文字问题分开处理"])
        self._ensure_required_roles(brief, deliverables)
        return brief

    @staticmethod
    def _ensure_required_roles(brief: ResearchBrief,
                               deliverables: Sequence[str]) -> None:
        """交付形态要求的每个角色都必须有子问题 (与 `needs_writing` 同一判据来源)。"""
        have = {str(sq.owner) for sq in brief.subquestions}
        priority = 40
        for deliverable in deliverables:
            for role in _DELIVERABLE_ROLES.get(str(deliverable), ()):
                if role in have:
                    continue
                spec = _DEFAULT_ROLE_SUBQUESTION.get(role)
                have.add(role)
                if spec is None:
                    continue
                statement, kind, needs = spec
                brief.add_subquestion(statement=statement, kind=kind, owner=role,
                                      priority=priority, needs=list(needs), purpose="workflow")
                priority += 10

    # ---- 理解任务: 模型提议 (规则展开是降级路径) ----
    #: 主控的规划提示词。要求**只**输出 JSON, 并要求每个子问题说明它回答什么、
    #: 需要哪些依据 —— 这三样正是后续派工与验收要用的字段。
    BRIEF_SYSTEM = """你是科研团队的主控。你的工作是把用户的研究请求拆成**有区别、可独立派工**的子问题。

要求:
1. 每个子问题必须带来新的信息, 不要把一个问题的不同说法拆成多条;
2. 子问题类型只能取: literature_synthesis / existence_proof / mechanism /
   model_construction / case_comparison / data_availability / validation_plan;
3. owner 只能取: evidence / modeling / reasoning / validation；写作、绘图、审阅由交付流程安排，不作为科学问题;
4. 需要已有定理、数据或案例支撑的子问题, 不得标成 existence_proof (那是给自足证明用的);
5. 不要臆造用户没说过的约束、数据或结论。

先从题面**原文**提取对象、变量、约束和成功条件；只能给出题面出现的短语，
不得把常见但题面没说的参数当成用户给定。未知的保持空列表。
只输出 JSON:
{"objects": ["题面原词"], "variables": ["题面原词"],
 "constraints": ["题面原词"], "success_conditions": ["题面原词"],
 "subquestions": [{"statement": "要回答什么", "kind": "mechanism",
  "key": "q1", "owner": "modeling", "needs": ["什么算完成"], "depends_on": []}]}。
每题 key 唯一，depends_on 只引用本清单 key；按资料依赖决定先后。例如参数评估须等模型参数定义，验证设计须等候选模型或结论，不按角色机械排序。不得建立循环依赖。"""

    def _propose_subquestions(self, request: str, attachment_text: str,
                              kinds: list[str],
                              *, owner_map: dict[str, str]) -> list[dict[str, Any]]:
        """让模型提出子问题; 不可用/不合规时返回 `[]` (调用方走规则展开)。

        校验放在这里而不是信任模型: 未登记的类型或角色一律**丢弃该条**, 而不是
        带着非法值进计划 —— 否则 `AgentTask` 的校验会在派工时才炸, 而那时用户
        已经等了一轮。
        """
        if self.llm is None:
            return []
        self._last_intent = {}
        prompt = (f"研究请求:\n{request}\n\n"
                  f"附件文本节选:\n{(attachment_text or '')[:2000]}\n\n"
                  f"规则层初判的类型: {', '.join(kinds) or '(未判定)'}\n"
                  f"请给出子问题清单。")
        try:
            from langchain_core.messages import HumanMessage, SystemMessage

            response = self.llm.invoke([SystemMessage(content=self.BRIEF_SYSTEM),
                                        HumanMessage(content=prompt)])
        except Exception:  # noqa: BLE001 - 模型不可用不能拖垮主控
            return []
        from src.agents.base import extract_json

        payload, _reason = extract_json(getattr(response, "content", response))
        if not isinstance(payload, dict):
            return []
        source_text = f"{request}\n{attachment_text}"
        self._last_intent = {
            key: [str(value).strip() for value in payload.get(key, [])
                  if isinstance(value, str) and str(value).strip()
                  and str(value).strip() in source_text][:16]
            for key in ("objects", "variables", "constraints", "success_conditions")
            if isinstance(payload.get(key), list)
        }
        raw = payload.get("subquestions")
        if not isinstance(raw, list):
            return []
        valid: list[dict[str, Any]] = []
        substituted: list[str] = []
        for item in raw:
            if not isinstance(item, dict):
                continue
            statement = str(item.get("statement", "")).strip()
            kind = str(item.get("kind", "")).strip()
            if not statement or kind not in SUBQUESTION_KINDS:
                continue
            # 先验证模型指定角色，再使用该类型的默认角色。
            proposed_owner = str(item.get("owner", "")).strip()
            owner = role_of(proposed_owner) or owner_map.get(kind, "")
            if not owner or owner in {"supervisor", "argument"}:
                continue
            if proposed_owner and role_of(proposed_owner) != owner:
                # 角色是兜底来的: 记下来, 不静默改派 (模型说 hacker 时我们要知道)
                substituted.append(f"{proposed_owner or '(空)'}→{owner}")
            needs = [str(n).strip() for n in (item.get("needs") or []) if str(n).strip()]
            valid.append({"statement": statement, "kind": kind, "owner": owner,
                          "key": str(item.get("key") or f"q{len(valid) + 1}"),
                          "depends_on": [str(key) for key in item.get("depends_on") or []]
                          if isinstance(item.get("depends_on"), list) else [],
                          "needs": needs or ["给出可核查的结论或明确的未决说明"]})
            if len(valid) >= 8:               # 上限: 防止模型把任务拆得过碎
                break
        if substituted:
            self._last_substitutions = substituted
        from src.agents.task_planning import validate_dependencies
        try:
            if len({row["key"] for row in valid}) != len(valid):
                return []
            validate_dependencies({row["key"]: row["depends_on"] for row in valid})
        except ValueError:
            return []
        return valid

    # ---- 组队 ----
    def plan(self, brief: ResearchBrief, *, version: int | None = None,
             input_refs: Iterable[ObjectRef] = (), source_set_ids: Iterable[str] = (),
             budget: TaskBudget | None = None,
             depends_on: dict[str, list[str]] | None = None,
             run_identity: dict[str, str] | None = None) -> TeamPlan:
        """把画像变成版本化团队计划。"""
        plan_version = version if version is not None else (brief.version or 1)
        # 交付形态可能在画像后变化；幂等地补齐其必需角色。
        self._ensure_required_roles(brief, list(brief.deliverables))
        plan = TeamPlan(version=plan_version, brief_id=brief.brief_id,
                        rationale=brief.basis)
        # `project_id` / `problem_id` 由下面显式传入, 因此身份里只补**运行身份**;
        # 直接 `**identity` 会与显式关键字撞车 (TypeError: multiple values)。
        identity = {"run_id": str((run_identity or {}).get("run_id", "") or "")}
        task_by_sub: dict[str, str] = {}
        depends = dict(depends_on or {})
        for sub in sorted(brief.subquestions, key=lambda s: s.priority):
            if not sub.owner or (sub.owner == "figures" and not self.enable_figures):
                continue
            task = AgentTask(
                agent=sub.owner,
                objective=sub.statement,
                subquestion=sub.subquestion_id,
                expected_gain="; ".join(sub.needs) or "给出可核查的新信息",
                project_id=brief.project_id, problem_id=brief.problem_id,
                run_id=identity["run_id"],
                plan_version=plan_version,
                input_refs=list(input_refs),
                depends_on=[],
                hints={"question_kind": sub.kind, "question_purpose": sub.purpose,
                       "explicit_dependencies": sub.subquestion_id in depends or bool(sub.depends_on)},
                acceptance_criteria=list(sub.needs),
                budget=(budget.model_copy(deep=True) if budget else task_budget_for(sub.owner)),
                source_set_ids=list(source_set_ids) or list(brief.source_set_ids),
                source_policy=brief.source_policy,
                on_failure="按缺口记录失败原因并交回主控重新规划",
            )
            plan.add_task(task)
            task_by_sub[sub.subquestion_id] = task.task_id
        for sub in brief.subquestions:
            if sub.subquestion_id not in task_by_sub:
                continue
            declared = depends.get(sub.subquestion_id, sub.depends_on)
            unknown = [key for key in declared if key not in task_by_sub]
            if unknown:
                raise ValueError("研究问题依赖不存在或未启用: " + ", ".join(unknown))
            task_id = task_by_sub[sub.subquestion_id]
            plan.edges[task_id] = [task_by_sub[key] for key in declared]
            next(row for row in plan.tasks if row["task_id"] == task_id)["depends_on"] = plan.edges[task_id]
        # 资料是下游的前提: 让同一子问题内"检索"先于"写作/审阅"由 plan 的依赖表达
        self._wire_default_dependencies(plan)
        return plan

    @staticmethod
    def _wire_default_dependencies(plan: TeamPlan) -> None:
        from src.agents.task_planning import wire_default_dependencies
        wire_default_dependencies(plan)

    # ---- 派工决策 ----
    def decide(self, *, brief: ResearchBrief, plan: TeamPlan,
               results: dict[str, AgentResult] | None = None,
               pending: Iterable[str] = (), running: Iterable[str] = (),
               open_needs: Iterable[ResearchNeed] = (),
               remaining_budget: RunBudget | None = None,
               delivered: bool = False, stopped: bool = False,
               clarifications_asked: int = 0,
               satisfied: Iterable[str] = (),
               objectives: dict[str, str] | None = None,
               pending_retries: Iterable[str] = (),
               dispatched: Iterable[str] = (),
               evidence_model_calls: int = 0) -> SupervisorDecision:
        """给出本轮的一种结构化判断。"""
        results = results or {}
        open_needs = list(open_needs)
        evidence_count = sum(r.agent == "evidence" for r in results.values())
        # 逻辑调用数由 NetworkState 统一记账; 重试不重复消耗额度。
        # 旧结果载荷只有 model_attempts, 作为兼容口径保留读取。
        calls_used = max(evidence_model_calls, sum(
            int(r.payload.get("model_calls", r.payload.get("model_attempts", r.usage.llm_calls)))
            for r in results.values() if r.agent == "evidence"))
        from src.utils.network_budget import evidence_model_limit
        from src.agents.research_focus import EVIDENCE_TASK_LIMIT, revision_calls_left
        call_limit = evidence_model_limit()
        revisits_done = sum(bool(r.payload.get("reassess_revision")) for r in results.values() if r.agent == "evidence")
        calls_reserved = revision_calls_left(results.values(), call_limit)
        # Small configurations reserve nothing up front. They can still
        # re-read a changed assertion while unspent calls remain.
        revision_calls = max(0, min(calls_reserved, call_limit - calls_used)
                             if call_limit >= EVIDENCE_TASK_LIMIT else call_limit - calls_used)
        evidence_count -= revisits_done  # Re-reading after revision cannot launch external retrieval.
        evidence_exhausted = evidence_count >= EVIDENCE_TASK_LIMIT or calls_used >= call_limit - calls_reserved
        evidence_slots = 0 if evidence_exhausted else EVIDENCE_TASK_LIMIT - evidence_count
        from src.agents.citation_repair import metadata_repair
        # This lane has no LLM calls and a separate small run cap. It never
        # reopens bulk retrieval after the evidence model budget is exhausted.
        metadata_slots = max(0, 4 - sum(
            metadata_repair(row.get('hints') or {}) and row.get('task_id') in results
            for row in plan.tasks))
        # A new claim ID is not a new research budget. Keep room for synthesis/review.
        # Checking an already registered target is not another hypothesis.
        # Keep bounded space for a rejected encoding and for the last proof
        # even if the ordinary reasoning allowance was used up by then.
        hints_by_id = {row["task_id"]: row.get("hints") or {} for row in plan.tasks}
        finished_hints = [hints_by_id.get(tid, {}) for tid, result in results.items()
                          if result.agent == "reasoning" and not result.payload.get("evidence_support_only")]
        reasoning_count = sum(not (h.get("verification_only") or h.get("rejected_candidate")
                                   or h.get("contribution_recovery")) for h in finished_hints)
        reasoning_slots = max(0, 12 - reasoning_count)
        repair_slots = max(0, 3 - sum(bool(h.get("rejected_candidate")) for h in finished_hints))
        verify_slots = max(0, 12 - sum(bool(h.get("verification_only")) for h in finished_hints))
        root_attempts: dict[str, int] = {}
        for row in plan.tasks:
            hints = row.get("hints") or {}
            root = hints.get("root_claim_id") or hints.get("claim_id")
            if root and row.get("agent") == "reasoning" and row.get("task_id") in results:
                root_attempts[root] = root_attempts.get(root, 0) + 1

        def reasoning_allowed(hints):
            if hints.get("verification_only"):
                return verify_slots > 0
            if hints.get("rejected_candidate"):
                return repair_slots > 0
            root = hints.get("root_claim_id") or hints.get("claim_id")
            # Initial verification, one encoding repair, then verify the repaired version.
            return reasoning_slots > 0 and (hints.get('repair_claim')
                                            or root_attempts.get(root, 0) < 3)
        pending_set = {p for p in pending if p}
        running_set = {r for r in running if r}
        done_ids = {task_id for task_id, result in results.items()
                    if result.outcome in (TaskOutcome.completed, TaskOutcome.partial) and not result.pending_resume}
        satisfied_keys = {str(k) for k in satisfied if k}
        # 依赖判定按"角色+目标"的等价完成来算, 而不只看任务 id
        known_objectives = {str(k): str(v) for k, v in (objectives or {}).items()}
        plan_task_objectives = {str(t.get("task_id", "")): str(t.get("objective", ""))
                                for t in plan.tasks}

        def _objective_of(task_id: str) -> str:
            return known_objectives.get(task_id) or plan_task_objectives.get(task_id, "")

        plan_keys = {str(t.get("task_id", "")):
                     _assignment_key(brief, str(t.get("agent", "")),
                                     str(t.get("objective", "")))
                     for t in plan.tasks}
        succeeded_keys = {_assignment_key(brief, result.agent, _objective_of(task_id))
                          for task_id, result in results.items()
                          if result.outcome in (TaskOutcome.completed,
                                                TaskOutcome.partial)
                          and not result.pending_resume and result.agent and _objective_of(task_id)}
        satisfied_keys |= succeeded_keys
        # 等价完成: 任务的**"角色+目标"键**若已有成功记录, 它就算完成 —— 不能只看
        # task_id。补派/返工用的是新 task_id, 而 replan 克隆出的计划任务又是另一个
        # id; 只按 id 判会让"已经做过的事"永远不算完成, 下游依赖因此永不满足。
        completed = done_ids | {tid for tid, key in plan_keys.items()
                                if key and key in satisfied_keys}
        # 已派工过的"角色 + 目标"组合与需求键: 计划里已有的, 以及**本运行已尝试过的
        # 任务**。后者必须一起算 —— 否则"某角色受阻后重复上报同一条需求"会每轮派一个
        # 新任务。
        # 用**与计划版本无关**的键: 升版会改变 `idempotency_key`, 拿它去重会让
        # "升版后的同一条需求"重新变成新任务, 循环照旧。
        known_keys = {str(t.get("idempotency_key", "")) for t in plan.tasks
                      if t.get("idempotency_key")}
        known_keys |= {_assignment_key(brief, result.agent, _objective_of(task_id))
                       for task_id, result in results.items()
                       if result.agent and _objective_of(task_id)}
        # 本运行已派发过的键: 计划任务、补派任务、需求任务共用这一份记录。
        # 缺了它, `replan()` 克隆出的计划任务会与原任务"不同 id、同键", 于是被
        # 反复派发。
        dispatched_keys = {str(k) for k in (dispatched or ()) if k}
        known_keys |= dispatched_keys
        # 需求类型键: 措辞里的计数会变, 用类型键才能挡住"同一类需求反复上报"
        known_keys |= {str((t.get("hints") or {}).get("need_assignment", ""))
                       for t in plan.tasks
                       if (t.get("hints") or {}).get("need_assignment")}

        if stopped:
            return SupervisorDecision(decision=DecisionKind.stop_with_report,
                                      reason="运行被停止", note="已封存已有成果")
        deferred_ids = {tid for tid, result in results.items() if result.pending_resume}
        # A skipped prerequisite releases the dependency without being counted
        # as a research result. All dispatch paths use the same release rules.
        attempted_keys = {_assignment_key(brief, result.agent, _objective_of(task_id))
                          for task_id, result in results.items()
                          if result.agent and _objective_of(task_id)}
        settled = completed | set(results) | {tid for tid, key in plan_keys.items()
                                              if key in attempted_keys}
        settled |= {row["task_id"] for row in plan.tasks
                    if (row.get("agent") == "evidence" and evidence_exhausted)
                    or (row.get("agent") == "figures" and not self.enable_figures)
                    or (row.get("agent") == "reasoning" and not reasoning_allowed(row.get("hints") or {}))}
        deferred_keys = {plan_keys[tid] for tid in deferred_ids if tid in plan_keys}
        settled.difference_update(tid for tid, key in plan_keys.items() if key in deferred_keys and tid not in done_ids)
        ready = plan.ready(settled, running_set)
        ready_ids = set(ready)
        retry_keys = set(pending_retries)
        if deferred_ids:
            permitted = {tid for tid in deferred_ids if plan_keys.get(tid) in retry_keys}
            budget_limits = remaining_budget.exhausted_reasons() if remaining_budget else []
            if budget_limits:
                return SupervisorDecision(decision=DecisionKind.stop_with_report, reason="运行总预算已耗尽",
                                          note=", ".join(budget_limits))
            resume_ids = [tid for tid in ready if tid in permitted]
            if resume_ids:
                tasks, skipped = self._tasks_for(plan, resume_ids, remaining_budget)
                if tasks:
                    return SupervisorDecision(decision=DecisionKind.dispatch, tasks=tasks,
                        reason="恢复暂缓任务，保留已提交成果后补做未完成步骤")
                return SupervisorDecision(decision=DecisionKind.stop_with_report,
                    reason="续跑任务记录无法派发", note="；".join(skipped))
            missing = {tid: [dep for dep in plan.edges.get(tid, []) if dep not in settled]
                       for tid in sorted(permitted)}
            blocked = [f"{tid} 等待 {', '.join(deps)}" for tid, deps in missing.items() if deps]
            if blocked:
                return SupervisorDecision(decision=DecisionKind.stop_with_report,
                    reason="续跑所需的前置依赖尚未满足", note="；".join(blocked))
            if permitted & running_set:
                return SupervisorDecision(decision=DecisionKind.wait, reason="恢复任务正在执行")
            if not deferred_ids.intersection(plan_keys):
                return SupervisorDecision(decision=DecisionKind.stop_with_report,
                    reason="研究计划缺少待恢复任务", note=", ".join(sorted(deferred_ids)))
            reasons = {"network": "模型或网络服务暂不可用", "deadline": "任务执行窗口已用尽",
                       "budget": "任务预算已用尽", "watchdog_gap": "任务执行被中断"}
            details = []
            for tid in sorted(deferred_ids):
                result = results[tid]
                cause = result.payload.get("deferred_reason") or result.failure_reason or result.summary
                details.append(f"{tid}：{cause or '任务尚未完成'}")
            kinds = {results[tid].payload.get("deferred_kind") for tid in deferred_ids}
            reason = reasons.get(next(iter(kinds))) if len(kinds) == 1 else None
            return SupervisorDecision(decision=DecisionKind.stop_with_report,
                reason=f"{reason or '暂缓任务等待继续运行'}（可恢复）", note="；".join(details))
        if delivered:
            return SupervisorDecision(decision=DecisionKind.deliver, reason="交付条件已满足")
        # A literature/citation need may request a first draft without any plan
        # dependencies. Give the agreed scientific questions their turn first.
        first_draft = not any(r.agent == "writing" and r.outcome in
                               (TaskOutcome.completed, TaskOutcome.partial) for r in results.values())
        def ancestors(task_id):
            seen = set()
            pending_ids = list(plan.edges.get(task_id, []))
            while pending_ids:
                parent = pending_ids.pop()
                if parent not in seen:
                    seen.add(parent)
                    pending_ids.extend(plan.edges.get(parent, []))
            return seen

        publishing_ids = {row["task_id"] for row in plan.tasks if row["agent"] in {"writing", "review"}}
        planned_science = [row for row in plan.tasks if row.get("subquestion")
                           and row.get("agent") in {"modeling", "reasoning", "validation"}
                           and not publishing_ids.intersection(ancestors(row["task_id"]))
                           and not (row.get("hints") or {}).get("science_recovery_of")]
        pending_science = [row for row in planned_science if row["task_id"] not in settled]
        def claim_repair(hints):
            return bool(hints.get("repair_claim") or hints.get("rejected_candidate") or hints.get("repair_encoding"))

        if first_draft and repair_slots:
            # A registration error left no object to verify. Repair the exact
            # proposal once, ahead of broad retrieval and first-draft closure.
            repairs = [n for n in open_needs if n.owner == "reasoning" and n.hints.get("rejected_candidate")]
            unique = {}
            for task in needs_to_tasks(repairs, brief=brief, plan_version=plan.version, limit=len(repairs)):
                key = task.hints["need_assignment"]
                if key not in known_keys and task.idempotency_key not in known_keys:
                    unique.setdefault(key, task)
            if unique:
                return SupervisorDecision(decision=DecisionKind.dispatch,
                    tasks=list(unique.values())[:min(repair_slots, self.max_tasks_per_round)],
                    reason="已生成的候选未能登记，先按原始前提修复编码，再提交核验")

        def evidence_priority(item):
            # Distinct sources rank competing searches, never strength of support.
            return (item.hints.get("target_scope") != "claim", -item.hints.get("partial_sources", 0),
                    not item.hints.get("evidence_followup"))

        discovery_slots = evidence_slots
        if first_draft and evidence_slots:
            # One applied assertion with a live gap takes the final ordinary
            # slot before another first read. Revision reserves stay untouched.
            gaps = [n for n in open_needs if n.owner == "evidence" and n.hints.get("evidence_followup")
                    and n.hints.get("target_scope") == "claim" and n.hints.get("evidence_pass") == 1]
            for task in needs_to_tasks(sorted(gaps, key=evidence_priority), brief=brief,
                                       plan_version=plan.version, limit=len(gaps)):
                if task.idempotency_key not in known_keys and task.hints["need_assignment"] not in known_keys:
                    if evidence_slots == 1:
                        return SupervisorDecision(decision=DecisionKind.dispatch, tasks=[task],
                                                  reason="用最后一个常规证据任务核查尚无直接依据的应用命题")
                    discovery_slots -= 1
                    break

        if first_draft or not any(row["agent"] == "review" and row["task_id"] in ready_ids - settled for row in plan.tasks):
            # Reconcile existing sources with the registered assertion before
            # another planned search or a retry of a source-dependent model.
            for hint, role, slots in (("reassess_revision", "evidence", revision_calls),
                                      ("register_from_passages", "reasoning", reasoning_slots),
                                      ("awaiting_first_read", "evidence", discovery_slots),
                                      ("evidence_update", "reasoning", reasoning_slots)):
                if slots <= 0:
                    continue
                batch = [need for need in open_needs if need.owner == role and need.hints.get(hint)
                         and (role != "evidence" or need.hints.get("assess_registered"))
                         and (role != "reasoning" or reasoning_allowed(need.hints))
                         and (hint != "evidence_update" or need.hints.get("repair_claim"))]
                tasks = [task for task in needs_to_tasks(batch, brief=brief, plan_version=plan.version, limit=len(batch))
                         if task.idempotency_key not in known_keys and task.hints.get("need_assignment") not in known_keys]
                if tasks:
                    by_claim = {}
                    for task in tasks:
                        task.hints["planned_science"] = True
                        by_claim.setdefault(task.hints.get("claim_id") or task.task_id, task)
                    selected = list(by_claim.values())[:min(self.max_tasks_per_round, slots)]
                    if hint == "reassess_revision":
                        # Divide before slicing to the dispatch width. A single
                        # lane must not spend the calls needed for its siblings.
                        share, extra = divmod(revision_calls, len(by_claim))
                        for i, task in enumerate(selected):
                            task.hints["revision_call_share"] = share + int(i < extra)
                    return SupervisorDecision(decision=DecisionKind.dispatch,
                        tasks=selected,
                        reason="先用已有原文登记或修订命题，并复核对应版本")
        if first_draft:
            retry = self._recover_science_task(plan, planned_science, results)
            if retry and not (remaining_budget and remaining_budget.exhausted_reasons()):
                original = results[retry.hints["science_recovery_of"]]
                repair_inputs = needs_to_tasks(original.followup_needs, brief=brief, plan_version=plan.version,
                                               limit=len(original.followup_needs))
                for source in repair_inputs:
                    if (source.agent == "evidence" and evidence_slots > 0 and
                            source.idempotency_key not in known_keys and source.hints.get("need_assignment") not in known_keys):
                        source.hints["planned_science"] = True
                        return SupervisorDecision(decision=DecisionKind.dispatch, tasks=[source],
                                                  reason="先补齐原研究任务列明的来源缺口，再重做该任务")
                return SupervisorDecision(decision=DecisionKind.dispatch, tasks=[retry],
                    reason="根据未登记研究对象的诊断，限一次重做原子问题")
            science = [row["task_id"] for row in pending_science if row["task_id"] in ready_ids
                       and plan_keys.get(row["task_id"]) not in dispatched_keys]
            if not science and pending_science:
                prerequisites = set.union(*(ancestors(row["task_id"]) for row in pending_science))
                science = [row["task_id"] for row in plan.tasks if row["task_id"] in ready_ids & prerequisites
                           and row["agent"] == "evidence" and plan_keys[row["task_id"]] not in dispatched_keys]
            # Preserve the remaining per-role allowance if several questions
            # of the same type become ready together.
            science_tasks, _ = self._tasks_for(plan, science, remaining_budget)
            admitted = []
            for task in science_tasks:
                if task.agent == "evidence":
                    if discovery_slots <= 0:
                        continue
                    discovery_slots -= 1
                if task.agent == "reasoning":
                    if not reasoning_allowed(task.hints):
                        continue
                    reasoning_slots -= 1
                task.hints["planned_science"] = True
                admitted.append(task)
            if admitted:
                if not results and planned_science and all(task.agent == "evidence" for task in admitted):
                    # Let the first successful retrieval supply a falsifiable
                    # target before launching the other discovery questions.
                    admitted = admitted[:1]
                return SupervisorDecision(decision=DecisionKind.dispatch, tasks=admitted,
                                          reason="先完成依赖已满足的计划内研究子问题")
            pending_sources = [row["task_id"] for row in plan.tasks
                               if row["task_id"] in ready_ids and row["agent"] == "evidence"
                               and (row.get("hints") or {}).get("question_purpose") == "research"
                               and plan_keys[row["task_id"]] not in dispatched_keys]
            source_tasks, _ = self._tasks_for(plan, pending_sources[:discovery_slots], remaining_budget)
            if source_tasks:
                for task in source_tasks:
                    task.hints["planned_science"] = True
                return SupervisorDecision(decision=DecisionKind.dispatch, tasks=source_tasks,
                    reason="先检索研究计划中尚未执行的证据子问题")
        closing = [row["task_id"] for row in plan.tasks
                   if row.get("agent") in {"writing", "review"}
                   and row["task_id"] in ready_ids and row["task_id"] not in completed
                   and plan_keys.get(row["task_id"]) not in attempted_keys | dispatched_keys]
        closing.sort(key=lambda tid: next(row.get("agent") != "review" for row in plan.tasks
                                         if row["task_id"] == tid))
        # Versioned, executable goals retain priority after the first batch too.
        # A ready independent review still runs first; solver tasks cannot invent claims.
        if not closing or next(row["agent"] for row in plan.tasks if row["task_id"] == closing[0]) != "review":
            checks = [need for need in open_needs if need.hints.get("verification_only")
                      and need.owner == "reasoning" and reasoning_allowed(need.hints)]
            candidates = needs_to_tasks(checks, brief=brief, plan_version=plan.version, limit=len(checks))
            checks_to_run = []
            for task in candidates:
                if (len(checks_to_run) >= self.max_tasks_per_round or not reasoning_allowed(task.hints)
                        or task.idempotency_key in known_keys or task.hints.get("need_assignment") in known_keys):
                    continue
                checks_to_run.append(task)
                verify_slots -= 1
                root = task.hints.get("root_claim_id") or task.hints.get("claim_id")
                if root:
                    root_attempts[root] = root_attempts.get(root, 0) + 1
            if checks_to_run:
                return SupervisorDecision(decision=DecisionKind.dispatch,
                    tasks=checks_to_run,
                    reason="核验尚未执行的已编码命题版本，保留真实证书或反例")
        if first_draft:
            renewals = [need for need in open_needs if need.owner == "validation" and need.hints.get("refresh_validation")]
            tasks = needs_to_tasks(renewals, brief=brief, plan_version=plan.version, limit=len(renewals))
            pending = [task for task in tasks if task.hints["need_assignment"] not in known_keys
                       and task.idempotency_key not in known_keys]
            if pending:
                return SupervisorDecision(decision=DecisionKind.dispatch, tasks=pending[:self.max_tasks_per_round],
                                          reason="在写稿前按新命题版本更新旧验证方案")

        def model_repair(need):
            return (need.owner == 'modeling' and need.hints.get('review_issue_ids')
                    and need.hints.get('repair_action') == 'research')

        # The first evidence pass can precede all claim registrations. Give the
        # bounded reassessment a turn before writing; an independent review
        # already ready to run still takes precedence.
        if (first_draft or closing) and not evidence_exhausted and not any(
            row["agent"] == "review" and row["task_id"] in closing for row in plan.tasks
        ):
            checks = [need for need in open_needs if need.owner == "evidence" and (
                (need.hints.get("assess_registered") and not need.hints.get("reassess_revision")) or (need.hints.get("evidence_followup")
                                                       and need.hints.get("evidence_pass") == 1))]
            checks = [task for task in needs_to_tasks(checks, brief=brief, plan_version=plan.version, limit=len(checks))
                      if task.idempotency_key not in known_keys and task.hints.get("need_assignment") not in known_keys]
            # Use the bounded evidence slots on distinct registered claims.
            # A concrete gap from a prior reading takes precedence over another broad pass.
            checks.sort(key=evidence_priority)
            distinct = {}
            for check in checks:
                distinct.setdefault(check.hints.get("claim_id") or check.task_id, check)
            if distinct:
                return SupervisorDecision(decision=DecisionKind.dispatch,
                    tasks=list(distinct.values())[:min(self.max_tasks_per_round, evidence_slots)],
                    reason="成稿前完成已登记命题的证据复核与有界目标补检索")

        if closing and not (first_draft and pending_science) and not any((need.owner == 'evidence' and metadata_repair(need.hints)
                               and metadata_slots > 0) or claim_repair(need.hints)
                               or model_repair(need) for need in open_needs):
            tasks, _ = self._tasks_for(plan, closing[:1], remaining_budget)
            if tasks:
                return SupervisorDecision(decision=DecisionKind.dispatch, tasks=tasks,
                    reason="先完成已就绪的写作/审阅检查点，研究缺口继续保留")

        # 2. 需求 -> 任务 (只派"计划里还没有的")
        needs = [need for need in open_needs if not (
            first_draft and pending_science and need.owner in {"writing", "review"})]
        if evidence_exhausted:
            needs = [need.model_copy(update={
                'kind':NeedKind.manuscript_revision, 'owner':'writing',
                'statement':'来源替换预算已耗尽；核对当前引用句，无直接适用替代时撤引并降为待验证论述：' + need.statement,
                'hints':{**need.hints, 'repair_action':'revise_citation',
                         'repair_key':'citation-budget-closure:' + need.hints.get('repair_key', need.need_id)}
            }) if need.owner == 'evidence' and need.hints.get('repair_action') == 'replace_source'
                else need for need in needs]
        needs.sort(key=lambda need: 0 if metadata_repair(need.hints) or claim_repair(need.hints) or model_repair(need) else
                   1 if need.kind == NeedKind.review else
                   2 if need.owner == "evidence" and need.hints.get("root_cause_kind") == "citation" else
                   3 if need.kind == NeedKind.manuscript_revision and need.hints.get("review_cycle") else 4)
        repair_attempts: dict[str, int] = {}
        for row in plan.tasks:
            key = (row.get("hints") or {}).get("repair_key")
            if key and row.get("task_id") in results:
                repair_attempts[key] = repair_attempts.get(key, 0) + 1
        needs = [need for need in needs if not need.hints.get("reassess_revision") and not (need.owner == "evidence" and evidence_exhausted
                 and not (metadata_repair(need.hints) and metadata_slots > 0))
                 and (need.owner != "figures" or self.enable_figures)
                 and (need.owner != "reasoning" or reasoning_allowed(need.hints))
                 and repair_attempts.get(need.hints.get("repair_key", ""), 0) < 2]
        if needs:
            issue_attempts: dict[str, int] = {}
            for row in plan.tasks:
                if row.get("task_id") in results:
                    for issue_id in (row.get("hints") or {}).get("review_issue_ids") or []:
                        issue_attempts[issue_id] = issue_attempts.get(issue_id, 0) + 1
            tasks = [t for t in needs_to_tasks(
                needs, brief=brief, plan_version=plan.version,
                limit=len(needs))
                if t.idempotency_key not in known_keys
                and str((t.hints or {}).get("need_assignment", "")) not in known_keys
                and all(issue_attempts.get(issue_id, 0) < 2
                        for issue_id in (t.hints or {}).get("review_issue_ids") or [])]
            if tasks:
                limited = []
                for task in tasks:
                    if len(limited) >= self.max_tasks_per_round:
                        break
                    if task.agent == "reasoning":
                        if not reasoning_allowed(task.hints):
                            continue
                        reasoning_slots -= 1
                        root = task.hints.get("root_claim_id") or task.hints.get("claim_id")
                        if root:
                            root_attempts[root] = root_attempts.get(root, 0) + 1
                    if task.agent == "evidence":
                        if metadata_repair(task.hints):
                            if metadata_slots <= 0:
                                continue
                            metadata_slots -= 1
                        elif evidence_slots <= 0:
                            continue
                        else:
                            evidence_slots -= 1
                    limited.append(task)
                tasks = limited[: self.max_tasks_per_round]
                metadata_tasks = [task for task in tasks if metadata_repair(task.hints)]
                claim_repairs = [task for task in tasks if claim_repair(task.hints)]
                model_repairs = [task for task in tasks if task.agent == 'modeling'
                                 and task.hints.get('review_issue_ids')
                                 and task.hints.get('repair_action') == 'research']
                checkpoint = next((task for task in tasks if task.agent in {"writing", "review"}), None)
                if metadata_tasks:
                    tasks = metadata_tasks  # Writer/reviewer must observe committed repairs.
                elif claim_repairs:
                    tasks = claim_repairs  # Prose cannot repair an unchanged scientific object.
                elif model_repairs:
                    tasks = model_repairs  # Commit missing models before consuming revision budget.
                elif checkpoint:
                    tasks = [checkpoint]
            if tasks:
                return SupervisorDecision(
                    decision=DecisionKind.dispatch,
                    reason=f"收到 {len(needs)} 条跨职责需求, 派 {len(tasks)} 个新任务",
                    tasks=tasks,
                    note="; ".join(f"{n.kind.value}: {n.statement}" for n in needs[:3]))

        # 3. 可派发。
        # 过滤用**"角色+目标"键**而不是任务 id: 补派任务会拿到新 task_id, 用 id 过滤
        # 会把"已尝试过的那件事"再派一遍, 同时把"已完成"误判成"没做过"。
        # 依赖判定也按同一把尺子 —— 否则补派成功解锁不了下游.
        ready = [t for t in ready
                 if t not in completed
                 and not (first_draft and pending_science and t in publishing_ids)
                 and not any(row.get("task_id") == t and row.get("agent") == "figures"
                             and not self.enable_figures for row in plan.tasks)
                 and not any(row.get("task_id") == t and row.get("agent") == "reasoning"
                             and not reasoning_allowed(row.get("hints") or {}) for row in plan.tasks)
                 and not (evidence_exhausted and any(row.get("task_id") == t and
                           row.get("agent") == "evidence" for row in plan.tasks))
                 and (plan_keys.get(str(t), "") not in attempted_keys
                      or plan_keys.get(str(t), "") in retry_keys)
                 and (plan_keys.get(str(t), "") not in dispatched_keys
                      or plan_keys.get(str(t), "") in retry_keys)]
        import os as _os
        if _os.getenv("AIR_TEAM_DEBUG"):
            import sys as _sys
            print(f"[decide] completed={sorted(completed)} ready={ready} "
                  f"plan_keys={plan_keys} attempted={sorted(attempted_keys)} "
                  f"dispatched={sorted(dispatched_keys)}", file=_sys.stderr)
        if ready and plan.version:
            tasks, skipped = self._tasks_for(plan, ready, remaining_budget)
            limited = []
            for task in tasks:
                if task.agent == "reasoning":
                    if not reasoning_allowed(task.hints):
                        continue
                    reasoning_slots -= 1
                    root = task.hints.get("root_claim_id") or task.hints.get("claim_id")
                    if root:
                        root_attempts[root] = root_attempts.get(root, 0) + 1
                if task.agent == "evidence":
                    if evidence_slots <= 0:
                        continue
                    evidence_slots -= 1
                limited.append(task)
            tasks = limited
            if tasks:
                return SupervisorDecision(
                    decision=DecisionKind.dispatch,
                    reason=f"依赖已满足, 派 {len(tasks)} 个子任务",
                    tasks=tasks, note=("; ".join(skipped) if skipped else ""))
            if skipped:
                return SupervisorDecision(
                    decision=DecisionKind.stop_with_report,
                    reason="可派任务都被预算或权限挡下",
                    note="; ".join(skipped))

        # 4. 还有任务在处理中 -> 等待
        if running_set:
            return SupervisorDecision(
                decision=DecisionKind.wait,
                reason=f"{len(running_set)} 个任务运行中, {len(pending_set)} 个待派")

        # 5. 交付判定: 交付形态要求的角色都**交回过**成果。
        # 这里只决定"循环可以结束、进入交付评估"; 交付等级由门槛算 (见 _finish)。
        missing = self._missing_roles(brief, results, completed_ids=completed)
        if not missing:
            partial = self._partial_roles(brief, results, completed_ids=completed)
            note = (f"以下角色只交回部分成果: {', '.join(partial)}" if partial else "")
            if evidence_exhausted:
                note += f"; 常规证据额度已用尽（最多 {EVIDENCE_TASK_LIMIT} 个任务，总模型额度 {call_limit}），保留尚未核清的缺口"
            if reasoning_count >= 12:
                note += "；常规推理额度已用尽，未证明命题保留为未决"
            return SupervisorDecision(decision=DecisionKind.deliver,
                                      reason="交付形态所需的角色成果齐备",
                                      note=note)
        if clarifications_asked >= 1 and all(
                results.get(t, AgentResult(task_id=t, outcome=TaskOutcome.blocked))
                .outcome == TaskOutcome.blocked
                for t in results) and results:
            return SupervisorDecision(
                decision=DecisionKind.stop_with_report,
                reason="所有任务均受阻且已请求过澄清",
                note="; ".join(missing))

        # 6. 无事可做: 诚实收尾
        return SupervisorDecision(
            decision=DecisionKind.stop_with_report,
            reason="没有可派发的任务, 且交付形态要求未满足",
            note="未满足: " + "; ".join(missing))

    @staticmethod
    def _recover_science_task(plan, planned, results):
        retried = {(row.get("hints") or {}).get("science_recovery_of") for row in plan.tasks}
        for row in planned:
            kind = {"modeling": "model", "validation": "validation_plan"}.get(row["agent"])
            tid = row["task_id"]
            result = results.get(tid)
            if not kind or result is None or tid in retried or result.pending_resume:
                continue
            registered = result.payload.get("registered_science_artifact")
            if registered is None:  # Older checkpoints have only proposals and rejection receipts.
                rejected = {item.get("proposal_id") for item in result.rejected_changes}
                registered = any(p.kind == kind and p.proposal_id not in rejected
                                 for p in result.proposed_changes) and result.outcome in (
                                     TaskOutcome.completed, TaskOutcome.partial)
            if registered:
                continue
            diagnostic = result.failure_reason or "；".join(result.unresolved) or result.summary
            return AgentTask(**{**row, "task_id": new_id("task"), "idempotency_key": "",
                "objective": "补做未登记的研究对象：" + row["objective"],
                "hints": {**(row.get("hints") or {}), "science_recovery_of": tid,
                          "previous_failure": diagnostic[:1200]},
                "expected_gain": "按原子问题和具体诊断修复；材料不足时列明未决条件。 " + diagnostic[:600]})
        return None

    def _tasks_for(self, plan: TeamPlan, ready: list[str],
                   remaining: RunBudget | None) -> tuple[list[AgentTask], list[str]]:
        """把计划记录还原为任务对象, 并如实报告被挡下的任务。"""
        records = {str(t.get("task_id", "")): t for t in plan.tasks}
        out: list[AgentTask] = []
        skipped: list[str] = []
        for task_id in ready[: self.max_tasks_per_round]:
            record = records.get(task_id)
            if record is None:
                continue
            try:
                task = AgentTask(**record)
            except Exception as e:  # noqa: BLE001 - 计划记录损坏时如实报告
                skipped.append(f"{task_id}: 计划记录无法还原 ({e})")
                continue
            # 主控派发的任务仍然要经运行时预留预算; 这里只做"全局已无余量"的初判
            if remaining is not None:
                if remaining.exhausted_reasons():
                    skipped.append(f"{task_id}: 运行总预算已耗尽 ({', '.join(remaining.exhausted_reasons())})")
                    continue
            out.append(task)
        return out, skipped

    @staticmethod
    def _missing_roles(brief: ResearchBrief, results: dict[str, AgentResult],
                       completed_ids: Iterable[str] | None = None) -> list[str]:
        """交付形态要求哪些角色的成果还没交回。"""
        required: set[str] = set()
        for deliverable in brief.deliverables:
            required.update(_DELIVERABLE_ROLES.get(deliverable, ()))
        done_ids = set(completed_ids) if completed_ids is not None else {
            t for t, r in results.items()
            if r.outcome in (TaskOutcome.completed, TaskOutcome.partial)}
        satisfied = {r.agent for task_id, r in results.items()
                     if task_id in done_ids and r.outcome in (TaskOutcome.completed,
                                                              TaskOutcome.partial) and not r.pending_resume}
        return sorted(required - satisfied)

    @staticmethod
    def _partial_roles(brief: ResearchBrief, results: dict[str, AgentResult],
                       completed_ids: Iterable[str] | None = None) -> list[str]:
        """交付形态要求、但只交回**部分**成果的角色 (据此降级而不是当成功)。"""
        required: set[str] = set()
        for deliverable in brief.deliverables:
            required.update(_DELIVERABLE_ROLES.get(deliverable, ()))
        done_ids = set(completed_ids) if completed_ids is not None else set(results)
        partial = {r.agent for task_id, r in results.items()
                   if task_id in done_ids and r.outcome == TaskOutcome.partial}
        return sorted(required & partial)

    @staticmethod
    def _equivalent_done(brief: ResearchBrief, plan: TeamPlan,
                         results: dict[str, AgentResult]) -> set[str]:
        """按角色和目标识别等价任务，补派成功即视为原任务完成。"""
        plan_keys: dict[str, str] = {}
        for record in plan.tasks:
            agent = str(record.get("agent", ""))
            objective = str(record.get("objective", ""))
            plan_keys[str(record.get("task_id", ""))] = _assignment_key(
                brief, agent, objective)
        succeeded = {plan_keys[tid] for tid, result in results.items()
                     if tid in plan_keys
                     and result.outcome in (TaskOutcome.completed, TaskOutcome.partial)}
        return {tid for tid, key in plan_keys.items() if key and key in succeeded}

    # ---- 复盘 ----
    def replan(self, plan: TeamPlan, results: dict[str, AgentResult], *,
               version: int | None = None,
               max_plan_version: int | None = None) -> TeamPlan:
        """按结果升版重规划。"""
        limit = max_plan_version or self.max_plan_version
        next_version = (version if version is not None else plan.version + 1)
        if next_version > limit:
            return plan
        clone = TeamPlan(plan_id=plan.plan_id, version=next_version,
                         brief_id=plan.brief_id,
                         tasks=[dict(t) for t in plan.tasks],
                         edges={k: list(v) for k, v in plan.edges.items()},
                         rationale="按结果重新规划")
        records = {str(t.get("task_id", "")): t for t in clone.tasks}
        for task_id, result in results.items():
            record = records.get(task_id)
            if record is None:
                continue
            if result.outcome in (TaskOutcome.completed, TaskOutcome.partial):
                continue
            record["attempt"] = int(record.get("attempt", 1)) + 1
            record["plan_version"] = next_version
            record["hints"] = {**(record.get("hints") or {}),
                               "previous_failure": result.failure_reason}
            clone.edges[task_id] = list(record.get("depends_on", []))
        return clone

    def adopt(self, plan: TeamPlan, extra: AgentTask, *,
              depends_on: Iterable[str] = ()) -> TeamPlan:
        """把**补派/返工任务**并入计划 (保持原有任务与依赖边不变)。

        计划因此始终只有一份任务身份表: 新任务带自己的 id 加入, 已有任务原样保留,
        依赖边继续有效。
        """
        for dep in depends_on:
            if dep not in plan.edges:
                plan.edges[dep] = []
        plan.add_task(extra)
        plan.edges[extra.task_id] = list(depends_on) or list(extra.depends_on)
        return plan

    # ---- 结果验收 ----
    def review_issues(self, plan: TeamPlan,
                      results: dict[str, AgentResult]) -> list[ReviewIssueRef]:
        """汇总所有审阅问题 (供返工派单与界面展示)。

        稳定的 `issue_id` 保证同一问题在多次审阅之间可追踪, 不会每次换新 id 导致
        "问题账本无法关闭"。
        """
        out: list[ReviewIssueRef] = []
        for result in results.values():
            out.extend(result.issues)
        return out

    def rework_tasks(self, issues: Iterable[ReviewIssueRef], *,
                     brief: ResearchBrief, plan_version: int,
                     limit: int = 3) -> list[AgentTask]:
        """按审阅问题派返工任务。

        **问题账本可关闭且有修复证据**: 每条返工任务的 `acceptance` 就是该问题的
        验收标准, 因此不能靠"总分上升"结束。
        """
        tasks: list[AgentTask] = []
        for issue in list(issues)[:limit]:
            from src.agents.review import repair_owner
            owner = repair_owner(issue) or _owner_for_issue(issue)
            if not owner:
                continue
            tasks.append(AgentTask(
                agent=owner,
                objective=f"处置审阅问题 {issue.issue_id}: {issue.summary}",
                expected_gain="给出可复核的修复证据或明确的无法修复说明",
                project_id=brief.project_id, problem_id=brief.problem_id,
                plan_version=plan_version,
                input_refs=list(issue.affected_refs),
                acceptance_criteria=list(issue.acceptance) or [
                    f"问题 {issue.issue_id} 有可核查的处置结论"],
                budget=task_budget_for(owner),
                on_failure="标注为未解决并交回主控",
            ))
        return tasks


_KIND_LABELS = {
    "literature_synthesis": "文献综合",
    "existence_proof": "存在性判定",
    "mechanism": "机理解释",
    "model_construction": "模型构造",
    "case_comparison": "案例比较",
    "data_availability": "数据可用性分析",
    "validation_plan": "验证方案",
}


def _short(text: str, limit: int = 60) -> str:
    body = " ".join((text or "").split())
    return body[:limit] + ("…" if len(body) > limit else "")


_ISSUE_OWNER: dict[str, str] = {
    "science": "reasoning",
    "logic": "reasoning",
    "derivation": "reasoning",
    "citation": "evidence",
    "source": "evidence",
    "evidence": "evidence",
    "model": "modeling",
    "figures": "figures",
    "figure": "figures",
    "readability": "writing",
    "writing": "writing",
    "format": "writing",
}


def _owner_for_issue(issue: ReviewIssueRef) -> str:
    key = (issue.category or "").strip().lower()
    return _ISSUE_OWNER.get(key, "writing")


def _attempted_pairs(plan: TeamPlan,
                     results: dict[str, AgentResult]) -> list[tuple[str, AgentResult]]:
    """把"已尝试的任务 id"还原为 `(objective, result)`, 用于派生幂等键。"""
    records = {str(t.get("task_id", "")): t for t in plan.tasks}
    return [(str(records.get(task_id, {}).get("objective", "")), result)
            for task_id, result in results.items()]


def _assignment_key(brief: ResearchBrief, agent: str, objective: str) -> str:
    """"谁去做哪件事"的键 (重复派工判据)。

    与 `AgentTask.idempotency_key` 同构 (都**不含计划版本**): 同一件事在升版、补派、
    重试后仍是同一件事, 因此两处必须得到同一个键 —— 否则"已派过"的判定会漏。
    """
    # 直接复用协议的幂等键实现: 两处必须是同一个键 (审计与去重共用一把尺子)
    return idempotency_key_for(brief.project_id, brief.problem_id, 0, agent, objective)


def assignment_key(brief: ResearchBrief, agent: str, objective: str) -> str:
    """公开入口: 供团队循环记录"哪件事已完成" (解锁下游依赖)。"""
    return _assignment_key(brief, agent, objective)


def needs_to_tasks(needs: Iterable[ResearchNeed], *, brief: ResearchBrief,
                   plan_version: int, limit: int = 3) -> list[AgentTask]:
    """把跨职责需求转成新任务。

    这是"主控转换需求"的唯一入口: 子智能体之间不互相派工。
    需求若没有明确承接角色, 如实记为无法派发, 而不是猜一个。
    """
    out: list[AgentTask] = []
    for need in list(needs)[:limit]:
        owner = need.owner
        if not owner or owner == "supervisor":
            continue
        # 目标文本用**需求措辞**: 它既进提示词, 也进"角色+目标"派工键。
        # 措辞里可能含会变的计数, 因此去重不能只靠它 —— `decide()` 另外用需求类型键
        # (`ResearchNeed.assignment_key`) 挡"同一类需求反复上报"。两条闸门合起来才能
        # 既让措辞可读, 又不至于每轮重派。
        out.append(AgentTask(
            agent=owner,
            objective=need.statement,
            subquestion="",
            expected_gain=need.why or "补上缺失的前置条件",
            project_id=brief.project_id, problem_id=brief.problem_id,
            source_set_ids=list(brief.source_set_ids),
            source_policy=brief.source_policy,
            plan_version=plan_version,
            input_refs=list(need.blocked_refs),
            depends_on=[],
            acceptance_criteria=list(need.acceptance) or [
                f"需求 {need.need_id} 被满足或有明确无法满足的说明"],
            budget=task_budget_for(owner),
            hints={**dict(need.hints), "need_kind": need.kind.value,
                   "need_assignment": need.assignment_key(brief.project_id,
                                                          brief.problem_id)},
            on_failure="记录失败原因并交回主控",
            needs_human=False,
        ))
    return out


def unresolved_report(brief: ResearchBrief, plan: TeamPlan,
                      results: dict[str, AgentResult]) -> dict[str, Any]:
    """未决报告: 诚实交付部分结果。

    主控**允许降低交付等级**: 纠正合并前的误判不以"等级不得低于旧版"维持错误结论。
    """
    completed = [t for t, r in results.items() if r.outcome == TaskOutcome.completed]
    blocked = [t for t, r in results.items() if r.outcome == TaskOutcome.blocked]
    failed = [t for t, r in results.items() if r.outcome == TaskOutcome.failed]
    unresolved: list[str] = []
    for result in results.values():
        unresolved.extend(result.unresolved)
        unresolved.extend(f"{n.kind.value}: {n.statement}" for n in result.followup_needs)
    return {
        "main_question": brief.main_question,
        "plan_version": plan.version,
        "completed_tasks": completed,
        "blocked_tasks": blocked,
        "failed_tasks": failed,
        "unresolved": list(dict.fromkeys(unresolved)),
        "deliverables_requested": list(brief.deliverables),
        "note": "未决项逐条列出; 未满足的交付形态不假装完成",
    }


def plan_fingerprint(plan: TeamPlan) -> str:
    """计划指纹 (审计: 两个计划是否为同一安排)。

    用**任务内容**而不是自动生成的 task_id 做基础 —— task_id 每次构造都不同,
    拿它算指纹会让"同一计划"永远不等, 审计意义归零。
    """
    body = [(str(t.get("agent", "")), str(t.get("objective", "")),
             str(t.get("subquestion", ""))) for t in plan.tasks]
    return stable_id("planfp", plan.version,
                     json.dumps(body, ensure_ascii=False, sort_keys=True))

