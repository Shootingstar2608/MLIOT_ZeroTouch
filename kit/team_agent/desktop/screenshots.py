"""Owner E: Capture X11 or gui.local runtime screen, with original dimensions.

Scaffold only. Do not register a tool until its behavior has meaningful tests.
"""
from ..contracts import ToolContext


async def capture_screen(ctx: ToolContext, backend: str) -> dict:
    """Capture X11 or gui.local runtime screen, with original dimensions."""
    raise NotImplementedError("Owner E: implement desktop/screenshots.py in a feature PR")
