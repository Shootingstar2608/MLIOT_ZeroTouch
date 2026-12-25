"""Owner E: Desktop provider exporting desktop_* tools for x11 and gui_http."""
from __future__ import annotations

from typing import Any

from ..contracts import ToolContext, ToolResult, ToolSpec
from .actions import SUPPORTED_ACTIONS, SUPPORTED_BACKENDS, perform_action
from .screenshots import capture_screen


def build_tools(ctx: ToolContext) -> list[ToolSpec]:
    """Build desktop ToolSpecs registered into the agent registry."""

    async def _handle_capture_screen(args: dict[str, Any]) -> ToolResult:
        backend = str(args["backend"])
        display = str(args.get("display", ":99"))
        gui_url = str(args.get("gui_url", "http://gui.local:8000/screenshot"))
        token_env = str(args.get("token_env", "GUI_HTTP_TOKEN"))

        res = await capture_screen(
            ctx,
            backend=backend,
            display=display,
            gui_url=gui_url,
            token_env=token_env,
        )
        if not res.get("ok"):
            return ToolResult.failure(
                code=str(res.get("error_code", "capture_failed")),
                message=str(res.get("message", "Screenshot capture failed")),
                retryable=bool(res.get("retryable", False)),
            )

        images = list(res.get("images", []))
        metadata = {k: v for k, v in res.items() if k not in {"ok", "images"}}
        return ToolResult(ok=True, data=metadata, images=images)

    async def _handle_perform_action(args: dict[str, Any]) -> ToolResult:
        backend = str(args["backend"])
        action = dict(args["action"])
        display = str(args.get("display", ":99"))
        action_url = str(args.get("action_url", "http://gui.local:8000/action"))
        token_env = str(args.get("token_env", "GUI_HTTP_TOKEN"))
        gui_url = str(args.get("gui_url", "http://gui.local:8000/screenshot"))
        res = await perform_action(
            ctx,
            backend=backend,
            action=action,
            display=display,
            action_url=action_url,
            gui_url=gui_url,
            token_env=token_env,
        )
        if not res.get("ok"):
            return ToolResult.failure(
                code=str(res.get("error_code", "action_failed")),
                message=str(res.get("message", "Desktop action failed")),
                retryable=bool(res.get("retryable", False)),
            )

        images = list(res.get("images", []))
        data = {k: v for k, v in res.items() if k not in {"ok", "images"}}
        return ToolResult(ok=True, data=data, images=images)

    return [
        ToolSpec(
            name="desktop_capture_screen",
            description=(
                "Capture the runtime screen from backend 'x11' (DISPLAY=:99) or "
                "'gui_http' (gui.local:8000). Returns original image dimensions "
                "in metadata and the image in ToolResult.images."
            ),
            parameters={
                "type": "object",
                "properties": {
                    "backend": {
                        "type": "string",
                        "enum": sorted(SUPPORTED_BACKENDS),
                        "description": "Screen backend: 'x11' or 'gui_http'.",
                    },
                    "display": {
                        "type": "string",
                        "description": "X11 display (default ':99').",
                    },
                    "gui_url": {
                        "type": "string",
                        "description": "Screenshot endpoint for gui_http.",
                    },
                    "token_env": {
                        "type": "string",
                        "description": "Container env var holding the gui_http runtime token.",
                    },
                },
                "required": ["backend"],
                "additionalProperties": False,
            },
            handler=_handle_capture_screen,
            timeout_sec=30.0,
        ),
        ToolSpec(
            name="desktop_perform_action",
            description=(
                "Execute a GUI input action ('click', 'double_click', 'right_click', "
                "'drag', 'type', 'key', 'scroll', 'wait') on backend 'x11' or 'gui_http'. "
                "Supports optional src_size/dst_size/crop_offset for coordinate mapping. "
                "Use verify_after with expected_text to check for visible confirmation of a save."
            ),
            parameters={
                "type": "object",
                "properties": {
                    "backend": {
                        "type": "string",
                        "enum": sorted(SUPPORTED_BACKENDS),
                        "description": "Desktop backend: 'x11' or 'gui_http'.",
                    },
                    "action": {
                        "type": "object",
                        "properties": {
                            "type": {
                                "type": "string",
                                "enum": sorted(SUPPORTED_ACTIONS),
                            },
                            "x": {"type": "integer", "minimum": 0},
                            "y": {"type": "integer", "minimum": 0},
                            "to_x": {"type": "integer", "minimum": 0},
                            "to_y": {"type": "integer", "minimum": 0},
                            "text": {"type": "string"},
                            "key": {"type": "string"},
                            "delta": {"type": "integer"},
                            "wait_sec": {"type": "number", "exclusiveMinimum": 0},
                            "src_size": {
                                "type": "array",
                                "items": {"type": "integer", "minimum": 1},
                                "minItems": 2,
                                "maxItems": 2,
                            },
                            "dst_size": {
                                "type": "array",
                                "items": {"type": "integer", "minimum": 1},
                                "minItems": 2,
                                "maxItems": 2,
                            },
                            "crop_offset": {
                                "type": "array",
                                "items": {"type": "integer"},
                                "minItems": 2,
                                "maxItems": 2,
                            },
                            "save_confirmed": {
                                "type": "boolean",
                                "description": "Deprecated input. The result uses post-action visual verification.",
                            },
                            "verify_after": {"type": "boolean"},
                            "expected_text": {"type": "string"},
                            "wait_after_sec": {"type": "number", "minimum": 0},
                        },
                        "required": ["type"],
                        "additionalProperties": False,
                    },
                    "display": {"type": "string"},
                    "action_url": {"type": "string"},
                    "gui_url": {"type": "string"},
                    "token_env": {"type": "string"},
                },
                "required": ["backend", "action"],
                "additionalProperties": False,
            },
            handler=_handle_perform_action,
            timeout_sec=30.0,
        ),
    ]
