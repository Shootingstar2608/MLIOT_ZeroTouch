"""Task-local agent loop, usable with fakes without Harbor or a gateway."""
from __future__ import annotations

import asyncio
from dataclasses import asdict
import json
from typing import Any

from .config import AgentSettings
from .contracts import BudgetExceeded, ModelProtocolError, ToolContext, ToolResult
from .model_client import VNPTModelClient
from .prompts import SYSTEM_PROMPT
from .registry import ToolRegistry
from .trajectory import Trajectory


def _result_payload(result: ToolResult, limit: int) -> str:
    payload: dict[str, Any] = {"ok": result.ok, "data": result.data,
                               "error": asdict(result.error) if result.error else None}
    text = json.dumps(payload, ensure_ascii=False, allow_nan=False)
    if len(text) <= limit:
        return text
    return json.dumps({"ok": result.ok, "truncated": True,
                       "preview": text[:limit],
                       "hint": "Query a smaller range or save/inspect results in the task."},
                      ensure_ascii=False)


def _history_size(value: Any) -> int:
    # Base64 bytes are not text tokens. Use a conservative image allowance;
    # image resizing/cropping remains the document/desktop provider's job.
    if isinstance(value, dict):
        if value.get("type") == "image_url":
            return 16000
        return sum(len(str(k)) + _history_size(v) for k, v in value.items())
    if isinstance(value, list):
        return sum(_history_size(v) for v in value)
    return len(str(value))


def compact_history(messages: list[dict], max_chars: int) -> list[dict]:
    """Keep system, original task and complete recent turns, never orphan tools."""
    if _history_size(messages) <= max_chars:
        return messages
    groups: list[list[dict]] = []
    for message in messages[2:]:
        if message["role"] == "assistant" or not groups:
            groups.append([])
        groups[-1].append(message)
    kept: list[list[dict]] = []
    size = _history_size(messages[:2])
    for group in reversed(groups):
        amount = _history_size(group)
        if size + amount > max_chars:
            break
        kept.insert(0, group)
        size += amount
    if not kept:
        raise ModelProtocolError("Most recent complete turn exceeds the history limit")
    return [*messages[:2], *[message for group in kept for message in group]]


async def run_session(*, instruction: str, model: VNPTModelClient,
                      ctx: ToolContext, registry: ToolRegistry, trajectory: Trajectory,
                      settings: AgentSettings) -> str:
    messages = [{"role": "system", "content": SYSTEM_PROMPT},
                {"role": "user", "content": instruction}]
    try:
        for step in range(settings.max_steps):
            if ctx.remaining_seconds() <= 0:
                raise BudgetExceeded("Task deadline reached")
            messages = compact_history(messages, settings.max_history_chars)
            async with asyncio.timeout(ctx.remaining_seconds()):
                completion = await model.complete(messages, registry.schemas(), force_tool=(step == 0))
            raw = completion.message
            calls = raw.get("tool_calls") or []
            # Do not replay SDK-specific response-only fields as request messages.
            assistant = {k: raw[k] for k in ("role", "content", "tool_calls") if k in raw}
            assistant.setdefault("role", "assistant")
            if not calls:
                if completion.finish_reason == "length":
                    raise ModelProtocolError("Model reply was truncated; not task completion")
                if step == 0:
                    raise ModelProtocolError("Model stopped without observing or acting on the task")
                trajectory.finish("completed", steps=step + 1,
                                  note="Model stopped; task correctness is determined by grader")
                return "completed"
            ids = [call.get("id") for call in calls]
            if not all(isinstance(i, str) and i for i in ids) or len(ids) != len(set(ids)):
                raise ModelProtocolError("Invalid or duplicated tool call IDs")
            messages.append(assistant)
            image_parts = []
            for call in calls:
                fn = call.get("function") or {}
                result = await registry.invoke(fn.get("name", ""), fn.get("arguments", ""), ctx)
                payload = _result_payload(result, settings.max_tool_output_chars)
                trajectory.record("tool_result", step=step, tool_call_id=call["id"],
                                  name=fn.get("name"), result=payload,
                                  images=[{"mime_type": im.mime_type,
                                           "width": im.width, "height": im.height}
                                          for im in result.images])
                messages.append({"role": "tool", "tool_call_id": call["id"], "content": payload})
                image_parts.extend(im.message_part() for im in result.images)
            if image_parts:
                messages.append({"role": "user", "content": [
                    {"type": "text", "text": "Runtime images from the preceding tools:"},
                    *image_parts]})
        trajectory.finish("step_limit", steps=settings.max_steps)
        return "step_limit"
    except BudgetExceeded:
        trajectory.finish("deadline")
        return "deadline"
    except TimeoutError:
        trajectory.finish("deadline")
        return "deadline"
    except asyncio.CancelledError:
        trajectory.finish("cancelled")
        raise
    except Exception as exc:
        trajectory.record("error", error_type=type(exc).__name__, message=str(exc))
        trajectory.finish("error")
        raise

