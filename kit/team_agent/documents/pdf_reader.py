"""Owner B: Read text with page provenance; render scan/visual pages via task tools.

Scaffold only. Do not register a tool until its behavior has meaningful tests.
"""
from ..contracts import ToolContext


async def read_pdf(ctx: ToolContext, path: str, pages: list[int] | None = None) -> dict:
    """Read text with page provenance; render scan/visual pages via task tools."""
    raise NotImplementedError("Owner B: implement documents/pdf_reader.py in a feature PR")
