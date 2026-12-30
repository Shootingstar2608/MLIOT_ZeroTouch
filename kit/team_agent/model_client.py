"""One async VNPT client per task; no hidden SDK retries or external models."""
from __future__ import annotations

import asyncio
from dataclasses import dataclass
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
import json
import math
from random import uniform
from time import monotonic
from typing import Any
from urllib.parse import urlsplit

from openai import APITimeoutError, AsyncOpenAI, RateLimitError

from .budget import TaskBudget
from .config import ALLOWED_MODELS, AgentSettings
from .contracts import ImageInput, ImageResult, ModelProtocolError
from .trajectory import Trajectory
from .gateway_pacing import gateway_pacer

_RATE_LIMIT_BACKOFF_SECONDS = (5, 15, 45)
_MIN_RETRY_REQUEST_SECONDS = 2


def _retry_after_seconds(error: RateLimitError) -> float | None:
    headers = error.response.headers
    for name, scale in (("retry-after-ms", 0.001), ("retry-after", 1)):
        value = headers.get(name)
        if not value:
            continue
        try:
            seconds = float(value) * scale
        except ValueError:
            if name != "retry-after":
                continue
            try:
                until = parsedate_to_datetime(value)
                if until.tzinfo is None:
                    until = until.replace(tzinfo=timezone.utc)
                seconds = (until - datetime.now(timezone.utc)).total_seconds()
            except (ValueError, TypeError, OverflowError):
                continue
        if math.isfinite(seconds) and seconds >= 0:
            return seconds
    return None


def _request_size(messages: list[dict], tools: list[dict] | None) -> dict[str, int]:
    image_count = 0
    text_messages = []
    for message in messages:
        content = message.get("content")
        if isinstance(content, list):
            image_count += sum(part.get("type") == "image_url" for part in content)
            content = [part for part in content if part.get("type") != "image_url"]
            message = {**message, "content": content}
        text_messages.append(message)
    return {
        "message_text_bytes": len(json.dumps(text_messages, ensure_ascii=False).encode("utf-8")),
        "tool_schema_bytes": len(json.dumps(tools, ensure_ascii=False).encode("utf-8")) if tools else 0,
        "image_count": image_count,
    }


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
        if (parsed.scheme not in ("http", "https") or not parsed.hostname
                or parsed.username or parsed.password or parsed.query or parsed.fragment):
            raise ValueError("Harbor must provide a valid HTTP(S) model gateway URL")
        if not api_key or not models or set(models) - ALLOWED_MODELS:
            raise ValueError("A key and competition model list are required")
        self.models = models
        self._budget = budget
        self._settings = settings
        self._trajectory = trajectory
        self._web_pacer = gateway_pacer(base_url, api_key) if client is None else None
        self._pacer = None
        self._client = client or AsyncOpenAI(base_url=base_url, api_key=api_key,
                                           max_retries=0, timeout=settings.request_timeout_sec)

    def enable_web_pacing(self) -> None:
        """Opt in only for the Web workflow; preserve existing non-Web timing."""
        self._pacer = self._web_pacer

    async def close(self) -> None:
        await self._client.close()

    async def complete(self, messages: list[dict], tools: list[dict] | None = None,
                       *, purpose: str = "agent", json_response: bool = False,
                       force_tool: bool = False, record_content: bool = True,
                       retry_until_deadline: bool = False, model_name: str | None = None,
                       max_output_tokens: int | None = None) -> Completion:
        if model_name is not None and model_name not in ALLOWED_MODELS:
            raise ValueError("Requested model is outside the competition model list")
        if model_name is not None and model_name not in self.models:
            raise ValueError("Requested model was not supplied in VNPTAI_MODELS")
        if max_output_tokens is not None and (type(max_output_tokens) is not int or not 1 <= max_output_tokens <= 8192):
            raise ValueError('Invalid per-request output token allowance')
        kwargs: dict[str, Any] = {
            "model": model_name or self.models[0], "messages": messages,
            "max_tokens": max_output_tokens or self._settings.max_tokens, "stream": False}
        if tools:
            kwargs.update(tools=tools, tool_choice="required" if force_tool else "auto",
                          parallel_tool_calls=False)
        if json_response:
            kwargs["response_format"] = {"type": "json_object"}
        request_size = _request_size(messages, tools)
        response, attempts = await self._request(
            kwargs, purpose, request_size, retry_until_deadline=retry_until_deadline)
        if not response.id or not response.choices:
            raise ModelProtocolError("Gateway response is missing an ID or choice")
        choice = response.choices[0]
        raw = choice.message.model_dump(exclude_none=True)
        usage = response.usage.model_dump() if response.usage else {}
        self._trajectory.model_response(
            response_id=response.id, model=kwargs["model"],
            message=raw if record_content else {"role": raw.get("role", "assistant")},
            usage={k: int(usage.get(k, 0) or 0) for k in
                   ("prompt_tokens", "completion_tokens", "total_tokens")},
            finish_reason=choice.finish_reason, purpose=purpose,
            request={**request_size, "attempts": attempts})
        return Completion(response.id, raw, choice.finish_reason)

    async def _request(self, kwargs: dict[str, Any], purpose: str,
                       request_size: dict[str, int], *, retry_until_deadline: bool) -> tuple[Any, int]:
        started = monotonic()
        # Vision can run within a tool's own timeout. Share one request window
        # across its attempts, including the waits between them.
        window = (self._settings.request_timeout_sec if purpose == "vision" and not retry_until_deadline
                  else self._budget.remaining_seconds())
        rate_limits = 0
        timeout_retried = False
        for attempt in range(1, len(_RATE_LIMIT_BACKOFF_SECONDS) + 3):
            if self._pacer:
                await self._pacer.wait(lambda: min(self._budget.remaining_seconds(),
                                                 window - (monotonic() - started)))
            timeout = self._budget.limit(self._settings.request_timeout_sec)
            timeout = min(timeout, window - (monotonic() - started))
            try:
                response = await self._client.chat.completions.create(**kwargs, timeout=timeout)
                if self._pacer:
                    self._pacer.succeeded()
                return response, attempt
            except (RateLimitError, APITimeoutError) as error:
                elapsed = monotonic() - started
                remaining = min(self._budget.remaining_seconds(), window - elapsed)
                retry_after = None
                delay = None
                if isinstance(error, RateLimitError):
                    kind = "model_rate_limit"
                    retry_after = _retry_after_seconds(error)
                    if rate_limits < len(_RATE_LIMIT_BACKOFF_SECONDS):
                        delay = (max(0.5, retry_after) if retry_after is not None
                                 else _RATE_LIMIT_BACKOFF_SECONDS[rate_limits] + uniform(0, 1))
                    rate_limits += 1
                else:
                    kind = "model_timeout"
                    if not timeout_retried:
                        delay = 1 + uniform(0, 1)
                        timeout_retried = True
                if delay is None:
                    reason = "retry_limit"
                else:
                    reason = "retry" if remaining >= delay + _MIN_RETRY_REQUEST_SECONDS else "deadline"
                self._trajectory.record(
                    kind, purpose=purpose, model=kwargs["model"], attempt=attempt,
                    elapsed_seconds=round(elapsed, 3),
                    remaining_seconds=round(max(remaining, 0), 3), retry_after_seconds=retry_after,
                    delay_seconds=round(delay, 3) if delay is not None else None,
                    outcome=reason, **request_size)
                if reason != "retry":
                    raise
                if self._pacer and isinstance(error, RateLimitError):
                    self._pacer.limited(delay)
                await asyncio.sleep(delay)
                if min(self._budget.remaining_seconds(), window - (monotonic() - started)) <= 0:
                    raise
        raise AssertionError("Model request loop exceeded the attempt limit")

    async def vision(self, images: list[ImageInput], prompt: str) -> ImageResult:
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

