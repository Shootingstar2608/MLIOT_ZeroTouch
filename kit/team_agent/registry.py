"""Provider composition and validation. Only A edits this integration file."""
from __future__ import annotations

import asyncio
import inspect
import json
import math
import re

from jsonschema import Draft202012Validator, ValidationError
from openai import APIError

from .contracts import BudgetExceeded, ToolContext, ToolResult, ToolSpec


class ToolRegistry:
    def __init__(self, specs: list[ToolSpec]):
        self._tools: dict[str, ToolSpec] = {}
        self._validators: dict[str, Draft202012Validator] = {}
        for spec in specs:
            if not re.fullmatch(r"(?:core|doc|file|web|desktop)_[a-z0-9_]+", spec.name):
                raise ValueError(f"Invalid tool name: {spec.name}")
            if spec.name in self._tools:
                raise ValueError(f"Duplicate tool name: {spec.name}")
            if (not inspect.iscoroutinefunction(spec.handler)
                    or not math.isfinite(spec.timeout_sec) or spec.timeout_sec <= 0):
                raise ValueError("Handlers must be async and have a positive timeout")
            Draft202012Validator.check_schema(spec.parameters)
            if spec.parameters.get("type") != "object":
                raise ValueError("Tool input schema must describe an object")
            self._tools[spec.name] = spec
            self._validators[spec.name] = Draft202012Validator(spec.parameters)

    def schemas(self) -> list[dict]:
        return [spec.api_schema() for spec in self._tools.values()]

    async def invoke(self, name: str, arguments: str, ctx: ToolContext) -> ToolResult:
        if name not in self._tools:
            return ToolResult.failure("UNKNOWN_TOOL", f"Unknown tool: {name}")
        try:
            args = json.loads(arguments)
            self._validators[name].validate(args)
        except (ValueError, TypeError, ValidationError) as exc:
            return ToolResult.failure("INVALID_ARGUMENTS", str(exc)[:800])
        remaining = ctx.remaining_seconds()
        if remaining <= 0:
            raise BudgetExceeded("No time left for another tool")
        spec = self._tools[name]
        try:
            async with asyncio.timeout(min(remaining, spec.timeout_sec)):
                result = await spec.handler(args)
                if not isinstance(result, ToolResult):
                    raise TypeError("Tool must return ToolResult")
                # Fail here rather than corrupt the next model request/trajectory.
                json.dumps(result.data, allow_nan=False)
                return result
        except (BudgetExceeded, APIError):
            raise
        except TimeoutError:
            return ToolResult.failure("TOOL_TIMEOUT", "Tool deadline exceeded")
        except Exception as exc:
            return ToolResult.failure("TOOL_ERROR", str(exc)[:800])


def build_registry(ctx: ToolContext, *, sales_report: bool = False, screen_only: bool = False,
                   x11_gui: bool = False, instruction: str = "",
                   workbook_edit: bool = False) -> ToolRegistry:
    from .terminal_tools import build_tools as core
    from .documents import build_tools as documents
    from .files import build_tools as files
    from .web import build_sales_tool, build_tools as web
    from .desktop import build_tools as desktop

    if sales_report:
        return ToolRegistry([*(tool for tool in documents(ctx) if tool.name == "doc_read_pdf"),
                             build_sales_tool(ctx)])
    if screen_only:
        return ToolRegistry([*desktop(ctx, observe_actions=True, action_sequences=True,
                                      annotate_grid=True, zoom_and_calc=True, normalized_coords=True),
                             *(tool for tool in files(ctx) if tool.name == "file_write_output")])
    if x11_gui:
        needed = []
        if re.search(r"/app/files/[^\s`'\"]+\.pdf\b", instruction, re.I):
            needed.extend(tool for tool in documents(ctx) if tool.name == "doc_read_pdf")
        if re.search(r"/app/output/[^\s`'\"]+\.(?:json|csv|xlsx)\b", instruction, re.I):
            needed.extend(tool for tool in files(ctx) if tool.name == "file_write_output")
        return ToolRegistry([*desktop(ctx, observe_actions=True, action_sequences=True,
                                      annotate_grid=True, zoom_and_calc=True, normalized_coords=True), *needed])
    if workbook_edit:
        return ToolRegistry([*core(ctx), *(tool for tool in files(ctx)
                                          if tool.name != "file_run_operation")])
    return ToolRegistry([tool for provider in (core, documents, files, web, desktop)
                         for tool in provider(ctx)])

