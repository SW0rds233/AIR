"""主控规划调用的记账载体, 与"主控不承接派工"的边界。

回归 (PR #31): `TeamRun` 构造时给主控的规划调用建了一条 `AgentTask`, 但
`AgentTask` 一直拒绝 supervisor 角色 —— 只要配置了主控模型, 建会话
(`POST /api/sessions`) 就会 500, 整个服务不可用。
"""

from __future__ import annotations

import pytest
from pydantic import ValidationError

from src.agents.protocol import AgentTask
from src.graph.research_graph import TeamRun
from src.research.task_store import TaskStore


class _FakeLLM:
    """构造阶段不应调用模型; 这里只用来证明"主控有可用模型"。"""

    def invoke(self, *_args, **_kwargs):  # pragma: no cover - 不应被调用
        raise AssertionError("构造阶段不应发起模型调用")


def test_supervisor_still_cannot_receive_a_dispatched_task() -> None:
    with pytest.raises(ValidationError, match="主控不承接派工任务"):
        AgentTask(agent="supervisor", objective="规划研究问题与依赖")


def test_supervisor_planning_task_is_a_metering_carrier() -> None:
    task = AgentTask(agent="supervisor", kind="planning", objective="规划研究问题与依赖")
    assert task.kind == "planning"
    assert task.is_worker() is False
    assert task.to_dict()["kind"] == "planning"


def test_worker_tasks_are_dispatches_by_default() -> None:
    task = AgentTask(agent="writing", objective="写稿")
    assert task.kind == "dispatch"
    assert task.is_worker() is True


def test_team_run_builds_the_planning_call_when_a_supervisor_model_exists(tmp_path) -> None:
    run = TeamRun(
        project_id="proj-supervisor", problem_id="prob-supervisor",
        run_id="run-supervisor", request="研究星网对渔业的影响",
        llm_factory=lambda _stage: _FakeLLM(),
        task_store=TaskStore("proj-supervisor", db_path=str(tmp_path / "run.db")),
    )
    assert run.supervisor is not None
    assert run._supervisor_task.kind == "planning"
