"""Owner B: PDF and image reading tools with page provenance and uncertainty."""
from __future__ import annotations

from collections.abc import Awaitable

from ..contracts import ToolContext, ToolResult, ToolSpec
from ._runtime import DocumentError
from .image_reader import read_image
from .pdf_reader import MAX_PAGES, TOOL_TIMEOUT_SEC, read_pdf

_PATH = {"type": "string", "minLength": 1, "maxLength": 4096,
         "description": "Absolute path inside the task, under /app or /tmp"}


async def _result(work: Awaitable[dict]) -> ToolResult:
    try:
        return ToolResult(True, await work)
    except DocumentError as exc:
        return ToolResult.failure(exc.code, str(exc), retryable=exc.retryable)


def build_tools(ctx: ToolContext) -> list[ToolSpec]:
    """Registration has no side effects; all work happens in the task."""
    async def pdf(args: dict) -> ToolResult:
        return await _result(read_pdf(ctx, **args))

    async def image(args: dict) -> ToolResult:
        return await _result(read_image(ctx, **args))

    return [
        ToolSpec(
            "doc_read_pdf",
            "Read a PDF in the task. Text is grouped under [Trang N | text_layer] or "
            "[Trang N | vision] so each value can be traced to its page. Pages without a "
            "usable text layer are read by vision automatically. The text layer never shows "
            "ticks, crossed-out text, stamps or handwriting: set visual=true for the pages "
            "where those matter (costs more). For a scan of at most five pages, focus can "
            "name the exact fields to read across those pages in one vision request. "
            "next_pages lists pages with unread content or "
            "deferred visual checks. Revisit them as needed within the remaining time. "
            "Treat uncertain_fields as unknown, never as confirmed data.",
            {"type": "object", "properties": {
                "path": _PATH,
                "pages": {"type": "array", "items": {"type": "integer", "minimum": 1},
                          "minItems": 1, "maxItems": MAX_PAGES, "uniqueItems": True,
                          "description": f"1-based pages; default is the first {MAX_PAGES}"},
                            "visual": {"type": "boolean"},
                            "focus": {"type": "string", "minLength": 1, "maxLength": 500}},
             "required": ["path"], "additionalProperties": False},
            pdf, timeout_sec=TOOL_TIMEOUT_SEC),
        ToolSpec(
            "doc_read_image",
            "Read a scan, photo, form or receipt in the task using vision. Keeps ticks, "
            "crossed-out text and stamps, and lists unclear fields in uncertain_fields: treat "
            "those as unknown. Handwriting can be misread without being listed there: set "
            "verify=true for handwriting. It costs a second, enlarged reading and lists every "
            "disagreement in uncertain_fields; settle those with crop=[left, top, right, "
            "bottom] in original pixels (see image.original_width/height).",
            {"type": "object", "properties": {
                "path": _PATH,
                "prompt": {"type": "string", "minLength": 1, "maxLength": 2000,
                           "description": "What to read, e.g. the fields needed"},
                "crop": {"type": "array", "items": {"type": "integer", "minimum": 0},
                         "minItems": 4, "maxItems": 4},
                "verify": {"type": "boolean"}},
             "required": ["path", "prompt"], "additionalProperties": False},
            image, timeout_sec=190.0),
    ]
