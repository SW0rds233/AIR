"""Candidate mechanism links for retrieval; splitting a chain establishes no truth."""
import ast
import re


def empirical_target(text: str) -> bool:
    """Bare formulas need symbolic checking, not a literature-support verdict."""
    if not isinstance(text, str) or not text.strip():
        return False
    if re.search(r"[\u4e00-\u9fff]", text):
        return True
    try:
        tree = ast.parse(text, mode="eval")
    except (SyntaxError, ValueError, RecursionError):
        return True
    return not any(isinstance(node, (ast.Compare, ast.BinOp, ast.Call)) for node in ast.walk(tree))


def mechanism_links(statement: str) -> list[str]:
    links = []
    for sentence in re.split(r"[；;。\n]", statement or ""):
        # A numeric series such as 13→18→33 describes measurements. Splitting
        # it creates truncated targets and can displace every real mechanism.
        start, parts = 0, []
        for arrow in re.finditer(r"→|⇒|->", sentence):
            if (re.search(r"\d\s*[%％‰°]?\s*$", sentence[:arrow.start()])
                    and re.match(r"\s*[+−-]?\d", sentence[arrow.end():])):
                continue
            parts.append(sentence[start:arrow.start()].strip())
            start = arrow.end()
        parts.append(sentence[start:].strip())
        for left, right in zip(parts, parts[1:]):
            if left and right:
                links.append(f"{left[-160:]} → {right[:160]}")
    return list(dict.fromkeys(links))[:8]


def evidence_targets(claim) -> dict[str, list[str]]:
    """Separate empirical premises from algebra; targets establish no support."""
    data = claim.model_dump() if hasattr(claim, "model_dump") else claim
    links = list(data.get("mechanism_links") or []) + mechanism_links(data.get("statement", ""))
    parameters = list(data.get("evidence_requirements") or [])
    if data.get("lhs") or data.get("rhs") or data.get("variable_domains"):
        parameters += list(data.get("premises") or [])
    if data.get("scope_conditions"):
        parameters.append(data["scope_conditions"])
    parameters = [text for text in parameters if empirical_target(text)]
    return {"mechanism_link": list(dict.fromkeys(links))[:8],
            "parameter_assumption": list(dict.fromkeys(parameters))[:12]}
