"""Atomic, secret-redacted trajectory snapshots in Harbor's logs directory."""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any


class Trajectory:
    def __init__(self, logs_dir: Path, secrets: tuple[str, ...] = ()):
        self.path = Path(logs_dir) / "trajectory.json"
        self._secrets = tuple(s for s in secrets if s)
        self._data: dict[str, Any] = {
            "schema_version": 1, "status": "running", "events": [],
            "usage": {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0}}
        self._flush()

    def _redact(self, value: Any) -> Any:
        if isinstance(value, str):
            for secret in self._secrets:
                value = value.replace(secret, "[REDACTED]")
            return value
        if isinstance(value, list):
            return [self._redact(v) for v in value]
        if isinstance(value, dict):
            return {self._redact(k): self._redact(v) for k, v in value.items()}
        return value

    def _flush(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        temporary = self.path.with_suffix(".json.tmp")
        temporary.write_text(json.dumps(self._redact(self._data), ensure_ascii=False,
                                       indent=2, allow_nan=False), encoding="utf-8")
        temporary.replace(self.path)

    def record(self, kind: str, **fields: Any) -> None:
        self._data["events"].append({"kind": kind, **fields})
        self._flush()

    def model_response(self, *, response_id: str, model: str, message: dict,
                       usage: dict[str, int], finish_reason: str | None,
                       purpose: str = "agent", request: dict[str, int] | None = None) -> None:
        for key in self._data["usage"]:
            self._data["usage"][key] += usage.get(key, 0) or 0
        self.record("model_response", response_id=response_id, model=model,
                    message=message, usage=usage, finish_reason=finish_reason, purpose=purpose,
                    request=request)

    def finish(self, status: str, **fields: Any) -> None:
        self._data.update(status=status, **fields)
        self._flush()

    def resume_after_gui_workflow(self) -> list[dict]:
        verified = [dict(event) for event in self._data["events"]
                    if event.get("kind") == "expense_verified"]
        self._data["status"] = "running"
        self._data.pop("note", None)
        self.record("gui_workflow_fallback", previously_verified=verified)
        return verified

    @property
    def usage(self) -> dict[str, int]:
        return dict(self._data["usage"])

