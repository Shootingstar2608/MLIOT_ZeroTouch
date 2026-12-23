"""Owner C: Inspect task workbook sheets/types without modifying source cells.

Scaffold only. Do not register a tool until its behavior has meaningful tests.
"""
from ..contracts import ToolContext


async def inspect_workbook(ctx: ToolContext, path: str) -> dict:
    """Inspect task workbook sheets/types without modifying source cells."""
    raise NotImplementedError("Owner C: implement files/spreadsheets.py in a feature PR")
