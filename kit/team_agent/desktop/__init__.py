"""Owner E: Desktop provider exporting desktop_* tools for x11 and gui_http."""
from __future__ import annotations

from collections import Counter, defaultdict, deque
from dataclasses import dataclass, field
from typing import Any

from ..contracts import ImageInput, ToolContext, ToolResult, ToolSpec
from ._gui_http import ACTION_URL, SCREENSHOT_URL
from .actions import SUPPORTED_ACTIONS, SUPPORTED_BACKENDS, _normalize_action_coordinates, perform_action
from .screenshots import capture_screen, screen_fingerprint


@dataclass
class _ScreenProgress:
    fingerprint: bytes | None = None
    unchanged_clicks: Counter[tuple[int, int]] = field(default_factory=Counter)
    recent_clicks: deque[tuple[bytes, tuple[int, int], bytes]] = field(default_factory=lambda: deque(maxlen=6))

    def observe(self, images: list[ImageInput]) -> bool | None:
        previous = self.fingerprint
        try:
            self.fingerprint = screen_fingerprint(images[0]) if images else None
        except ValueError:
            self.fingerprint = None
        if previous is not None and self.fingerprint == previous:
            return False
        self.unchanged_clicks.clear()
        return True if previous is not None and self.fingerprint is not None else None

    def repeated_transition(self, before: bytes, point: tuple[int, int], after: bytes) -> bool:
        transition = (before, point, after)
        self.recent_clicks.append(transition)
        return before != after and self.recent_clicks.count(transition) >= 2

    def would_repeat_cycle(self, point: tuple[int, int]) -> bool:
        destinations = Counter(after for before, click, after in self.recent_clicks
                               if before == self.fingerprint and click == point and before != after)
        return any(count >= 2 for count in destinations.values())


def _screen_key(backend: str, display: str, url: str, token_env: str) -> tuple:
    if backend == "x11":
        return backend, display
    return backend, SCREENSHOT_URL if url == ACTION_URL else url, token_env


def build_tools(ctx: ToolContext, *, observe_actions: bool = False) -> list[ToolSpec]:
    """Build desktop ToolSpecs registered into the agent registry."""
    screens: dict[tuple, _ScreenProgress] = defaultdict(_ScreenProgress)

    async def _handle_capture_screen(args: dict[str, Any]) -> ToolResult:
        backend = str(args["backend"])
        display = str(args.get("display", ":99"))
        gui_url = str(args.get("gui_url", SCREENSHOT_URL))
        token_env = str(args.get("token_env", "GUI_HTTP_TOKEN"))
        key = _screen_key(backend, display, gui_url, token_env)

        res = await capture_screen(
            ctx,
            backend=backend,
            display=display,
            gui_url=gui_url,
            token_env=token_env,
        )
        if not res.get("ok"):
            screens[key].observe([])
            return ToolResult.failure(
                code=str(res.get("error_code", "capture_failed")),
                message=str(res.get("message", "Screenshot capture failed")),
                retryable=bool(res.get("retryable", False)),
            )

        images = list(res.get("images", []))
        screens[key].observe(images)
        metadata = {k: v for k, v in res.items() if k not in {"ok", "images"}}
        return ToolResult(ok=True, data=metadata, images=images)

    async def _handle_perform_action(args: dict[str, Any]) -> ToolResult:
        backend = str(args["backend"])
        action = dict(args["action"])
        if observe_actions:
            action.setdefault("verify_after", True)
        display = str(args.get("display", ":99"))
        action_url = str(args.get("action_url", ACTION_URL))
        token_env = str(args.get("token_env", "GUI_HTTP_TOKEN"))
        gui_url = str(args.get("gui_url", SCREENSHOT_URL))
        key = _screen_key(backend, display, gui_url, token_env)
        progress = screens[key]
        point = None
        if action.get("type") == "click":
            try:
                mapped, _ = _normalize_action_coordinates(action)
                point = mapped["x"], mapped["y"]
            except (KeyError, TypeError, ValueError):
                pass  # The action handler reports invalid coordinates.
        if point is not None and progress.unchanged_clicks[point] >= 2:
            return ToolResult.failure(
                "GUI_REPEATED_CLICK",
                "The last two clicks at this location left the same screen. No click was sent. "
                "Choose a different visible control or scroll based on the current screenshot.",
            )
        if point is not None and progress.would_repeat_cycle(point):
            return ToolResult.failure(
                "GUI_REPEATED_TRANSITION",
                "This click already led from the current screen to the same destination twice. "
                "No click was sent. Check task progress and choose a different route through the visible UI.",
            )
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
            progress.observe([])
            return ToolResult.failure(
                code=str(res.get("error_code", "action_failed")),
                message=str(res.get("message", "Desktop action failed")),
                retryable=bool(res.get("retryable", False)),
            )

        images = list(res.get("images", []))
        data = {k: v for k, v in res.items() if k not in {"ok", "images"}}
        before = progress.fingerprint
        changed = progress.observe(images)
        if changed is not None:
            data["screen_changed"] = changed
        if point is not None and changed is False:
            progress.unchanged_clicks[point] += 1
            if sum(progress.unchanged_clicks.values()) >= 2:
                data["navigation_hint"] = (
                    "Multiple clicks left the same screen. Inspect the screenshot and try a different visible control."
                )
        if (point is not None and before is not None and progress.fingerprint is not None
                and progress.repeated_transition(before, point, progress.fingerprint)):
            data["navigation_hint"] = (
                "This click repeated an earlier transition between the same screens. "
                "Check task progress and choose a different visible route if the previous attempt did not help."
            )
        return ToolResult(ok=True, data=data, images=images)

    return [
        ToolSpec(
            name="desktop_capture_screen",
            description=(
                "Capture the runtime screen from backend 'x11' (DISPLAY=:99) or "
                "'gui_http' (default gui.local:8000/v1/screenshot with the task token). "
                "Returns original image dimensions "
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
                        "description": "Optional environment token override for gui_http.",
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
                "'drag', 'type', 'key', 'scroll', 'wait') on backend 'x11' or 'gui_http' "
                "(default gui.local:8000/v1/action with the task token). "
                "Supports optional src_size/dst_size/crop_offset for coordinate mapping. "
                "Set action.verify_after=true whenever you need to see the screen after the action. "
                "The tool returns the new screenshot in the same response. Supply expected_text "
                "only when separately verifying a specific visible save confirmation."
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
                            "key": {"type": "string", "description": "Key name, e.g. PageDown or Ctrl+f."},
                            "delta": {"type": "integer", "description": "Scroll steps: negative down, positive up. GUI HTTP uses up to 10 steps per action."},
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
                            "verify_after": {
                                "type": "boolean",
                                "description": "Return the post-action screenshot in this response.",
                            },
                            "expected_text": {"type": "string"},
                            "wait_after_sec": {"type": "number", "minimum": 0},
                        },
                        "required": ["type"],
                        "additionalProperties": False,
                    },
                    "display": {"type": "string"},
                    "action_url": {
                        "type": "string",
                        "description": "POST endpoint for the action. Omit for gui.local/v1/action.",
                    },
                    "gui_url": {
                        "type": "string",
                        "description": "GET screenshot endpoint for verify_after. Omit for gui.local/v1/screenshot.",
                    },
                    "token_env": {"type": "string"},
                    "visual_notes": {
                        "type": "object",
                        "description": "Optional task notes from screenshots already seen. Preserved across later turns.",
                        "properties": {
                            "policy": {"type": "string", "maxLength": 1000},
                            "progress": {"type": "string", "maxLength": 1400},
                        },
                        "additionalProperties": False,
                    },
                },
                "required": ["backend", "action"],
                "additionalProperties": False,
            },
            handler=_handle_perform_action,
            timeout_sec=30.0,
        ),
    ]
