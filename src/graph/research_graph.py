from __future__ import annotations

"""团队研究的主控循环：决策、派工、登记成果和复盘。"""

import logging
import time
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from typing import Any

from src.agents.protocol import (
    AgentResult,
    AgentTask,
    ContextPack,
    ResearchNeed,
    ReviewIssueRef,
    RunBudget,
    TaskOutcome,
    TaskStatus,
    UsageRecord,
)
from src.agents.registry import describe_team
from src.agents.citation_repair import metadata_repair
from src.utils.network_budget import evidence_model_limit
from src.agents.task_budget import task_budget_for
from src.agents.runtime import AgentRuntime, CancelToken, InProcessExecutor
from src.agents.supervisor import (
    DecisionKind,
    ResearchBrief,
    SupervisorAgent,
    SupervisorDecision,
    TeamPlan,
    assignment_key,
    unresolved_report,
)
from src.research.projection import object_rows
from src.research.schemas import ObjectRef, new_id
from src.research.task_store import (
    TaskStore,
    new_agent_run,
    summarize_recovery,
)

logger = logging.getLogger(__name__)


def _review_positions(results, task_order):
    writer, reviewer = -1, -1
    manuscript = None
    for index, task_id in enumerate(task_order):
        result = results.get(task_id)
        if result is None:
            continue
        if result.agent == "writing" and result.outcome in (TaskOutcome.completed, TaskOutcome.partial):
            if result.pending_resume:
                continue
            writer = index
            manuscript = result.payload.get("manuscript") or manuscript
        elif result.agent == "review":
            reviewer = index
    return writer, reviewer, manuscript


def _review_matches_manuscript(results, task_order, manuscript=None, *, semantic=True):
    writer, reviewer, written = _review_positions(results, task_order)
    if semantic:
        reviewer = next((i for i in range(len(task_order) - 1, -1, -1)
                         if task_order[i] in results and results[task_order[i]].agent == "review"
                         and results[task_order[i]].payload.get("semantic_reviewed")), -1)
    if reviewer < 0:
        return False
    verdict = results[task_order[reviewer]].payload
    if semantic and not verdict.get("semantic_reviewed"):
        return False
    reviewed = verdict.get("reviewed_manuscript") or {}
    current = manuscript or written
    if reviewed.get("content_hash") and current:
        from src.publication.manuscript_state import manuscript_identity
        identity = manuscript_identity(current)
        return (reviewed.get("manuscript_id") == identity["manuscript_id"]
                and reviewed["content_hash"] == identity["content_hash"])
    # Legacy runs have no fingerprint; failed/blocked writing never invalidates them.
    return reviewer > writer


def _final_review_task(results, task_order, manuscript=None):
    """每个最后稿件至少审阅一次；失败的写作调用没有新稿件可复审。"""
    latest_writer, _, written = _review_positions(results, task_order)
    if (latest_writer >= 0 or manuscript) and not _review_matches_manuscript(
            results, task_order, manuscript or written, semantic=False):
        return AgentTask(agent="review", budget=task_budget_for("review"), objective="独立审阅最后一版稿件及引用，更新交付结论",
                         hints={"final_review_for": task_order[latest_writer] if latest_writer >= 0 else "stored"})
    return None


def _current_review_needs(needs, review):
    """Retire previous-round review work; only the current independent review can renew it."""
    current = {issue.issue_id for issue in review.issues}
    return [need for need in needs if not need.hints.get("review_cycle")
            and (not need.hints.get("review_issue_ids")
                 or bool(set(need.hints["review_issue_ids"]) & current))]


def _review_recovery(state, task_order, manuscript):
    """One retry of an invalid current review; never spend the next round on research."""
    if not manuscript or not _review_matches_manuscript(state.results, task_order, manuscript, semantic=False):
        return None, ""
    writer, last, _ = _review_positions(state.results, task_order)
    if last < 0 or state.results[task_order[last]].payload.get("semantic_reviewed"):
        return None, ""
    latest = state.results[task_order[last]].payload
    if latest.get("partial_revision_ready"):  # Saved runs may carry the old handoff marker.
        return None, _incomplete_review_reason(latest)
    if latest.get("recovery_blocked"):
        return None, str(latest.get("recovery_required") or "审阅服务不可用，需要外部恢复后继续")
    from src.publication.manuscript_state import manuscript_identity
    identity = manuscript_identity(manuscript)
    last_positions = {tid: index for index, tid in enumerate(task_order)}
    failed = [state.results[tid] for tid, index in last_positions.items() if tid in state.results
              and state.results[tid].agent == "review" and not state.results[tid].pending_resume
              and not state.results[tid].payload.get("semantic_reviewed")
              and (state.results[tid].payload.get("reviewed_manuscript", {}).get("content_hash") == identity["content_hash"]
                   or (index > writer and not state.results[tid].payload.get("reviewed_manuscript")))]
    if len(failed) >= 2:
        return None, "当前稿件的独立审阅连续两次无效，停止重复调用并封存诊断与部分成果"
    return AgentTask(agent="review", budget=task_budget_for("review"), objective="修复当前稿件的审阅格式与定位，不扩展研究",
                     hints={"review_recovery_for": identity["content_hash"]}), ""


def _incomplete_review_reason(verdict):
    coverage = verdict.get("review_coverage") or {}
    progress = f"（已核准 {coverage['completed']}/{coverage['total']} 批）" if coverage.get("total") else ""
    return f"全文审阅未完成{progress}，保留当前版本、已登记意见和待补审页"


def _review_before_delivery(state, task_order, max_revisions, max_rounds, remaining_budget=None):
    """A failed current review gets a bounded repair or an explicit partial reason."""
    reviews = [(tid, state.results[tid]) for tid in task_order if tid in state.results
               and state.results[tid].agent == "review"]
    if not reviews:
        return None, ""
    review_id, result = reviews[-1]
    verdict = result.payload
    if (verdict.get("review_coverage") or {}).get("status") == "incomplete" or verdict.get("checkpoint_repair_stalled"):
        return None, _incomplete_review_reason(verdict)
    if verdict.get("accepted") or not verdict.get("semantic_reviewed"):
        return None, ""
    if state.review_revisions >= max_revisions:
        return None, "审阅未通过；已达到修订次数上限，保留未解决问题"
    if state.rounds + 1 >= max_rounds:
        return None, "审阅未通过；剩余轮次不足以完成修订与复审"
    if remaining_budget is not None:
        total, used = remaining_budget.total, remaining_budget.allocated
        if ((total.max_llm_calls and total.max_llm_calls - used.max_llm_calls < 2)
                or (total.max_tokens and total.max_tokens <= used.max_tokens)
                or (total.max_cost_usd is not None and total.max_cost_usd <= remaining_budget.allocated_cost_usd)):
            return None, "审阅未通过；剩余模型或费用预算不足以完成修订与复审"
    if any((row.get("hints") or {}).get("review_task_id") == review_id for row in state.plan.tasks):
        return None, "审阅未通过；本轮修订已尝试但仍有未解决问题"
    from src.agents.review import repair_owner
    issues = [issue for issue in result.issues if repair_owner(issue) == "writing"]
    if not issues:
        return None, "审阅未通过；剩余问题需补充科学依据或修正模型，不能靠文字修订解决"
    attempts: dict[str, int] = {}
    for row in state.plan.tasks:
        if row.get("task_id") in state.results:
            for issue_id in (row.get("hints") or {}).get("review_issue_ids") or []:
                attempts[issue_id] = attempts.get(issue_id, 0) + 1
    issues = [issue for issue in issues if attempts.get(issue.issue_id, 0) < 2]
    if not issues:
        return None, "审阅未通过；同一问题已尝试两次修复，保留未决，需新的依据后再处理"
    from src.agents.review import _revision_need
    review_context = ContextPack(objects={"manuscript": [verdict.get("reviewed_manuscript") or {}]})
    need = _revision_need(review_context, issues, {"decision": "revision", **verdict})
    return AgentTask(agent="writing", budget=task_budget_for("writing"), objective="按最后一轮审阅修订相关章节并重新提交审阅",
        hints={**need.hints, "need_kind": "manuscript_revision", "review_task_id": review_id},
        acceptance_criteria=need.acceptance), ""

__all__ = [
    "TeamLoopState",
    "TeamRun",
    "TeamRunOutcome",
    "build_default_team",
    "run_team",
]


@dataclass
class TeamLoopState:
    """主控循环的显式状态。"""

    brief: ResearchBrief | None = None
    plan: TeamPlan | None = None
    results: dict[str, AgentResult] = field(default_factory=dict)
    last_decision: dict[str, Any] = field(default_factory=dict)
    open_needs: list[ResearchNeed] = field(default_factory=list)
    #: 派工历史: `task_id -> objective`。判"补派是否等价于原任务完成"必须用它 ——
    #: 计划克隆后 task_id 会变, 只看当前计划会漏掉历史成果。
    objectives: dict[str, str] = field(default_factory=dict)
    #: 允许重试的"角色+目标"键。**默认不允许**: 同一件事实失败两次不会因为再派
    #: 一次就成功, 只会把预算烧光。依据版本变了才在这里放行。
    pending_retries: set[str] = field(default_factory=set)
    #: 本运行已派发过的"角色+目标"键。计划任务与补派任务共用, 防止 replan
    #: 克隆出的同键任务被反复派发。
    dispatched: set[str] = field(default_factory=set)
    clarifications: int = 0
    rounds: int = 0
    review_revisions: int = 0
    network_recoveries: int = 0
    watchdog_recoveries: int = 0
    stop_reason: str = ""
    finished: bool = False

    def can_resume(self, max_rounds: int, status: str = "") -> bool:
        if not self.brief or not self.plan or self.rounds >= max_rounds:
            return False
        return not self.finished or status == "waiting_user" or any(
            (result := self.results.get(row.get("task_id"))) and result.pending_resume
            for row in self.plan.tasks
        )

    def snapshot(self) -> dict[str, Any]:
        """给会话引擎/界面用的**只读摘要** (不含正文, 只含身份与状态)。"""
        return {
            "rounds": self.rounds,
            "review_revisions": self.review_revisions,
            "network_recoveries": self.network_recoveries,
            "watchdog_recoveries": self.watchdog_recoveries,
            "finished": self.finished,
            "stop_reason": self.stop_reason,
            "tasks": sorted(self.results),
            "open_needs": len(self.open_needs),
            "clarifications": self.clarifications,
        }


@dataclass
class TeamRunOutcome:
    """一次团队运行的产出 (给入口/界面/交付包)。"""

    run_id: str = ""
    brief: ResearchBrief | None = None
    plan: TeamPlan | None = None
    decisions: list[SupervisorDecision] = field(default_factory=list)
    results: dict[str, AgentResult] = field(default_factory=dict)
    task_order: list[str] = field(default_factory=list)
    status: str = "queued"
    rounds: int = 0
    stop_reason: str = ""
    open_needs: list[ResearchNeed] = field(default_factory=list)
    issues: list[ReviewIssueRef] = field(default_factory=list)
    unresolved_report: dict[str, Any] = field(default_factory=dict)
    #: 交付评估 (等级 + 三道门槛的理由, 见 `research/delivery.py`)。**不是**"角色跑过"
    #: 的摘要: 它由研究有效性/论文表达/出版完备门槛算出。
    delivery: dict[str, Any] = field(default_factory=dict)
    usage: UsageRecord = field(default_factory=UsageRecord)

    def completed_results(self) -> list[AgentResult]:
        return [r for r in self.results.values()
                if r.outcome in (TaskOutcome.completed, TaskOutcome.partial)]

    def needs_human(self) -> bool:
        return any(t.needs_human for d in self.decisions for t in d.tasks)

    def to_dict(self) -> dict[str, Any]:
        return {
            "run_id": self.run_id,
            "brief": self.brief.to_dict() if self.brief else None,
            "plan": self.plan.to_dict() if self.plan else None,
            "decisions": [d.to_dict() for d in self.decisions],
            "results": {k: v.to_dict() for k, v in self.results.items()},
            "task_order": list(self.task_order),
            "status": self.status,
            "rounds": self.rounds,
            "stop_reason": self.stop_reason,
            "open_needs": [n.to_dict() for n in self.open_needs],
            "issues": [i.to_dict() for i in self.issues],
            "unresolved_report": dict(self.unresolved_report),
            "delivery": dict(self.delivery),
            "usage": self.usage.to_dict(),
        }


def build_default_team() -> InProcessExecutor:
    """注册研究角色及只读的成稿前论证检查。"""
    from src.agents.argument import ArgumentAgent
    from src.agents.evidence import EvidenceAgent
    from src.agents.figures import FigureAgent
    from src.agents.modeling import ModelingAgent
    from src.agents.reasoning import ReasoningAgent
    from src.agents.review import ReviewAgent
    from src.agents.validation_planning import ValidationPlanningAgent
    from src.agents.writing import WritingAgent

    executor = InProcessExecutor(AgentRuntime())
    for agent in (EvidenceAgent(), ModelingAgent(), ReasoningAgent(),
                  ValidationPlanningAgent(), ArgumentAgent(), WritingAgent(), FigureAgent(),
                  ReviewAgent()):
        executor.register(agent, prompt_version=agent.prompt_version)
    return executor


def _is_review_revision(task: AgentTask) -> bool:
    return task.agent == "writing" and bool((task.hints or {}).get("review_cycle"))


def _review_revisions_from_history(
    plan: TeamPlan | None, results: dict[str, AgentResult],
) -> int:
    if plan is None:
        return 0
    return sum(
        1 for row in plan.tasks
        if row.get("task_id") in results
        and row.get("agent") == "writing"
        and bool((row.get("hints") or {}).get("review_cycle"))
    )


class TeamRun:
    """团队运行编排器: 主控循环 + 任务执行 + 成果登记。

    它只管流程与登记; 科学判定 (命题状态、验证等级、交付等级) 在判定层。因此这里
    既不写命题状态, 也不把"任务完成"当成"研究完成" —— `AgentTask` 完成只表示
    "这一小步交回了成果", 是否继续由主控按缺口判断。
    """

    def __init__(self, *, project_id: str, problem_id: str = "", run_id: str = "",
                 session_id: str = "",
                 request: str = "", supervisor: SupervisorAgent | None = None,
                 executor: InProcessExecutor | None = None,
                 runtime: AgentRuntime | None = None,
                 task_store: TaskStore | None = None,
                 projection: Any | None = None,
                 llm_factory: Callable[[str], Any] | None = None,
                 max_rounds: int = 24,
                 max_review_revisions: int | None = None,
                 review_threshold: int | None = None,
                 run_budget: RunBudget | None = None,
                 attachments: list[dict[str, Any]] | None = None,
                 attachment_text: str = "",
                 source_set_ids: Iterable[str] = (),
                 source_policy: str = "user_kb",
                 autonomous_retrieval: bool = False,
                 cancel: CancelToken | None = None,
                 sink: Any = None) -> None:
        self.project_id = project_id
        self.problem_id = problem_id or new_id("prob")
        self.run_id = run_id or new_id("run")
        self.session_id = session_id
        self.request = request
        self.cancel = cancel or CancelToken()
        self._elapsed_base = 0.0
        self._clock_started = None
        if run_budget is None and (runtime is None or runtime.run_budget is None):
            from src.agents.task_budget import run_budget_from_env
            run_budget = run_budget_from_env()
        self.runtime = runtime or AgentRuntime(sink=sink, cancel=self.cancel,
                                               llm_factory=llm_factory,
                                               run_budget=run_budget)
        self.runtime.cancel = self.cancel
        if llm_factory is not None:
            self.runtime._llm_factory = llm_factory
        if run_budget is not None:
            self.runtime.run_budget = run_budget
        self.executor = executor or build_default_team()
        self.executor.runtime = self.runtime
        # 角色通过运行时拿到核验服务 (读本运行的研究库做账本与输入闭包); 对象写入
        # 仍然只走唯一提交口 —— 角色没有直接写库的路径。
        self.runtime.research_store = None
        #: 主控自己的模型调用用量 (它不在某个任务里, 但仍要计入本次运行 ——
        #: 否则"团队真的调了模型"这件事在用量里看不出来)。
        self._supervisor_usage = UsageRecord()
        self.supervisor = supervisor or SupervisorAgent(llm=self._supervisor_model())
        self.task_store = task_store or TaskStore(self.project_id)
        self._owns_task_store = task_store is None
        self.runtime.research_store = self.task_store.store
        if projection is None:
            from src.research.projection import TeamProjection

            # 投影绑定本运行: 查询默认只返回本次运行产出的对象
            projection = TeamProjection(self.task_store.store, run_id=run_id)
        self.projection = projection
        self.max_rounds = max(1, max_rounds)
        if max_review_revisions is None:
            from src.config import MAX_REVISIONS

            max_review_revisions = MAX_REVISIONS
        if int(max_review_revisions) < 0:
            raise ValueError("max_review_revisions must be non-negative")
        self.max_review_revisions = int(max_review_revisions)
        from src.config import CONTRIBUTION_RECOVERY_ROUNDS, REVIEW_ACCEPT_THRESHOLD
        if review_threshold is None:
            review_threshold = REVIEW_ACCEPT_THRESHOLD
        if not 0 <= int(review_threshold) <= 100:
            raise ValueError("review_threshold must be between 0 and 100")
        self.review_threshold = int(review_threshold)
        self.attachments = list(attachments or [])
        self.attachment_text = attachment_text
        self.source_set_ids = [s for s in source_set_ids if s]
        self.source_policy = source_policy
        self.autonomous_retrieval = source_policy in {"both", "autonomous"}
        self.outcome = TeamRunOutcome(run_id=self.run_id)
        self.contribution_recovery_rounds = CONTRIBUTION_RECOVERY_ROUNDS
        self.contribution_assessment = {}
        self._context_builder: Callable[[AgentTask, dict[str, Any]],
                                        ContextPack] | None = None
        self._cached_default_builder: Any = None
        self._source_set_rows: list[dict[str, Any]] = []
        #: 唯一提交口: 懒建, 与投影共用同一研究存储。
        self._commit: Any = None
        #: 主控循环的**显式状态**。
        #: 抽出来是为了让循环可以**逐轮驱动** (会话引擎需要"一步一事件 + 可中断"),
        #: 而不是把状态埋在 `run()` 的局部变量里 —— 那样外部无法在轮次之间接手。
        self.loop = TeamLoopState()

    # ---- 生命周期 ----
    def _supervisor_model(self):
        """主控的角色模型 (缺省从运行时解析, 并计入本运行用量)。"""
        model = self.runtime._resolve_llm("supervisor")
        if model is None:
            return None
        self._supervisor_task = AgentTask(agent="supervisor", kind="planning",
                                         objective="规划研究问题与依赖",
                                         budget=task_budget_for("supervisor"))
        remaining = self.runtime.run_budget
        if remaining and remaining.total.max_seconds:
            self._supervisor_task.budget.max_wall_seconds = min(
                self._supervisor_task.budget.max_wall_seconds, remaining.total.max_seconds)
        try:
            self.runtime.reserve_budget(self._supervisor_task)
        except ValueError as error:
            self.runtime.emit("task_budget_blocked", {"agent": "supervisor", "reason": str(error)})
            return None
        return self.runtime.llm(self._supervisor_task, self._supervisor_usage, stage="supervisor")

    def _elapsed_seconds(self) -> float:
        started = getattr(self, "_clock_started", None)
        return getattr(self, "_elapsed_base", 0.) + (time.monotonic() - started if started is not None else 0.)

    def _start_clock(self) -> None:
        if getattr(self, "_clock_started", None) is None:
            self._clock_started = time.monotonic()

    def _budget_exhausted(self) -> str:
        budget = getattr(getattr(self, "runtime", None), "run_budget", None)
        if budget is None:
            return ""
        reasons = budget.exhausted_reasons()
        if budget.total.max_seconds and self._elapsed_seconds() >= budget.total.max_seconds:
            reasons.append("max_seconds")
        return "运行总预算已耗尽: " + ", ".join(reasons) if reasons else ""

    def _review_window_stop(self, task: AgentTask, previous: AgentResult | None) -> str:
        if task.agent != "review" or previous is None:
            return ""
        measured = previous.payload.get("last_measured_review") or previous.payload
        coverage = measured.get("review_coverage") or {}
        if coverage.get("status") != "incomplete":
            return ""
        from src.config import LLM_TIMEOUT
        from src.utils.network_budget import review_page_window
        window = task.hints.get("review_task_window_seconds") or task.budget.max_wall_seconds
        window = min(window, task.budget.max_seconds or window)
        timing = coverage.get("page_timing") or {}
        required = review_page_window(timing, LLM_TIMEOUT, window)
        limit = self.runtime.run_budget.total.max_seconds if self.runtime.run_budget else 0
        remaining = min(window, max(0., limit - self._elapsed_seconds())) if limit else window
        if remaining >= required:
            return ""
        return (f"剩余预算不足以完成审阅：可用 {remaining:.0f} 秒，启动一批预计需 {required:.0f} 秒；"
                f"已核准 {coverage.get('completed', 0)}/{coverage.get('total', 0)} 批，封存当前稿件和审阅检查点")

    def close(self) -> None:
        if self._owns_task_store:
            self.task_store.close()

    def stop(self, reason: str = "") -> None:
        """Seal committed work on the owning worker, including a stop before planning."""
        if self.loop.finished and self.outcome.status == "stopped":
            return
        self.cancel.cancel(reason or self.cancel.reason or "用户停止")
        self.loop.brief = self.loop.brief or ResearchBrief(main_question=self.request,
            project_id=self.project_id, problem_id=self.problem_id)
        self.loop.plan = self.loop.plan or TeamPlan()
        self.outcome.brief, self.outcome.plan = self.loop.brief, self.loop.plan
        self._finish(self.loop, self.cancel.reason, status="stopped")
        self.runtime.emit("run_stopped", {"reason": self.loop.stop_reason})

    def __enter__(self) -> TeamRun:
        return self

    def __exit__(self, *exc) -> None:
        self.close()

    def set_context_builder(self, builder: Callable[[AgentTask, dict[str, Any]],
                                                    ContextPack]) -> None:
        """注入上下文组装器 (由入口按存储提供研究对象快照)。

        没有注入时**缺省走投影层**: 下游角色能看到上游登记的证据/结论/稿件。
        """
        self._context_builder = builder
        self._cached_default_builder = None

    def set_source_sets(self, rows: list[dict[str, Any]]) -> None:
        """登记本任务可用的资料源摘要 (只放可读范围, 不放全文)。"""
        self._source_set_rows = list(rows or [])
        self._cached_default_builder = None

    def _persist_spec(self) -> None:
        """把这次研究的输入规格落盘 (团队运行同样要有可查的问题规格)。"""
        from src.research.schemas import SourcePolicy
        from src.research.store import KIND_SPEC

        try:
            previous = self.task_store.store.get(KIND_SPEC, self.problem_id)
            if previous:
                frozen = (previous.get("contract") or {}).get("frozen_version", 0)
                empty_template = (not previous.get("confirmed") and not frozen
                    and not str(previous.get("problem_statement") or "").strip()
                    and str(previous.get("original_request") or "") == self.request
                    and str(previous.get("direction") or "").strip() in ("", self.request.strip())
                    and bool(self.attachment_text.strip()))
                if not empty_template:
                    return
            from src.research.question_planner import build_spec_from_input

            from src.research.query_planner import research_question_text
            question = research_question_text("\n".join([self.request, self.attachment_text]))
            spec = build_spec_from_input(
                request=question, topic="", project_id=self.project_id,
                problem_id=self.problem_id)
            spec.original_request = self.request
            if previous:
                spec.version = int(previous.get("version") or 1) + 1
            if not spec.problem_statement:
                spec.problem_statement = question
            spec.source_set_id = (self.source_set_ids[0] if self.source_set_ids else "")
            try:
                spec.source_policy = SourcePolicy(self.source_policy)
            except ValueError:
                spec.source_policy = SourcePolicy.user_kb
            brief = getattr(getattr(self, "loop", None), "brief", None)
            if brief is not None:
                spec.objects = list(brief.objects)
                spec.variables = list(brief.variables)
                spec.quantifiers = brief.quantifiers
                spec.user_constraints = list(brief.constraints)
                spec.success_conditions = list(brief.success_conditions)
            if not spec.domain:
                spec.unknown_fields.append("domain: 尚未明确登记学科/变量域")
            self.task_store.store.put(KIND_SPEC, self.problem_id,
                                      spec.model_dump(mode="json"))
            self.runtime.emit("spec_persisted", {
                "project_id": self.project_id, "problem_id": self.problem_id,
                "research_type": spec.research_type})
        except Exception as e:  # noqa: BLE001 - 规格落盘失败不得阻断研究, 但要可见
            self.runtime.emit("spec_persist_failed",
                              {"problem_id": self.problem_id, "reason": str(e)})

    # ---- 主循环: 准备 + 逐轮 ----
    def prepare(self) -> ResearchBrief:
        """建立 `ResearchBrief` 与首版 `TeamPlan` (**幂等**: 已准备过就直接返回)。

        为什么把"准备"和"逐轮"分开: 会话引擎要先拿到画像才能决定是不是接着派工,
        并且要在 interrupt/续跑时**不重复生成计划**(重复生成会换掉任务身份,
        依赖边与幂等键都会失效 —— 这正是 M1 修过的缺陷)。
        """
        self._start_clock()
        if self.loop.brief is not None and self.loop.plan is not None:
            return self.loop.brief
        try:
            brief = self.supervisor.brief(
                self.request, project_id=self.project_id, problem_id=self.problem_id,
                attachments=self.attachments, attachment_text=self.attachment_text,
                source_set_ids=self.source_set_ids, source_policy=self.source_policy,
                autonomous_retrieval=self.autonomous_retrieval)
        finally:
            if self.runtime.run_budget and getattr(self, "_supervisor_task", None):
                planning_budget = self.runtime._task_network_budgets.get(self._supervisor_task.task_id)
                self.runtime.run_budget.settle(self._supervisor_task.task_id, self._supervisor_usage,
                    model_attempts=planning_budget.model_attempts if planning_budget else None)
        self.loop.brief = brief
        self.outcome.brief = brief
        plan = self.supervisor.plan(brief, version=1,
                                    source_set_ids=self.source_set_ids,
                                    # 身份由运行时统一注入: 计划里每条任务都必须带
                                    # run_id, 否则投影无法区分同项目的两次运行
                                    run_identity={"project_id": self.project_id,
                                                  "problem_id": self.problem_id,
                                                  "run_id": self.run_id})
        self.loop.plan = plan
        self.outcome.plan = plan
        # 工作台和交付清单按 problem_id 查找已持久化的输入规格。
        self._persist_spec()
        try:
            from src.research.progress import write_plan_progress

            root = write_plan_progress(
                project_id=self.project_id, problem_id=self.problem_id,
                run_id=self.run_id, brief=brief.to_dict(), plan=plan.to_dict(),
                spec=self.task_store.store.get("spec", self.problem_id))
            self.runtime.emit("progress_saved", {
                "stage": "planned", "path": str(root),
                "files": ["brief.json", "plan.json", "research_spec.json", "progress.json"]})
        except Exception as e:  # noqa: BLE001 - presentation must not block research
            self.runtime.emit("progress_export_failed", {
                "stage": "planned", "reason": f"{type(e).__name__}: {e}"})
        # 画像/计划一算出来就落盘: "任务落盘不等于恢复团队" —— 只有画像
        # 与计划也在磁盘上, 续跑才能复用**同一批任务身份与依赖边**, 而不是重新画像。
        self.outcome.status = TaskStatus.running.value
        self.save_state()
        self.runtime.emit("brief_ready", {"project_id": self.project_id,
                                          "problem_id": self.problem_id,
                                          "brief": brief.to_dict()})
        self.runtime.emit("plan_ready", {"plan_id": plan.plan_id,
                                         "version": plan.version,
                                         "tasks": plan.task_ids(),
                                         "task_details": [dict(row) for row in plan.tasks]})
        return brief

    @property
    def max_review_rounds(self) -> int:
        """审阅次数上限 = 首审 + 每次修订后的复审。

        与修订上限绑死: 只靠修订上限管不住"非修订产出新稿件又重新送审"这条路径,
        它会额外消耗一轮审阅却不改变结论。
        """
        return int(self.max_review_revisions) + 1

    def _review_capacity_reason(self, state: TeamLoopState) -> str:
        """审阅次数用尽时的收尾理由 (空串 = 仍可送审)。

        计的是**不同的已执行审阅任务数**(含新建的无效审阅恢复任务)。同一任务的
        检查点续跑不占用修订后复审名额；续跑仍受恢复次数和共享预算限制。
        """
        done = sum(1 for task_id in set(self.outcome.task_order)
                   if task_id in state.results and state.results[task_id].agent == "review")
        if done < self.max_review_rounds:
            return ""
        return (f"审阅次数达到上限 {self.max_review_rounds} 次 (首审 1 次 + 修订后复审"
                f" {self.max_review_revisions} 次)；当前稿件未再送审，保留未解决问题")

    def _refresh_contributions(self, review=None):
        from src.research.argument_contract import assessment_for
        from src.research.snapshot import snapshot_from_store

        snapshot = snapshot_from_store(self.task_store.store, project_id=self.project_id,
                                       problem_id=self.problem_id, run_id=self.run_id)
        previous = {"argument_review": review} if review else self.contribution_assessment
        self.contribution_assessment, material = assessment_for(snapshot, self.loop.brief.to_dict(), previous)
        return material

    def _route_paper(self, decision):
        from src.graph.contribution_workflow import route_manuscript

        if decision.decision != DecisionKind.dispatch:
            return decision
        writer = next((t for t in decision.tasks if t.agent == "writing"), None)
        if writer is None:
            return decision
        # If both have been offered in a batch, commit the research first.
        science = [t for t in decision.tasks if t.agent in {"evidence", "reasoning", "modeling", "validation"}]
        if science:
            return SupervisorDecision(decision=DecisionKind.dispatch, tasks=science,
                                      reason="先提交研究对象，再检查可成稿的成果与版本")
        # Reconsider any other pending writes after this version is reviewed.
        decision = decision.model_copy(update={"tasks": [writer]})
        previous = self.loop.results.get(writer.task_id)
        if (_is_review_revision(writer) and not (previous and previous.pending_resume)
                and self.loop.review_revisions >= self.max_review_revisions):
            return SupervisorDecision(decision=DecisionKind.stop_with_report,
                reason=f"审稿后修订达到上限 {self.max_review_revisions} 次；当前审稿仍未通过")
        try:
            self._refresh_contributions()
        except Exception as exc:
            logger.exception("研究成果核对失败")
            return SupervisorDecision(decision=DecisionKind.stop_with_report,
                                      reason=f"研究成果核对失败，保留已提交对象：{type(exc).__name__}")
        return route_manuscript(decision, self.contribution_assessment, state=self.loop,
                                remaining_rounds=self.max_rounds - self.loop.rounds,
                                recovery_limit=self.contribution_recovery_rounds)

    def step(self) -> bool:
        """推进**一轮**主控循环; 返回是否应当继续 (`True` = 还有下一轮)。

        单轮做的事 (与 `run()` 内联时逐字一致):
        主控决策 → 派工并执行 → 重规划 → 刷新重试许可; 或按决策收尾。
        `run()` 就是 `prepare()` + 反复 `step()` 直到返回 False —— 因此两条路径
        **共用同一份实现**, 不会出现"逐轮驱动"与"一次跑完"行为不一致。
        """
        if self.cancel.cancelled:
            self.stop()
            return False
        self.prepare()
        state = self.loop
        budget_stop = self._budget_exhausted()
        if budget_stop:
            self._finish(state, budget_stop, status=TaskStatus.partial.value)
            return False
        state.review_revisions = max(
            state.review_revisions, _review_revisions_from_history(state.plan, state.results))
        state.rounds += 1
        self.outcome.rounds = state.rounds
        if self.cancel.cancelled:
            self._finish(state, state.stop_reason or self.cancel.reason or "运行被停止",
                         status="stopped")
            self.runtime.emit("run_stopped", {"reason": state.stop_reason})
            return False

        self._enqueue_unverified_formal_claims()
        network_state = self._network_state()
        decision = self.supervisor.decide(
            brief=state.brief, plan=state.plan, results=state.results,
            pending=[t for t in state.plan.task_ids() if t not in state.results],
            running=[], open_needs=state.open_needs,
            remaining_budget=self.runtime.run_budget,
            clarifications_asked=state.clarifications, objectives=state.objectives,
            pending_retries=state.pending_retries, dispatched=state.dispatched,
            evidence_model_calls=(network_state.evidence_model_attempts
                                  if network_state is not None else 0))
        # Review is a workflow checkpoint, not a side effect of an empty need queue.
        # Leave the final five rounds for synthesis -> review -> bounded revision.
        resumable = any(result.pending_resume for result in state.results.values())
        closing = (state.rounds >= max(1, self.max_rounds - 4)
                   or decision.decision == DecisionKind.deliver)
        closing = closing and any(row.get("agent") == "writing" for row in state.plan.tasks)
        if not resumable and decision.decision in {
                DecisionKind.dispatch, DecisionKind.deliver, DecisionKind.stop_with_report}:
            writer_pos, _, written = _review_positions(state.results, self.outcome.task_order)
            manuscript = self._latest_manuscript() or written
            final_review = _final_review_task(state.results, self.outcome.task_order, manuscript)
            review_retry, review_stop = _review_recovery(state, self.outcome.task_order, manuscript)
            review_capacity = self._review_capacity_reason(state)
            research_pos = max((i for i, tid in enumerate(self.outcome.task_order)
                                if tid in state.results and state.results[tid].agent in {
                                    "reasoning", "modeling", "evidence", "validation"}),
                               default=-1)
            synthesis_tried = any(row["task_id"] in state.results and (row.get("hints") or {}).get("closing_synthesis")
                                  for row in state.plan.tasks)
            if review_stop:
                decision = SupervisorDecision(decision=DecisionKind.stop_with_report, reason=review_stop)
            elif review_retry and review_capacity:
                decision = SupervisorDecision(decision=DecisionKind.stop_with_report,
                                              reason=review_capacity)
            elif review_retry:
                decision = SupervisorDecision(decision=DecisionKind.dispatch, tasks=[review_retry],
                    reason="当前审阅无效，先完成一次有界恢复，不继续检索")
            elif writer_pos < 0 and any(task.hints.get("planned_science") or task.hints.get("rejected_candidate")
                                        or task.hints.get("science_recovery_of") for task in decision.tasks):
                pass  # Soft closure must honor the scientific prerequisites of the first draft.
            elif (final_review is None and decision.tasks
                  and all(task.hints.get("verification_only") for task in decision.tasks)
                  and state.rounds <= self.max_rounds - 2):
                pass  # Complete bounded solver work before final synthesis, leaving room for review.
            elif (final_review is None and decision.tasks
                  and all(task.hints.get("repair_claim") for task in decision.tasks)
                  and state.rounds <= self.max_rounds - 3):
                pass  # Repair the reviewed claim before verification, synthesis and review.
            elif closing and not synthesis_tried and (writer_pos < 0 or research_pos > writer_pos):
                decision = SupervisorDecision(decision=DecisionKind.dispatch,
                    tasks=[AgentTask(agent="writing", budget=task_budget_for("writing"), objective="汇总最终推导、证据边界与可执行实验建议，提交完整稿件供独立审阅",
                        hints={"closing_synthesis": True},
                        acceptance_criteria=["区分已核验定理、定义、模型假设和未决问题；不得将待验证建议写成已执行结果"])],
                    reason="预留收尾轮次，停止扩展研究需求并综合已有成果")
            elif final_review is not None and review_capacity:
                decision = SupervisorDecision(decision=DecisionKind.stop_with_report,
                                              reason=review_capacity)
            elif final_review is not None and state.rounds <= self.max_rounds:
                planned_review = next((task for task in decision.tasks if task.agent == "review"), None)
                decision = SupervisorDecision(
                    decision=DecisionKind.dispatch, tasks=[planned_review or final_review],
                    reason="新稿件已就绪，先独立审阅再继续研究或交付")
            elif final_review is None and (closing or decision.decision == DecisionKind.deliver):
                revision, reason = _review_before_delivery(
                    state, self.outcome.task_order, self.max_review_revisions, self.max_rounds,
                    self.runtime.run_budget)
                if revision:
                    decision = SupervisorDecision(decision=DecisionKind.dispatch, tasks=[revision],
                                                  reason="审阅未通过且仍有预算，先修订再复审")
                elif reason:
                    decision = SupervisorDecision(decision=DecisionKind.stop_with_report, reason=reason)
                elif closing:
                    decision = SupervisorDecision(decision=DecisionKind.deliver,
                        reason="完成收尾写作与审阅检查点；按真实证据和未决项评估交付")
        decision = self._route_paper(decision)
        self.outcome.decisions.append(decision)
        state.last_decision = {
            "round": state.rounds, "decision": decision.decision.value,
            "reason": decision.reason, "note": decision.note,
            "tasks": [t.task_id for t in decision.tasks],
        }
        self.runtime.emit("supervisor_decision", state.last_decision)

        if decision.decision == DecisionKind.dispatch:
            if not decision.tasks:
                self._finish(state, "主控决定派工但没有给出任务")
                return False
            for task in decision.tasks:
                if self.cancel.cancelled:
                    self._finish(state, self.cancel.reason or "用户停止", status="stopped")
                    self.runtime.emit("run_stopped", {"reason": state.stop_reason})
                    return False
                # An earlier task in this batch may have consumed the last call.
                network = self._network_state()
                if (task.agent == "evidence" and task.task_id not in state.results
                        and not metadata_repair(task.hints) and network is not None):
                    from src.agents.research_focus import revision_calls_left
                    limit = evidence_model_limit()
                    if not task.hints.get("reassess_revision"):
                        limit -= revision_calls_left(state.results.values(), limit)
                    if network.evidence_model_attempts >= limit:
                        self.runtime.emit("evidence_task_skipped", {
                            "task_id": task.task_id, "reason": "本次证据任务可用的模型调用额度已用尽",
                        })
                        continue
                resuming = task.task_id in state.results and state.results[task.task_id].pending_resume
                if resuming and (reason := self._review_window_stop(task, state.results[task.task_id])):
                    self._finish(state, reason, status=TaskStatus.partial.value)
                    return False
                key = assignment_key(state.brief, task.agent, task.objective)
                state.pending_retries.discard(key)   # 本次已放行, 不重复放行
                state.dispatched.add(key)
                need_key = str((task.hints or {}).get("need_assignment", ""))
                if need_key:
                    state.dispatched.add(need_key)
                # 补派/返工任务**并入**计划 (保持既有任务身份与依赖边不变)
                if task.task_id not in state.plan.edges:
                    self.supervisor.adopt(state.plan, task)
                state.open_needs = [need for need in state.open_needs
                    if need.assignment_key(state.brief.project_id, state.brief.problem_id) != need_key]
                self.outcome.status = TaskStatus.running.value
                self.save_state()
                result = self._execute_one(task, state.results)
                if _is_review_revision(task) and not resuming:
                    state.review_revisions += 1
                state.results[task.task_id] = result
                if task.agent == "argument" and not result.pending_resume:
                    review = result.payload.get("argument_review") or {
                        "signature": task.hints.get("argument_signature"), "decision": "unavailable",
                        "reason": result.failure_reason or "核心论证未完成，未取得独立复核回执。"}
                    self._refresh_contributions(review)
                state.objectives[task.task_id] = task.objective
                self.outcome.task_order.append(task.task_id)
                if task.agent == "review" and result.payload.get("semantic_reviewed"):
                    state.open_needs = _current_review_needs(state.open_needs, result)
                if not result.pending_resume:
                    state.open_needs.extend(result.followup_needs)
                state.plan = self.supervisor.replan(
                    state.plan, {task.task_id: result}, version=state.plan.version)
                self.outcome.plan = state.plan
                # Persist each completed task, not just the entire batch. A hard
                # exit during the next task must not replay already committed work.
                self.save_state()
                if self.cancel.cancelled:
                    self._finish(state, self.cancel.reason or "用户停止", status="stopped")
                    self.runtime.emit("run_stopped", {"reason": state.stop_reason})
                    return False
                if result.pending_resume:
                    if result.payload.get("deferred_kind") == "review_account":
                        self._finish(state, result.payload["recovery_required"], status=TaskStatus.partial.value)
                        return False
                    if reason := self._review_window_stop(task, result):
                        self._finish(state, reason, status=TaskStatus.partial.value)
                        return False
                    if self._recover_checkpoint_task(task, result, state) or self._recover_network_task(task,result,state):
                        return True
                    if self.cancel.cancelled:
                        self._finish(state,self.cancel.reason or '用户停止',status='stopped')
                        return False
                    reason = result.payload.get("deferred_reason") or "任务未完成，保留已有成果（可恢复）"
                    if task.agent == "review" and result.payload.get("checkpoint_repair_stalled"):
                        reason = _incomplete_review_reason(result.payload) + "。" + str(reason)
                    self._finish(state, str(reason) + '；可在同一会话继续未完成任务', status=TaskStatus.partial.value)
                    return False
                if task.agent == "review" and result.payload.get("recovery_required"):
                    if result.payload.get("recovery_blocked"):
                        self._finish(state, str(result.payload["recovery_required"]),
                                     status=TaskStatus.partial.value)
                        return False
                    # The next decision applies the existing two-attempt review
                    # limit; finishing here made that recovery path unreachable.
                    break
                if task.agent == "evidence":
                    self._recheck_evidence(task, result, state)
            if any(t.agent in {"reasoning", "modeling", "evidence", "validation"} for t in decision.tasks):
                try:
                    self._refresh_contributions()
                except Exception:
                    logger.exception("未能更新研究成果预览")
                    self.contribution_assessment = {}
            # 只有依据对象的版本变化，才允许重试失败任务。
            # 判据是**该任务实际依据的对象的版本**(它自己的输入引用与 read-set),
            # 而不是全局版本计数 —— 后者每轮都因为新登记对象而变化, 等于给所有
            # 失败任务无限重试许可。
            self._refresh_retry_allowance(state.brief, state.results, state.objectives,
                                          state.pending_retries)
            # 每轮结束都落盘: 进程被杀时最多丢掉"本轮正在执行的那一个动作",
            # 已交回的成果与派工历史不会重跑。
            self.save_state()
            if self.contribution_assessment:
                view = self.contribution_assessment
                review = view.get("argument_review") or {}
                self.runtime.emit("contribution_assessed", {
                    "ready": view["ready"], "result_count": len(view["results"]),
                    "gap_count": len(view["gaps"]), "decision": review.get("decision"),
                    "reason": review.get("reason")})
            if state.rounds >= self.max_rounds:
                # 达到轮次上限也要写入终态和交付评估。
                self._finish(state, f"达到轮次上限 {self.max_rounds}",
                             status=TaskStatus.partial.value)
                return False
            return True

        if decision.decision == DecisionKind.wait:
            self._finish(state, decision.reason or "任务在等待依赖")
            return False

        if decision.decision == DecisionKind.request_clarification:
            state.clarifications += 1
            self._finish(state, decision.reason, status="waiting_user")
            return False

        if decision.decision == DecisionKind.deliver:
            self._finish(state, decision.reason, status=TaskStatus.completed.value)
            return False

        # stop_with_report
        stop_reason = "；".join(part for part in (decision.reason, decision.note) if part)
        self._finish(state, stop_reason, status=TaskStatus.partial.value)
        return False

    def _recheck_evidence(self, parent: AgentTask, result: AgentResult,
                          state: TeamLoopState) -> None:
        """Recheck only evidence obligations, against the committed store, with no LLM."""
        targets = {str(p.payload.get("claim_id") or "") for p in result.proposed_changes
                   if p.kind == "evidence"}
        for claim_id in sorted(targets - {""}):
            if self.cancel.cancelled:
                break
            task = AgentTask(agent="reasoning", objective=f"证据入库后复核 {claim_id}",
                             project_id=self.project_id, problem_id=self.problem_id,
                             run_id=self.run_id, session_id=self.session_id,
                             source_set_ids=list(parent.source_set_ids),
                             source_policy=parent.source_policy,
                             hints={"claim_id": claim_id, "evidence_support_only": True})
            context = self._build_context(task, state.results)
            if not any(row.get("claim_id") == claim_id and row.get("kind") == "evidence_support"
                       and row.get("status") != "closed"
                       for row in context.objects.get("obligation") or []):
                continue
            self.supervisor.adopt(state.plan, task)
            checked = self._execute_one(task, state.results)
            state.results[task.task_id] = checked
            state.objectives[task.task_id] = task.objective
            self.outcome.task_order.append(task.task_id)
            state.plan = self.supervisor.replan(state.plan, {task.task_id: checked},
                                                version=state.plan.version)
            self.outcome.plan = state.plan

    def _finish(self, state: TeamLoopState, stop_reason: str,
                status: str = "") -> None:
        """收尾: 落定状态、未决报告与用量, 并发出 `run_finished`。"""
        self._elapsed_base = self._elapsed_seconds()
        self._clock_started = None
        if status:
            self.outcome.status = status
        if not stop_reason:
            stop_reason = "主控循环结束"
        state.stop_reason = stop_reason
        state.finished = True
        self.outcome.stop_reason = stop_reason
        self.outcome.results = state.results
        self.outcome.open_needs = state.open_needs
        self.outcome.issues = self.supervisor.review_issues(state.plan, state.results)
        self.outcome.unresolved_report = unresolved_report(
            state.brief, state.plan, state.results)
        self.outcome.unresolved_report["stop_reason"] = stop_reason
        if self.outcome.status == TaskStatus.partial.value and stop_reason:
            unresolved = self.outcome.unresolved_report.setdefault("unresolved", [])
            if stop_reason not in unresolved:
                unresolved.append(stop_reason)
        # 用量必须含**主控自己**的模型调用: 它不属任何任务, 漏掉就会让
        # "这次运行有没有真的调模型"在用量里显示为 0 (审计判据之一)。
        self.outcome.usage = _sum_usage(state.results).merge(self._supervisor_usage)
        if self.outcome.status in (TaskStatus.completed.value, TaskStatus.partial.value):
            self._apply_delivery_assessment()
        else:
            # 其它终态 (等澄清/被停止) 没有产出可评估: 如实说明"未评估", 不编一个等级。
            self.outcome.delivery = {
                "level": "", "accepted": False,
                "blocking": [], "unresolved": [],
                "counts": {}, "notes": [f"运行在 {self.outcome.status} 结束, 未做交付评估"],
            }
        # 收尾状态也落盘: 续跑据此知道"这次运行已经结束", 不会重跑一遍。
        state.stop_reason = self.outcome.stop_reason
        self.outcome.unresolved_report["stop_reason"] = state.stop_reason
        self.save_state(status=self.outcome.status)
        self.runtime.emit("run_finished", {
            "run_id": self.run_id, "status": self.outcome.status,
            "stop_reason": state.stop_reason, "rounds": self.outcome.rounds,
            "usage": self.outcome.usage.to_dict(),
            "delivery": self.outcome.delivery,
        })

    def _apply_delivery_assessment(self) -> None:
        """用交付门槛复核"主控说可以交付"这件事 (失败即降级, 并给出理由)。"""
        from src.research.delivery import apply_review_gate, assess_delivery, delivery_stop_reason
        from src.research.snapshot import manuscript_markdown
        from src.research.questions import research_questions_from_brief

        store = self.task_store.store
        try:
            assessment = assess_delivery(
                store, project_id=self.project_id, problem_id=self.problem_id,
                run_id=self.run_id, manuscript_md=manuscript_markdown(store, problem_id=self.problem_id, run_id=self.run_id),
                research_questions=(research_questions_from_brief(self.outcome.brief.to_dict()) or None
                                    if hasattr(self.outcome.brief, "to_dict") else None),
                compile_status="deferred",
                on_skip=lambda payload: self.runtime.emit(
                    "snapshot_export_incomplete", payload))
        except Exception as e:  # noqa: BLE001 - 门槛本身出错不得伪装成"通过"
            self.outcome.delivery = {
                "level": "研究备忘录", "accepted": False,
                "blocking": [f"交付门槛评估失败: {type(e).__name__}: {e}"],
                "unresolved": [], "counts": {},
            }
            self.outcome.status = TaskStatus.partial.value
            self.outcome.stop_reason = (self.outcome.stop_reason +
                                        " | 交付门槛评估失败, 已降级为部分交付")
            self.runtime.emit("delivery_gate_failed",
                              {"reason": str(e), "recoverable": True})
            return
        self.outcome.delivery = assessment.to_dict()
        if self.outcome.brief and any(
                item in {"full_paper", "theoretical_conclusion", "problem_report",
                         "source_list", "review_report"}
                for item in self.outcome.brief.deliverables):
            review_index = next((index for index in range(len(self.outcome.task_order) - 1, -1, -1)
                                 if (self.loop.results.get(self.outcome.task_order[index])
                                     and self.loop.results[self.outcome.task_order[index]].agent == "review")), -1)
            reviewed = (self.loop.results[self.outcome.task_order[review_index]]
                        if review_index >= 0 else None)
            latest_attempt = dict(reviewed.payload or {}) if reviewed else {}
            if not latest_attempt.get("semantic_reviewed"):
                reviewed = next((self.loop.results[tid] for tid in reversed(self.outcome.task_order)
                                 if tid in self.loop.results and self.loop.results[tid].agent == "review"
                                 and self.loop.results[tid].payload.get("semantic_reviewed")), reviewed)
            judgement = dict(reviewed.payload or {}) if reviewed else {}
            review = {
                **judgement,
                "score": judgement.get("score"), "threshold": self.review_threshold,
                "decision": judgement.get("decision", "unreviewed"),
                "accepted": bool(judgement.get("accepted")),
                "recovery_required": str(latest_attempt.get("recovery_required") or judgement.get("recovery_required") or ""),
                "semantic_reviewed": bool(judgement.get("semantic_reviewed")),
                "reviewed_manuscript": judgement.get("reviewed_manuscript"),
                "issues": judgement.get("issues", []),
                "latest_attempt": latest_attempt,
                "latest_attempt_incomplete": bool(latest_attempt and not latest_attempt.get("semantic_reviewed")),
                "current": _review_matches_manuscript(self.loop.results, self.outcome.task_order,
                                                       self._latest_manuscript())}
            self.outcome.delivery = apply_review_gate(self.outcome.delivery, review)
            if (not review["current"] and not self.outcome.stop_reason.startswith("运行总预算已耗尽")
                    and not any(r.pending_resume for r in self.loop.results.values())):
                self.outcome.stop_reason = review["recovery_required"] or "研究已封存，最后一版稿件未复审"
        self.outcome.unresolved_report["delivery"] = dict(self.outcome.delivery)
        if not self.outcome.delivery["accepted"]:
            self.outcome.status = TaskStatus.partial.value
            self.outcome.stop_reason = delivery_stop_reason(self.outcome.stop_reason, self.outcome.delivery)
            self.outcome.unresolved_report.setdefault("unresolved", [])
            self.outcome.unresolved_report["unresolved"].extend(
                [*self.outcome.delivery["blocking"], *assessment.unresolved])
        self.runtime.emit("delivery_assessed", {**self.outcome.delivery, "phase": "before_export"})

    # ---- 主循环 (一次跑完) ----
    def run(self) -> TeamRunOutcome:
        """跑完一轮团队闭环 (= `prepare()` + 反复 `step()`)。"""
        self.prepare()
        while self.step():
            pass
        if not self.loop.finished:
            # 达到轮次上限: 与旧实现同一句话 (措辞参与界面与用例断言)
            self._finish(self.loop, f"达到轮次上限 {self.max_rounds}")
        return self.outcome

    # ---- 单任务执行 ----
    def _execute_one(self, task: AgentTask, results: dict[str, AgentResult],
                     ) -> AgentResult:
        # **把运行身份钉在任务上**: 计划任务与需求任务走的是同一个执行口, 但
        # `needs_to_tasks` 生成的补派任务没有 run_id —— 它提交的对象 `_scope.run_id`
        # 因此为空, 而按运行裁剪的视图 (交付摘要的登记对象、run 过滤的产物清单) 会
        # 把它们算成"不是这次运行产出的"。
        # 身份只在这一个执行口回填, 角色自己不需要 (也不应该) 关心运行身份。
        if not task.run_id:
            task.run_id = self.run_id
        if self.session_id:
            task.session_id = self.session_id
        if not task.project_id:
            task.project_id = self.project_id
        if not task.problem_id:
            task.problem_id = self.problem_id
        if not task.source_set_ids:
            task.source_set_ids = list(self.source_set_ids)
        if not task.source_policy:
            task.source_policy = self.source_policy
        if task.agent == "review":
            task.hints["review_threshold"] = self.review_threshold
        if task.agent == "evidence":
            from src.agents.research_focus import EVIDENCE_TASK_LIMIT, revision_calls_left

            used_slots = sum(r.agent == "evidence" and tid != task.task_id and not r.payload.get("reassess_revision")
                             for tid, r in results.items())
            task.hints["evidence_slots_remaining"] = max(1, EVIDENCE_TASK_LIMIT - used_slots)
            previous = [r for tid, r in results.items() if tid != task.task_id]
            task.hints["evidence_calls_reserved"] = revision_calls_left(previous, evidence_model_limit())
        if "max_wall_seconds" not in task.budget.model_fields_set:
            task.budget.max_wall_seconds = task_budget_for(task.agent).max_wall_seconds
        if task.agent == "review":
            task.hints["review_task_window_seconds"] = min(
                task.budget.max_wall_seconds, task.budget.max_seconds or task.budget.max_wall_seconds)
            previous = results.get(task.task_id)
            if previous:
                measured = previous.payload.get("last_measured_review") or previous.payload
                coverage = measured.get("review_coverage") or {}
                if coverage.get("page_timing"):
                    task.hints["review_page_timing"] = {
                        "signature": coverage.get("signature"), "page_timing": coverage["page_timing"]}
        run_budget = getattr(getattr(self, "runtime", None), "run_budget", None)
        if run_budget and run_budget.total.max_seconds:
            remaining_seconds = run_budget.total.max_seconds - self._elapsed_seconds()
            if remaining_seconds <= 0:
                return AgentResult(task_id=task.task_id, agent=task.agent, outcome=TaskOutcome.blocked,
                                   failure_reason="运行总墙钟预算已耗尽", payload={"budget_exhausted": True})
            task.budget.max_wall_seconds = min(task.budget.max_wall_seconds, remaining_seconds)
        context = self._build_context(task, results)
        network = self._network_state()
        if task.agent == "evidence" and network is not None:
            network.evidence_model_attempts = max(
                network.evidence_model_attempts,
                sum(int(r.payload.get("model_calls",
                                      r.payload.get("model_attempts", r.usage.llm_calls)))
                    for r in results.values() if r.agent == "evidence"))
        try:
            self.task_store.create(task, plan_id=self.outcome.plan.plan_id
                                   if self.outcome.plan else "")
        except Exception as e:  # noqa: BLE001 - 登记失败不阻断执行, 但要可见
            self.runtime.emit("task_persist_failed",
                              {"task_id": task.task_id, "reason": str(e)})
        run = new_agent_run(task, attempt=self.task_store.next_attempt(task.task_id))
        result = self.executor.execute(task, context)
        previous = results.get(task.task_id)
        if previous is not None and previous.pending_resume:
            measured = previous.payload.get("last_measured_review") or previous.payload
            if (task.agent == "review" and not result.payload.get("reviewed_manuscript")
                    and (measured.get("review_coverage") or {}).get("status") == "incomplete"):
                from src.publication.manuscript_state import manuscript_identity
                manuscript = (context.objects.get("manuscript") or [{}])[-1]
                if measured.get("reviewed_manuscript") == manuscript_identity(manuscript):
                    result.payload["last_measured_review"] = {
                        key: measured[key] for key in ("reviewed_manuscript", "review_coverage",
                            "semantic_reviewed", "issues", "partial_finding_ids") if key in measured}
            # Same task, new attempt: keep spent usage without re-committing old changes.
            result.payload["model_calls"] = sum(int(r.payload.get(
                "model_calls", r.payload.get("model_attempts", r.usage.llm_calls)))
                for r in (previous, result))
            result.payload["model_attempts"] = (int(previous.payload.get("model_attempts", previous.usage.llm_calls))
                                               + int(result.payload.get("model_attempts", result.usage.llm_calls)))
            result.usage = previous.usage.merge(result.usage)
        result.agent_run_id = result.agent_run_id or run.agent_run_id
        # 角色读到的是上下文对象快照；用存储修订号形成 read-set，不能用
        # claim.version（科学陈述版本）替代。后者可能在状态更新时保持不变。
        result.input_versions.update(context_read_versions(context))
        self._persist_result(task, result)
        return result

    def _persist_result(self, task: AgentTask, result: AgentResult) -> None:
        """通过唯一提交口落盘任务成果。"""
        service = self._commit_service()
        rejects = [dict(item) for item in (result.rejected_changes or [])]
        watched = dict(result.input_versions or {})
        try:
            outcome = service.commit(
                task, result,
                current_versions=self._current_versions(),
                reject_reasons=rejects,
                events=[("task_finished", {
                    "task_id": task.task_id, "agent": task.agent,
                    "objective": task.objective, "outcome": result.outcome.value,
                    "summary": result.summary})])
        except Exception as e:  # noqa: BLE001 - 提交失败必须可见, 不能静默丢成果
            if task.agent in {"modeling", "validation"}:
                result.payload["registered_science_artifact"] = False
                result.unresolved.append(f"研究对象提交失败：{type(e).__name__}: {e}")
            self.runtime.emit("commit_failed",
                              {"task_id": task.task_id, "agent": task.agent,
                               "reason": f"{type(e).__name__}: {e}"})
            return

        science_kind = {"modeling": "model", "validation": "validation_plan"}.get(task.agent)
        if science_kind:
            rows = self.task_store.store.list_latest(science_kind, run_id=self.run_id)
            registered = any(row.get("_task_id") == task.task_id for row in rows)
            result.payload["registered_science_artifact"] = registered
            if not registered:
                result.unresolved.extend(str(item["reason"])[:500] for item in outcome.rejected
                                         if item.get("kind") == science_kind and item.get("reason"))
                result.unresolved.append(f"本任务未登记 {science_kind}，后续写作须保留此缺口")
        if outcome.stale:
            # 依据的输入在派工之后换代了: 拒绝合入并交给主控决定重做 (不是静默丢弃)
            self.runtime.emit("input_version_conflict", {
                "task_id": task.task_id, "agent": task.agent,
                "stale": {k: list(v) for k, v in outcome.stale.items()},
                "watched": watched,
            })
        if outcome.idempotent:
            self.runtime.emit("commit_replayed", {
                "task_id": task.task_id, "agent": task.agent,
                "agent_run_id": result.agent_run_id,
                "note": "同一 attempt 已提交过, 本次不重复写入"})
        for item in outcome.rejected:
            self.runtime.emit("candidate_rejected", {
                "task_id": task.task_id, "agent": task.agent, **item})
        for proposal in result.proposed_changes:
            object_id = proposal.object_id or ""
            self.runtime.emit("change_proposed", {
                "task_id": task.task_id, "agent": task.agent,
                "proposal_id": proposal.proposal_id, "kind": proposal.kind,
                "object_id": object_id,
                "expected_revision": proposal.expected_revision,
                "registered_version": outcome.versions.get(object_id) if object_id else None,
                "committed": bool(outcome.committed),
            })
        for claim_id, state in outcome.claims.items():
            self.runtime.emit("claim_state_reconciled", {
                "claim_id": claim_id, **state, "source": "commit_service"})
        if outcome.task_saved:
            try:
                from src.research.progress import write_run_progress

                written_files = []
                root = write_run_progress(
                    self.task_store.store, project_id=self.project_id,
                    problem_id=self.problem_id, run_id=self.run_id,
                    task=task, result=result, written_files=written_files)
                self.runtime.emit("progress_saved", {
                    "task_id": task.task_id, "agent": task.agent,
                    "path": str(root), "files": written_files})
            except Exception as e:  # noqa: BLE001 - a view failure must not roll back committed science
                self.runtime.emit("progress_export_failed", {
                    "task_id": task.task_id, "reason": f"{type(e).__name__}: {e}"})

    def _commit_service(self):
        """懒建唯一提交口 (与投影共用同一个研究存储, 不新造第二个库)。"""
        if getattr(self, "_commit", None) is None:
            from src.research.commit import ResearchCommitService

            self._commit = ResearchCommitService(
                self.task_store.store, project_id=self.project_id,
                problem_id=self.problem_id, run_id=self.run_id,
                task_store=self.task_store)
        return self._commit

    def _build_context(self, task: AgentTask,
                       results: dict[str, AgentResult]) -> ContextPack:
        pack = ContextPack(task_id=task.task_id, agent=task.agent,
                           request=self.request, attachments=self.attachments)
        builder = self._context_builder or self._default_context_builder()
        if builder is not None:
            try:
                built = builder(task, results)
            except Exception as e:  # noqa: BLE001 - 组装失败如实记录并继续
                built = None
                pack.notes.append(f"上下文组装失败: {e}")
            if built is not None:
                built.task_id = task.task_id
                built.agent = task.agent
                pack = built
        pack.upstream = pack.upstream or [
            {"task_id": tid, "agent": r.agent, "outcome": r.outcome.value,
             "summary": r.summary, "issues": [i.to_dict() for i in r.issues]}
            for tid, r in list(results.items())[-6:]
        ]
        if self.outcome.brief is not None:
            brief_row = self.outcome.brief.to_dict()
            brief_row.setdefault("id", self.outcome.brief.brief_id)
            pack.objects.setdefault("brief", [brief_row])
        pack.notes.append(f"资料策略 {self.source_policy}")
        if task.agent == "argument":
            material = self._refresh_contributions()
            if task.hints.get("argument_signature") == self.contribution_assessment["signature"]:
                pack.objects["argument_material"] = [material]
        return pack

    def _default_context_builder(self):
        """缺省注入投影层: 让下游角色看到上游登记的证据/结论/稿件。

        没有它, 后续角色只能看到请求与资料源摘要, 会如实报"缺输入" —— 那样团队
        永远走不到写作与审阅。**对象范围由 projection 快照决定, 不由角色自己扩大。**
        """
        if self.projection is None:
            return None
        if self._cached_default_builder is not None:
            return self._cached_default_builder
        source_sets = self._source_set_rows
        def projected(kind):
            from src.research.projection import TeamProjection
            if kind in {"evidence", "claim", "verification", "obligation"} and isinstance(self.projection, TeamProjection):
                # Rank within the run before clipping: later claim assessments
                # and a cited source can both arrive after the first 40 hits.
                return object_rows(self.projection.store, kind, limit=None, run_id=self.run_id)
            return (self.projection.rows(kind) if hasattr(self.projection, "rows")
                    else object_rows(self.projection.store, kind,
                                     limit=None if kind == "review_issue" else 40, run_id=self.run_id))
        def source_rows(kind, task=None):
            rows = projected(kind)
            from src.agents.review_state import latest_review_issues
            limit = len(rows) if kind in {"claim", "verification", "obligation"} else 40
            if kind == 'review_issue':
                rows = latest_review_issues(rows)
                limit = len(rows)
            if kind == "manuscript":
                # Review/patch the actual current text and tables, never a truncated copy.
                return rows[-1:]
            if kind == "evidence":
                if task and task.agent == "evidence" and task.hints.get("assess_registered"):
                    # The local reader ranks all run-scoped passages against its target,
                    # then bounds the selected inputs before invoking the model.
                    return slim_object_rows(rows, limit=len(rows), text_limit=6000)
                manuscripts = projected('manuscript')
                cited = {ref.get("id") for manuscript in manuscripts[-1:]
                         for section in manuscript.get("sections", []) for block in section.get("blocks", [])
                         for ref, ref_kind in zip(block.get("refs", []), block.get("ref_kinds", []))
                         if ref_kind == "source"}
                # A missing citation is, by definition, not in the cited set.
                # Preserve sources named by the current review before trimming.
                issues = latest_review_issues(projected('review_issue'))
                if issues and manuscripts and task is not None and task.agent == "review":
                    from src.publication.manuscript_state import manuscript_identity
                    identity = manuscript_identity(manuscripts[-1])
                    # A page's new findings must not reorder its own input sources on restart.
                    # Findings predating that page still guide source selection.
                    issues = [(issue.get("history_before_partial") or {})
                              if issue.get("review_scope") == "partial" and issue.get("_task_id") == task.task_id
                              and issue.get("reviewed_manuscript") == identity else issue for issue in issues]
                cited.update(ref.get('id') for issue in issues
                             for ref in issue.get('affected_refs') or [] if isinstance(ref,dict))
                cited.update(gap.get('source_id') for manuscript in manuscripts[-1:]
                             for gap in manuscript.get('gaps') or [] if gap.get('kind')=='ineligible_reference')
                versions = {c["id"]: c.get("version", 1) for c in projected("claim") if c.get("id")}
                if task and (task.hints.get("evidence_support_only") or task.hints.get("applied_obligations")):
                    # Deterministic verification must see every current judgement
                    # on this claim, even past the general context's 64-row cut.
                    cid = task.hints.get("claim_id")
                    bound = [row for row in rows if row.get("claim_id") == cid
                             and row.get("claim_version", 1) == versions.get(cid)]
                    return slim_object_rows(bound, limit=len(bound), text_limit=6000)
                if task is not None and task.agent == "review" and manuscripts and any(
                    block.get("refs") for section in manuscripts[-1].get("sections") or []
                    for block in section.get("blocks") or []
                ):
                    from src.publication.review_batches import review_evidence_rows
                    # Some archived blocks name their input IDs without parallel ref_kinds.
                    cited.update(ref["id"] for section in manuscripts[-1]["sections"]
                                 for block in section.get("blocks") or [] for ref in block.get("refs") or []
                                 if isinstance(ref, dict) and ref.get("id"))
                    science = (row for kind in ("claim", "model", "obligation", "verification")
                               for row in projected(kind))
                    rows = review_evidence_rows(rows, versions, cited, science)
                    return slim_object_rows(rows, limit=len(rows), text_limit=6000)
                def priority(row):
                    cited_here = (row.get("source_id") or row.get("id")) in cited
                    assessed = bool(row.get("claim_id") and row.get("claim_version", 1) == versions.get(row["claim_id"]))
                    return (not cited_here, not assessed)
                rows = sorted(rows, key=priority)
                limit = max(64, sum((r.get("source_id") or r.get("id")) in cited for r in rows))
                if task is not None and task.agent == "writing":
                    # Never cut a current reading off from the document whose
                    # version the frozen bibliography will resolve.
                    limit = max(limit, sum(priority(row) != (True, True) for row in rows))
                    documents = {row["source_id"] for row in rows[:limit] if row.get("source_id")}
                    rows = rows[:limit] + [row for row in rows[limit:] if row.get("id") in documents]
                    limit = len(rows)
            return slim_object_rows(rows, limit=limit,
                text_limit=6000 if kind in {"manuscript", "model", "claim", "evidence"} else 600)
        self._cached_default_builder = make_context_builder(
            brief_getter=lambda: self.outcome.brief,
            object_source=source_rows,
            evidence_source=lambda task: source_rows("evidence", task),
            source_sets=source_sets,
            request=self.request,
            attachments=self.attachments,
        )
        return self._cached_default_builder

    def _enqueue_unverified_formal_claims(self):
        """Schedule a bounded check of a registered claim, including after resume."""
        from src.research.classification import is_applied_assertion
        store = getattr(getattr(self, "task_store", None), "store", None)
        if store is None or not callable(getattr(store, "list_latest", None)):
            return
        records = object_rows(store, "verification", run_id=self.run_id)
        attempted = {(str((row.get("hints") or {}).get("claim_id") or ""),
                      int((row.get("hints") or {}).get("claim_version") or 1))
                     for row in self.loop.plan.tasks
                     if row.get("task_id") in self.loop.results
                     and (row.get("hints") or {}).get("verification_only")}
        claims = object_rows(store, "claim", run_id=self.run_id, limit=None)
        versions = {row["id"]: row.get("version", 1) for row in claims}
        from src.research.snapshot import stale_validation_targets
        obsolete = stale_validation_targets(object_rows(store, "validation_plan", run_id=self.run_id, limit=None), versions)
        self.loop.open_needs = [need for need in self.loop.open_needs if not need.hints.get("refresh_validation")]
        attempted_designs = {(hints.get("claim_id"), hints.get("claim_version")) for row in self.loop.plan.tasks
                             if (hints := row.get("hints") or {}).get("refresh_validation")}
        for cid in obsolete:
            version = versions[cid]
            if (cid, version) in attempted_designs:
                continue
            self.loop.open_needs.append(ResearchNeed(kind="empirical_support", owner="validation",
                statement=f"按命题 {cid} v{version} 的现有义务和预测重新评估旧验证方案",
                acceptance=["登记对应新版本的未执行方案；若当前已无待区分的预测或义务，说明原因"],
                hints={"refresh_validation": True, "planned_science": True, "claim_id": cid, "claim_version": version,
                       "trigger_id": f"validation-design:{cid}:v{version}"}))
        self.loop.open_needs = [need for need in self.loop.open_needs if not (
            (need.hints.get("assess_registered") or need.hints.get("evidence_followup") or need.hints.get("evidence_update"))
            and need.hints.get("claim_version") is not None
            and need.hints.get("claim_version") != versions.get(need.hints.get("claim_id")))]
        materials = object_rows(store, "evidence", run_id=self.run_id, limit=None)
        readable = any(row.get("excerpt") and (row.get("locator") or row.get("location")) for row in materials)
        judged = {(row.get("claim_id"), row.get("claim_version", 1)) for row in materials
                  if row.get("reviewer") in {"llm", "human"} and row.get("claim_id")}
        # Reconcile from committed records, including local follow-ups and
        # resumed runs. A newly supported or superseded target leaves the queue.
        from src.agents.research_focus import whole_claim_followup
        self.loop.open_needs = [n for n in self.loop.open_needs if not (
            n.hints.get("evidence_followup") and n.hints.get("target_scope") == "claim")]
        if not any(r.agent == "writing" for r in self.loop.results.values()):
            searched = {h.get("claim_id") for row in self.loop.plan.tasks
                        if (h := row.get("hints") or {}).get("evidence_followup")
                        and h.get("target_scope") == "claim" and row.get("task_id") in self.loop.results}
            for claim in claims:
                if claim["id"] not in searched and (gap := whole_claim_followup(claim, materials)):
                    self.loop.open_needs.append(gap)
        if not claims and readable and any(row.get("agent") in {"modeling", "reasoning"}
                                           and (row.get("hints") or {}).get("question_purpose") == "research"
                                           for row in self.loop.plan.tasks):
            if not any(need.hints.get("register_from_passages") for need in self.loop.open_needs):
                self.loop.open_needs.append(ResearchNeed(kind="derivation", owner="reasoning",
                    statement="依据首批已入库原文提出可逐项核对的候选命题",
                    why="先确定摘录所涉及的对象、可观测关系和适用条件，供后续检索与判读使用",
                    acceptance=["登记可证伪的单一观察或机制假设，仅主张原文覆盖的范围；无法提取时保留缺口"],
                    hints={"register_from_passages": True, "trigger_id": "register-from-passages"}))
        if claims:
            self.loop.open_needs = [need for need in self.loop.open_needs if not need.hints.get("register_from_passages")]
        for claim in claims:
            cid, version = claim["id"], int(claim.get("version") or 1)
            previous = any(key == cid and earlier < version for key, earlier in judged)
            if (not readable or (cid, version) in judged or claim.get("statement_role") == "definition"
                    or not (previous or is_applied_assertion(claim) or claim.get("evidence_requirements")
                            or claim.get("mechanism_links"))):
                continue
            need = next((item for item in self.loop.open_needs if item.hints.get("assess_registered")
                         and item.hints.get("claim_id") == cid and item.hints.get("claim_version") == version), None)
            if need is None:
                need = ResearchNeed(kind="empirical_support", owner="evidence",
                    statement=f"针对 {cid} v{version} 复核已登记来源摘录",
                    why="当前命题版本尚无语义判读，优先核读已有原文",
                    acceptance=["保存与当前版本对应的判读、定位和适用范围"],
                    hints={"assess_registered": True, "claim_id": cid, "claim_version": version,
                           "trigger_id": f"assess-registered:{cid}:v{version}"})
                self.loop.open_needs.append(need)
            if previous:
                need.hints["reassess_revision"] = True
            else:
                need.hints["awaiting_first_read"] = True
        for claim in claims:
            applied = is_applied_assertion(claim)
            if not applied and (not claim.get("formal_spec") or claim.get("statement_role") != "assertion"):
                continue
            cid, version = claim["id"], int(claim.get("version") or 1)
            done = (cid, version) in attempted or (not applied and any(
                record.get("claim_id") == cid and int(record.get("claim_version") or 1) == version
                and not record.get("stale") and record.get("usable") is not False
                and record.get("scope") == "target" for record in records))
            self.loop.open_needs = [need for need in self.loop.open_needs
                if not (need.hints.get("verification_only") and need.hints.get("claim_id") == cid)]
            if done:
                continue
            self.loop.open_needs.append(ResearchNeed(kind="derivation",
                statement=f"核验{'应用命题的范围、依据和设计' if applied else '已编码命题'} {cid} v{version}: {claim['statement'][:300]}",
                why="按命题版本执行已登记的核查，保留证书和未满足的条件",
                hints={"verification_only": True, "claim_id": cid, "claim_version": version,
                       "applied_obligations": applied,
                       "root_claim_id": cid, "trigger_id": f"reasoning-proof:{cid}:v{version}"},
                acceptance=["提交与当前版本对齐的真实核验证书、反例或能力限制"], blocking=True))

    def _latest_manuscript(self):
        projection = getattr(self, "projection", None)
        if projection is None:
            return None
        rows = (projection.rows("manuscript") if hasattr(projection, "rows")
                else object_rows(projection.store, "manuscript"))
        return rows[-1] if rows else None

    # ---- 恢复 ----
    def recovery_view(self) -> dict[str, Any]:
        """可恢复性视图: 已提交/运行中/待派 + **能否重建主控循环**。

        恢复的判据只有一条: 落盘的 `TeamLoopState` 能不能读回来。只报"库里有几条任务"
        是不够的 —— 任务落盘不等于恢复团队: 没有画像与计划,
        主控只能从零重新画像并重新派工, 于是"已提交的动作"会被再做一遍。
        """
        view = self.task_store.recoverable()
        payload = self._load_run_payload()
        restored = rebuild_loop_state(payload) if payload else None
        return {"summary": summarize_recovery(view), **view,
                "loop_state_restorable": restored is not None,
                "resumable": saved_run_resumable(payload, restored)}

    # ---- 持久化与恢复 ----
    def save_state(self, *, status: str = "") -> bool:
        """把主控循环状态落盘 (`KIND_TEAM_RUN`), 返回是否写入成功。

        存的是**可重建循环的最小充分集**: 画像、计划、已交回的成果、派工历史、
        重试许可、轮次与停止原因, 以及运行身份。不存正文 —— 正文在研究对象库与
        交付包里, 这里只有引用与摘要。
        """
        from src.research.store import KIND_SPEC, KIND_TEAM_RUN

        state = self.loop
        payload: dict[str, Any] = {
            "run_id": self.run_id,
            "session_id": self.session_id,
            "project_id": self.project_id,
            "problem_id": self.problem_id,
            "spec_version": self.task_store.store.latest_version(KIND_SPEC, self.problem_id),
            "request": self.request,
            "source_set_ids": list(self.source_set_ids),
            "source_policy": self.source_policy,
            "autonomous_retrieval": bool(self.autonomous_retrieval),
            "attachments": list(self.attachments),
            "attachment_text": self.attachment_text,
            "max_rounds": self.max_rounds,
            "max_review_revisions": self.max_review_revisions,
            "max_review_rounds": self.max_review_rounds,
            "review_threshold": self.review_threshold,
            "run_budget": self.runtime.run_budget.to_dict() if self.runtime.run_budget else None,
            "elapsed_seconds": round(self._elapsed_seconds(), 3),
            "contribution_recovery_rounds": self.contribution_recovery_rounds,
            "contribution_assessment": self.contribution_assessment,
            "supervisor_usage": self._supervisor_usage.to_dict(),
            "rounds": state.rounds,
            "review_revisions": state.review_revisions,
            "network_recoveries": state.network_recoveries,
            "watchdog_recoveries": state.watchdog_recoveries,
            "finished": state.finished,
            "stop_reason": state.stop_reason,
            "clarifications": state.clarifications,
            "status": status or self.outcome.status,
            "delivery": dict(self.outcome.delivery),
            "unresolved_report": dict(self.outcome.unresolved_report),
            "brief": state.brief.to_dict() if state.brief else None,
            "plan": state.plan.to_dict() if state.plan else None,
            "objectives": dict(state.objectives),
            "dispatched": sorted(state.dispatched),
            "pending_retries": sorted(state.pending_retries),
            "results": {tid: r.to_dict() for tid, r in state.results.items()},
            "open_needs": [n.to_dict() for n in state.open_needs],
            "task_order": list(self.outcome.task_order),
            "last_decision": state.last_decision,
            "saved_at": _now(),
        }
        try:
            self.task_store.store.put(KIND_TEAM_RUN, self.run_id, payload)
            return True
        except Exception as e:  # noqa: BLE001 - 落盘失败必须可见, 但不阻断运行
            self.runtime.emit("run_state_persist_failed",
                              {"run_id": self.run_id, "reason": str(e)})
            return False

    def _load_loop_state(self) -> TeamLoopState | None:
        """从磁盘重建主控循环状态; 读不回来时返回 `None` (不假装可恢复)。"""
        payload = self._load_run_payload()
        return rebuild_loop_state(payload) if payload else None

    def _load_run_payload(self) -> dict[str, Any]:
        """落盘的运行状态原文 (含收尾状态, 供恢复时如实还原)。"""
        from src.research.store import KIND_TEAM_RUN

        try:
            return dict(self.task_store.store.get(KIND_TEAM_RUN, self.run_id) or {})
        except Exception:  # noqa: BLE001
            return {}

    def submit_feedback(self, *, statement: str, owner: str,
                        target_ref: Any | None = None,
                        why: str = "", acceptance: list[str] | None = None,
                        kind: Any = None, max_rounds: int | None = None,
                        feedback_id: str = "",
                        hints: dict[str, Any] | None = None) -> dict[str, Any]:
        """把一条用户意见变成**需求**交回主控, 然后继续推进。

        为什么走需求而不是直接改对象: 子智能体之间不互相派工, 人类意见同样必须由
        主控转成任务 —— 否则"谁改了这条结论"就没有单一入口可查。需求进 `open_needs`
        后由 `SupervisorAgent.decide` 转成 `AgentTask`, 成果仍经**唯一提交口**落盘。

        为什么允许"重新开启已收尾的运行": 用户是在看到交付之后才提意见的, 此时运行
        已经 `finished`。这里把状态改回进行中(而不是新建一次运行), 因此**已提交的动作
        不会重跑** —— 画像、计划、派工历史都还在。`stop_reason` 清空并记事件, 让人
        能看到"这次继续是因为用户意见", 而不是把它当成一次新研究。
        """
        from src.agents.protocol import NeedKind, ResearchNeed

        if self.loop.brief is None:
            self.restore_state()
        self.prepare()
        if feedback_id:
            prior = any(
                str((task.get("hints") or {}).get("feedback_id", "")) == feedback_id
                for task in (self.loop.plan.tasks if self.loop.plan else [])
            ) or any(str(need.hints.get("feedback_id", "")) == feedback_id
                     for need in self.loop.open_needs)
            if prior:
                return {"ok": True, "duplicate": True, "feedback_id": feedback_id,
                        "rounds_used": 0, "rounds": self.loop.rounds,
                        "status": self.outcome.status,
                        "stop_reason": self.loop.stop_reason}
        need = ResearchNeed(
            kind=kind or NeedKind.clause,
            statement=statement,
            why=why or "用户对当前产出提出意见",
            acceptance=list(acceptance or ["修订结果可查, 或明确说明无法执行的原因"]),
            owner=owner,
            blocking=False,
            blocked_refs=[target_ref] if target_ref is not None else [],
            hints={**dict(hints or {}), "feedback": statement[:400],
                   "feedback_id": feedback_id or ""},
        )
        if not feedback_id:
            need.hints["feedback_id"] = need.need_id
        self.loop.open_needs.append(need)
        self.loop.finished = False
        self.loop.stop_reason = ""
        # 用户意见之后必须重新过交付门槛 (等级可能升也可能降), 因此状态回到进行中
        self.outcome.status = TaskStatus.running.value
        self.runtime.emit("user_feedback", {
            "need_id": need.need_id, "owner": owner, "statement": statement[:200],
            "target": (getattr(target_ref, "id", "") if target_ref is not None else "")})
        self.save_state(status=TaskStatus.running.value)
        limit = int(max_rounds if max_rounds is not None else self.max_rounds)
        # **用户意见必须有它自己的轮次额度**: 恢复出来的循环已经用过 `rounds` 轮,
        # 若沿用原上限, `step()` 会因为 `rounds >= max_rounds` 立刻收尾 —— 需求根本
        # 派不出去, 而返回结果看起来像"已处理"。因此把上限抬到"当前轮次 + 本次额度"。
        self.max_rounds = max(self.max_rounds, self.loop.rounds + limit)
        before = self.loop.rounds
        while self.step() and (self.loop.rounds - before) < limit:
            pass
        if not self.loop.finished:
            self._finish(self.loop, f"用户意见处理后达到轮次上限 {self.max_rounds}",
                         status=TaskStatus.partial.value)
        result = {"ok": True, "need_id": need.need_id, "owner": owner,
                "status": self.outcome.status,
                # `rounds` 是绝对轮次 (与恢复出来的循环一致); `rounds_used` 是本次意见
                # 实际用掉的额度 —— 两者含义不同, 混成一个会让"这次处理了几轮"说不清。
                "rounds": self.loop.rounds,
                "rounds_used": self.loop.rounds - before,
                "stop_reason": self.outcome.stop_reason,
                "delivery": dict(self.outcome.delivery),
                "applied": [{"need_id": need.need_id, "owner": owner}]}
        # 对结论/资料/方法的人工修订会使旧正文的对象版本失效。必须在主控完成
        # 本次修订**之后**再派写作，而不是直接把旧稿重新导出成“新版交付”。
        # 这仍走同一 TeamRun/唯一提交口，不引入第二条写作流水线。
        if owner != "writing" and self.task_store.store.list_latest("manuscript"):
            redraft = self.submit_feedback(
                statement=f"根据人工调整 {need.need_id} 的最新研究对象修订正文与引用版本",
                owner="writing", kind=NeedKind.manuscript_revision,
                why="研究对象经人工调整后，旧正文的对象引用可能失效",
                acceptance=["正文引用最新对象版本，且原论证链与局限仍可反查"],
                feedback_id=(feedback_id or need.need_id) + ":redraft",
                max_rounds=limit,
            )
            result["rounds_used"] += int(redraft.get("rounds_used", 0))
            result["rounds"] = self.loop.rounds
            result["status"] = self.outcome.status
            result["stop_reason"] = self.outcome.stop_reason
            result["delivery"] = dict(self.outcome.delivery)
            result["applied"].extend(redraft.get("applied", []))
            result["redraft"] = redraft.get("ok", False)
        return result

    def resume(self) -> TeamRunOutcome:
        """从落盘状态继续这次运行 (已提交的动作不重跑)。"""
        if not self.restore_state():
            self.runtime.emit("run_state_missing", {"run_id": self.run_id})
            return self.run()
        restored = self.loop
        self.reopen_deferred()
        payload = self._load_run_payload()
        self.runtime.emit("run_resumed", {
            "run_id": self.run_id, "rounds": restored.rounds,
            "tasks_done": len(restored.results),
            "dispatched": len(restored.dispatched),
            "finished": restored.finished})
        if restored.finished:
            self._finish(restored, restored.stop_reason or "该运行已收尾",
                         status=str(payload.get("status", "") or ""))
            return self.outcome
        while self.step():
            pass
        if not self.loop.finished:
            self._finish(self.loop, f"达到轮次上限 {self.max_rounds}",
                         status=TaskStatus.partial.value)
        return self.outcome

    def _recover_checkpoint_task(self, task, result, state) -> bool:
        """Continue saved publication work, bounded by progress and real run limits."""
        if result.payload.get("checkpoint_repair_stalled"):
            self.runtime.emit("checkpoint_failure_repeated", {"task_id": task.task_id,
                "failures": (result.payload.get("review_coverage") or {}).get("repeated_failures", {})})
            return False
        if (task.agent not in {"writing", "review"} or self.cancel.cancelled
                or state.rounds >= self.max_rounds or self._budget_exhausted()
                or result.payload.get("deferred_kind") == "budget"):
            return False
        progress = result.payload.get("checkpoint_progress") or result.payload.get("review_coverage") or {}
        signature = str(progress.get("signature") or "")
        try:
            completed, total = int(progress.get("completed", -1)), int(progress.get("total", 0))
        except (TypeError, ValueError):
            return False
        if not signature or completed < 0 or total < 1:
            return False
        row = next((row for row in state.plan.tasks if row.get("task_id") == task.task_id), None)
        if row is None:
            return False
        previous = (row.get("hints") or {}).get("checkpoint_resume") or {}
        attempts = int(previous.get("attempts", 0)) + 1
        high = int(previous.get("high_water", previous.get("completed", 0)))
        verified_hashes = set(previous.get("verified_page_hashes") or [])
        fresh_hashes = set((result.payload.get("review_coverage") or {}).get("newly_verified_page_hashes") or [])
        if task.agent == "review":
            # A draft that has fewer unchecked fields earns another bounded
            # attempt, but does not contribute to verified coverage or scores.
            seen_repairs = set(previous.get("seen_draft_hashes") or [])
            repairs = set((result.payload.get("review_coverage") or {}).get("advanced_draft_hashes") or [])
            advanced = completed > high or bool(fresh_hashes - verified_hashes) or bool(repairs - seen_repairs)
        else:
            advanced = previous.get("signature") != signature or completed > int(previous.get("completed", -1))
        stalled = 0 if advanced else int(previous.get("stalled", 0)) + 1
        if attempts > total + 2 or stalled >= 2:
            result.payload["checkpoint_resume_stalled"] = True
            result.payload["deferred_reason"] = "分段任务续跑未取得新进展，保留检查点与未完成原因，停止重复调用"
            self.runtime.emit("checkpoint_resume_stalled", {"task_id": task.task_id, "completed": completed,
                                                          "total": total, "high_water": max(high, completed),
                                                          "attempts": attempts})
            return False
        row["hints"] = {**(row.get("hints") or {}), "checkpoint_resume": {
            "signature": signature, "completed": completed, "high_water": max(high, completed),
            "attempts": attempts, "stalled": stalled,
            **({"verified_page_hashes": sorted(verified_hashes | fresh_hashes),
                "seen_draft_hashes": sorted(seen_repairs | repairs)} if task.agent == "review" else {})}}
        row["attempt"] = int(row.get("attempt", 1)) + 1
        state.pending_retries.add(assignment_key(state.brief, task.agent, task.objective))
        self.save_state()
        self.runtime.emit("checkpoint_task_retry_scheduled", {"task_id": task.task_id, "agent": task.agent,
            "completed": completed, "total": total, "attempt": row["attempt"]})
        return True

    def _recover_network_task(self, task, result, state) -> bool:
        """Reopen the same task once per interruption kind within the run budget."""
        kind = result.payload.get("deferred_kind")
        if (kind not in {"network", "watchdog_gap"} or result.payload.get("checkpoint_resume_stalled") or self.cancel.cancelled
                or state.rounds >= self.max_rounds):
            return False
        row = next((row for row in state.plan.tasks if row.get("task_id") == task.task_id), None)
        if row is None:
            return False
        if kind == "watchdog_gap":
            if state.watchdog_recoveries >= 1:
                return False
            state.watchdog_recoveries += 1
        elif not self._wait_for_network(task, state):
            return False
        row["attempt"] = int(row.get("attempt", 1)) + 1
        state.pending_retries.add(assignment_key(state.brief, task.agent, task.objective))
        self.save_state()
        event = "watchdog_task_retry_scheduled" if kind == "watchdog_gap" else "network_task_retry_scheduled"
        self.runtime.emit(event, {"task_id": task.task_id, "attempt": row["attempt"]})
        return True

    def _network_state(self):
        """本运行的网络/模型额度状态。

        轻量测试替身可以不带 `runtime` 或 `network_state` (例如只实现 `emit` 的
        SimpleNamespace, 或用 `__new__` 拼起来的 TeamRun): 此时视为额度尚未用尽,
        而不是让整轮崩溃。
        """
        return getattr(getattr(self, "runtime", None), "network_state", None)

    def _wait_for_network(self, task, state) -> bool:
        network = self.runtime.network_state
        wait = max(0., network.unavailable_until-time.monotonic())
        if state.network_recoveries >= 1 or wait > 61:
            return False
        state.network_recoveries += 1
        self.save_state()
        self.runtime.emit('network_cooldown_wait', {'task_id':task.task_id,'wait_seconds':round(wait),
            'attempt':state.network_recoveries,'action':'resume_original_task'})
        deadline=time.monotonic()+min(wait,60.)
        heartbeat=time.monotonic()+15
        while time.monotonic()<deadline:
            if self.cancel.cancelled:
                return False
            time.sleep(max(0.,min(1.,deadline-time.monotonic())))
            if time.monotonic()>=heartbeat:
                self.runtime.emit('task_heartbeat', {'task_id':task.task_id,'phase':'network_cooldown',
                    'remaining_seconds':round(max(0.,deadline-time.monotonic()))})
                heartbeat=time.monotonic()+15
        if self.cancel.cancelled:
            return False
        network.failures=0
        network.unavailable_until=0
        return True

    def reopen_deferred(self) -> bool:
        """Explicit resume re-enables original task identities, never successful tasks."""
        pending = {tid for tid, result in self.loop.results.items() if result.pending_resume}
        if not pending or not self.loop.can_resume(self.max_rounds) or self._budget_exhausted():
            return False
        found = []
        for row in self.loop.plan.tasks:
            if row.get("task_id") not in pending:
                continue
            payload = self.loop.results[row["task_id"]].payload
            if row.get("agent") == "review" and (payload.get("checkpoint_repair_stalled") or payload.get("checkpoint_resume_stalled")):
                hints = row.setdefault("hints", {})
                hints["review_retry_epoch"] = int(hints.get("review_retry_epoch") or 0) + 1
                hints.pop("checkpoint_resume", None)
            key = assignment_key(self.loop.brief, row["agent"], row["objective"])
            if key not in self.loop.pending_retries:
                self.loop.pending_retries.add(key)
                row["attempt"] = int(row.get("attempt", 1)) + 1
            found.append(row["task_id"])
        if not found:
            return False
        if self.outcome.status == "stopped":
            # This method is called only on explicit resume, never on a stop request.
            self.cancel.cancelled = False
            self.cancel.reason = ""
            self.cancel.requested_at = ""
        transient_needs = {need.need_id for tid in pending
                           for need in self.loop.results[tid].followup_needs}
        self.loop.open_needs = [need for need in self.loop.open_needs if need.need_id not in transient_needs]
        self.loop.finished = False
        self.loop.stop_reason = ""
        self.outcome.stop_reason = ""
        self.outcome.status = TaskStatus.running.value
        self.runtime.emit("tasks_pending_resume", {"task_ids": found, "action": "retry_original_tasks"})
        self.save_state(status=TaskStatus.running.value)
        return True

    def restore_state(self) -> bool:
        """只恢复已落盘团队状态，不在此方法里执行任何任务。

        HTTP 会话续跑和人工反馈共用此入口；调用者再决定是展示终态、
        等待澄清，还是继续逐轮派工。不能用 `resume()` 来做这一步，因为它会
        立即把所有剩余轮次跑完，丢失 SSE 的逐轮事件。
        """
        payload = self._load_run_payload()
        restored = rebuild_loop_state(payload) if payload else None
        if restored is None:
            return False
        self.loop = restored
        # 只有落盘里有轮次上限时才覆盖: 没有该字段的旧检查点沿用当前实例的设置。
        if payload.get("max_rounds") is not None:
            self.max_rounds = int(payload["max_rounds"])
        self._elapsed_base = max(0., float(payload.get("elapsed_seconds") or 0.))
        self._clock_started = None
        if isinstance(payload.get("run_budget"), dict):
            self.runtime.run_budget = RunBudget.model_validate(payload["run_budget"])
        elif "run_budget" in payload and payload["run_budget"] is None:
            # Explicitly unbounded older runs keep the budget recorded at launch.
            self.runtime.run_budget = None
        if isinstance(payload.get("supervisor_usage"), dict):
            self._supervisor_usage = UsageRecord.model_validate(payload["supervisor_usage"])
        self.max_review_revisions = int(payload.get(
            "max_review_revisions", self.max_review_revisions))
        self.review_threshold = int(payload.get("review_threshold", self.review_threshold))
        self.outcome.brief = restored.brief
        self.outcome.plan = restored.plan
        self.outcome.results = restored.results
        self.outcome.open_needs = restored.open_needs
        self.outcome.task_order = [str(task_id) for task_id in
                                   (payload.get("task_order") or restored.results)
                                   if str(task_id) in restored.results]
        self.outcome.rounds = restored.rounds
        self.outcome.status = str(payload.get("status", "") or "")
        self.outcome.stop_reason = restored.stop_reason
        self.outcome.delivery = dict(payload.get("delivery") or {})
        self.contribution_assessment = dict(payload.get("contribution_assessment") or {})
        if payload.get("contribution_recovery_rounds") is not None:
            self.contribution_recovery_rounds = int(payload["contribution_recovery_rounds"])
        self.outcome.unresolved_report = dict(payload.get("unresolved_report") or {})
        if not restored.finished and self.outcome.status in {"queued", "running"}:
            self.outcome.status = "interrupted"
            restored.stop_reason = self.outcome.stop_reason = "上次运行未正常收尾；已恢复逐任务检查点，可继续或导出部分成果"
            for row in restored.plan.tasks:
                if row.get("task_id") not in restored.results:
                    restored.pending_retries.add(assignment_key(restored.brief, row["agent"], row["objective"]))
            self.save_state(status="interrupted")
            self.runtime.emit("run_interrupted", {"run_id": self.run_id, "reason": restored.stop_reason})
        return True

    def _current_versions(self) -> dict[str, int]:
        """当前研究对象版本索引 (用于判断"依据是否变了")。

        投影层不可用时返回空字典 —— 那就没有版本变化可言, 不因此假装有变化。
        """
        if self.projection is None or not hasattr(self.projection, "latest_versions"):
            return {}
        try:
            return dict(self.projection.latest_versions())
        except Exception:  # noqa: BLE001 - 版本索引不可读时按"无变化"处理
            return {}

    def _refresh_retry_allowance(self, brief: ResearchBrief,
                                 results: dict[str, AgentResult],
                                 objectives: dict[str, str],
                                 pending_retries: set[str]) -> None:
        """只对"依据的对象真的换代了"的失败任务放行重试。

        依据集合 = 任务的输入引用 + 它读到的对象版本 (read-set) + 它声明受阻的对象。
        这三者任一对象的当前版本**高于**当时依据的版本, 才说明出现了新条件。
        """
        current = self._current_versions()
        if not current:
            return
        fingerprints: dict[str, str] = getattr(self, "_retry_fingerprints", {})
        for task_id, result in results.items():
            if result.outcome not in (TaskOutcome.failed, TaskOutcome.blocked):
                continue
            objective = objectives.get(task_id, "")
            if not objective:
                continue
            watched = dict(result.input_versions or {})
            for need in result.followup_needs:
                for ref in need.blocked_refs:
                    watched.setdefault(ref.id, ref.version)
            fingerprint = "|".join(f"{k}@{v}" for k, v in sorted(watched.items()))
            before = fingerprints.get(task_id)
            fingerprints[task_id] = fingerprint
            if before is None:
                continue                      # 首次记录: 不视为"依据变了"
            if before == fingerprint:
                continue
            key = assignment_key(brief, result.agent, objective)
            if any(current.get(obj_id, 0) > int(version)
                   for obj_id, version in watched.items()):
                pending_retries.add(key)
        self._retry_fingerprints = fingerprints


def run_team(request: str, *, project_id: str, problem_id: str = "",
             run_id: str = "", **kwargs: Any) -> TeamRunOutcome:
    """便捷入口: 建一次团队运行并跑完。"""
    with TeamRun(project_id=project_id, problem_id=problem_id, run_id=run_id,
                 request=request, **kwargs) as team:
        return team.run()


def rebuild_loop_state(payload: dict[str, Any]) -> TeamLoopState | None:
    """落盘载荷 → `TeamLoopState` (读不回来时返回 `None`, 不半真半假地恢复)。

    字段缺失/类型不对一律按"不可恢复"处理: 一个只恢复了一半的循环比拒绝恢复更危险
    —— 它会用空的派工历史重跑已经做过的事。
    """
    try:
        state = TeamLoopState()
        brief_row = payload.get("brief")
        plan_row = payload.get("plan")
        state.brief = ResearchBrief.model_validate(brief_row) if brief_row else None
        state.plan = TeamPlan.model_validate(plan_row) if plan_row else None
        state.results = {str(tid): AgentResult.model_validate(row)
                         for tid, row in (payload.get("results") or {}).items()}
        state.objectives = {str(k): str(v)
                            for k, v in (payload.get("objectives") or {}).items()}
        state.dispatched = {str(v) for v in (payload.get("dispatched") or [])}
        state.pending_retries = {str(v) for v in (payload.get("pending_retries") or [])}
        state.open_needs = [ResearchNeed.model_validate(row)
                            for row in (payload.get("open_needs") or [])]
        state.rounds = int(payload.get("rounds", 0) or 0)
        state.last_decision = dict(payload.get("last_decision") or {})
        state.network_recoveries = max(0,int(payload.get('network_recoveries',0) or 0))
        state.watchdog_recoveries = max(0, int(payload.get("watchdog_recoveries", 0) or 0))
        state.review_revisions = max(
            int(payload.get("review_revisions", 0) or 0),
            _review_revisions_from_history(state.plan, state.results),
        )
        state.clarifications = int(payload.get("clarifications", 0) or 0)
        state.finished = bool(payload.get("finished", False))
        state.stop_reason = str(payload.get("stop_reason", "") or "")
        return state
    except Exception:  # noqa: BLE001 - 载荷不完整就按不可恢复处理
        return None


def saved_run_resumable(payload: dict, loop: TeamLoopState | None = None) -> bool:
    loop = loop or rebuild_loop_state(payload)
    try:
        if not loop or not loop.can_resume(int(payload.get("max_rounds", 24)), payload.get("status", "")):
            return False
        if payload.get("run_budget") is None:
            return True
        budget = RunBudget.model_validate(payload["run_budget"])
        limit = budget.total.max_seconds
        return not budget.exhausted_reasons() and (
            not limit or float(payload.get("elapsed_seconds") or 0) < limit)
    except (TypeError, ValueError):
        return False


def make_context_builder(*, brief_getter: Callable[[], ResearchBrief | None],
                         object_source: Callable[[str], list[dict[str, Any]]],
                         evidence_source: Callable[[AgentTask], list[dict[str, Any]]] | None = None,
                         source_sets: list[dict[str, Any]] | None = None,
                         gaps: list[dict[str, Any]] | None = None,
                         attachments: list[dict[str, Any]] | None = None,
                         request: str = "") -> Callable[[AgentTask,
                                                         dict[str, AgentResult]],
                                                        ContextPack]:
    """构造"按任务裁剪的角色视图"组装器。

    只放**引用与摘要**: 每条对象的 `text/abstract/excerpt` 截断到展示长度, 正文留在
    存储与产物里。这样图状态与提示词都不会出现"复制一份可写状态"。
    """
    def _builder(task: AgentTask, results: dict[str, AgentResult]) -> ContextPack:
        brief = brief_getter()
        pack = ContextPack(task_id=task.task_id, agent=task.agent, request=request,
                           attachments=list(attachments or []),
                           sources=list(source_sets or []),
                           gaps=list(gaps or []))
        for kind in ("claim", "obligation", "model", "evidence", "verification",
                     "validation_plan", "manuscript", "figure", "gap", "dataset",
                     "case", "revision_task", "review_issue"):
            rows = evidence_source(task) if kind == "evidence" and evidence_source else object_source(kind)
            if rows:
                pack.objects[kind] = rows
        if brief is not None:
            row = brief.to_dict()
            row.setdefault("id", brief.brief_id)
            pack.objects["brief"] = [row]
        pack.upstream = [
            {"task_id": tid, "agent": r.agent, "outcome": r.outcome.value,
             "summary": r.summary, "issues": [i.to_dict() for i in r.issues]}
            for tid, r in list(results.items())[-8:]
        ]
        return pack
    return _builder


#: 进入角色上下文的字段白名单 (其余字段按摘要裁剪, 避免大文本进提示词)。
_CONTEXT_TEXT_KEYS = ("text", "abstract", "excerpt", "quote", "search_text", "body")


def context_read_versions(context: ContextPack) -> dict[str, int]:
    """记录角色上下文实际包含的对象存储修订，用于提交时的过期检查。"""
    read: dict[str, int] = {}
    for rows in context.objects.values():
        for row in rows:
            object_id = str(row.get("id") or "")
            revision = row.get("_storage_revision")
            if object_id and isinstance(revision, int) and revision > 0:
                read[object_id] = revision
    return read


def slim_object_rows(rows: list[dict[str, Any]], *, text_limit: int = 600,
                     limit: int = 40) -> list[dict[str, Any]]:
    """把存储行裁剪为角色视图 (长文本截断, 数量上限)。"""
    out: list[dict[str, Any]] = []
    for row in rows[:limit]:
        slim: dict[str, Any] = {}
        for key, value in row.items():
            if key in _CONTEXT_TEXT_KEYS and isinstance(value, str):
                slim[key] = value[:text_limit]
            elif key == "sections" and isinstance(value, list):
                slim[key] = _slim_sections(value, text_limit)
            else:
                slim[key] = value
        out.append(slim)
    return out


def _slim_sections(sections: list[Any], text_limit: int) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for section in sections[:20]:
        if not isinstance(section, dict):
            continue
        blocks = [{
            "block_id": b.get("block_id", ""), "role": b.get("role", ""),
            "text": str(b.get("text", ""))[:text_limit],
            "refs": b.get("refs", []), "ref_kinds": b.get("ref_kinds", []),
            "needs_check": b.get("needs_check", False), "math": b.get("math", ""),
        } for b in (section.get("blocks") or []) if isinstance(b, dict)]
        out.append({"heading": section.get("heading", ""),
                    "level": section.get("level", 1),
                    "role": section.get("role", ""), "blocks": blocks})
    return out


def _now() -> str:
    """当前时刻 (落盘时间戳; 与项目其它地方的 ISO 格式一致)。"""
    from src.research.schemas import utcnow

    return utcnow()


def _sum_usage(results: dict[str, AgentResult]) -> UsageRecord:
    total = UsageRecord()
    for result in results.values():
        total = total.merge(result.usage)
    return total


def team_capabilities() -> list[dict[str, Any]]:
    """当前团队的真实可用能力 (界面与验收使用)。"""
    return describe_team()


def task_for_role(plan: TeamPlan, role: str) -> list[AgentTask]:
    """从计划里取某角色的任务 (界面按角色显示任务数, 而不是重复头像)。"""
    records = [r for r in plan.tasks if r.get("agent") == role]
    return [task for task in (_restore_task(r) for r in records) if task is not None]


def _restore_task(record: dict[str, Any]) -> AgentTask | None:
    try:
        return AgentTask(**record)
    except Exception:  # noqa: BLE001 - 损坏的计划记录跳过而不是崩掉界面
        return None


def object_refs_from(rows: Iterable[dict[str, Any]]) -> list[ObjectRef]:
    """把存储行投影为 `ObjectRef` (只带身份与版本)。"""
    return [ObjectRef(id=str(row.get("id", "")), version=int(row.get("version", 1) or 1))
            for row in rows if row.get("id")]
