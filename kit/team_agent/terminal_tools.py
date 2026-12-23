"""Minimal working baseline: commands run in the task, never on the host."""
from .contracts import ToolContext, ToolResult, ToolSpec


def build_tools(ctx: ToolContext) -> list[ToolSpec]:
    async def shell(arguments: dict) -> ToolResult:
        result = await ctx.exec(arguments["command"], timeout_sec=arguments.get("timeout_sec", 30))
        return ToolResult(True, {"exit_code": result.exit_code,
                                 "stdout": result.stdout, "stderr": result.stderr})

    return [ToolSpec(
        "core_run_shell",
        "Run a shell command inside this task's container. Read task inputs, run code, "
        "or create the required output. Respect the instruction's allowed paths, "
        "services and immutable sources. A nonzero exit code is not success.",
        {"type": "object", "properties": {
            "command": {"type": "string", "minLength": 1},
            "timeout_sec": {"type": "number", "exclusiveMinimum": 0, "maximum": 60}},
         "required": ["command"], "additionalProperties": False},
        shell, timeout_sec=65)]
