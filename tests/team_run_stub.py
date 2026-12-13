"""A bare `TeamRun` for unit tests that drive one method in isolation.

`TeamRun.__new__` bypasses `__init__`, so the run-scoped fields the real
constructor seeds are missing. `step` and `_finish` now read the contribution
preview and the supervisor usage ledger, so a stub that only sets the attributes
of the method under test fails where a real run cannot. Seed those defaults here
so a red test means broken behavior, not a half-built object.
"""
from types import SimpleNamespace

from src.agents.protocol import UsageRecord
from src.config import CONTRIBUTION_RECOVERY_ROUNDS
from src.graph.research_graph import TeamRun


class _EmptyStore:
    """Minimal research store: enough for `snapshot_from_store` to see nothing."""

    def list_latest(self, *args, **kwargs):
        return []

    def latest_version(self, *args, **kwargs):
        return 0

    def get(self, *args, **kwargs):
        return None


def bare_team_run(**attrs):
    run = TeamRun.__new__(TeamRun)
    run.project_id = "p"
    run.problem_id = "q"
    run.run_id = "run"
    run.task_store = SimpleNamespace(store=_EmptyStore())
    run.contribution_assessment = {}
    run.contribution_recovery_rounds = CONTRIBUTION_RECOVERY_ROUNDS
    run._supervisor_usage = UsageRecord()
    for name, value in attrs.items():
        setattr(run, name, value)
    return run
