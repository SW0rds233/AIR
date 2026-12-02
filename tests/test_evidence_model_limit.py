"""证据层模型调用额度：可配置，且按逻辑调用计数（传输层重试不重复消耗）。"""
from __future__ import annotations

import pytest

from src.utils import network_budget
from src.utils.network_budget import (
    ModelBudgetExceeded,
    NetworkBudget,
    NetworkState,
    model_call,
    task_network_budget,
)


def _budget(*, role: str = "evidence", attempts: int = 0) -> NetworkBudget:
    return NetworkBudget(
        task_id="task-evidence",
        role=role,
        state=NetworkState(evidence_model_attempts=attempts),
    )


def test_limit_comes_from_configuration(monkeypatch):
    monkeypatch.setattr("src.config.EVIDENCE_MODEL_LIMIT", 7)

    assert network_budget.evidence_model_limit() == 7


def test_evidence_limit_blocks_the_next_logical_call(monkeypatch):
    monkeypatch.setattr("src.config.EVIDENCE_MODEL_LIMIT", 2)
    budget = _budget(attempts=2)

    with task_network_budget(budget):
        with pytest.raises(ModelBudgetExceeded) as excinfo:
            model_call(lambda: "unused", timeout=5, phase="llm")

    assert "达到 2 次上限" in str(excinfo.value)
    assert budget.state.evidence_model_attempts == 2
    assert budget.logical_model_calls == 0


def test_transport_retries_do_not_consume_the_evidence_quota(monkeypatch):
    monkeypatch.setattr("src.config.EVIDENCE_MODEL_LIMIT", 1)
    monkeypatch.setattr(network_budget, "retry_wait", lambda _seconds: None)
    calls = {"count": 0}

    def flaky():
        calls["count"] += 1
        if calls["count"] < 3:
            raise ConnectionError("connection reset by peer")
        return "ok"

    budget = _budget(attempts=0)
    with task_network_budget(budget):
        assert model_call(flaky, timeout=5, phase="llm") == "ok"

    assert calls["count"] == 3
    assert budget.model_attempts == 3
    assert budget.logical_model_calls == 1
    assert budget.state.evidence_model_attempts == 1


def test_other_roles_are_not_subject_to_the_evidence_quota(monkeypatch):
    monkeypatch.setattr("src.config.EVIDENCE_MODEL_LIMIT", 1)
    budget = _budget(role="writing", attempts=5)

    with task_network_budget(budget):
        assert model_call(lambda: "ok", timeout=5, phase="llm") == "ok"

    assert budget.state.evidence_model_attempts == 5
    assert budget.logical_model_calls == 1


def test_propagated_model_calls_count_one_per_call(monkeypatch):
    """父调用内部再发起的嵌套调用（KB helper）不重复记账。"""
    monkeypatch.setattr("src.config.EVIDENCE_MODEL_LIMIT", 10)
    budget = _budget(attempts=0)

    def nested():
        return model_call(lambda: "inner", timeout=5, phase="kb")

    with task_network_budget(budget):
        assert model_call(nested, timeout=5, phase="llm") == "inner"

    assert budget.state.evidence_model_attempts == 1
