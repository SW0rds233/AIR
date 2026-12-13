"""A reproducible, read-only view of the science available for an argument."""
import hashlib
import json

from pydantic import BaseModel, ConfigDict, Field

from src.research.questions import research_questions_from_brief


class _Step(BaseModel):
    model_config = ConfigDict(strict=True, str_strip_whitespace=True)
    claim_id: str
    claim_version: int
    basis_ids: list[str] = Field(min_length=1)
    contribution: str = Field(min_length=1, max_length=600)
    derivation: str = Field(min_length=1, max_length=1800)
    boundary: str = Field(min_length=1, max_length=600)


class _Check(BaseModel):
    model_config = ConfigDict(strict=True, str_strip_whitespace=True)
    claim_id: str
    answers_question: bool
    follows_from_basis: bool
    scope_respected: bool
    challenge: str = Field(min_length=1, max_length=700)


def _indexed(rows, schema):
    if not isinstance(rows, list) or not rows:
        raise ValueError("论证或复核清单为空")
    parsed = [schema.model_validate(item) for item in rows]
    mapped = {row.claim_id: row for row in parsed}
    if len(mapped) != len(rows):
        raise ValueError("论证或复核清单重复")
    return mapped


def validate_argument(raw, material):
    steps = _indexed(raw.get("argument"), _Step)
    candidates = {r["claim_id"]: r for r in material["results"]}
    for key, step in steps.items():
        row = candidates.get(key)
        if not row or step.claim_version != row["claim_version"]:
            raise ValueError("核心推论与当前命题版本不符")
        allowed = set(row["verification_ids"] + row["evidence_ids"])
        if not set(step.basis_ids) <= allowed:
            raise ValueError("引用了未经核验或其他命题的依据")
    return [s.model_dump() for s in steps.values()]


def adjudicate(argument, raw):
    checks = _indexed(raw.get("checks"), _Check)
    if set(checks) != {row["claim_id"] for row in argument}:
        raise ValueError("核心推论未逐条复核")
    failed = [c.challenge for c in checks.values() if not (
        c.answers_question and c.follows_from_basis and c.scope_respected)]
    return {"decision": "revise" if failed else "passed",
            "reason": "；".join(failed) if failed else "核心推论已逐项核对原题、依据和适用边界，仍须全文审阅。",
            "checks": [check.model_dump() for check in checks.values()],
            "argument": [{**row, "challenge": checks[row["claim_id"]].challenge} for row in argument]}


def _digest(value):
    return hashlib.sha256(json.dumps(value, ensure_ascii=False, sort_keys=True,
                                     separators=(",", ":")).encode("utf-8")).hexdigest()


def argument_material(snapshot, brief, assessment):
    """Bind the audit to its exact scientific inputs, independent of paper revisions."""
    results = sorted(assessment["results"], key=lambda row: row["claim_id"])
    proofs = {key for row in results for key in row["verification_ids"]}
    sources = {key for row in results for key in row["evidence_ids"]}
    material = {
        "question": brief.get("original_request") or brief.get("main_question", ""),
        "questions": research_questions_from_brief(brief),
        "requirements": brief.get("success_conditions", []),
        "results": results,
        "gaps": sorted(assessment["gaps"], key=lambda row: row["claim_id"]),
        "verification": {v.id: v.model_dump(mode="json", include={
            "claim_id", "claim_version", "tool", "checked_formula", "premises", "scope", "status",
            "counterexample", "verification_closure", "input_hash", "output_digest", "detail", "arguments"})
            for v in snapshot.verifications if v.id in proofs},
        "evidence": {e.id: e.model_dump(mode="json", include={
            "title", "version", "claim_id", "claim_version", "location", "excerpt", "support",
            "support_scope", "support_reason", "support_evidence", "literature_id", "file_hash",
            "source_id", "page", "source_material_fingerprint"})
            for e in snapshot.evidence if e.id in sources},
        "models": {m.id: m.model_dump(mode="json", include={
            "version", "name", "formal_encoding", "units", "applicability", "open_conditions"})
            for m in snapshot.models if m.selected},
    }
    certificates = {v.id: _digest([v.raw_output, v.certificate])
                    for v in snapshot.verifications if v.id in proofs}
    return material, _digest({"schema": 1, "material": material, "certificates": certificates})


def assessment_for(snapshot, brief, previous=None):
    from src.research.contributions import assess_contributions

    assessment = assess_contributions(snapshot)
    material, signature = argument_material(snapshot, brief, assessment)
    assessment["signature"] = signature
    assessment["question"] = material["question"]
    addressed = {key for row in assessment["results"] for key in row["question_ids"]}
    assessment["unanswered"] = [q["statement"] for q in material["questions"]
                                 if q["question_id"] not in addressed]
    review = (previous or {}).get("argument_review") or {}
    if assessment["ready"] and review.get("signature") == signature:
        assessment["argument_review"] = review
        if review.get("decision") == "passed" and not argument_passed(assessment):
            assessment.pop("argument_review")
    if previous and previous.get("signature") == signature and previous.get("next_step"):
        assessment["next_step"] = previous["next_step"]
    assessment["can_draft"] = argument_passed(assessment)
    return assessment, material


def argument_passed(assessment):
    review = assessment.get("argument_review") or {}
    if not (assessment.get("ready") and assessment.get("signature")
            and review.get("signature") == assessment["signature"] and review.get("decision") == "passed"):
        return False
    # Reuse the same schema and exact claim/basis checks for restored receipts.
    try:
        validated = adjudicate(validate_argument(review, assessment), review)
    except ValueError:
        return False
    return validated["decision"] == "passed" and validated["argument"] == review["argument"]


def report_markdown(assessment):
    """Short research record, separate from the manuscript even when no paper is possible."""
    review = assessment.get("argument_review") or {}
    lines = ["# 研究成果与未决问题", "", assessment.get("question", ""), "",
             "本记录用于复核研究过程，不代表论文已通过审阅。", "",
             "## 已核验成果", ""]
    for result in assessment.get("results", []):
        refs = result["verification_ids"] + result["evidence_ids"]
        verdict = "已反驳" if result["status"] == "refuted" else "在所列条件下成立"
        lines.extend([f"### {result['claim_id']} v{result['claim_version']}", "",
                      result["statement"], "", f"{verdict}（{result['support_kind']}）",
                      "核验与证据记录 " + "、".join(refs), "", result.get("scope") or "", ""])
        if result.get("premises"):
            lines.extend(["前提", "", *["- " + text for text in result["premises"]], ""])
        if result.get("counterexample"):
            lines.extend(["可回代的反例", "", json.dumps(result["counterexample"], ensure_ascii=False), ""])
    if not assessment.get("results"):
        lines.extend(["当前没有可独立核验的核心成果，不能据此撰写全文。", ""])
    if review:
        lines.extend(["## 成稿前论证检查", "", review["reason"], ""])
        if argument_passed(assessment):
            for row in review["argument"]:
                lines.extend([f"### {row['claim_id']} v{row['claim_version']}", "",
                              row["contribution"], "", row["derivation"], "",
                              "适用条件与反例", "", row["boundary"], "", row["challenge"], ""])
    if assessment.get("unanswered"):
        lines.extend(["## 尚无已核验结果直接对应的研究问题", ""])
        lines.extend("- " + q for q in assessment["unanswered"])
    if assessment.get("gaps"):
        lines.extend(["## 未决问题", ""])
        for gap in assessment["gaps"]:
            lines.append(f"- {gap['claim_id']} {gap.get('statement', '')[:180]}")
            lines.extend("  - " + reason for reason in gap["reasons"])
    if assessment.get("next_step"):
        lines.extend(["", "## 下一步", "", assessment["next_step"]])
    return "\n".join(lines) + "\n"
