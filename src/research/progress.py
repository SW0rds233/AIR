from __future__ import annotations

"""Inspectable run snapshots; the ResearchStore remains the single authority."""

import hashlib
import json
import os
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from src.research.projection import object_rows
from src.utils.event_redaction import redact_event_payload
from src.utils.file_utils import sanitize_filename


def progress_dir(project_id: str, run_id: str) -> Path:
    from src.config import OUTPUT_DIR

    project = sanitize_filename(project_id).strip("._")
    run = sanitize_filename(run_id).strip("._")
    if not project or not run:
        raise ValueError("project_id and run_id are required")
    return OUTPUT_DIR / "research" / project / run / "progress"


def _atomic_text(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    descriptor, name = tempfile.mkstemp(prefix=".progress-", dir=path.parent)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
            handle.write(content)
        os.replace(name, path)
    finally:
        if os.path.exists(name):
            os.unlink(name)


def append_run_event(*, project_id: str, problem_id: str, run_id: str,
                     kind: str, payload: dict[str, Any], at: str | None = None) -> Path:
    """Durable, bounded event record independent of the final package/SSE buffer."""
    root = progress_dir(project_id, run_id)
    root.mkdir(parents=True, exist_ok=True)
    identity = root / "progress.json"
    if not identity.exists():
        _atomic_text(identity, json.dumps({
            "project_id": project_id, "problem_id": problem_id,
            "run_id": run_id, "stage": "running",
            "note": "运行事件已开始记录；研究对象将在任务提交后更新",
        }, ensure_ascii=False, indent=2))
    record = {"at": at or datetime.now(timezone.utc).isoformat(),
              "project_id": project_id, "problem_id": problem_id,
              "run_id": run_id, "event": kind,
              "payload": redact_event_payload(kind, payload)}
    path = root / "events.jsonl"
    with path.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(record, ensure_ascii=False) + "\n")
        handle.flush()
        os.fsync(handle.fileno())
    if kind == "delivery_assessed" and payload.get("phase") == "after_export":
        report = json.loads(identity.read_text("utf-8"))
        report.update(stage="exported", delivery=record["payload"],
                      note="已导出快照；交付判定和编译结果见 delivery")
        _atomic_text(identity, json.dumps(report, ensure_ascii=False, indent=2))
    return path


def write_plan_progress(*, project_id: str, problem_id: str, run_id: str,
                        brief: dict[str, Any], plan: dict[str, Any],
                        spec: dict[str, Any] | None = None) -> Path:
    """Expose the understood problem and dispatch plan before the first agent runs."""
    root = progress_dir(project_id, run_id)
    for name, payload in (("brief.json", brief), ("plan.json", plan),
                          ("research_spec.json", spec or {})):
        _atomic_text(root / name, json.dumps(payload, ensure_ascii=False, indent=2))
    _atomic_text(root / "progress.json", json.dumps({
        "project_id": project_id, "problem_id": problem_id, "run_id": run_id,
        "stage": "planned", "counts": {},
        "note": "研究计划已落盘；后续角色成果将在本目录逐步更新",
    }, ensure_ascii=False, indent=2))
    return root


def write_review_plan(*, project_id: str, problem_id: str, run_id: str, plan: dict) -> Path:
    """Archive the complete page manifest before a call; live events are bounded previews."""
    root = progress_dir(project_id, run_id)
    content = json.dumps({**plan, "project_id": project_id, "problem_id": problem_id, "run_id": run_id},
                         ensure_ascii=False, indent=2, sort_keys=True)
    digest = hashlib.sha256(content.encode("utf-8")).hexdigest()
    archive = root / "review-plans" / f"{digest}.json"
    if not archive.exists():
        _atomic_text(archive, content)
    latest = root / "review-plan.json"
    _atomic_text(latest, content)
    return latest


def write_run_progress(store: Any, *, project_id: str, problem_id: str,
                       run_id: str, task: Any, result: Any, written_files: list[str] | None = None) -> Path:
    """After each committed task, publish readable, non-authoritative views."""
    root = progress_dir(project_id, run_id)
    def publish(path: Path, content: str) -> None:
        _atomic_text(path, content)
        if written_files is not None:
            written_files.append(path.name)

    kinds = ("evidence", "evidence_link", "model", "claim", "obligation", "verification",
             "validation_plan", "figure", "review_issue", "manuscript")
    counts: dict[str, int] = {}
    for kind in kinds:
        rows = object_rows(store, kind, limit=None, run_id=run_id)
        counts[kind] = len(rows)
        if rows:
            publish(root / f"{kind}.json", json.dumps(rows, ensure_ascii=False, indent=2))
        if kind == "manuscript" and rows:
            from src.agents.writing import render_markdown
            from src.publication.manuscript_state import manuscript_identity
            from src.publication.schemas import Manuscript

            payload = rows[-1].get("manuscript") or rows[-1]
            manuscript = Manuscript.model_validate(
                {key: value for key, value in payload.items() if not key.startswith("_")})
            publish(root / "manuscript-draft.md", render_markdown(manuscript))
            history_path = root / "manuscript-history.json"
            if task.agent == "writing" or not history_path.is_file():
                history = []
                for latest in rows:
                    for revision in store.list_versions(kind, latest["id"]):
                        data = revision["data"]
                        if (data.get("_scope") or {}).get("run_id") == run_id:
                            history.append({**data, "_storage_revision": revision["version"],
                                            "content_hash": manuscript_identity(data)["content_hash"]})
                # Older runs can have separate storage IDs for the initial draft
                # and its revisions. Keep their original identities for auditing.
                history.sort(key=lambda row: (row.get("_submitted_at", ""),
                                              row.get("version", 1), row["_storage_revision"]))
                publish(history_path, json.dumps(history, ensure_ascii=False, indent=2))
    report = {
        "project_id": project_id, "problem_id": problem_id, "run_id": run_id,
        "latest_task": {"task_id": task.task_id, "agent": task.agent,
                        "objective": task.objective, "outcome": result.outcome.value,
                        "summary": result.summary},
        "counts": counts,
        "review": dict(result.payload or {}) if task.agent == "review" else None,
        "note": "过程快照；科研对象以 ResearchStore 为准，稿件尚未完成最终审阅",
    }
    if task.agent == "review":
        attempt_path = root / "review-attempt.json"
        if result.payload.get("reviewed_manuscript") or not attempt_path.is_file():
            publish(attempt_path, json.dumps(dict(result.payload or {}), ensure_ascii=False, indent=2))
        if result.payload.get("semantic_reviewed"):
            publish(root / "review-report.json",
                         json.dumps(dict(result.payload), ensure_ascii=False, indent=2))
    if task.agent == "writing" and result.payload.get("checkpoint_progress"):
        progress = dict(result.payload["checkpoint_progress"])
        progress["state"] = "incomplete"
        publish(root / "writing-progress.json", json.dumps(progress, ensure_ascii=False, indent=2))
        from src.publication.writing_checkpoints import WritingCheckpointService
        draft = WritingCheckpointService(store, problem_id=problem_id, run_id=run_id).load(progress["signature"])
        if draft:
            publish(root / "writing-sections.json", json.dumps({
                **draft, "signature": progress["signature"], "run_id": run_id, "problem_id": problem_id,
                "note": "可续写的章节检查点，尚非最终论文或通过审阅的成果"}, ensure_ascii=False, indent=2))
            from src.agents.writing import render_markdown, writing_checkpoint_preview
            preview = writing_checkpoint_preview(draft)
            if preview is not None:
                publish(root / "writing-preview.md", render_markdown(preview))
    elif task.agent == "writing" and result.payload.get("manuscript"):
        from src.publication.manuscript_state import manuscript_identity
        draft = result.payload["manuscript"]
        assembled = draft.get("sections") or []
        sections = [s for s in assembled if s.get("role") != "references"]
        identity = manuscript_identity(draft)
        publish(root / "writing-progress.json", json.dumps({
            "state": "completed", "completed": len(sections), "total": len(sections),
            "metadata_completed": True, "document_kind": draft.get("document_kind", "paper"),
            "manuscript": identity, "semantic_reviewed": False}, ensure_ascii=False, indent=2))
        publish(root / "writing-sections.json", json.dumps({
            "note": "sections 统计正文章节。完整稿件和参考文献见 manuscript.json。",
            "manuscript": identity, "body_section_count": len(sections), "assembled_section_count": len(assembled),
            "sections": sections}, ensure_ascii=False, indent=2))
    if (root / "review-report.json").is_file():
        try:
            report["last_completed_review"] = json.loads((root / "review-report.json").read_text("utf-8"))
        except (OSError, ValueError):
            pass
    if (root / "review-attempt.json").is_file():
        try:
            attempt = json.loads((root / "review-attempt.json").read_text("utf-8"))
            report["latest_review_attempt"] = attempt
            report["review"] = attempt
        except (OSError, ValueError):
            pass
    publish(root / "progress.json", json.dumps(report, ensure_ascii=False, indent=2))
    return root
