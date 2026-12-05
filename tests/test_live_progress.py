"""Focused checks for visible, durable in-task progress."""

import json
from types import SimpleNamespace

from langchain_core.messages import AIMessage

from src.agents.protocol import TaskBudget, UsageRecord
from src.agents.runtime import BudgetedLLM, ToolLoop, ToolSpec, _safe_tool_arguments
from src.graph.team_session import TeamApp, TeamSession
from src.research.progress import append_run_event


def test_batch_events_show_the_recorded_outcome_duration_and_journal_time(tmp_path, monkeypatch):
    from src import config
    monkeypatch.setattr(config, "OUTPUT_DIR", tmp_path)
    emitted = []
    team = SimpleNamespace(project_id="p", problem_id="q", run_id="r",
                           runtime=SimpleNamespace(sink=SimpleNamespace(event=lambda *args: None)))
    TeamSession(team, emit=emitted.append)
    for name, seconds in [("review_batch_failed", 258.443), ("review_batch_completed", 11.826)]:
        team.runtime.sink.event(name, {"kind": "material", "batch_id": "material-a", "elapsed_seconds": seconds})
    journal = (tmp_path / "research/p/r/progress/events.jsonl").read_text("utf8").splitlines()
    assert [item["team_event"]["at"] for item in emitted] == [json.loads(line)["at"] for line in journal]
    assert "未通过" in emitted[0]["text"] and "258.4" in emitted[0]["text"]
    assert "已核准" in emitted[1]["text"] and "11.8" in emitted[1]["text"]


def test_review_failure_reason_and_final_coverage_survive_live_export(tmp_path, monkeypatch):
    from src import config
    monkeypatch.setattr(config, "OUTPUT_DIR", tmp_path)
    emitted = []
    team = SimpleNamespace(project_id="p", problem_id="q", run_id="r",
                           runtime=SimpleNamespace(sink=SimpleNamespace(event=lambda *args: None)))
    TeamSession(team, emit=emitted.append)
    reason = "摘要重复覆盖窗口 Bearer secret-test-value"
    team.runtime.sink.event("review_batch_failed", {"batch_id": "content-a", "reason": reason})
    team.runtime.sink.event("delivery_assessed", {"phase": "after_export", "review": {
        "review_coverage": {"by_kind": {"content": {"completed": 7, "total": 12}},
                            "errors": [reason], "repeated_failures": {"content-a": [reason]}}}})
    progress = json.loads((tmp_path / "research/p/r/progress/progress.json").read_text("utf8"))
    coverage = progress["delivery"]["review"]["review_coverage"]
    assert "摘要重复覆盖窗口" in emitted[0]["text"]
    assert coverage["by_kind"]["content"] == {"completed": 7, "total": 12}
    assert coverage["errors"] == coverage["repeated_failures"]["content-a"] == ["摘要重复覆盖窗口 [已隐藏]"]
    assert "secret-test-value" not in str(emitted) + str(progress)


def test_bound_llm_emits_visible_output_but_not_private_reasoning():
    events = []

    class Model:
        def bind_tools(self, tools):
            return self

        def invoke(self, messages):
            return AIMessage(content="<think>private scratchpad</think>公开的阶段结论",
                             additional_kwargs={"reasoning_content": "hidden"})

    llm = BudgetedLLM(Model(), UsageRecord(), TaskBudget(), task_id="t",
                      stage="evidence", on_event=lambda kind, payload: events.append((kind, payload)))
    llm.bind_tools([]).invoke([])
    assert [kind for kind, _ in events] == ["llm_started", "llm_result"]
    assert events[-1][1]["output_preview"] == "公开的阶段结论"
    assert "hidden" not in json.dumps(events, ensure_ascii=False)


def test_tool_progress_distinguishes_start_and_result():
    events = []

    class Model:
        calls = 0

        def bind_tools(self, tools):
            return self

        def invoke(self, messages):
            self.calls += 1
            if self.calls == 1:
                return AIMessage(content="", tool_calls=[{"id": "1", "name": "lookup",
                                                          "args": {"query": "paper"}}])
            return AIMessage(content="完成")

    loop = ToolLoop([ToolSpec(name="lookup", fn=lambda query: "找到资料", description="lookup")],
                    sink=SimpleNamespace(event=lambda kind, payload: events.append((kind, payload))),
                    agent="evidence")
    loop.run(Model(), [], task_id="t")
    assert [kind for kind, _ in events] == ["tool_started", "tool_run"]
    assert events[0][1]["arguments"] == {"query": "paper"}
    assert events[1][1]["result_preview"] == "找到资料"


def test_tool_limit_inside_one_model_reply_preserves_formatted_observation_and_final_answer():
    from langchain_core.messages import ToolMessage
    from src.agents.protocol import TaskBudget, UsageRecord
    from src.agents.runtime import BudgetedLLM

    invoked = []
    def lookup(query):
        invoked.append(query)
        return {"id": query, "extra": "raw provider metadata"}

    class Model:
        def bind_tools(self, tools):
            return self

        def invoke(self, messages):
            if any(isinstance(message, ToolMessage) for message in messages):
                return AIMessage(content="审阅意见")
            return AIMessage(content="", tool_calls=[
                {"id": key, "name": "lookup", "args": {"query": key}} for key in ("a", "b")])

    usage = UsageRecord()
    budget = TaskBudget(max_tool_calls=1, max_llm_calls=2)
    tool = ToolSpec("lookup", lookup, description="lookup", formatter=lambda row: "source " + row["id"])
    messages = []
    text, observations = ToolLoop([tool], agent="review").run(
        BudgetedLLM(Model(), usage, budget), messages, budget=budget, usage=usage)
    assert invoked == ["a"] and (usage.tool_calls, usage.llm_calls) == (1, 2)
    assert [obs.status for obs in observations] == ["ok", "blocked"]
    assert observations[0].result["extra"] == "raw provider metadata"
    replies = [message for message in messages if isinstance(message, ToolMessage)]
    assert [message.tool_call_id for message in replies] == ["a", "b"]
    assert replies[0].content == "source a" and "额度" in replies[1].content
    assert text == "审阅意见"


def test_agent_json_uses_the_final_answer_across_provider_content_formats():
    from src.agents.base import extract_json

    final = '{"claim":"待验证"}'
    draft = '{"claim":"已证明"}'
    assert extract_json([{"type": "reasoning", "text": draft},
                         {"type": "output_text", "text": final}]) == ({"claim": "待验证"}, "")
    assert extract_json("<think>```json\n" + draft + "\n```</think>" + final) == ({"claim": "待验证"}, "")


def test_tool_credentials_are_redacted_in_ui_and_journal(tmp_path, monkeypatch):
    from src import config

    monkeypatch.setattr(config, "OUTPUT_DIR", tmp_path)
    arguments = {
        "key": "sk-plain-key-111", "Authorization": "Bearer sk-auth-222",
        "headers": {"Authorization": "Bearer sk-hdr-333"},
        "env": "OPENAI_API_KEY=sk-env-444", "apiKey": "sk-camel-777",
        "passwd": "pw-999", "query": "Bearer sk-query-12345",
    }
    emitted = []
    team = SimpleNamespace(project_id="p", problem_id="q", run_id="r",
                           runtime=SimpleNamespace(sink=SimpleNamespace(event=lambda *args: None)))
    TeamSession(team, emit=emitted.append)
    team.runtime.sink.event("tool_started", {"arguments": arguments})
    append_run_event(project_id="p", problem_id="q", run_id="direct",
                     kind="tool_started", payload={"arguments": arguments})

    visible = json.dumps(_safe_tool_arguments(arguments), ensure_ascii=False)
    live = json.dumps(emitted, ensure_ascii=False)
    journal = (tmp_path / "research" / "p" / "direct" / "progress" /
               "events.jsonl").read_text(encoding="utf-8")
    for secret in ("sk-plain-key-111", "sk-auth-222", "sk-hdr-333",
                   "sk-env-444", "sk-camel-777", "pw-999", "sk-query-12345"):
        assert secret not in visible + live + journal


def test_team_event_reaches_ui_before_task_finishes_and_is_durable(tmp_path, monkeypatch):
    from src import config

    monkeypatch.setattr(config, "OUTPUT_DIR", tmp_path)
    emitted = []
    original = SimpleNamespace(event=lambda kind, payload: None)
    team = SimpleNamespace(project_id="p", problem_id="q", run_id="r",
                           runtime=SimpleNamespace(sink=original))
    TeamSession(team, emit=emitted.append)
    team.runtime.sink.event("llm_started", {"agent": "evidence", "task_id": "t"})
    assert emitted[0]["type"] == "node"
    assert emitted[0]["team_event"]["event"] == "llm_started"
    journal = tmp_path / "research" / "p" / "r" / "progress" / "events.jsonl"
    assert json.loads(journal.read_text(encoding="utf-8").splitlines()[0])["event"] == "llm_started"


def test_live_team_events_are_not_replayed_after_step(tmp_path, monkeypatch):
    from src import config

    monkeypatch.setattr(config, "OUTPUT_DIR", tmp_path)
    emitted = []
    loop = SimpleNamespace(brief=object(), finished=False)
    # stream() 现在会尝试继续暂缓任务并读取 team.outcome.delivery, 替身补齐这两个入口
    team = SimpleNamespace(project_id="p", problem_id="q", run_id="r", loop=loop,
                           runtime=SimpleNamespace(sink=SimpleNamespace(event=lambda *args: None)),
                           outcome=SimpleNamespace(delivery={}),
                           cancel=SimpleNamespace(cancelled=False),
                           prepare=lambda: None, reopen_deferred=lambda: False)
    session = TeamSession(team, emit=emitted.append)

    def step():
        team.runtime.sink.event("task_started", {"agent": "evidence", "task_id": "t"})
        loop.finished = True
        return False

    team.step = step
    session._clarification_pending = lambda: False
    session.export = lambda: None
    session.outcome_summary = lambda: {}
    assert [next(iter(TeamApp(session).stream()))] == [{"research_team_done": {
        "node": "research_team_done", "summary": {}, "package_dir": "", "delivery": {}}}]
    assert [event["team_event"]["event"] for event in emitted] == ["task_started"]
