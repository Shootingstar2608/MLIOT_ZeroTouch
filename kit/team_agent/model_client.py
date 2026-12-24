"""One async VNPT client per task; no hidden SDK retries or external models."""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any
from urllib.parse import urlsplit

from openai import AsyncOpenAI

from .budget import TaskBudget
from .config import ALLOWED_MODELS, AgentSettings
from .contracts import ImageInput, ImageResult, ModelProtocolError
from .trajectory import Trajectoryzz


@dataclass(frozen=True, slots=True)
class Completion:
    response_id: str
    message: dict[str, Any]
    finish_reason: str | None


class VNPTModelClient:
    def __init__(self, *, base_url: str, api_key: str, models: tuple[str, ...],
                 budget: TaskBudget, settings: AgentSettings, trajectory: Trajectory,
                 client: Any | None = None):
        parsed = urlsplit(base_url)
        if (parsed.scheme != "https" or parsed.hostname != "api.genai.vnpt.vn"
                or parsed.path.rstrip("/") != "/llm/v1" or parsed.username
                or parsed.password or parsed.query or parsed.fragment
                or parsed.port not in (None, 443)):
            raise ValueError("Use the competition's documented VNPT gateway")
        if not api_key or not models or set(models) - ALLOWED_MODELS:
            raise ValueError("A key and competition model list are required")
        self.models = models
        self._budget = budget
        self._settings = settings
        self._trajectory = trajectory
        self._client = client or AsyncOpenAI(base_url=base_url, api_key=api_key,
                                           max_retries=0, timeout=settings.request_timeout_sec)

    async def close(self) -> None:
        await self._client.close()

    async def complete(self, messages: list[dict], tools: list[dict] | None = None,
                       *, purpose: str = "agent", json_response: bool = False,
                       force_tool: bool = False) -> Completion:
        kwargs: dict[str, Any] = {
            "model": self.models[0], "messages": messages,
            "max_tokens": self._settings.max_tokens, "stream": False,
            "timeout": self._budget.limit(self._settings.request_timeout_sec)}
        if tools:
            kwargs.update(tools=tools, tool_choice="required" if force_tool else "auto",
                          parallel_tool_calls=False)
        if json_response:
            kwargs["response_format"] = {"type": "json_object"}
        # SDK infrastructure exceptions intentionally retain their original class.
        response = await self._client.chat.completions.create(**kwargs)
        if not response.id or not response.choices:
            raise ModelProtocolError("Gateway response is missing an ID or choice")
        choice = response.choices[0]
        raw = choice.message.model_dump(exclude_none=True)
        usage = response.usage.model_dump() if response.usage else {}
        self._trajectory.model_response(
            response_id=response.id, model=kwargs["model"], message=raw,
            usage={k: int(usage.get(k, 0) or 0) for k in
                   ("prompt_tokens", "completion_tokens", "total_tokens")},
            finish_reason=choice.finish_reason, purpose=purpose)
        return Completion(response.id, raw, choice.finish_reason)

    async def vision(self, images: list[ImageInput], prompt: str) -> ImageResult:
        import json

        if not images:
            raise ValueError("Vision requires at least one runtime image")
        result = await self.complete([
            {"role": "system", "content":
             'Read the provided images faithfully. Return JSON with "text" (string) '
             'and "uncertain_fields" (array of strings). Preserve Vietnamese accents, '
             'crossed-out text, ticks, crosses and stamps. Do not invent unreadable fields.'},
            {"role": "user", "content": [
                {"type": "text", "text": prompt}, *(im.message_part() for im in images)]}],
            purpose="vision", json_response=True)
        if result.finish_reason == "length":
            raise ModelProtocolError("Vision response was truncated")
        try:
            obj = json.loads(result.message.get("content") or "")
            text, uncertain = obj["text"], obj["uncertain_fields"]
            if not isinstance(text, str) or not isinstance(uncertain, list) or any(
                    not isinstance(x, str) for x in uncertain):
                raise ValueError("Invalid vision result types")
        except (ValueError, TypeError, KeyError) as exc:
            raise ModelProtocolError("Vision response does not match contract v1") from exc
        return ImageResult(text, uncertain)

