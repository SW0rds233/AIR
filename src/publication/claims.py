"""Shared wording guard: a proof assertion is not a verification certificate."""
import re


def discloses_pending_claim(text: str) -> bool:
    return bool(re.search(
        r'待核验|尚未.{0,12}核验|未经.{0,12}核验|未完成.{0,12}核验|待检验(?:的)?(?:命题|预测|候选)|'
        r'(?:条件性推论|条件性结论).{0,8}(?:而非|并非)(?:经验|实证)结论|'
        r'\b(?:remain(?:s)? unverified|pending verification|untested hypothesis)\b',
        text, re.I))


def pending_claim_note(kinds: set[str], language: str) -> str:
    english = language.lower() in {"en", "english", "英语", "英文"} or language.lower().startswith("en-")
    labels = {"scope_check": ("适用范围", "scope"), "control_confound": ("混杂因素", "confounding"),
              "evidence_support": ("证据支持程度", "supporting evidence"),
              "predictive_validation": ("预测表现", "predictive validity")}
    scopes = [label[english] for kind, label in labels.items() if kind in kinds]
    if english:
        return "Pending verification: " + (", ".join(scopes) or "claims discussed here") + "."
    return "有关推论的" + ("、".join(scopes) or "成立条件") + "仍待核验。"


def anchored_science_findings(blocks, issues):
    return _anchored_findings(blocks, issues, "science", {"revise_text"})


def anchored_citation_findings(blocks, issues):
    return _anchored_findings(blocks, issues, "citation",
                              {"verify_source", "replace_source", "revise_citation", "withdraw_citation", "revise_text", "research"})


def _anchored_findings(blocks, issues, category, actions):
    """Locate an open substantive correction by its original quote in the named block."""
    by_id = {block.block_id: "".join((block.text + "\n" + block.math).split()) for block in blocks}
    matches = []
    for issue in issues:
        if (issue.get("category") != category or issue.get("severity") not in {"major", "blocking"}
                or issue.get("repair_action") not in actions
                or issue.get("status", "open") not in {"open", "not_rechecked"}):
            continue
        quote = "".join(str(issue.get("quoted_text") or "").split())
        if not quote:
            continue
        for ref in issue.get("affected_refs") or []:
            block_id = ref.get("id") if isinstance(ref, dict) else None
            if block_id in by_id and quote in by_id[block_id]:
                matches.append((block_id, issue))
    return matches


_PROOF_ASSERTION = re.compile(
    r"我们证明|已(?:经)?(?:完成|完整)?证明|已被完整证明|完整证明了|严格证明|证明了|归约成立|"
    r"必定成立|必然成立|\bqed\b|we (?:have )?(?:prove[d]?|establish)|has been proven", re.I)
_NEGATION = re.compile(
    r"(?:尚未|未能|不能|不得|不声称|不作为|不视作|不视为|不算作|不作|并非|不是|不代表|没有|尚无|未见|缺乏|"
    r"不(?:应|宜|能|可)?(?:写作|表述为|称为|记为|当作|视为))"
    r"[^，,。；;\n但却而]{0,80}$", re.I)
_REQUIREMENT = re.compile(r"(?:须|需|(?<![效反响适对供])应|必须|要求|请)\s*(?:给出|提供|完成)?\s*$")


def asserts_completed_proof(text: str) -> bool:
    for clause in re.split(r"[。；;\n，,]", str(text or "")):
        for match in _PROOF_ASSERTION.finditer(clause):
            prefix = clause[:match.start()]
            if match.group() in {"必定成立", "必然成立"} and re.search(r"不(?:再)?\s*$", prefix):
                continue
            if not _NEGATION.search(prefix) and not _REQUIREMENT.search(prefix):
                return True
    return False
