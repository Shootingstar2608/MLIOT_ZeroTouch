"""The sole bridge from team tools to Harbor's task environment."""
from __future__ import annotations

import asyncio
import math
from pathlib import Path, PurePosixPath
from typing import Any

from .budget import TaskBudget
from .contracts import ExecResult, ImageInput, ImageResult
from .model_client import VNPTModelClient


class HarborToolContext:
    def __init__(self, *, environment: Any, budget: TaskBudget,
                 model: VNPTModelClient, scratch_dir: Path):
        self._environment = environment
        self._budget = budget
        self._model = model
        self._scratch = scratch_dir.resolve()

    def remaining_seconds(self) -> float:
        return self._budget.remaining_seconds()

    async def exec(self, command: str, timeout_sec: float = 30.0) -> ExecResult:
        timeout = self._budget.limit(timeout_sec)
        # Harbor 0.27.0 uses return_code, not exit_code. Keep this detail here.
        async with asyncio.timeout(timeout):
            result = await self._environment.exec(
                command=command, timeout_sec=max(1, math.ceil(timeout)))
        return ExecResult(result.return_code, result.stdout or "", result.stderr or "")

    def _local_path(self, raw: str) -> Path:
        path = Path(raw).resolve()
        if not path.is_relative_to(self._scratch):
            raise ValueError("Host transfers are limited to this task's log scratch directory")
        return path

    @staticmethod
    def _task_path(raw: str) -> str:
        path = PurePosixPath(raw)
        if not path.is_absolute() or ".." in path.parts:
            raise ValueError("Task transfers require an absolute POSIX path without '..'")
        return str(path)

    async def upload_file(self, local_path: str, task_path: str) -> None:
        source = self._local_path(local_path)
        target = self._task_path(task_path)
        async with asyncio.timeout(self._budget.limit(30)):
            await self._environment.upload_file(source_path=source, target_path=target)

    async def download_file(self, task_path: str, local_path: str) -> None:
        source = self._task_path(task_path)
        target = self._local_path(local_path)
        target.parent.mkdir(parents=True, exist_ok=True)
        async with asyncio.timeout(self._budget.limit(30)):
            await self._environment.download_file(source_path=source, target_path=target)

    async def vision(self, images: list[ImageInput], prompt: str) -> ImageResult:
        return await self._model.vision(images, prompt)

