"""Offline source-to-manuscript regression; never invokes models or changes a run.

Usage: python -m scripts.replay_manuscript_inputs PROGRESS_DIRECTORY OUTPUT_DIRECTORY
The output is an explicitly labelled research memo, not a new research result.
"""
import argparse
import json
from pathlib import Path

from src.agents.protocol import AgentTask, ContextPack
from src.agents.writing import WritingAgent, build_packet_from_context, finalise_manuscript, render_markdown
from src.kb.text_quality import source_text_issues, text_quality_issues
from src.publication.references import format_reference, research_citation_eligible
from src.publication.render_latex import render_latex
from src.publication.research_coverage import assess_research_coverage
from src.research.questions import is_workflow_subquestion


def replay(progress: Path, destination: Path) -> dict:
    if destination.resolve() == progress.resolve() or progress.resolve() in destination.resolve().parents:
        raise ValueError("回放结果必须写到原运行目录之外，不能覆盖原始证据")
    objects = {}
    for kind in ("brief", "evidence", "claim", "model", "verification", "obligation", "validation_plan"):
        path = progress / f"{kind}.json"
        if path.exists():
            value = json.loads(path.read_text("utf-8"))
            objects[kind] = value if isinstance(value, list) else [value]
    brief = (objects.get("brief") or [{}])[0]
    task = AgentTask(agent="writing", objective="离线材料回放，不新增科研结论",
                     project_id=brief.get("project_id", "replay"), problem_id=brief.get("problem_id", "replay"))
    packet = build_packet_from_context(task, ContextPack(objects=objects, request=brief.get("original_request", "")))
    manuscript, note = WritingAgent().deterministic_manuscript(task, packet)
    finalise_manuscript(manuscript, packet)
    references = {str(s.get("source_id") or s.get("id")): format_reference(s)
                  for s in packet.sources if research_citation_eligible(s)}
    tex = render_latex(manuscript, references=references, date="离线输入回放")
    report = {
        "source_progress": str(progress.resolve()), "mode": "offline_replay_no_new_research",
        "scientific_questions": len(packet.research_questions),
        "excluded_workflow_tasks": [r.get("statement") for r in brief.get("subquestions") or [] if is_workflow_subquestion(r)],
        "quarantined_records": sum(bool(source_text_issues(s)) for s in packet.sources),
        "quarantined_source_ids": sorted({str(s.get("source_id") or s.get("id")) for s in packet.sources if source_text_issues(s)}),
        "unreadable_body_blocks": sum(bool(text_quality_issues(b.text)) for b in manuscript.all_blocks()),
        "latex_text_issues": text_quality_issues(tex), "document_kind": manuscript.document_kind,
        "question_coverage": assess_research_coverage(manuscript), "note": note,
        "compiled": False, "semantic_reviewed": False,
    }
    destination.mkdir(parents=True, exist_ok=True)
    for name, value in (("replay-report.json", report), ("replay-manuscript.json", manuscript.to_dict())):
        (destination / name).write_text(json.dumps(value, ensure_ascii=False, indent=2), encoding="utf-8")
    (destination / "replay-memo.md").write_text(render_markdown(manuscript), encoding="utf-8")
    (destination / "replay-memo.tex").write_text(tex, encoding="utf-8")
    return report


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("progress", type=Path)
    parser.add_argument("output", type=Path)
    args = parser.parse_args()
    result = replay(args.progress, args.output)
    print(json.dumps({k: result[k] for k in ("scientific_questions", "excluded_workflow_tasks", "quarantined_records",
        "unreadable_body_blocks", "latex_text_issues", "document_kind", "compiled", "semantic_reviewed")}, ensure_ascii=False, indent=2))
