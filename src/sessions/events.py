from __future__ import annotations

"""保存会话事件日志，并提供可恢复的事件游标。"""

import threading
from collections.abc import Iterable
from typing import Any

__all__ = [
    "DEFAULT_LOG_LIMIT",
    "EventLog",
    "accepts_message",
    "event_to_message",
    "iter_types",
    "replay_gap_note",
]

#: 重放日志的长度上限: 用于补偿短时断线, 不是完整归档。
DEFAULT_LOG_LIMIT = 500


def event_to_message(event: dict[str, Any]) -> dict[str, Any] | None:
    """把 SSE 事件映射为会话消息记录 (供历史回看与落盘)。

    返回 `None` 表示该事件不进会话历史 (例如工具日志之外的内部事件)。
    """
    kind = event.get("type")
    if kind in ("node", "log"):
        team_kind = str((event.get("team_event") or {}).get("event") or "")
        if team_kind in ("llm_call", "capability_granted"):
            return None
        role = ("llm" if team_kind.startswith("llm_") else
                "tool" if team_kind.startswith("tool_") else "node")
        return {"role": role, "text": event.get("text", "")}
    if kind == "interrupt":
        payload = event.get("payload") or {}
        return {
            "role": "interrupt",
            "title": payload.get("title", ""),
            "hint": payload.get("hint", ""),
            "content": payload.get("content", ""),
        }
    if kind == "done":
        state = event.get("state") or {}
        if (state.get("summary") or {}).get("status") in {"partial", "interrupted"}:
            return {"role": "done", "text": ("本轮部分完成，可从历史会话继续。" if state.get("resumable")
                                              else "本轮未完整完成。")}
        return {"role": "done", "text": "完成"}
    if kind == "stopped":
        return {"role": "stopped", "text": "已停止"}
    if kind == "error":
        return {"role": "error", "text": event.get("message", "")}
    return None


class EventLog:
    """一个会话的事件序号、实时队列与有界重放日志。

    线程安全: 研究线程写, SSE 协程读, 因此内部用一把可重入锁保护序号与日志。
    """

    def __init__(self, limit: int = DEFAULT_LOG_LIMIT, sink: Any = None):
        self.limit = max(1, int(limit))
        self.seq = 0
        self.records: list[dict[str, Any]] = []
        self.lock = threading.RLock()
        #: 实时出口 (通常是 `queue.Queue`); 为空表示只做日志。
        #: **SSE 不再消费它**: 一个队列只能被一个读者取走一条,
        #: 两个页面同时订阅就是互相抢事件。订阅者改为各自持游标读日志 + 等通知。
        #: 保留它是因为既有调试/用例入口按名取用, 不是交付路径。
        self.sink = sink
        #: 通知用的条件变量 (与 `lock` 共用一把锁, 避免"读到旧 seq 再等待"的竞态)。
        self.condition = threading.Condition(self.lock)

    # 写
    def append(self, event: dict[str, Any]) -> dict[str, Any]:
        """登记一个事件: 分配序号 → 进日志 (有界) → 通知订阅者 → 进实时出口。"""
        with self.condition:
            self.seq += 1
            record = {**event, "_seq": self.seq}
            self.records.append(record)
            # 只保留最近 `limit` 条: 重放日志用于补偿短时断线, 不是完整归档
            if len(self.records) > self.limit:
                del self.records[:-self.limit]
            self.condition.notify_all()
        if self.sink is not None:
            self.sink.put(record)
        return record

    # 订阅 (每个订阅者有自己的游标)
    def wait_for(self, cursor: int, timeout: float = 0.5) -> bool:
        """等到日志里出现**晚于 `cursor`** 的事件, 或超时; 返回是否已有新事件。

        判据是 `seq > cursor` 而不是"队列里有没有东西": 日志是真值来源, 因此
        "等到了"与"读得到"永远一致 (不会出现被别的订阅者取走的情况)。
        """
        try:
            wanted = int(cursor or 0)
        except (TypeError, ValueError):
            wanted = 0
        with self.condition:
            if self.seq > wanted:
                return True
            self.condition.wait(timeout)
            return self.seq > wanted

    # 读
    def snapshot_seq(self) -> int:
        """当前序号 (读快照; 与日志读取需在同一临界区内配合使用)。"""
        with self.lock:
            return self.seq

    def replay(self, last_event_id: int = 0) -> tuple[list[dict[str, Any]], bool]:
        """返回 `(缺失事件, 是否发生缺口)`。

        缺口判据: 请求的游标早于日志里**最早**保留的序号 —— 那部分已经被裁掉,
        如实返回 `True`, 让调用方决定重新加载投影而不是假装补齐。
        """
        try:
            cursor = int(last_event_id or 0)
        except (TypeError, ValueError):
            cursor = 0
        with self.lock:
            records = [e for e in self.records if int(e.get("_seq", 0) or 0) > cursor]
            truncated = bool(self.records) and cursor < int(
                self.records[0].get("_seq", 0) or 0) - 1
            return records, truncated

    def tail(self, count: int) -> list[dict[str, Any]]:
        """最近 `count` 条 (调试与用例用)。"""
        with self.lock:
            return list(self.records[-max(0, int(count)):])


def accepts_message(messages: list[dict[str, Any]],
                    message: dict[str, Any] | None) -> bool:
    """是否需要把 `message` 追加进会话历史 (False 表示重复, 丢弃)。

    断点续跑时 checkpoint 会重新抛出与历史最后一条相同的 interrupt, 去重避免
    历史里出现重复的中断卡片 (SSE 事件照常推送, 只影响落盘)。
    """
    if message is None:
        return False
    if (message.get("role") == "interrupt" and messages
            and messages[-1].get("role") == "interrupt"
            and messages[-1].get("title") == message.get("title")):
        return False
    return True


def replay_gap_note(truncated: bool) -> str:
    """缺口的人可读说明 (界面据此重新加载投影, 而不是继续按游标追)。"""
    return ("事件日志已截断, 缺失部分无法回放 —— 请重新加载研究投影"
            if truncated else "")


def iter_types(events: Iterable[dict[str, Any]]) -> list[str]:
    """事件类型序列 (用例与调试辅助)。"""
    return [str(e.get("type", "")) for e in events]
