"""Runtime settings must govern actual task budgets and truthful review states."""
from src.publication.quality import publication_quality
from src.publication.schemas import Manuscript
from src.publication.manuscript_state import manuscript_identity
from src.research.delivery import apply_review_gate


def test_explicit_project_configuration_keeps_endpoint_and_key_together(tmp_path, monkeypatch):
    import os
    import subprocess
    import sys

    selected = tmp_path / "project.env"
    selected.write_text("OPENAI_BASE_URL=https://example.invalid/v1\nOPENAI_API_KEY=file-fixture\n", "utf-8")
    monkeypatch.setenv("AIR_ENV_FILE", str(selected))
    monkeypatch.setenv("OPENAI_API_KEY", "inherited-fixture")
    probe = ("from src.config import LLM_CONFIG; "
             "assert (LLM_CONFIG['base_url'], LLM_CONFIG['api_key']) == ('https://example.invalid/v1', 'file-fixture')")
    subprocess.run([sys.executable, "-c", probe], env=os.environ.copy(), check=True)


def test_task_budget_factory_uses_role_defaults_and_preserves_explicit_limits(monkeypatch):
    import src.config as config
    from src.agents.task_budget import task_budget_for
    monkeypatch.setattr(config, "TASK_MAX_WALL_SECONDS", 410)
    monkeypatch.setattr(config, "WRITING_TASK_MAX_WALL_SECONDS", 510)
    monkeypatch.setattr(config, "REVIEW_TASK_MAX_WALL_SECONDS", 610)
    assert task_budget_for("evidence").max_wall_seconds == 410
    assert task_budget_for("writing").max_wall_seconds == 510
    assert task_budget_for("review").max_wall_seconds == 610
    explicit = task_budget_for("writing", max_wall_seconds=45, max_tokens=100, max_cost_usd=0.2)
    assert (explicit.max_wall_seconds, explicit.max_tokens, explicit.max_cost_usd) == (45, 100, 0.2)


def test_run_environment_limits_are_actual_budget_fields(monkeypatch):
    import src.config as config
    from src.agents.task_budget import run_budget_from_env
    monkeypatch.setattr(config, "RESEARCH_MAX_TOKENS", 5000)
    monkeypatch.setattr(config, "RESEARCH_MAX_COST_USD", 0.3)
    monkeypatch.setattr(config, "RESEARCH_MAX_WALL_SECONDS", 1200)
    budget = run_budget_from_env()
    assert (budget.total.max_tokens, budget.total.max_cost_usd, budget.total.max_seconds) == (5000, 0.3, 1200)
    for key in ("RESEARCH_MAX_TOKENS", "RESEARCH_MAX_COST_USD", "RESEARCH_MAX_WALL_SECONDS"):
        monkeypatch.setattr(config, key, 0)
    assert run_budget_from_env() is None


def test_never_reviewed_delivery_has_no_numeric_grade():
    result = apply_review_gate({"level": "论文草稿", "accepted": True},
        {"semantic_reviewed": False, "decision": "unreviewed", "score": 0})
    assert result["review"]["score"] is None
    assert result["review"]["state"] == "not_started"
    assert not result["accepted"]


def test_failed_review_attempt_differs_from_no_review():
    draft = Manuscript(manuscript_id="ms", title="第七轮稿件").to_dict()
    empty = publication_quality(draft, {})
    assert empty["review"]["state"] == "not_started"
    attempt = {"semantic_reviewed": False, "decision": "unreviewed", "score": 0,
               "reviewed_manuscript": manuscript_identity(draft), "model_attempts": 1}
    failed = publication_quality(draft, {"task_order": ["review"],
        "results": {"review": {"agent": "review", "payload": attempt}}})
    assert failed["review"]["state"] == "incomplete"
    assert failed["review"]["score"] is None


def test_writing_checkpoint_is_visible_before_a_complete_manuscript():
    result = publication_quality({}, {"task_order": ["w"], "results": {"w": {"agent": "writing", "payload": {
        "pending_resume": True, "checkpoint_progress": {"completed": 4, "total": 7, "metadata_completed": False}}}}})
    assert result["writing"]["state"] == "incomplete"
    assert result["writing"]["completed"] == 4 and result["writing"]["checkpoint_available"]
    assert result["manuscript"]["version"] is None and not result["delivery"]["accepted"]


def test_completed_low_score_remains_a_reviewed_rejection():
    draft = Manuscript(manuscript_id="ms", title="当前稿").to_dict()
    review = {"semantic_reviewed": True, "decision": "major_revision", "score": 0,
              "accepted": False, "current": True, "reviewed_manuscript": manuscript_identity(draft)}
    result = apply_review_gate({"level": "论文草稿", "accepted": False}, review)
    assert result["review"]["state"] == "completed"
    assert result["review"]["score"] == 0
    quality = publication_quality(draft, {"delivery": {"review": result["review"]}})
    assert quality["review"]["state"] == "completed"


def test_team_budget_projection_uses_settled_ledger_instead_of_engine_defaults(monkeypatch):
    from src.research.inspection import StoreInspection
    from types import SimpleNamespace
    run = {"problem_id": "p", "run_id": "new-team", "finished": True, "rounds": 8, "max_rounds": 24,
           "elapsed_seconds": 2400, "run_budget": {"total": {"max_tokens": 1000, "max_seconds": 3000},
           "allocated": {"max_tokens": 600, "max_llm_calls": 5, "max_tool_calls": 2},
           "allocated_cost_usd": 0.2, "reservations": {"pending": {"max_tokens": 100, "max_llm_calls": 1, "max_cost_usd": 0.05}}}}
    view = StoreInspection(SimpleNamespace(list_latest=lambda kind: [run], get=lambda *args: {"run_id": "old-engine"}),
                           SimpleNamespace(problem_id="p", project_id="project"))
    budget = view.budget_payload()
    assert budget["kind"] == "team" and budget["done"]
    assert budget["tokens_used"] == 500 and budget["reserved"]["tokens"] == 100
    assert budget["max_rounds"] == 24 and "max_actions" not in budget
    assert view.usage_summary()["wall_seconds"] == 2400
    assert view.identity()["run_id"] == "new-team"
    run["run_budget"]["unaccounted_usage"] = {"timed-out": "模型已请求但没有用量回执"}
    uncertain = view.budget_payload()
    assert uncertain["usage_uncertain"] and uncertain["cost_usd"] is None
    assert "保守上界" in uncertain["usage_note"]


def test_export_uses_frozen_run_limits_not_current_environment(tmp_path, monkeypatch):
    import json
    import src.config as config
    from src.research.package import export_package
    from src.research.schemas import ResearchSnapshot
    from src.agents.task_budget import run_budget_limits
    from src.agents.protocol import RunBudget, TaskBudget
    monkeypatch.setattr(config, "RESEARCH_MAX_TOKENS", 999999)
    effective = run_budget_limits(RunBudget(total=TaskBudget(max_tokens=750, max_seconds=900)))
    path = export_package(ResearchSnapshot(project_id="p", problem_id="q", run_id="r"), None, [], "",
                          base_dir=tmp_path, budget_limits=effective)
    limits = json.loads((path / "manifest.json").read_text(encoding="utf-8"))["budget_limits"]
    assert limits["max_tokens"] == 750 and limits["max_wall_seconds"] == 900
