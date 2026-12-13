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
import re

REVIEW_BATCH_VERSION = "grounded-review-batches/v7"
REVIEW_PROMPT_CHARS = 28000
MAX_DIGEST_WINDOWS = 9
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
    material_ids: list[str] = field(default_factory=list)
    review_focus: dict = field(default_factory=dict)

    @property
    def key(self):
        return f"{self.kind}-{_hash(self.scope)[:20]}"

    @property
    def scope(self):
        return {"kind": self.kind, "segments": self.segments,
                "previous_issues": self.history, "consistency_digest": self.digests,
                **({"review_focus": self.review_focus} if self.review_focus else {}),
                **({"material_page": self.material_page} if self.material_page else {})}


def review_block_text(block: dict) -> str:
    """Keep prose, formula and raw structured values together, even if co-present."""
    parts = [str(block[key]) for key in ("text", "math", "pending_disclosure") if block.get(key)]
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
                if current and (length + len(part) > max_chars or len(current) >= MAX_DIGEST_WINDOWS):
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
        size = len(_json(row)) + 1  # Include the comma separating rows in the serialized array.
        if current and length + size > max_chars:
            groups.append(current)
            current, length = [], 0
        current.append(row)
        length += size
    if current:
        groups.append(current)
    return groups


def followup_batches(history: list[dict], digests: list[dict], *, max_global_chars=15000,
                     pending_blocks=frozenset(), prefix_length=None) -> list[ReviewBatch]:
    """Publish only pages whose final input is known, in manuscript order.

    A targeted history check needs every window of its target blocks. Untargeted
    checks need the whole manuscript map. Global groups use the same size-based
    packing on every resume; only the last group of a contiguous prefix can grow.
    """
    batches = []
    manuscript_blocks = pending_blocks | {row["block_id"] for row in digests}
    for rows in _pack(history, 6000):
        targets_by_issue = [{ref.get("id") for ref in row.get("affected_refs") or []
                             if isinstance(ref, dict)} & manuscript_blocks for row in rows]
        needs_full_map = not all(targets_by_issue)
        targets = set().union(*targets_by_issue)
        if pending_blocks and (needs_full_map or targets & pending_blocks):
            continue
        relevant = digests if needs_full_map else [row for row in digests if row.get("block_id") in targets]
        batches.append(ReviewBatch("history", history=rows, digests=relevant))
    # Two groups plus the system instructions, coverage map and figure/citation
    # metadata fit the usual prompt. Every pair is still reviewed.
    groups = _pack(digests[:prefix_length], max(1, max_global_chars // 2))
    if pending_blocks:
        groups = groups[:-1]
    if not pending_blocks and len(groups) <= 2:
        batches.append(ReviewBatch("global", digests=digests))
    else:
        # Every pair of digest groups is compared; no chapter disappears at a cap.
        for left, right in combinations(groups, 2):
            batches.append(ReviewBatch("global", digests=left + right))
    return batches


def passage_anchors(text: str) -> list[str]:
    """Literal spans for compact, one-based sentence references in a review response."""
    sentences = re.split(r"(?<=[。！？；])|(?<=[.!?;])\s+|\n+", text)
    return [part.strip()[start:start + 160] for part in sentences if part.strip()
            for start in range(0, len(part.strip()), 160)]


def literal_review_quote(quote, text):
    """Restore typographic double quotes only when one exact original span matches."""
    if not isinstance(quote, str) or not quote or quote in text:
        return quote
    marks = str.maketrans({'“': '"', '”': '"'})
    original, requested = text.translate(marks), quote.translate(marks)
    offset = original.find(requested)
    if offset >= 0 and original.find(requested, offset + 1) < 0:
        return text[offset:offset + len(quote)]
    return quote


def normalize_batch_digests(batch: ReviewBatch, payload: dict) -> dict:
    """Resolve the reviewer's selected window and passage against the exact input."""
    rows = payload.get("consistency_digest")
    if batch.kind != "content" or not isinstance(rows, list):
        return payload
    normalized = []
    by_segment = {segment["segment_id"]: segment for segment in batch.segments}
    for row in rows:
        if isinstance(row, dict) and "window" in row:
            window, passage = row.get("window"), row.get("passage")
            statement = row.get("statement")
            row = {"window": window, "passage": passage, "statement": statement}
            if type(window) is int and 1 <= window <= len(batch.segments):
                segment = batch.segments[window - 1]
                choices = passage_anchors(segment["text"])
                if type(passage) is int and 1 <= passage <= len(choices):
                    row = {"segment_id": segment["segment_id"], "block_id": segment["block_id"],
                           "quoted_text": choices[passage - 1], "statement": statement}
        if isinstance(row, dict) and isinstance(row.get("segment_id"), str):
            segment = by_segment.get(row["segment_id"])
            if segment:
                row = {**row, "heading": segment.get("heading", "")}
                if row.get("block_id") == segment["block_id"] and "quoted_text" in row:
                    row["quoted_text"] = literal_review_quote(row["quoted_text"], segment["text"])
        normalized.append(row)
    return {**payload, "consistency_digest": normalized}


def digest_errors(batch: ReviewBatch, payload: dict) -> list[str]:
    if batch.kind != "content":
        return []
    rows = normalize_batch_digests(batch, payload).get("consistency_digest")
    if not isinstance(rows, list):
        return ["正文批次缺少供跨章节复核的 consistency_digest"]
    expected = {row["segment_id"]: row for row in batch.segments}
    errors, seen = [], set()
    normalize = lambda value: "".join(str(value or "").split())
    for row in rows:
        if not isinstance(row, dict):
            errors.append("一致性摘要不是结构化对象")
            continue
        key = row.get("segment_id")
        segment = expected.get(key) if isinstance(key, str) else None
        if (not segment or row.get("block_id") != segment["block_id"]
                or not normalize(row.get("quoted_text"))
                or normalize(row["quoted_text"]) not in normalize(segment["text"])
                or not isinstance(row.get("statement"), str) or not row["statement"].strip()):
            errors.append("一致性摘要未锚定本批正文窗口")
        elif key in seen:
            errors.append("一致性摘要重复覆盖同一正文窗口")
        else:
            seen.add(row["segment_id"])
    if set(expected) - seen:
        errors.append("一致性摘要未覆盖全部正文窗口")
    if len(_json(rows)) > 9000:
        errors.append("一致性摘要超过 9000 字符，须压缩摘要后复审")
    return errors


def review_evidence_rows(rows, versions, cited, scientific_rows):
    """Include every current reading and preserve records needed to resolve explicit references."""
    referenced = {key for key in cited if key}
    ids = {str(row[key]) for row in rows for key in ("id", "source_id") if row.get(key)}
    if ids:
        # Earlier claims cite source IDs inside a premise or an argument, not
        # always in a source_refs field. Operational read sets do not qualify.
        pattern = re.compile(r"(?<![a-zA-Z0-9_-])(?:" + "|".join(map(re.escape, sorted(ids))) + r")(?![a-zA-Z0-9_-])")
        for row in scientific_rows:
            referenced.update(pattern.findall(_json({k: v for k, v in row.items() if not k.startswith("_")})))
    selected = []
    for row in rows:
        claim = row.get("claim_id")
        old_binding = bool(claim) and row.get("claim_version", 1) != versions.get(claim)
        named = row.get("id") in referenced or row.get("source_id") in referenced
        if named or (claim in versions and not old_binding and not row.get("stale")):
            selected.append({**row, "stale": True} if old_binding else row)
    return selected


def review_signature(context, *, policy=None) -> str:
    from src.agents.review_state import latest_review_issues
    from src.publication.manuscript_state import manuscript_identity
    objects = context.objects
    manuscript = (objects.get("manuscript") or [{}])[-1]
    def scientific_fields(row):
        # Commits add operational provenance and may return rows in a different
        # order on resume. Neither changes the science viewed by a reviewer.
        return {key: value for key, value in row.items() if not key.startswith("_")}
    return _hash({"schema": REVIEW_BATCH_VERSION, "manuscript": manuscript_identity(manuscript),
        "manuscript_payload": scientific_fields(manuscript),
        "request": context.request, "policy": policy or {},
        "materials": {key: sorted((scientific_fields(row) for row in objects.get(key) or []), key=_json) for key in
            ("brief", "claim", "model", "evidence", "verification", "obligation", "figure")},
        "history": latest_review_issues(objects.get("review_issue") or [])})


def page_input_hash(prompt, identity, policy):
    return _hash([REVIEW_BATCH_VERSION, prompt, identity, policy])


def library_revision(topics):
    """A mutable local read/search needs a stricter checkpoint than a prompt-only answer."""
    from pathlib import Path
    from src.kb.store import default_db_path
    from src.rag.vector_store import persist_directory

    paths = [default_db_path(topic) for topic in topics]
    paths.append(Path(persist_directory()) / "chroma.sqlite3")
    stamps = []
    for db in paths:
        for path in (db, Path(str(db) + "-wal")):
            try:
                stat = path.stat()
                # A read-only SQLite connection may create an empty WAL.
                # With no frames it contains no library updates. Keep every
                # nonempty WAL and the main database stamp in the signature.
                if path != db and stat.st_size == 0:
                    stamps.append((str(path), None))
                else:
                    stamps.append((str(path), stat.st_size, stat.st_mtime_ns))
            except FileNotFoundError:
                stamps.append((str(path), None))
    return _hash(stamps)


class ReviewCheckpointService:
    """Stores operational progress; never commits a scientific claim or issue."""
    def __init__(self, *, store=None, problem_id="", run_id=""):
        self.store, self.problem_id, self.run_id = store, problem_id, run_id

    def _id(self, signature, batch):
        return "rvbatch-" + _hash([self.problem_id, self.run_id, signature, batch.key])[:32]

    def load(self, signature: str, batch: ReviewBatch, *, draft=False) -> dict | None:
        if self.store is None:
            return None
        row = self.store.get("review_checkpoint", self._id(signature, batch))
        if (row and row.get("signature") == signature and row.get("batch_id") == batch.key
                and row.get("schema") == REVIEW_BATCH_VERSION
                and bool(row.get("draft")) == draft):
            return row.get("response")
        return None

    def save(self, signature: str, batch: ReviewBatch, response: dict, *, draft=False):
        if self.store is not None:
            self.store.put("review_checkpoint", self._id(signature, batch), {
                "schema": REVIEW_BATCH_VERSION, "signature": signature, "batch_id": batch.key,
                "problem_id": self.problem_id, "run_id": self.run_id,
                "scope": batch.scope, "response": response, "draft": draft})

    def failure(self, signature, batch, epoch):
        if self.store is None:
            return {}
        row = self.store.get("review_page_failure", self._id(signature, batch)) or {}
        # Older failure counts compared only the diagnostic text. They must not
        # prevent the field-aware repair from examining an existing paid draft.
        return row if row.get("epoch") == epoch and isinstance(row.get("remaining"), list) else {}

    def record_failure(self, signature, batch, epoch, reasons, blockers, *, saved_draft=False):
        previous = self.failure(signature, batch, epoch)
        fingerprint = _hash([sorted(set(reasons)), sorted(set(blockers))])
        remaining = sorted(set(blockers))
        # An unreadable reply has no inspectable fields. It must never count
        # as fewer blockers than a paid draft with a missing quote. Conversely,
        # the first usable draft after a parse failure needs its own repair.
        old = set(previous.get("remaining", []))
        advanced = ("receipt" not in remaining and (
            saved_draft if "receipt" in old else set(remaining) < old))
        count = 1 if advanced else previous.get("count", 0) + 1
        row = {"run_id": self.run_id, "problem_id": self.problem_id, "batch_id": batch.key,
               "epoch": epoch, "fingerprint": fingerprint, "count": count, "reasons": reasons,
               "remaining": remaining, "draft_advanced": bool(advanced and saved_draft)}
        if self.store is not None:
            self.store.put("review_page_failure", self._id(signature, batch), row)
        return row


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
        "scope_notes": [note for row in responses for note in row.get("scope_notes") or []],
        "unresolved_decisions": [item for row in responses for item in row.get("unresolved_decisions") or []],
        "unresolved": list(dict.fromkeys(str(note) for row in responses for note in row.get("unresolved") or []))}
