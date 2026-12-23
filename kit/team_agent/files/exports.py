"""Owner C: Validate and write the requested JSON/CSV/XLSX inside the task.

Scaffold only. Do not register a tool until its behavior has meaningful tests.
"""
from ..contracts import ToolContext


async def write_output(ctx: ToolContext, path: str, format_name: str, data: dict) -> dict:
    """Validate and write the requested JSON/CSV/XLSX inside the task."""
    raise NotImplementedError("Owner C: implement files/exports.py in a feature PR")
