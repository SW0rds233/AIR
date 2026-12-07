"""Identity of the reader-facing manuscript, independent of task attempts."""
import hashlib
import json


def manuscript_identity(row: dict) -> dict:
    row = row.get("manuscript", row)
    content = {key: row.get(key, "") for key in ("title", "abstract", "keywords")}
    content["sections"] = [{
        "heading": section.get("heading", ""), "level": section.get("level", 1),
        "blocks": [{key: block.get(key) for key in
                    ("block_id", "role", "heading", "text", "math", "data", "refs", "ref_kinds")}
                   for block in section.get("blocks", [])],
    } for section in row.get("sections", [])]
    # Empty additions preserve legacy fingerprints; changed question scope must
    # invalidate the review of a previously narrower manuscript.
    if row.get("research_questions"):
        content["research_questions"] = row["research_questions"]
    if row.get("document_kind") and row["document_kind"] != "paper":
        content["document_kind"] = row["document_kind"]
    for section, original in zip(content["sections"], row.get("sections", [])):
        if original.get("question_ids"):
            section["question_ids"] = original["question_ids"]
        for block, source in zip(section["blocks"], original.get("blocks", [])):
            if source.get("pending_disclosure"):
                block["pending_disclosure"] = source["pending_disclosure"]
    digest = hashlib.sha256(json.dumps(content, ensure_ascii=False, sort_keys=True,
                                      separators=(",", ":")).encode("utf-8")).hexdigest()
    return {"manuscript_id": row.get("manuscript_id") or row.get("id") or "",
            "version": row.get("version", 1), "content_hash": digest}
