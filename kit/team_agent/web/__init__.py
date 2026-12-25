"""Owner D. Web provider registering implemented container-side web_ tools."""
from __future__ import annotations

from typing import Any

from ..contracts import ImageInput, ToolContext, ToolResult, ToolSpec
from .attachments import read_attachment
from .forms import submit_form
from .http_client import request_page


def _to_tool_result(payload: dict[str, Any]) -> ToolResult:
    if not payload.get("ok"):
        err = payload.get("error") or {}
        code = str(err.get("code") or "WEB_ERROR")
        message = str(err.get("message") or "Web request failed; inspect URL and session state.")
        retryable = bool(err.get("retryable", False))
        return ToolResult.failure(code, message, retryable=retryable)
    raw_images = payload.get("_images") or []
    images = [im for im in raw_images if isinstance(im, ImageInput)]
    clean = {k: v for k, v in payload.items() if k != "ok" and not k.startswith("_")}
    return ToolResult(True, clean, images=images)


def build_tools(ctx: ToolContext) -> list[ToolSpec]:
    """Register implemented web_ tools in deterministic order (page, form, attachment)."""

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
        )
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
        return _to_tool_result(res)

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
            "to traverse paginated lists safely without context bloat.",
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
            "Download and verify an allowed attachment inside the task container using the active "
            "session cookies. Decodes RFC 6266/8187 filenames, validates format by magic bytes, "
            "and returns full provenance (source_url, final_url, filename, declared_mime, "
            "detected_type, size_bytes, sha256, format_mismatch, saved_path). Returns text preview "
            "for text files, attaches PNG/JPEG/WebP via ToolResult.images (never base64 in data) "
            "with optional vision_prompt inspection, and saves binary docs to saved_path for doc/file tools.",
            read_attachment_schema,
            handle_read_attachment,
            timeout_sec=45.0,
        ),
    ]
