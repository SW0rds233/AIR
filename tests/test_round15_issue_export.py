import json

from src.research.package import export_package
from src.research.snapshot import freeze_snapshot, snapshot_from_store
from src.research.store import ResearchStore


def test_export_keeps_earlier_review_findings_and_reconciles_the_report(tmp_path):
    def issue(key, sig, run="run", status="open"):
        return {"id": key, "issue_id": key, "review_scope": "partial", "review_signature": sig,
                "status": status, "severity": "major", "quoted_text": "正文原句",
                "reviewed_manuscript": {"manuscript_id": "ms", "version": 1, "content_hash": "draft"},
                "_scope": {"project_id": "p", "problem_id": "q", "run_id": run}}

    with ResearchStore("p", tmp_path / "store.sqlite") as store:
        for row in [issue("a", "older"), issue("b", "current"), issue("closed", "older", status="resolved"),
                    issue("foreign", "current", run="other"), issue("a", "foreign", run="other")]:
            store.put("review_issue", row["id"], row)
        store.put("review_issue", "legacy", issue("legacy", "initial", run=""))
        unscoped = snapshot_from_store(store, project_id="p", problem_id="q", run_id="")
        assert [row["issue_id"] for row in unscoped.review_issues] == ["legacy"]
        snapshot = snapshot_from_store(store, project_id="p", problem_id="q", run_id="run")
        freeze_snapshot(store, snapshot, run_id="run")
        snapshot = store.load_snapshot(snapshot.snapshot_id)

    report = {"issues": [{"issue_id": "b"}, {"issue_id": "uncommitted"}], "semantic_reviewed": False}
    from src.graph.team_session import _record_delivery_verdict

    out = export_package(snapshot, None, [], "", base_dir=tmp_path / "export")
    _record_delivery_verdict(out, {"review": report, "accepted": False})
    ledger = json.loads((out / "review_issue.json").read_text("utf-8"))
    assert {row["issue_id"] for row in ledger} == {"a", "b", "closed"}
    assert next(row for row in ledger if row["issue_id"] == "a")["review_signature"] == "older"
    summary = json.loads((out / "manifest.json").read_text("utf-8"))["review_issue_ledger"]
    assert (summary["registered"], summary["reported"], summary["registered_in_report"], summary["other_registered"]) == (3, 2, 1, 2)
    assert summary["report_only_ids"] == ["uncommitted"]
    assert summary["by_status"] == {"open": 2, "resolved": 1}


def test_delivery_labels_incomplete_batch_review_without_a_whole_paper_score():
    from src.research.delivery import apply_review_gate

    review = {"semantic_reviewed": False, "decision": "unreviewed", "score": 80,
              "review_coverage": {"signature": "s", "status": "incomplete", "completed": 8, "total": 29}}
    result = apply_review_gate({"accepted": True, "level": "条件性研究报告"}, review)
    assert result["level"] == "条件性研究报告（审阅未完成）"
    assert any("8/29" in text for text in result["blocking"])
    assert result["review"]["score"] is None and not result["accepted"]
