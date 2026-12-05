from __future__ import annotations

"""将智能体候选成果登记为版本化研究对象；结论判定由验证层负责。"""

from typing import Any

from src.agents.protocol import AgentResult, AgentTask, ChangeProposal, ObjectRef
from src.research.schemas import Claim, ResearchModel, stable_id, utcnow
from src.research.store import ResearchStore

__all__ = [
    "KIND_MAP",
    "TeamProjection",
    "latest_versions",
    "object_payload_for",
    "object_rows",
]

#: 候选变更的对象种类 -> 存储 kind。**一次迁移中每种对象只有一个权威写入口**:
#: 这里就是这些种类的唯一写入口 (除判定层自己产出的 verification/claim 状态)。
#: 补齐: `obligation`/`verification`/`gap` 此前**不在这张表里**, 于是角色
#: 提交的义务与核验记录被登记层当成"未登记的候选种类"整批丢掉 —— 团队形式化路径
#: 因此永远走不到"义务 → 核验 → 状态归并"。它们的存储 kind 与 `research/store.py`
#: 的常量同名 (KIND_OBLIGATION/KIND_VERIFICATION/KIND_GAP), 因为这两处必须指向
#: 同一个存储族, 否则判定层读不到团队写的义务。
KIND_MAP: dict[str, str] = {
    "evidence": "evidence",
    "source": "evidence",
    "card": "evidence",
    "case": "evidence",
    "dataset": "evidence",
    # 证据归属: 与材料分开存储, 因为它是"材料 × 命题"的关系而不是材料。
    "evidence_link": "evidence_link",
    # 新颖性对照: 交付包/出版层按它决定能否宣称原创
    "novelty": "novelty",
    "model": "model",
    "assumption": "assumption",
    "definition": "definition",
    "claim": "claim",
    "obligation": "obligation",
    "verification": "verification",
    "attempt": "attempt",
    "gap": "gap",
    "validation_plan": "validation_plan",
    "manuscript": "manuscript",
    "figure": "figure",
    "review_issue": "review_issue",
    "revision_task": "review_issue",
}


class TeamProjection:
    """把团队成员提交的候选登记进研究存储, 并提供角色视图所需的查询。"""

    def __init__(self, store: ResearchStore, *, run_id: str = "") -> None:
        self.store = store
        #: 本投影所属的运行: `rows()` 据此只返回本次运行的对象。
        #: 留空 = 项目级投影 (调用方要显式这样构造, 例如归档浏览)。
        self.run_id = str(run_id or "")
        self.registered: dict[str, int] = {}      # proposal_id -> 存储版本
        self.skipped: list[dict[str, str]] = []   # 未登记的候选与原因

    # ---- 登记 ----
    def register(self, task: AgentTask, result: AgentResult) -> dict[str, int]:
        """登记一次成果里的全部候选变更; 返回 `{object_id: version}`。

        幂等: 同一候选的 `idempotency_key` 已登记过则跳过 (重连/重试不重复写入)。
        """
        versions: dict[str, int] = {}
        for proposal in result.proposed_changes:
            version = self._register_one(task, result, proposal)
            if version is not None:
                versions[proposal.object_id or proposal.proposal_id] = version
        return versions

    def _register_one(self, task: AgentTask, result: AgentResult,
                      proposal: ChangeProposal) -> int | None:
        kind = KIND_MAP.get(proposal.kind)
        if kind is None:
            self.skipped.append({"proposal_id": proposal.proposal_id,
                                 "reason": f"未登记的候选种类 {proposal.kind!r}"})
            return None
        key = proposal.idempotency_key(task.task_id)
        if self.store.has_event(f"projection:{key}"):
            return None                      # 幂等命中: 不重复登记
        try:
            object_id, payload = object_payload_for(task, result, proposal, kind)
            version = self.store.put(kind, object_id, payload,
                                     expected_revision=proposal.expected_revision)
        except Exception as e:  # noqa: BLE001 - 版本冲突等如实记录, 不静默覆盖
            self.skipped.append({"proposal_id": proposal.proposal_id,
                                 "reason": f"登记失败: {e}"})
            self.store.append_event("projection_rejected", {
                "task_id": task.task_id, "proposal_id": proposal.proposal_id,
                "kind": kind, "reason": str(e),
            })
            return None
        self.store.append_event("projection_registered", {
            "task_id": task.task_id, "proposal_id": proposal.proposal_id,
            "kind": kind, "object_id": object_id, "version": version,
            "agent": result.agent or task.agent,
        }, idempotency_key=f"projection:{key}")
        self.registered[proposal.proposal_id] = version
        return version

    # ---- 查询 (角色视图) ----
    def rows(self, kind: str, *, limit: int | None = None) -> list[dict[str, Any]]:
        """本运行的对象行。

        默认**按本运行的 `run_id` 裁剪**: `TeamProjection` 总是绑定在某次运行上,
        返回项目全部最新对象会让"同项目的另一次运行"混进当前画面。
        需要项目级视图时调用 `project_rows`。
        """
        if kind == "review_issue":
            from src.agents.review_state import latest_review_issues
            # The current review can refer to an old open issue. Historical
            # exports use object_rows; the role view needs the whole open set.
            active = latest_review_issues(object_rows(self.store, kind, limit=None, run_id=self.run_id))
            return active[:limit]
        return object_rows(self.store, kind, limit=40 if limit is None else limit,
                           run_id=getattr(self, "run_id", "") or "")

    def project_rows(self, kind: str, *, limit: int = 40) -> list[dict[str, Any]]:
        """项目级对象行 (刻意跨运行, 用于历史归档/对比)。"""
        return object_rows(self.store, kind, limit=limit)

    def evidence_rows(self) -> list[dict[str, Any]]:
        return self.rows("evidence")

    def claim_rows(self) -> list[dict[str, Any]]:
        return self.rows("claim")

    def manuscript_rows(self) -> list[dict[str, Any]]:
        return self.rows("manuscript")

    def latest_versions(self) -> dict[str, int]:
        return latest_versions(self.store)


def object_payload_for(task: AgentTask, result: AgentResult, proposal: ChangeProposal,
                       kind: str) -> tuple[str, dict[str, Any]]:
    """候选 → (对象 ID, 待写载荷) 的**纯**映射。

    抽成纯函数是为了让唯一提交口 (`research/commit.py`) 与投影层走同一份字段映射:
    两处各写一遍, "候选种类 / 运行身份 / 提交者" 这些元数据迟早会在其中一处丢掉
。
    """
    payload = dict(proposal.payload)
    # A versioned model is cited by its public ID throughout the research chain.
    model_id = payload.get("id") if kind == "model" else ""
    object_id = proposal.object_id or model_id or _object_id_for(kind, proposal, task)
    payload.setdefault("id", object_id)
    payload["_submitted_by"] = result.agent or task.agent
    payload["_task_id"] = task.task_id
    payload["_agent_run_id"] = result.agent_run_id
    payload["_plan_version"] = task.plan_version
    payload["_proposal_id"] = proposal.proposal_id
    payload["_input_versions"] = dict(proposal.input_versions)
    payload["_submitted_at"] = utcnow()
    payload["_may_change_conclusion"] = proposal.may_change_conclusion
    payload["_rationale"] = proposal.rationale
    # 保留**候选自己的种类**: `KIND_MAP` 把 source/card/case/dataset 都归到
    # `evidence` 存储族 (为了让查询与版本化只有一处实现), 但若不额外留一个区分字段,
    # 还需保留候选类型，避免来源、案例卡和数据集卡失去语义区分。
    payload["_candidate_kind"] = str(proposal.kind)
    # 对象必须记住自己的**运行身份**: 否则查询只能读"项目全部最新对象",
    # 同项目两次运行的对象会互相串; 有了这三个字段才能按 problem/run 裁剪。
    payload["_scope"] = {
        "project_id": str(task.project_id),
        "problem_id": str(task.problem_id),
        "run_id": str(task.run_id),
    }
    # 命题的**载荷**里也有 `problem_id` 字段。只写 `_scope` 不够:
    # 所有按问题过滤的既有读法 (工作台、验收、导出) 都优先读这个字段, 它空着就会被
    # 当成"归属不明", 于是同项目的每个问题都看得到这条命题 (实测: 两个问题的结论集合
    # 完全相同)。`_scope` 仍是权威身份, 这里只是把它同步到有该字段的对象上。
    if "problem_id" in getattr(_model_for_kind(kind), "model_fields", {}):
        # 空串等同于"没写": 以运行身份为准 (候选自己填的值若与身份冲突, 也以身份为准,
        # 否则智能体可以用一个字段把对象挂到别人的问题上)。
        payload["problem_id"] = str(task.problem_id)
    if kind == "model":
        payload.update(ResearchModel.model_validate(payload).model_dump(mode="json"))
    if kind == "claim":
        payload.update(Claim.model_validate(payload).model_dump(mode="json"))
    return object_id, payload


def _model_for_kind(kind: str):
    """候选种类 → 研究对象模型 (只用于判断"这个对象有没有某字段")。

    找不到时返回 `None` (调用方按"没有该字段"处理) —— 这里刻意**不**猜一个模型,
    猜错会把字段写到不该有它的对象上。
    """
    from src.research import schemas

    return {
        "claim": schemas.Claim,
        "attempt": schemas.ProofAttempt,
        "obligation": schemas.ProofObligation,
        "evidence": schemas.SourceEvidence,
        "source": schemas.SourceEvidence,
        "card": schemas.SourceEvidence,
        "case": schemas.SourceEvidence,
        "dataset": schemas.SourceEvidence,
        "model": schemas.ResearchModel,
        "assumption": schemas.Assumption,
        "definition": schemas.Definition,
        "route": schemas.ResearchRoute,
        "gap": schemas.ResearchGap,
        "novelty": schemas.NoveltyRecord,
        "evidence_link": schemas.EvidenceLink,
        "verification": schemas.VerificationRecord,
    }.get(str(kind))


def object_rows(store: ResearchStore, kind: str, *, limit: int | None = 40,
                run_id: str = "") -> list[dict[str, Any]]:
    """取某类对象的最新版本行 (带版本号)。

    `run_id` 非空时**只返回该次运行产出的对象**: 项目级 `list_latest`
    会把同一项目的历史运行全部混在一起, 默认视图必须按当前运行裁剪。
    留空表示"刻意要项目级视图" (例如历史归档浏览), 调用方要显式选择。
    """
    stored = KIND_MAP.get(kind, kind)
    if stored == "model":
        rows = store.list_latest(stored, strip_meta=False, run_id=run_id)
    else:
        rows = store.list_latest(stored)
    if run_id and stored != "model":
        rows = [row for row in rows
                if str((row.get("_scope") or {}).get("run_id", "")) == run_id]
    if stored == "review_issue":
        # list_latest is oldest first. Apply the limit to the current review
        # before history, or long runs lose precisely their newest findings.
        rows.sort(key=lambda row: row.get("_submitted_at", ""), reverse=True)
    rows = rows[:limit]
    for row in rows:
        if stored == "model":
            row.update(ResearchModel.model_validate(row).model_dump(mode="json"))
        if stored == "claim":
            row.update(Claim.model_validate(row).model_dump(mode="json"))
        object_id = str(row.get("id", ""))
        if object_id:
            if stored == "model":
                revision = row.pop("__version__")
                row.pop("__obj_id__")
            else:
                revision = store.latest_version(stored, object_id)
            row["_storage_revision"] = revision
            # 命题的 version 表示陈述/编码版本；仅证明状态变化也会追加
            # 存储修订，不能让后者冒充新的科学命题版本。
            # Legacy initial drafts may be stored under a separate object ID.
            # A first storage revision can therefore already be manuscript v2.
            if stored == "manuscript":
                row.setdefault("version", revision)
            elif stored != "claim":
                row["version"] = revision
    return rows


def latest_versions(store: ResearchStore) -> dict[str, int]:
    """把各类对象的版本索引合并为 `{object_id: version}` (read-set 检查用)。"""
    merged: dict[str, int] = {}
    for stored in sorted(set(KIND_MAP.values())):
        merged.update(store.version_index(stored))
    return merged


def _object_id_for(kind: str, proposal: ChangeProposal, task: AgentTask) -> str:
    """新建对象时派生**确定性** ID。

    确定性很重要: 重复导入/重放同一批候选时不产生内容相同但 ID 不同的对象,
    否则幂等键失效、版本历史被污染。
    """
    basis = (kind, proposal.kind, task.project_id, task.problem_id,
             proposal.rationale, _stable_payload(proposal.payload))
    return stable_id(f"{kind[:3]}obj", *basis)


def _stable_payload(payload: dict[str, Any]) -> str:
    import json

    keys = ("source_id", "title", "name", "statement", "locator", "schema",
            "issue_id", "paper_id", "figure_id")
    return json.dumps({k: payload.get(k) for k in keys if payload.get(k) is not None},
                      sort_keys=True, ensure_ascii=False, default=str)


def refs_of(rows: list[dict[str, Any]]) -> list[ObjectRef]:
    return [ObjectRef(id=str(row.get("id", "")), version=int(row.get("version", 1) or 1))
            for row in rows if row.get("id")]
