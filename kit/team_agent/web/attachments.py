"""Owner D: Retrieve allowed task attachments with the session and preserve provenance.

Scaffold only. Do not register a tool until its behavior has meaningful tests.
"""
from ..contracts import ToolContext


async def read_attachment(ctx: ToolContext, url: str) -> dict:
    """Retrieve allowed task attachments with the session and preserve provenance."""
    raise NotImplementedError("Owner D: implement web/attachments.py in a feature PR")
