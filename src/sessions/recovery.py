"""Reconcile conversation history with its original durable team run."""
from contextlib import closing
import json
from pathlib import Path
import sqlite3

from src.research.query_planner import continuation_only
from src.research.store import KIND_TEAM_RUN, default_db_path


def conversation_recovery(record: dict) -> dict:
    request = record.get("request") if isinstance(record.get("request"), dict) else {}
    summary = record.get("summary") if isinstance(record.get("summary"), dict) else {}
    status = record.get("status", "")
    outcome = summary["summary"].get("status") if isinstance(summary.get("summary"), dict) else None
    if status == "done" and outcome in {"partial", "interrupted", "stopped"}:
        status = outcome
    view = {"status": status, "resumable": False}
    project = request.get("project_id")
    problem = request.get("problem_id")
    run = request.get("run_id") or record.get("run_id")
    if (not isinstance(project, str) or not project or Path(project).name != project or not problem or not run
            or (record.get("run_id") and record["run_id"] != run)
            or (record.get("project_id") and record["project_id"] != project)
            or not record.get("thread_id") or request.get("mode") == "theory"
            or continuation_only(request.get("request") or record.get("topic"), request.get("attachment_text"))
            or status not in {"running", "waiting", "partial", "interrupted", "stopped", "error"}):
        return view
    db_path = default_db_path(project)
    if not db_path.is_file():
        return view
    try:
        with closing(sqlite3.connect(db_path.resolve().as_uri() + "?mode=ro", uri=True)) as db:
            row = db.execute("SELECT data FROM objects WHERE project_id=? AND kind=? AND obj_id=? "
                             "ORDER BY version DESC LIMIT 1", (project, KIND_TEAM_RUN, run)).fetchone()
        if not row:
            return view
        saved = json.loads(row[0])
        if (not isinstance(saved, dict) or saved.get("project_id") != project or saved.get("problem_id") != problem
                or saved.get("run_id") != run
                or (saved.get("session_id") and saved["session_id"] != record.get("session_id"))
                or (saved.get("request") and saved["request"] != (request.get("request") or record.get("topic")))
                or ("attachments" in saved and saved["attachments"] != (request.get("attachments") or []))
                or ("source_policy" in saved and saved["source_policy"] != (request.get("source_policy") or "user_kb"))
                or ("source_set_ids" in saved and saved["source_set_ids"] !=
                    ([request["source_set_id"]] if request.get("source_set_id") else []))):
            return view
        from src.graph.research_graph import saved_run_resumable

        view["resumable"] = saved_run_resumable(saved)
    except (sqlite3.Error, OSError, ValueError, TypeError):
        pass
    return view
