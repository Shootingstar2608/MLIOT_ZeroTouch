"""Owner D: Use the task session and an allowed runtime URL from inside the container.

Scaffold only. Do not register a tool until its behavior has meaningful tests.
"""
from ..contracts import ToolContext


async def request_page(ctx: ToolContext, url: str, method: str = "GET", form: dict | None = None) -> dict:
    """Use the task session and an allowed runtime URL from inside the container."""
    raise NotImplementedError("Owner D: implement web/http_client.py in a feature PR")
