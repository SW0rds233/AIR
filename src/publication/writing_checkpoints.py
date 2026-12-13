"""Persist draft work separately from the canonical, reviewable manuscript."""
from __future__ import annotations

import hashlib
import json
from copy import deepcopy

VERSION = "section-draft/v1"


class DraftInterrupted(RuntimeError):
    def __init__(self, reason: str, progress: dict):
        super().__init__(reason)
        self.progress = progress


def drafting_signature(packet) -> str:
    # Exclude generated packet IDs and runtime clocks. Changed sources, claims,
    # requirements or prior manuscript invalidate earlier work deliberately.
    fields = ("main_question", "original_request", "research_questions", "output_language", "deliverables",
              "claims", "models", "obligations", "verifications", "validations", "sources", "figures",
              "review_issues", "prior_manuscript", "unresolved", "input_versions",
              "argument_signature", "argument")
    body = {key: getattr(packet, key) for key in fields}
    return hashlib.sha256(json.dumps({"schema": VERSION, "inputs": body}, ensure_ascii=False,
                                     sort_keys=True, default=str).encode("utf-8")).hexdigest()


class WritingCheckpointService:
    def __init__(self, store=None, *, problem_id="", run_id=""):
        self.store, self.problem_id, self.run_id = store, problem_id, run_id
        self.memory = {}

    def _id(self, signature):
        value = ":".join((self.problem_id, self.run_id, signature))
        return "writecp-" + hashlib.sha256(value.encode()).hexdigest()[:24]

    def load(self, signature):
        row = self.store.get("writing_checkpoint", self._id(signature)) if self.store is not None else self.memory.get(signature)
        if row and row.get("schema") == VERSION and row.get("signature") == signature:
            return deepcopy(row.get("draft") or {})
        return {}

    def save(self, signature, draft):
        row = {"schema": VERSION, "signature": signature, "problem_id": self.problem_id,
               "run_id": self.run_id, "draft": deepcopy(draft)}
        if self.store is not None:
            self.store.put("writing_checkpoint", self._id(signature), row)
        else:
            self.memory[signature] = row


def checkpoint_progress(signature, draft):
    return {"signature": signature, "completed": len(draft.get("sections") or []),
            "total": len(draft.get("outline") or []),
            "outline_completed": bool(draft.get("outline")), "metadata_completed": bool(draft.get("meta"))}
