"""Owner B: Read a runtime image via ctx.vision and preserve uncertain fields.

Scaffold only. Do not register a tool until its behavior has meaningful tests.
"""
from ..contracts import ToolContext


async def read_image(ctx: ToolContext, path: str, prompt: str) -> dict:
    """Read a runtime image via ctx.vision and preserve uncertain fields."""
    raise NotImplementedError("Owner B: implement documents/image_reader.py in a feature PR")
