"""Owner D. Web provider registering implemented container-side web_ tools."""
from __future__ import annotations

from typing import Any

from ..contracts import ImageInput, ToolContext, ToolError, ToolResult, ToolSpec
from ._runner import MAX_BATCH_URLS
from .attachments import read_attachment
from .forms import submit_form
from .http_client import _exec_runner, request_page


def _to_tool_result(payload: dict[str, Any]) -> ToolResult:
    if not payload.get("ok"):
        err = payload.get("error") or {}
        code = str(err.get("code") or "WEB_ERROR")
        message = str(err.get("message") or "Web request failed; inspect URL and session state.")
        retryable = bool(err.get("retryable", False))
        extra = {
            k: v
            for k, v in payload.items()
            if k not in {"ok", "error"} and not k.startswith("_")
        }
        return ToolResult(False, data=extra, error=ToolError(code, message, retryable=retryable))
    raw_images = payload.get("_images") or []
    images = [im for im in raw_images if isinstance(im, ImageInput)]
    clean = {k: v for k, v in payload.items() if k != "ok" and not k.startswith("_")}
    return ToolResult(True, clean, images=images)


def build_sales_tool(ctx: ToolContext) -> ToolSpec:
    async def report(args: dict[str, Any]) -> ToolResult:
        result = await _exec_runner(ctx, {**args, "mode": "sales_report"}, requested_timeout=110)
        return _to_tool_result(result)

    properties = {
        "start_url": {"type": "string"},
        "cookie_file": {"type": "string", "pattern": "^/app/"},
        "output_path": {"type": "string", "pattern": "^/app/output/[^/]+\\.json$"},
        "as_of": {"type": "string", "pattern": "^\\d{4}-\\d{2}-\\d{2}$"},
        "close_day": {"type": "integer", "minimum": 1, "maximum": 28},
        "delivered_status": {"type": "string", "minLength": 1},
        "customer_tiers": {"type": "array", "items": {"type": "string"}},
        "metrics": {"type": "array", "minItems": 1, "maxItems": 16, "items": {
            "type": "object",
            "properties": {
                "key": {"type": "string", "minLength": 1},
                "kind": {"enum": ["top_sku", "delivered_count", "customer_above", "net_sales"]},
                "month": {"type": "string", "pattern": "^\\d{4}-(0[1-9]|1[0-2])$"},
                "channel": {"type": "string"},
                "threshold": {"type": "integer", "description": "Strict threshold in đồng for customer_above."},
            },
            "required": ["key", "kind", "month"],
            "if": {"properties": {"kind": {"const": "customer_above"}}},
            "then": {"required": ["threshold"]},
            "additionalProperties": False,
        }},
    }
    return ToolSpec(
        "web_sales_report",
        "Calculate and write the complete read-only sales report in a single call. Use the task's "
        "Web entry URL and session cookie file. Set the requested metric keys, months, channel, "
        "and customer threshold from the task; set delivered status, eligible customer tiers and "
        "monthly closing day from its PDF. Uses delivery dates, item prices and quantities, "
        "excludes zero-price gifts from SKU ranking, excludes shipping from sales, and applies late "
        "refunds in the refund month. Use only if these rules match the PDF. Returns written answers.",
        {"type": "object", "properties": properties, "required": list(properties), "additionalProperties": False},
        report, timeout_sec=115,
    )


def build_tools(ctx: ToolContext) -> list[ToolSpec]:
    """Register the Web tools in deterministic order."""
    saved_sources: set[tuple[str, str]] = set()

    async def handle_request_page(args: dict[str, Any]) -> ToolResult:
        res = await request_page(
            ctx,
            args["url"],
            method=args.get("method", "GET"),
            form=args.get("form"),
            headers=args.get("headers"),
            json_body=args.get("json_body"),
            session_id=args.get("session_id", "default"),
            allowed_hosts=args.get("allowed_hosts"),
            max_redirects=args.get("max_redirects", 10),
            max_chars=args.get("max_chars", 4000),
            detail=args.get("detail", "compact"),
            timeout_sec=args.get("timeout_sec", 20.0),
            follow_pagination=args.get("follow_pagination", False),
            max_pages=args.get("max_pages", 3),
            save_large_html=True,
        )
        if res.get("saved_path"):
            saved_sources.add((res["saved_path"], res["final_url"]))
        return _to_tool_result(res)

    async def handle_submit_form(args: dict[str, Any]) -> ToolResult:
        res = await submit_form(
            ctx,
            args["url"],
            args.get("fields", {}),
            form_index=args.get("form_index"),
            form_id=args.get("form_id"),
            action_contains=args.get("action_contains"),
            submitter=args.get("submitter"),
            in_reply_to=args.get("in_reply_to"),
            session_id=args.get("session_id", "default"),
            allowed_hosts=args.get("allowed_hosts"),
            max_chars=args.get("max_chars", 4000),
            timeout_sec=args.get("timeout_sec", 20.0),
            headers=args.get("headers"),
        )
        return _to_tool_result(res)

    async def handle_read_attachment(args: dict[str, Any]) -> ToolResult:
        res = await read_attachment(
            ctx,
            args["url"],
            source_page_url=args.get("source_page_url"),
            base_url=args.get("base_url"),
            session_id=args.get("session_id", "default"),
            allowed_hosts=args.get("allowed_hosts"),
            max_bytes=args.get("max_bytes", 5 * 1024 * 1024),
            max_chars=args.get("max_chars", 4000),
            save_to_tmp=args.get("save_to_tmp", True),
            vision_prompt=args.get("vision_prompt"),
            headers=args.get("headers"),
            timeout_sec=args.get("timeout_sec", 25.0),
        )
        if res.get("ok") and res.get("saved_path") and res.get("detected_type") == "html":
            saved_sources.add((res["saved_path"], res["final_url"]))
        return _to_tool_result(res)

    async def handle_read_batch(args: dict[str, Any]) -> ToolResult:
        if (listing := args.get("listing")) and (listing["saved_path"], args["base_url"]) not in saved_sources:
            return ToolResult.failure("WEB_INVALID_LISTING", "Use saved_path and final_url from the same Web result.")
        result = await _exec_runner(ctx, {**args, "mode": "batch"}, requested_timeout=40.0)
        return _to_tool_result(result)

    request_page_schema: dict[str, Any] = {
        "type": "object",
        "properties": {
            "url": {"type": "string", "minLength": 1},
            "method": {"type": "string", "enum": ["GET", "POST", "PUT", "PATCH", "DELETE", "HEAD"]},
            "form": {
                "type": "object",
                "additionalProperties": {
                    "oneOf": [
                        {"type": "string"},
                        {"type": "number"},
                        {"type": "boolean"},
                        {"type": "array", "items": {"type": "string"}},
                    ]
                },
            },
            "json_body": {"type": ["object", "array", "string", "number", "boolean", "null"]},
            "headers": {"type": "object", "additionalProperties": {"type": "string"}},
            "session_id": {"type": "string", "minLength": 1, "maxLength": 64},
            "allowed_hosts": {"type": "array", "items": {"type": "string", "minLength": 1}},
            "max_redirects": {"type": "integer", "minimum": 0, "maximum": 20},
            "max_chars": {"type": "integer", "minimum": 200, "maximum": 20000},
            "detail": {"type": "string", "enum": ["compact", "full"]},
            "timeout_sec": {"type": "number", "exclusiveMinimum": 0, "maximum": 60},
            "follow_pagination": {"type": "boolean"},
            "max_pages": {"type": "integer", "minimum": 1, "maximum": 10},
        },
        "required": ["url"],
        "additionalProperties": False,
    }

    submit_form_schema: dict[str, Any] = {
        "type": "object",
        "properties": {
            "url": {"type": "string", "minLength": 1},
            "fields": {
                "type": "object",
                "additionalProperties": {
                    "oneOf": [
                        {"type": "string"},
                        {"type": "number"},
                        {"type": "boolean"},
                        {"type": "null"},
                        {"type": "array", "items": {"type": "string"}},
                        {
                            "type": "object",
                            "properties": {
                                "filename": {"type": "string", "minLength": 1},
                                "content": {"type": "string"},
                                "content_b64": {"type": "string"},
                                "content_type": {"type": "string"},
                            },
                            "required": ["filename"],
                            "additionalProperties": False,
                        },
                    ]
                },
            },
            "form_index": {"type": "integer", "minimum": 0},
            "form_id": {"type": "string", "minLength": 1},
            "action_contains": {"type": "string", "minLength": 1},
            "submitter": {"type": "string", "minLength": 1},
            "in_reply_to": {"type": "string", "minLength": 1},
            "session_id": {"type": "string", "minLength": 1, "maxLength": 64},
            "allowed_hosts": {"type": "array", "items": {"type": "string", "minLength": 1}},
            "max_chars": {"type": "integer", "minimum": 200, "maximum": 20000},
            "timeout_sec": {"type": "number", "exclusiveMinimum": 0, "maximum": 60},
            "headers": {"type": "object", "additionalProperties": {"type": "string"}},
        },
        "required": ["url", "fields"],
        "additionalProperties": False,
    }

    read_attachment_schema: dict[str, Any] = {
        "type": "object",
        "properties": {
            "url": {"type": "string", "minLength": 1},
            "source_page_url": {"type": "string", "minLength": 1},
            "base_url": {"type": "string", "minLength": 1},
            "session_id": {"type": "string", "minLength": 1, "maxLength": 64},
            "allowed_hosts": {"type": "array", "items": {"type": "string", "minLength": 1}},
            "max_bytes": {"type": "integer", "minimum": 1024, "maximum": 20971520},
            "max_chars": {"type": "integer", "minimum": 200, "maximum": 20000},
            "save_to_tmp": {"type": "boolean"},
            "vision_prompt": {"type": "string", "minLength": 1},
            "headers": {"type": "object", "additionalProperties": {"type": "string"}},
            "timeout_sec": {"type": "number", "exclusiveMinimum": 0, "maximum": 60},
        },
        "required": ["url"],
        "additionalProperties": False,
    }

    return [
        ToolSpec(
            "web_request_page",
            "Fetch or read a web page inside the task container, following allowed redirects, "
            "persisting RFC 6265 session cookies, and returning distilled text, alerts, tables, "
            "links, pagination metadata, email thread/amendment hints, and form hints. Output "
            "preview is capped by max_chars (default 4000); use follow_pagination=true (max_pages<=10) "
            "to traverse paginated lists. A large HTML page may include saved_path with its full content. "
            "Parse that file for bulk calculations; use web_read_attachment if no saved_path is available. "
            "Use web_read_batch for multiple detail links found in that listing.",
            request_page_schema,
            handle_request_page,
            timeout_sec=35.0,
        ),
        ToolSpec(
            "web_submit_form",
            "SIDE-EFFECT tool that may mutate server state: fetches the real HTML form from url, "
            "preserves hidden/CSRF, readonly, and RFC 5322 in_reply_to/references fields per HTML rules, "
            "merges caller fields, submits once, and returns only observed response details (alerts, "
            "invalid_fields, status, outcome_observed). Do not assume success from HTTP 200; verify "
            "saved state before retrying to avoid duplicate writes. If multiple forms match, inspect "
            "form hints and select one with form_index, form_id, or action_contains. All supplied "
            "selectors must match.",
            submit_form_schema,
            handle_submit_form,
            timeout_sec=40.0,
        ),
        ToolSpec(
            "web_read_attachment",
            "Download and verify an allowed attachment or HTML page inside the task container using the active "
            "session cookies. Decodes RFC 6266/8187 filenames, validates format by magic bytes, "
            "and returns full provenance (source_url, final_url, filename, declared_mime, "
            "detected_type, size_bytes, sha256, format_mismatch, saved_path). Returns text preview "
            "for text files, attaches PNG/JPEG/WebP via ToolResult.images (never base64 in data) "
            "with optional vision_prompt inspection, and saves the complete response to saved_path "
            "when save_to_tmp is true. Process large HTML tables from this file in the task container.",
            read_attachment_schema,
            handle_read_attachment,
            timeout_sec=45.0,
        ),
        ToolSpec(
            "web_read_batch",
            "Read multiple observed Web links using GET on one origin. Prefer listing: pass "
            "its saved_path, final_url as base_url, an observed detail path_prefix, and optional "
            "row_contains text. This selects and reads links in one call. Reuse the listing's "
            "authentication. Use manifest_path items (url, status, saved_path) to compute in the task. "
            "Check failed_count, unattempted_count and next_offset for coverage. For Web tasks only.",
            {
                "type": "object",
                "properties": {
                    "base_url": {"type": "string", "minLength": 1, "maxLength": 2048},
                    "urls": {"type": "array", "minItems": 1, "maxItems": MAX_BATCH_URLS,
                             "items": {"type": "string", "minLength": 1, "maxLength": 2048}},
                    "urls_file": {"type": "string", "pattern": "^/tmp/"},
                    "listing": {
                        "type": "object",
                        "properties": {
                            "saved_path": {"type": "string", "pattern": "^/tmp/"},
                            "path_prefix": {"type": "string", "pattern": "^/[^/]", "maxLength": 2048},
                            "row_contains": {"type": "array", "maxItems": 8,
                                             "items": {"type": "string", "minLength": 1, "maxLength": 160}},
                            "offset": {"type": "integer", "minimum": 0},
                            "limit": {"type": "integer", "minimum": 1, "maximum": MAX_BATCH_URLS},
                        },
                        "required": ["saved_path", "path_prefix"],
                        "additionalProperties": False,
                    },
                    "headers": {"type": "object", "additionalProperties": {"type": "string"}},
                    "session_id": {"type": "string", "minLength": 1, "maxLength": 64},
                    "allowed_hosts": {"type": "array", "items": {"type": "string", "minLength": 1}},
                },
                "required": ["base_url"],
                "oneOf": [{"required": [name]} for name in ("listing", "urls", "urls_file")],
                "additionalProperties": False,
            },
            handle_read_batch,
            timeout_sec=45.0,
        ),
    ]
