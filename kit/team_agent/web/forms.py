"""Owner D: Discover/submit the real form and verify saved state without duplicate mutation.

Scaffold only. Do not register a tool until its behavior has meaningful tests.
"""
from ..contracts import ToolContext


async def submit_form(ctx: ToolContext, url: str, fields: dict) -> dict:
    """Discover/submit the real form and verify saved state without duplicate mutation."""
    raise NotImplementedError("Owner D: implement web/forms.py in a feature PR")
