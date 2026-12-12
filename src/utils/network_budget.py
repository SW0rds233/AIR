"""One task deadline and failure budget shared by LLM, HTTP and embedding calls.

Only remote reads run in daemon workers. A late response is discarded: callers
perform parsing, accounting and database writes after this boundary returns.
"""
from __future__ import annotations

from contextlib import contextmanager
from contextvars import ContextVar, copy_context
from dataclasses import dataclass, field
from queue import Empty, Queue
from threading import BoundedSemaphore, Lock, Thread
import re
import sys
import time
from typing import Callable, Any


class NetworkUnavailable(ConnectionError):
    pass


class TaskDeadlineExceeded(TimeoutError):
    pass


class ModelCallTimeout(TaskDeadlineExceeded):
    """One model call exceeded its limit; the shared network is still usable."""


class SingleCallTimeout(TaskDeadlineExceeded):
    """One transport call (typically a slow PDF fetch) exceeded its own slice.

    The task still has wall-clock budget, so this must stay a source-level
    failure: marking the whole run deferred because one host stalled would end
    every remaining planned task with "单次调用超过时间预算".
    """


class ModelBudgetExceeded(RuntimeError):
    pass


class ReviewAccountError(RuntimeError):
    """Provider access must be restored before another review call can run."""


def review_account_reason(error: BaseException) -> str:
    """Read SDK/HTTP status first, including wrapped failures, then known quota codes."""
    labels = {401: "认证失败", 402: "余额或支付额度不足", 403: "账户无权访问该审阅模型"}
    seen, messages = set(), []
    while error is not None and id(error) not in seen:
        if isinstance(error, ReviewAccountError):
            return str(error)
        seen.add(id(error))
        status = getattr(error, "status_code", None) or getattr(getattr(error, "response", None), "status_code", None)
        if status in labels:
            return f"审阅服务商返回 HTTP {status}（{labels[status]}）"
        messages.append(str(error))
        error = error.__cause__ or error.__context__
    message = " ".join(messages)
    code = re.search(r"(?:error code\s*:\s*|HTTP(?:/\d\.\d)?\s+)(401|402|403)\b", message, re.I)
    if code:
        status = int(code[1])
        return f"审阅服务商返回 HTTP {status}（{labels[status]}）"
    if re.search(r"insufficient[_ ]quota|exceeded.{0,30}quota|quota.{0,30}exhaust|"
                 r"balance is insufficient|余额不足|配额耗尽", message, re.I):
        return "审阅服务商报告账户余额或配额不足"
    return ""


# Use an elapsed clock that includes system sleep and ignores civil clock changes.
if sys.platform == "win32":
    import ctypes
    _tick_count = ctypes.windll.kernel32.GetTickCount64
    _tick_count.restype = ctypes.c_uint64

    def _watchdog_clock() -> float:
        return _tick_count() / 1000
elif hasattr(time, "CLOCK_BOOTTIME"):
    def _watchdog_clock() -> float:
        return time.clock_gettime(time.CLOCK_BOOTTIME)
else:
    _watchdog_clock = time.monotonic


DEFAULT_EVIDENCE_MODEL_LIMIT = 150


def evidence_model_limit() -> int:
    """证据层每次运行的模型调用额度（逻辑调用；重试不重复消耗）。"""
    try:
        from src.config import EVIDENCE_MODEL_LIMIT as configured
    except Exception:  # 配置不可用时退回默认, 不让配额口径依赖导入顺序
        return DEFAULT_EVIDENCE_MODEL_LIMIT
    try:
        return max(0, int(configured))
    except (TypeError, ValueError):
        return DEFAULT_EVIDENCE_MODEL_LIMIT


@dataclass
class NetworkState:
    failures: int = 0
    unavailable_until: float = 0
    workers: BoundedSemaphore = field(default_factory=lambda: BoundedSemaphore(3))
    evidence_model_attempts: int = 0
    lock: Lock = field(default_factory=Lock, repr=False)


@dataclass
class NetworkBudget:
    seconds: float = 600
    task_id: str = ""
    emit: Callable[[str, dict], None] | None = None
    cancel: Callable[[], None] | None = None
    state: NetworkState = field(default_factory=NetworkState)
    max_failures: int = 3
    heartbeat_seconds: float = 30
    started: float = field(default_factory=time.monotonic)
    failures: int = 0
    backoff_used: float = 0
    retry_attempts: int = 0
    deferred: bool = False
    unavailable_notified: bool = False
    role: str = ""
    model_attempts: int = 0
    logical_model_calls: int = 0
    evidence_task_allowance: int = 0
    stop_reason: str = ""
    deferred_reason: str = ""
    poll_interrupted: bool = False

    def defer(self, phase: str, *, cooldown: bool = False) -> None:
        self.deferred = True
        if cooldown:
            self.state.unavailable_until = max(self.state.unavailable_until, time.monotonic() + 60)
        if not self.unavailable_notified:
            self.unavailable_notified = True
            self.event("network_unavailable", phase=phase,
                       retry_after_seconds=max(0, round(self.state.unavailable_until - time.monotonic())),
                       action="local_sources_only")

    def remaining(self) -> float:
        return max(0., self.seconds - (time.monotonic() - self.started))

    def event(self, kind: str, **data: Any) -> None:
        if self.emit:
            self.emit(kind, {"task_id": self.task_id, **data})

    def check(self) -> None:
        if self.cancel:
            self.cancel()
        if self.stop_reason:
            raise ModelBudgetExceeded(self.stop_reason)
        if self.poll_interrupted:
            raise TaskDeadlineExceeded(self.deferred_reason)
        if self.remaining() <= 0:
            if not self.deferred:
                self.event("task_deadline", phase="task", action="resume_unfinished")
            self.deferred = True
            self.deferred_reason = "任务墙钟预算耗尽，保留已有成果，待恢复后补做"
            raise TaskDeadlineExceeded("任务墙钟预算耗尽，保留已有成果，待恢复后补做")
        if self.failures >= self.max_failures or self.state.unavailable_until > time.monotonic():
            self.defer("budget_check", cooldown=self.failures >= self.max_failures)
            raise NetworkUnavailable("网络暂不可用，已暂停本任务远程步骤，保留本地资料")


_current: ContextVar[NetworkBudget | None] = ContextVar("network_budget", default=None)
_in_call: ContextVar[bool] = ContextVar("inside_remote_read", default=False)
_in_model_call: ContextVar[bool] = ContextVar("inside_model_call", default=False)


@dataclass
class ReviewAccountState:
    reason: str = ""


@dataclass
class PageModelMeter:
    page_id: str
    attempts: int = 0
    attempt_limit: int = 0
    account: ReviewAccountState | None = None

    def check_slot(self):
        if self.account and self.account.reason:
            raise ReviewAccountError(self.account.reason)
        if self.attempt_limit and self.attempts >= self.attempt_limit:
            raise ModelBudgetExceeded("本页预留的审阅模型调用额度已用完，保留当前进度")


_page_meter: ContextVar[PageModelMeter | None] = ContextVar("review_page_meter", default=None)


@contextmanager
def page_model_meter(page_id, *, attempt_limit=0, account=None):
    meter = PageModelMeter(page_id, attempt_limit=attempt_limit, account=account)
    token = _page_meter.set(meter)
    try:
        yield meter
    finally:
        _page_meter.reset(token)


def current_review_page():
    meter = _page_meter.get()
    return meter.page_id if meter else ""


def check_review_model_slot():
    meter = _page_meter.get()
    if meter:
        meter.check_slot()
    return meter


def review_page_window(timing: dict, timeout: float, task_seconds: float) -> float:
    """Reserve one measured page plus retry headroom. Cold starts respect short configured tasks."""
    count = timing.get("count", 0)
    elapsed = timing.get("elapsed_seconds", 0)
    if count > 0 and elapsed > 0:
        return max(min(timeout, 30., task_seconds * 0.25), 1.2 * elapsed / count)
    return min(170., timeout, task_seconds * 0.25)


def review_call_fits(budget, timeout):
    """A page already admitted can finish a short field check within its hard deadline."""
    return budget is None or budget.remaining() >= min(timeout, 30., budget.seconds * 0.25)


def current_budget() -> NetworkBudget | None:
    return _current.get()


@contextmanager
def task_network_budget(budget: NetworkBudget):
    token = _current.set(budget)
    try:
        yield budget
    finally:
        _current.reset(token)


def network_allowed() -> bool:
    budget = current_budget()
    if budget is None:
        return True
    try:
        budget.check()
        return True
    except (NetworkUnavailable, TaskDeadlineExceeded, ModelBudgetExceeded):
        return False


def phase_event(phase: str, **data: Any) -> None:
    if budget := current_budget():
        budget.event(phase, **data)


def model_call(fn: Callable[[], Any], *, timeout: float, phase: str) -> Any:
    """Count one logical model call once (transport retries do not re-consume quota)."""
    budget = current_budget()
    if budget is None or _in_model_call.get():
        return network_call(fn, timeout=timeout, phase=phase)
    token = _in_model_call.set(True)
    try:
        budget.check()
        meter = check_review_model_slot()
        if budget.role == "evidence":
            limit = evidence_model_limit()
            if budget.state.evidence_model_attempts >= limit:
                budget.deferred = True
                budget.stop_reason = (
                    f"证据层累计模型调用达到 {limit} 次上限；保留资料，转入写作与缺口报告"
                )
                raise ModelBudgetExceeded(budget.stop_reason)
            if budget.evidence_task_allowance and budget.logical_model_calls >= budget.evidence_task_allowance:
                raise ModelBudgetExceeded("本次证据任务的模型额度已用完；保留原文与未决项")
        with budget.state.lock:
            budget.logical_model_calls += 1
        if budget.role == "evidence":
            budget.state.evidence_model_attempts += 1
        for attempt in range(3):
            budget.check()
            if meter:
                meter.check_slot()
            with budget.state.lock:
                budget.model_attempts += 1
            if meter:
                meter.attempts += 1
            try:
                return network_call(fn, timeout=timeout, phase=phase)
            except Exception as error:
                if meter and meter.account and (reason := review_account_reason(error)):
                    meter.account.reason = reason
                    raise ReviewAccountError(reason) from error
                if (isinstance(error,(NetworkUnavailable,TaskDeadlineExceeded,ModelBudgetExceeded))
                        or not network_error(error)):
                    raise
                if attempt == 2 or budget.deferred or budget.remaining() <= 3:
                    budget.deferred_reason = '模型连接失败，保留当前任务待恢复'
                    budget.defer(phase, cooldown=True)
                    raise
                if meter:
                    meter.check_slot()
                retry_wait((.8,2.)[attempt])
    finally:
        _in_model_call.reset(token)


def network_error(error: BaseException) -> bool:
    if isinstance(error, TaskDeadlineExceeded):
        return False
    return isinstance(error, (ConnectionError, TimeoutError, OSError)) or any(
        name in type(error).__name__.lower() for name in ("connection", "connect", "timeout", "readerror"))


def error_diagnostics(error: BaseException) -> dict:
    """Types and hostname only: never credentials, headers, paths or query keys."""
    from urllib.parse import urlsplit
    chain, seen, host = [], set(), ''
    current = error
    while current is not None and id(current) not in seen and len(chain)<6:
        seen.add(id(current))
        chain.append(type(current).__name__)
        try:
            request = getattr(current,'request',None)
            host = host or (urlsplit(str(getattr(request,'url',''))).hostname or '')
        except (ValueError,RuntimeError):
            pass
        current = current.__cause__ or current.__context__
    return {'error_chain':chain,'root_cause_type':chain[-1], 'endpoint_host':host}


def network_call(fn: Callable[[], Any], *, timeout: float = 120, phase: str = "network",
                 failure_scope: str = "") -> Any:
    budget = current_budget()
    if budget is None or _in_call.get():
        return fn()
    budget.check()
    acquired = budget.state.workers.acquire(blocking=False)
    if not acquired and current_review_page():
        # A timeout can leave one read finishing in the transport pool. Do not
        # mistake a short queue of other live pages for a network outage.
        wait_until = time.monotonic() + min(timeout, 30., budget.remaining())
        while not acquired and (left := wait_until - time.monotonic()) > 0:
            budget.check()
            acquired = budget.state.workers.acquire(timeout=min(1., left))
    if not acquired:
        budget.defer(phase)
        raise NetworkUnavailable("先前网络请求尚未退出，暂不增加后台调用")
    result: Queue = Queue(maxsize=1)
    context = copy_context()
    def work():
        token = _in_call.set(True)
        try:
            try:
                result.put((True, fn()))
            except BaseException as error:
                result.put((False, error))
        finally:
            _in_call.reset(token)
            budget.state.workers.release()
    call_seconds = min(max(.001, timeout), budget.remaining())
    deadline = time.monotonic() + call_seconds
    wall_deadline = _watchdog_clock() + call_seconds
    last_poll = _watchdog_clock()

    def check_poll() -> None:
        nonlocal last_poll
        now = _watchdog_clock()
        gap = now - last_poll
        last_poll = now
        if now >= wall_deadline and gap >= 60:
            # The caller normally wakes every second, even with a slow server.
            # A long gap can also mean process suspension, so record what we saw.
            budget.poll_interrupted = budget.deferred = True
            budget.deferred_reason = "远程调用监控长时间中断并超时，需恢复原任务"
            budget.event("task_watchdog_gap", phase=phase, gap_seconds=round(gap),
                         action="discard_late_reply")
            raise TaskDeadlineExceeded(budget.deferred_reason)

    heartbeat = time.monotonic() + budget.heartbeat_seconds
    Thread(target=lambda: context.run(work), daemon=True, name="air-remote-read").start()
    try:
        while True:
            check_poll()
            budget.check()
            remaining = min(deadline - time.monotonic(), wall_deadline - last_poll,
                            budget.remaining())
            if remaining <= 0:
                error_type = (ModelCallTimeout if _in_model_call.get()
                              else SingleCallTimeout if budget.remaining() > 0
                              else TaskDeadlineExceeded)
                raise error_type(f"{phase} 单次调用超过时间预算，迟到结果不再采用")
            try:
                try:
                    ok, value = result.get(timeout=min(remaining, 1., budget.heartbeat_seconds))
                finally:
                    check_poll()
                if not ok:
                    raise value
                budget.check()
                if time.monotonic() >= deadline or last_poll >= wall_deadline:
                    error_type = (ModelCallTimeout if _in_model_call.get()
                                  else SingleCallTimeout if budget.remaining() > 0
                                  else TaskDeadlineExceeded)
                    raise error_type(f"{phase} 单次调用超过时间预算，迟到结果不再采用")
                if not failure_scope and budget.state.unavailable_until:
                    budget.event("network_recovered", phase=phase)
                if not failure_scope:
                    budget.failures = 0
                    budget.state.failures = 0
                    budget.state.unavailable_until = 0
                return value
            except Empty:
                if time.monotonic() >= heartbeat:
                    budget.event("task_heartbeat", phase=phase, status="waiting_network",
                                 elapsed_seconds=round(time.monotonic() - budget.started, 1),
                                 remaining_seconds=round(budget.remaining(), 1))
                    heartbeat = time.monotonic() + budget.heartbeat_seconds
    except Exception as error:
        if isinstance(error, SingleCallTimeout):
            # 单个来源抓取超时只放弃该来源, 不把整个运行置为待恢复。
            budget.event("network_error", phase=phase, host=failure_scope or "",
                         error_type="SingleCallTimeout",
                         scope="host" if failure_scope else "task", action="skip_source")
            raise
        if (_in_model_call.get() and not isinstance(error, TaskDeadlineExceeded)
                and (isinstance(error, TimeoutError) or "timeout" in type(error).__name__.lower())):
            raise ModelCallTimeout("模型单次调用超时，未判定为网络中断") from error
        if isinstance(error, TaskDeadlineExceeded):
            if not isinstance(error, ModelCallTimeout) and not budget.deferred:
                budget.deferred = True
                budget.deferred_reason = str(error)
                budget.event("task_deadline", phase=phase, action="resume_unfinished")
            raise
        if network_error(error):
            if failure_scope and budget.remaining() > 0:
                budget.event("network_error", phase=phase, host=failure_scope,
                             error_type=type(error).__name__, scope="host")
                raise
            budget.failures += 1
            budget.state.failures += 1
            budget.event("network_error", phase=phase, error_type=type(error).__name__,
                         failures=budget.failures, **error_diagnostics(error))
            if budget.state.failures >= budget.max_failures:
                budget.defer(phase, cooldown=True)
        raise


def retry_wait(seconds: float) -> None:
    budget = current_budget()
    if budget is None:
        time.sleep(seconds)
        return
    budget.check()
    with budget.state.lock:
        if budget.retry_attempts >= 3:
            budget.defer("retry_budget", cooldown=True)
            raise NetworkUnavailable("本任务共享重试次数已耗尽")
        wait = min(max(0., seconds), 30 - budget.backoff_used, budget.remaining())
        if wait <= 0:
            budget.defer("backoff_budget", cooldown=True)
            raise NetworkUnavailable("本任务重试等待预算已耗尽")
        budget.backoff_used += wait
        budget.retry_attempts += 1
    budget.event("network_retry", wait_seconds=wait)
    time.sleep(wait)
    budget.check()
