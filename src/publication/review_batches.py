"""Bounded review work and exact-input checkpoints, separate from research conclusions.

Content windows are lossless. History is never sliced off to fit a prompt. The
global pass sees grounded digests of all content, in pairwise groups when needed.
Only the caller can certify a batch response and write its checkpoint.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from hashlib import sha256
from itertools import combinations
import json

REVIEW_BATCH_VERSION = "grounded-review-batches/v4"
REVIEW_PROMPT_CHARS = 28000
FRONT_MATTER_BLOCKS = {"title": "blk-manuscript-title", "abstract": "blk-manuscript-abstract"}


def _json(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, default=str)


def _hash(value):
    return sha256(_json(value).encode("utf-8")).hexdigest()


@dataclass
class ReviewBatch:
    kind: str
    segments: list[dict] = field(default_factory=list)
    history: list[dict] = field(default_factory=list)
    digests: list[dict] = field(default_factory=list)
    material_page: int = 0

    @property
    def key(self):
        return f"{self.kind}-{_hash(self.scope)[:20]}"

    @property
    def scope(self):
        return {"kind": self.kind, "segments": self.segments,
                "previous_issues": self.history, "consistency_digest": self.digests,
                **({"material_page": self.material_page} if self.material_page else {})}


def review_block_text(block: dict) -> str:
    """Keep prose, formula and raw structured values together, even if co-present."""
    parts = [str(block[key]) for key in ("text", "math") if block.get(key)]
    if block.get("data"):
        parts.append("结构化数据：\n" + _json(block["data"]))
    return "\n".join(parts)


def plan_content_batches(manuscript: dict, *, max_chars: int = 6000) -> list[ReviewBatch]:
    max_chars = max(1000, max_chars)
    batches, current, length = [], [], 0
    front = [{"block_id": block_id, "text": manuscript[key], "refs": [], "ref_kinds": []}
             for key, block_id in FRONT_MATTER_BLOCKS.items() if manuscript.get(key)]
    sections = [{"heading": "标题与摘要", "blocks": front}, *(manuscript.get("sections") or [])]
    for section_index, section in enumerate(sections):
        for block_index, block in enumerate(section.get("blocks") or []):
            block_id = str(block.get("block_id") or f"unidentified-{section_index}-{block_index}")
            text = review_block_text(block)
            if not text:
                continue
            for start in range(0, len(text), max_chars):
                part = text[start:start + max_chars]
                if current and length + len(part) > max_chars:
                    batches.append(ReviewBatch("content", segments=current))
                    current, length = [], 0
                current.append({"segment_id": f"{block_id}:{start}:{start + len(part)}",
                    "block_id": block_id, "heading": section.get("heading", ""),
                    "offset": start, "text": part, "refs": block.get("refs") or [],
                    "ref_kinds": block.get("ref_kinds") or []})
                length += len(part)
    if current:
        batches.append(ReviewBatch("content", segments=current))
    return batches


def _pack(rows: list[dict], max_chars: int):
    groups, current, length = [], [], 0
    for row in rows:
        size = len(_json(row))
        if current and length + size > max_chars:
            groups.append(current)
            current, length = [], 0
        current.append(row)
        length += size
    if current:
        groups.append(current)
    return groups


def followup_batches(history: list[dict], digests: list[dict]) -> list[ReviewBatch]:
    batches = []
    for rows in _pack(history, 6000):
        targets = {ref.get("id") for row in rows for ref in row.get("affected_refs") or []
                   if isinstance(ref, dict)}
        relevant = [row for row in digests if row.get("block_id") in targets]
        # Unanchored historical issues need the manuscript-wide map, not omission.
        batches.append(ReviewBatch("history", history=rows, digests=relevant or digests))
    groups = _pack(digests, 4500)
    if len(groups) <= 2:
        batches.append(ReviewBatch("global", digests=digests))
    else:
        # Every pair of digest groups is compared; no chapter disappears at a cap.
        for left, right in combinations(groups, 2):
            batches.append(ReviewBatch("global", digests=left + right))
    return batches


def digest_errors(batch: ReviewBatch, payload: dict) -> list[str]:
    if batch.kind != "content":
        return []
    rows = payload.get("consistency_digest")
    if not isinstance(rows, list):
        return ["正文批次缺少供跨章节复核的 consistency_digest"]
    expected = {row["segment_id"]: row for row in batch.segments}
    errors, seen = [], set()
    normalize = lambda value: "".join(str(value or "").split())
    for row in rows:
        if not isinstance(row, dict):
            errors.append("一致性摘要不是结构化对象")
            continue
        segment = expected.get(row.get("segment_id"))
        if (not segment or row.get("block_id") != segment["block_id"]
                or not normalize(row.get("quoted_text"))
                or normalize(row["quoted_text"]) not in normalize(segment["text"])
                or not str(row.get("statement") or "").strip()):
            errors.append("一致性摘要未锚定本批正文窗口")
        else:
            seen.add(row["segment_id"])
    if set(expected) - seen:
        errors.append("一致性摘要未覆盖全部正文窗口")
    if len(_json(rows)) > 9000:
        errors.append("一致性摘要超过 9000 字符，须压缩摘要后复审")
    return errors


def review_signature(context, *, policy=None) -> str:
    from src.agents.review_state import latest_review_issues
    from src.publication.manuscript_state import manuscript_identity
    objects = context.objects
    manuscript = (objects.get("manuscript") or [{}])[-1]
    return _hash({"schema": REVIEW_BATCH_VERSION, "manuscript": manuscript_identity(manuscript),
        "manuscript_payload": manuscript,
        "request": context.request, "policy": policy or {},
        "materials": {key: objects.get(key) or [] for key in
            ("brief", "claim", "model", "evidence", "verification", "obligation", "figure")},
        "history": latest_review_issues(objects.get("review_issue") or [])})


class ReviewCheckpointService:
    """Stores operational progress; never commits a scientific claim or issue."""
    def __init__(self, *, store=None, problem_id="", run_id=""):
        self.store, self.problem_id, self.run_id = store, problem_id, run_id

    def _id(self, signature, batch):
        return "rvbatch-" + _hash([self.problem_id, self.run_id, signature, batch.key])[:32]

    def load(self, signature: str, batch: ReviewBatch) -> dict | None:
        if self.store is None:
            return None
        row = self.store.get("review_checkpoint", self._id(signature, batch))
        if (row and row.get("signature") == signature and row.get("batch_id") == batch.key
                and row.get("schema") == REVIEW_BATCH_VERSION):
            return row.get("response")
        return None

    def save(self, signature: str, batch: ReviewBatch, response: dict):
        if self.store is not None:
            self.store.put("review_checkpoint", self._id(signature, batch), {
                "schema": REVIEW_BATCH_VERSION, "signature": signature, "batch_id": batch.key,
                "problem_id": self.problem_id, "run_id": self.run_id,
                "scope": batch.scope, "response": response})


def aggregate_responses(responses: list[dict]) -> dict:
    categories = ("science", "fidelity", "citation", "readability", "figure", "completeness")
    scores = {key: min(row["category_scores"][key] for row in responses
                       if isinstance(row.get("category_scores", {}).get(key), (int, float)))
              for key in categories if any(isinstance(row.get("category_scores", {}).get(key),
                                                       (int, float)) for row in responses)}
    return {"issues": [issue for row in responses for issue in row.get("issues") or []],
        "category_scores": scores,
        "category_notes": {key: "各已完成批次取最低分；" + "；".join(dict.fromkeys(
            str(row.get("category_notes", {}).get(key) or "") for row in responses
            if row.get("category_notes", {}).get(key))) for key in scores},
        "previous_issue_checks": [check for row in responses for check in row.get("previous_issue_checks") or []],
        "unresolved": list(dict.fromkeys(str(note) for row in responses for note in row.get("unresolved") or []))}
