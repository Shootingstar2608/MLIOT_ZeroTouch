"""Public integration contract v1. A owns changes; B-E depend only on this file.

Provider modules export build_tools(ctx) -> list[ToolSpec]. No provider may
create a model client, access host task data, or manage the conversation loop.
"""
from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any, Protocol

CONTRACT_VERSION = 1


@dataclass(frozen=True, slots=True)
class ExecResult:
    exit_code: int
    stdout: str = ""
    stderr: str = ""


@dataclass(frozen=True, slots=True)
class ImageInput:
    mime_type: str
    data_base64: str
    width: int
    height: int

    def __post_init__(self) -> None:
        if self.mime_type not in {"image/png", "image/jpeg", "image/webp"}:
            raise ValueError("Unsupported image MIME type")
        if self.width <= 0 or self.height <= 0 or not self.data_base64:
            raise ValueError("Image dimensions and content are required")

    def message_part(self) -> dict[str, Any]:
        return {"type": "image_url", "image_url": {
            "url": f"data:{self.mime_type};base64,{self.data_base64}"}}


@dataclass(frozen=True, slots=True)
class ImageResult:
    text: str
    uncertain_fields: list[str] = field(default_factory=list)


@dataclass(frozen=True, slots=True)
class ToolError:
    code: str
    message: str
    retryable: bool = False


@dataclass(slots=True)
class ToolResult:
    ok: bool
    data: dict[str, Any] = field(default_factory=dict)
    error: ToolError | None = None
    images: list[ImageInput] = field(default_factory=list)

    def __post_init__(self) -> None:
        if self.ok == (self.error is not None):
            raise ValueError("Successful results have no error; failed results require one")

    @classmethod
    def failure(cls, code: str, message: str, *, retryable: bool = False) -> ToolResult:
        return cls(False, error=ToolError(code, message, retryable))


ToolHandler = Callable[[dict[str, Any]], Awaitable[ToolResult]]


@dataclass(frozen=True, slots=True)
class ToolSpec:
    name: str
    description: str
    parameters: dict[str, Any]
    handler: ToolHandler
    timeout_sec: float = 30.0

    def api_schema(self) -> dict[str, Any]:
        return {"type": "function", "function": {
            "name": self.name, "description": self.description,
            "parameters": self.parameters}}


class ToolContext(Protocol):
    async def exec(self, command: str, timeout_sec: float = 30.0) -> ExecResult: ...
    async def upload_file(self, local_path: str, task_path: str) -> None: ...
    async def download_file(self, task_path: str, local_path: str) -> None: ...
    async def vision(self, images: list[ImageInput], prompt: str) -> ImageResult: ...
    def remaining_seconds(self) -> float: ...


class BudgetExceeded(TimeoutError):
    """The task's own operation budget is exhausted."""


class ModelProtocolError(RuntimeError):
    """A response cannot safely be used as a chat completion."""

