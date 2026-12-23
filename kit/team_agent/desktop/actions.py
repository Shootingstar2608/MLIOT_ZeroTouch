"""Owner E: Execute allowed input, preserve coordinate scale, and verify saved state.

Scaffold only. Do not register a tool until its behavior has meaningful tests.
"""
from ..contracts import ToolContext


async def perform_action(ctx: ToolContext, backend: str, action: dict) -> dict:
    """Execute allowed input, preserve coordinate scale, and verify saved state."""
    raise NotImplementedError("Owner E: implement desktop/actions.py in a feature PR")
