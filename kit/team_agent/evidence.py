"""Keep task observations accessible without replaying every large tool result."""
from __future__ import annotations

import json
from pathlib import PurePosixPath

from .contracts import ToolResult, ToolSpec
from .registry import ToolRegistry


class TaskEvidence:
    def __init__(self):
        self.entries: dict[str, tuple[str, str]] = {}
        self.notes: dict[str, str] = {}
        self.observation_ids: dict[str, str] = {}
        self.reads: dict[tuple[str, str], ToolResult] = {}

    def registry(self) -> ToolRegistry:
        return ToolRegistry([ToolSpec(
            "core_recall_evidence",
            "Recover a prior text observation by evidence_id, optionally paged by offset. "
            "Provide note to record a confirmed field, its page, or a remaining uncertainty for that evidence.",
            {"type": "object", "properties": {
                "evidence_id": {"type": "string", "pattern": "^e[0-9]+$"},
                "offset": {"type": "integer", "minimum": 0},
                "note": {"type": "string", "minLength": 1, "maxLength": 350},
            }, "required": ["evidence_id"], "additionalProperties": False},
            self.recall,
        )])

    def capture(self, call_id: str, function: dict, result: ToolResult, payload: str) -> str | None:
        if not result.ok or result.images or len(payload) < 600 or function["name"] == "core_recall_evidence":
            return None
        args = json.loads(function["arguments"])
        target = args.get("path")
        label = function["name"]
        if isinstance(target, str):
            label += " " + PurePosixPath(target).as_posix()[:160]
            if args.get("pages"):
                label += f" pages={str(args['pages'])[:50]}"
        ident = f"e{len(self.entries) + 1}"
        self.entries[ident] = (label, payload)
        self.observation_ids[call_id] = ident
        return ident

    @staticmethod
    def read_key(function: dict) -> tuple[str, str] | None:
        name = function.get("name")
        if name not in {"doc_read_pdf", "doc_read_image"}:
            return None
        try:
            args = json.loads(function.get("arguments", ""))
        except (TypeError, ValueError):
            return None
        if not isinstance(args, dict):
            return None
        path = args.get("path")
        if not isinstance(path, str):
            return None
        logical = PurePosixPath(path)
        if ".." in logical.parts or logical.parts[:3] not in {
            ("/", "app", "files"), ("/", "app", "chia_se"),
        }:
            return None
        return name, json.dumps(args, sort_keys=True, ensure_ascii=False)

    def save_read(self, key: tuple[str, str], result: ToolResult) -> None:
        if (result.ok and result.data.get("text") and not result.data.get("uncertain_fields")
                and not result.data.get("unread_count")):
            self.reads[key] = result

    def mask(self, messages: list[dict], *, tail: int = 2) -> list[dict]:
        recent = [i for i, message in enumerate(messages) if message["role"] == "assistant"]
        boundary = recent[-tail] if len(recent) >= tail else len(messages)
        if len(recent) <= tail:
            return messages
        masked = []
        for i, message in enumerate(messages):
            ident = self.observation_ids.get(message.get("tool_call_id")) if message["role"] == "tool" else None
            if i < boundary and ident:
                label, _ = self.entries[ident]
                message = {**message, "content": json.dumps(
                    {"evidence_id": ident, "source": label, "archived": True}, ensure_ascii=False
                )}
            masked.append(message)
        return masked

    def index(self) -> str:
        limit = min(500, 6200 // max(1, len(self.entries)))
        return "\n".join(
            (f"{ident} {label}" + (f" — {self.notes[ident]}" if ident in self.notes else ""))[:limit]
            for ident, (label, _) in self.entries.items()
        )

    async def recall(self, args: dict) -> ToolResult:
        ident = args["evidence_id"]
        if ident not in self.entries:
            return ToolResult.failure("UNKNOWN_EVIDENCE", "Evidence ID is absent from this task")
        label, payload = self.entries[ident]
        if note := args.get("note"):
            self.notes[ident] = note
            if "offset" not in args:
                return ToolResult(True, {"evidence_id": ident, "source": label, "note_saved": True})
        offset = args.get("offset", 0)
        stop = offset + 2000
        return ToolResult(True, {"evidence_id": ident, "source": label, "text": payload[offset:stop],
                                 "next_offset": stop if stop < len(payload) else None})
