"""Owner E: Desktop provider exporting desktop_* tools for x11 and gui_http."""
from __future__ import annotations

from collections import Counter, defaultdict, deque
from dataclasses import dataclass, field
import base64
from typing import Any

from ..contracts import ImageInput, ToolContext, ToolError, ToolResult, ToolSpec
from ._gui_http import ACTION_URL, SCREENSHOT_URL
from .actions import (SUPPORTED_ACTIONS, SUPPORTED_BACKENDS, _normalize_action_coordinates,
                      _validate_action_dict, perform_action)
from .calculator import evaluate_calculations
from .screenshots import capture_screen, screen_fingerprint
from .visual_grounding import DecodedPNG, annotate_screen, decode_png, zoom_region

_RECOVERY_KEYS = {
    "tab", "shift+tab", "next", "prior", "home", "end",
    "left", "right", "up", "down", "return", "enter", "escape", "space",
}


@dataclass
class _ScreenProgress:
    fingerprint: bytes | None = None
    width: int | None = None
    height: int | None = None
    unchanged_clicks: Counter[tuple[int, int]] = field(default_factory=Counter)
    unchanged_keys: Counter[str] = field(default_factory=Counter)
    unchanged_cluster: deque[tuple[int, int]] = field(default_factory=lambda: deque(maxlen=8))
    consecutive_scrolls: int = 0
    out_of_bounds_clicks: Counter[tuple[int, int]] = field(default_factory=Counter)
    recent_clicks: deque[tuple[bytes, tuple[int, int], bytes]] = field(default_factory=lambda: deque(maxlen=6))
    navigation_recovery_required: bool = False
    recovery_attempts: int = 0
    last_raw_image: ImageInput | None = None
    last_decoded: DecodedPNG | None = None
    last_click: tuple[int, int] | None = None
    last_click_label: str | None = None

    def observe(self, images: list[ImageInput]) -> bool | None:
        previous = self.fingerprint
        try:
            self.fingerprint = screen_fingerprint(images[0]) if images else None
            self.width = images[0].width if images else None
            self.height = images[0].height if images else None
            self.last_raw_image = images[0] if images else None
        except ValueError:
            self.fingerprint = None
            self.width = self.height = None
            self.last_raw_image = None
        if not images or self.fingerprint is None or self.fingerprint != previous:
            self.last_decoded = None
        if previous is not None and self.fingerprint == previous:
            return False
        self.unchanged_clicks.clear()
        self.unchanged_keys.clear()
        self.unchanged_cluster.clear()
        self.out_of_bounds_clicks.clear()
        return True if previous is not None and self.fingerprint is not None else None

    def in_bounds(self, action: dict[str, Any]) -> bool:
        if self.width is None or self.height is None:
            return True
        points = []
        for x_key, y_key in (("x", "y"), ("to_x", "to_y")):
            if action.get(x_key) is not None or action.get(y_key) is not None:
                points.append((action.get(x_key), action.get(y_key)))
        return all(x is not None and y is not None and 0 <= x < self.width and 0 <= y < self.height
                   for x, y in points)

    def crowded_unchanged_cluster(self, point: tuple[int, int], *, radius: int = 120, limit: int = 3) -> bool:
        nearby = sum((x - point[0]) ** 2 + (y - point[1]) ** 2 <= radius ** 2
                     for x, y in self.unchanged_cluster)
        return nearby >= limit

    def reset_unchanged_navigation(self) -> None:
        self.unchanged_clicks.clear()
        self.unchanged_cluster.clear()

    def repeated_invalid_point(self, point: tuple[int, int] | None) -> bool:
        if point is None:
            return False
        self.out_of_bounds_clicks[point] += 1
        return self.out_of_bounds_clicks[point] >= 2

    def clear_navigation_recovery(self) -> None:
        self.navigation_recovery_required = False
        self.recovery_attempts = 0

    def unsuccessful_recovery(self) -> bool:
        self.recovery_attempts += 1
        return self.recovery_attempts >= 3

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


def build_tools(ctx: ToolContext, *, observe_actions: bool = False,
                action_sequences: bool = False, annotate_grid: bool = False,
                zoom_and_calc: bool = False, normalized_coords: bool = False) -> list[ToolSpec]:
    """Build desktop ToolSpecs registered into the agent registry."""
    screens: dict[tuple, _ScreenProgress] = defaultdict(_ScreenProgress)
    recovery_display: list[str | None] = [None]
    coord_space = 1000 if normalized_coords else None

    def _maybe_annotate(progress: _ScreenProgress, images: list[ImageInput]) -> list[ImageInput]:
        if annotate_grid and images:
            return [annotate_screen(images[0], last_click=progress.last_click,
                                    coord_space=coord_space,
                                    click_label=progress.last_click_label), *images[1:]]
        return images

    def _map_norm_action(progress: _ScreenProgress, action: dict[str, Any]) -> tuple[dict[str, Any], tuple[int, int] | None, tuple[int, int] | None, bool]:
        """Map 0..1000 normalized coords to actual pixels when enabled and no explicit src/dst_size."""
        if not normalized_coords or action.get("src_size") is not None or action.get("dst_size") is not None:
            return action, None, None, True
        mapped = dict(action)
        norm_point: tuple[int, int] | None = None
        px_point: tuple[int, int] | None = None
        for xk, yk in (("x", "y"), ("to_x", "to_y")):
            xv, yv = mapped.get(xk), mapped.get(yk)
            if xv is None and yv is None:
                continue
            if xv is None or yv is None or not (0 <= xv <= 1000 and 0 <= yv <= 1000):
                return mapped, (xv, yv) if xk == "x" else norm_point, None, False
            if xk == "x":
                norm_point = (int(xv), int(yv))
            if progress.width is not None and progress.height is not None:
                px = min(progress.width - 1, max(0, round(xv * progress.width / 1000)))
                py = min(progress.height - 1, max(0, round(yv * progress.height / 1000)))
                mapped[xk], mapped[yk] = px, py
                if xk == "x":
                    px_point = (px, py)
            elif xk == "x":
                px_point = (int(xv), int(yv))
        return mapped, norm_point, px_point, True

    async def _handle_capture_screen(args: dict[str, Any]) -> ToolResult:
        backend = str(args["backend"])
        display = str(args.get("display", ":99"))
        if recovery_display[0] is not None and (backend != "x11" or display != recovery_display[0]):
            progress = screens[("x11", recovery_display[0])]
            exhausted = progress.unsuccessful_recovery()
            return ToolResult(False, {"action_applied": False, "navigation_recovery_required": True,
                                      "recovery_attempts": progress.recovery_attempts,
                                      "recovery_exhausted": exhausted}, ToolError(
                "GUI_RECOVERY_EXHAUSTED" if exhausted else "GUI_NAVIGATION_RECOVERY_REQUIRED",
                "Recovery is locked to the observed X11 display; no alternate screen was read."))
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
        progress = screens[key]
        changed = progress.observe(images)
        progress.last_click = None
        progress.last_click_label = None
        progress.consecutive_scrolls = 0
        metadata = {k: v for k, v in res.items() if k not in {"ok", "images"}}
        if normalized_coords:
            metadata["coord_space"] = "0..1000"
        if backend == "x11":
            metadata["screen_changed"] = changed
            if progress.navigation_recovery_required:
                if changed is True:
                    progress.clear_navigation_recovery()
                    recovery_display[0] = None
                elif changed is False and progress.unsuccessful_recovery():
                    return ToolResult(False, {"action_applied": False, "recovery_exhausted": True,
                                              "recovery_attempts": progress.recovery_attempts},
                                      ToolError("GUI_RECOVERY_EXHAUSTED",
                                                "Three recovery observations showed no visible screen change."),
                                      images=_maybe_annotate(progress, images))
                metadata["navigation_recovery_required"] = progress.navigation_recovery_required
        metadata.setdefault("width", screens[key].width)
        metadata.setdefault("height", screens[key].height)
        return ToolResult(ok=True, data=metadata, images=_maybe_annotate(progress, images))

    async def _perform_action_core(args: dict[str, Any], *, annotate: bool = True) -> ToolResult:
        backend = str(args["backend"])
        action = dict(args["action"])
        if observe_actions:
            action.setdefault("verify_after", True)
        display = str(args.get("display", ":99"))
        if recovery_display[0] is not None and (backend != "x11" or display != recovery_display[0]):
            progress = screens[("x11", recovery_display[0])]
            exhausted = progress.unsuccessful_recovery()
            return ToolResult(False, {"action_applied": False, "navigation_recovery_required": True,
                                      "recovery_attempts": progress.recovery_attempts,
                                      "recovery_exhausted": exhausted}, ToolError(
                "GUI_RECOVERY_EXHAUSTED" if exhausted else "GUI_NAVIGATION_RECOVERY_REQUIRED",
                "Recovery is locked to the observed X11 display; no alternate screen action was sent."))
        action_url = str(args.get("action_url", ACTION_URL))
        token_env = str(args.get("token_env", "GUI_HTTP_TOKEN"))
        gui_url = str(args.get("gui_url", SCREENSHOT_URL))
        key = _screen_key(backend, display, gui_url, token_env)
        progress = screens[key]
        raw_action = action
        action, norm_point, mapped_px, norm_ok = _map_norm_action(progress, raw_action)
        action_type = action.get("type")
        if not norm_ok:
            if backend == "x11":
                bad_pt = norm_point if (norm_point and None not in norm_point) else None
                repeated_invalid = progress.repeated_invalid_point(bad_pt)
                if repeated_invalid:
                    progress.navigation_recovery_required = True
                    recovery_display[0] = display
                return ToolResult(False, {
                    "action_applied": False,
                    "valid_bounds": {"x": [0, 1000], "y": [0, 1000]},
                    "navigation_recovery_required": progress.navigation_recovery_required,
                    "recovery_attempts": progress.recovery_attempts,
                    "recovery_exhausted": False,
                }, ToolError("GUI_REPEATED_CLICK" if repeated_invalid else "GUI_OUT_OF_BOUNDS",
                             "Normalized coordinates must be within 0..1000; no action was sent."))
            return ToolResult(False, {
                "action_applied": False,
                "valid_bounds": {"x": [0, 1000], "y": [0, 1000]},
            }, ToolError("GUI_OUT_OF_BOUNDS",
                         "Normalized coordinates must be within 0..1000; no action was sent."))
        point = None
        if action.get("type") in {"click", "double_click", "right_click", "drag"}:
            try:
                mapped, _ = _normalize_action_coordinates(action)
                point = mapped["x"], mapped["y"]
            except (KeyError, TypeError, ValueError):
                pass  # The action handler reports invalid coordinates.
        try:
            normalized, _ = _normalize_action_coordinates(action)
        except (KeyError, TypeError, ValueError):
            normalized = action
        if not progress.in_bounds(normalized):
            if backend == "x11":
                repeated_invalid = progress.repeated_invalid_point(point)
                if repeated_invalid:
                    progress.navigation_recovery_required = True
                    recovery_display[0] = display
                return ToolResult(False, {
                    "action_applied": False,
                    "valid_bounds": ({"x": [0, 1000], "y": [0, 1000]} if normalized_coords
                                     else {"x": [0, progress.width - 1], "y": [0, progress.height - 1]}),
                    "navigation_recovery_required": progress.navigation_recovery_required,
                    "recovery_attempts": progress.recovery_attempts,
                    "recovery_exhausted": False,
                }, ToolError("GUI_REPEATED_CLICK" if repeated_invalid else "GUI_OUT_OF_BOUNDS",
                             "Pointer coordinates are outside the latest screenshot; no action was sent."))
            return ToolResult(False, {
                "action_applied": False,
                "valid_bounds": ({"x": [0, 1000], "y": [0, 1000]} if normalized_coords
                                 else {"x": [0, progress.width - 1], "y": [0, progress.height - 1]}),
            }, ToolError("GUI_OUT_OF_BOUNDS",
                         "Pointer coordinates are outside the latest screenshot; no action was sent."))
        recovery_action = (action_type == "scroll" or
                           (action_type == "key" and str(action.get("key", "")).casefold() in _RECOVERY_KEYS))
        if backend == "x11" and progress.navigation_recovery_required and not recovery_action:
            exhausted = progress.unsuccessful_recovery()
            return ToolResult(False, {"action_applied": False, "navigation_recovery_required": True,
                                      "recovery_attempts": progress.recovery_attempts,
                                      "recovery_exhausted": exhausted}, ToolError(
                "GUI_RECOVERY_EXHAUSTED" if exhausted else "GUI_NAVIGATION_RECOVERY_REQUIRED",
                "No pointer action was sent. Use Tab, Shift+Tab, Next, Prior, an arrow key, or scroll and reobserve."
                + (" No visible recovery occurred after three attempts." if exhausted else ""),
            ))
        if backend == "x11" and point is not None and progress.crowded_unchanged_cluster(point):
            progress.navigation_recovery_required = True
            progress.recovery_attempts = 0
            recovery_display[0] = display
            return ToolResult(False, {"action_applied": False}, ToolError(
                "GUI_REPEATED_CLICK",
                "Three nearby clicks left the same screen. No click was sent; use keyboard navigation, scroll, "
                "or a visibly distinct control after reobserving.",
            ))
        if backend != "x11" and point is not None and progress.unchanged_clicks[point] >= 2:
            return ToolResult(False, {"action_applied": False}, ToolError(
                "GUI_REPEATED_CLICK",
                "The last two clicks at this location left the same screen. No click was sent. "
                "Choose a different visible control or scroll based on the current screenshot.",
            ))
        if point is not None and progress.would_repeat_cycle(point):
            if backend == "x11":
                progress.navigation_recovery_required = True
                progress.recovery_attempts = 0
                recovery_display[0] = display
            return ToolResult(False, {"action_applied": False}, ToolError(
                "GUI_REPEATED_TRANSITION",
                "This click already led from the current screen to the same destination twice. "
                "No click was sent. Check task progress and choose a different route through the visible UI.",
            ))
        if action_type == "scroll" and progress.consecutive_scrolls >= 5:
            return ToolResult(False, {"action_applied": False}, ToolError(
                "GUI_REPEATED_SCROLL",
                "Five consecutive scrolls without meaningful interaction. For short PDFs use delta=-1/-2, "
                "zoom out ('-') or desktop_zoom_region, save verified notes into visual_notes.policy, "
                "and switch back to the working tab or interact with a visible control.",
            ))
        key_norm = str(action.get("key", "")).casefold() if action_type == "key" else ""
        if key_norm and progress.unchanged_keys[key_norm] >= 3:
            return ToolResult(False, {"action_applied": False}, ToolError(
                "GUI_REPEATED_KEY",
                "Pressing this key three times left the screen unchanged (you may be at the end of a list/dropdown "
                "or focused on a different control). Inspect the screenshot and choose another key or visible control.",
            ))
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
            images = []
            definitely_not_sent = str(res.get("error_code", "")) in {"invalid_params", "budget_exhausted", "invalid_backend"}
            if backend == "x11" and not definitely_not_sent:
                shot = await capture_screen(ctx, backend="x11", display=display)
                images = list(shot.get("images", [])) if shot.get("ok") else []
                progress.observe(images)
            elif backend != "x11":
                progress.observe([])
            exhausted = (backend == "x11" and progress.navigation_recovery_required
                         and progress.unsuccessful_recovery())
            out_images = _maybe_annotate(progress, images) if annotate else images
            return ToolResult(False, {**({"action_applied": False} if definitely_not_sent else {}),
                                      "navigation_recovery_required": progress.navigation_recovery_required,
                                      "recovery_attempts": progress.recovery_attempts,
                                      "recovery_exhausted": exhausted}, ToolError(
                "GUI_RECOVERY_EXHAUSTED" if exhausted else str(res.get("error_code", "action_failed")),
                str(res.get("message", "Desktop action failed")),
                retryable=bool(res.get("retryable", False)),
            ), images=out_images)

        images = list(res.get("images", []))
        data = {k: v for k, v in res.items() if k not in {"ok", "images"}}
        if point is not None:
            progress.last_click = point
            if normalized_coords and norm_point is not None:
                progress.last_click_label = f"({norm_point[0]},{norm_point[1]})"
                data["last_click"] = [norm_point[0], norm_point[1]]
            else:
                progress.last_click_label = f"({point[0]},{point[1]})"
                data["last_click"] = [point[0], point[1]]
        elif action_type in {"type", "key", "scroll"}:
            progress.last_click = None
            progress.last_click_label = None
        before = progress.fingerprint
        changed = progress.observe(images) if images else None
        if changed is not None:
            data["screen_changed"] = changed
        if progress.width is not None and progress.height is not None:
            data["screen_width"] = progress.width
            data["screen_height"] = progress.height
        if point is not None and changed is False:
            progress.unchanged_clicks[point] += 1
            if backend == "x11":
                progress.unchanged_cluster.append(point)
            if sum(progress.unchanged_clicks.values()) >= 2:
                data["navigation_hint"] = (
                    "Multiple clicks left the same screen. Inspect the screenshot and try a different visible control."
                )
        if action_type == "key" and key_norm:
            if changed is False:
                progress.unchanged_keys[key_norm] += 1
                if progress.unchanged_keys[key_norm] >= 2:
                    data["navigation_hint"] = (
                        "Repeated key presses left the screen unchanged. Check focus/control type on the screenshot."
                    )
            elif changed is True:
                progress.unchanged_keys.clear()
        elif action_type != "key":
            progress.unchanged_keys.clear()
        if action_type == "scroll":
            progress.consecutive_scrolls += 1
            if progress.consecutive_scrolls >= 3:
                data["navigation_hint"] = (
                    "Multiple consecutive scrolls without meaningful interaction. Use delta=-1/-2 or zoom out, "
                    "save what you read into visual_notes.policy, and switch tabs or interact with a control."
                )
        elif action_type in {"type", "key", "drag", "double_click"}:
            progress.consecutive_scrolls = 0
        elif action_type in {"click", "right_click"} and changed is True:
            progress.consecutive_scrolls = 0
        if (point is not None and before is not None and progress.fingerprint is not None
                and progress.repeated_transition(before, point, progress.fingerprint)):
            data["navigation_hint"] = (
                "This click repeated an earlier transition between the same screens. "
                "Check task progress and choose a different visible route if the previous attempt did not help."
            )
        if backend != "x11" and action_type in {"key", "scroll"}:
            progress.reset_unchanged_navigation()
        if backend == "x11" and (action_type == "scroll" or (action_type == "key" and str(action.get("key", "")).casefold() in {
                "tab", "shift+tab", "next", "prior", "pagedown", "page_down", "pageup", "page_up", "home", "end",
                "left", "right", "up", "down",
        })):
            progress.reset_unchanged_navigation()
            if progress.navigation_recovery_required:
                if changed is True:
                    progress.clear_navigation_recovery()
                    recovery_display[0] = None
                else:
                    exhausted = progress.unsuccessful_recovery()
                    if exhausted:
                        out_images = _maybe_annotate(progress, images) if annotate else images
                        return ToolResult(False, {"action_applied": True, "navigation_recovery_required": True,
                                                  "recovery_attempts": progress.recovery_attempts,
                                                  "recovery_exhausted": True,
                                                  "screen_width": progress.width, "screen_height": progress.height},
                                          ToolError("GUI_RECOVERY_EXHAUSTED",
                                                    "Three navigation attempts made no visible screen change."),
                                          images=out_images)
        data["action_applied"] = True
        data["navigation_recovery_required"] = progress.navigation_recovery_required
        out_images = _maybe_annotate(progress, images) if annotate else images
        return ToolResult(ok=True, data=data, images=out_images)

    async def _handle_perform_action(args: dict[str, Any]) -> ToolResult:
        return await _perform_action_core(args, annotate=True)

    tools = [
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
                + ("Coordinates x, y are normalized 0..1000 (0,0 top-left; 1000,1000 bottom-right) "
                   "matching the overlaid grid; the tool maps them to actual pixels automatically. "
                   if normalized_coords else
                   "Supports optional src_size/dst_size/crop_offset for coordinate mapping. ")
                + "For 'drag', pass start (x, y) and end (to_x, to_y) — never from_x/from_y. "
                + "Set action.verify_after=true whenever you need to see the screen after the action. "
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
                            "policy": {"type": "string", "maxLength": 4000},
                            "progress": {"type": "string", "maxLength": 3000},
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
    if action_sequences:
        async def _handle_action_sequence(args: dict[str, Any]) -> ToolResult:
            actions = args["actions"]
            if not actions or len(actions) > 8:
                return ToolResult.failure("INVALID_ACTION_SEQUENCE", "Provide between 1 and 8 actions.")
            backend = str(args.get("backend", "x11"))
            display = str(args.get("display", ":99"))
            action_url = str(args.get("action_url", ACTION_URL))
            gui_url = str(args.get("gui_url", SCREENSHOT_URL))
            token_env = str(args.get("token_env", "GUI_HTTP_TOKEN"))
            if recovery_display[0] is not None and (backend != "x11" or display != recovery_display[0]):
                progress = screens[("x11", recovery_display[0])]
                exhausted = progress.unsuccessful_recovery()
                return ToolResult(False, {"action_applied": False, "steps_completed": 0,
                                          "navigation_recovery_required": True,
                                          "recovery_attempts": progress.recovery_attempts,
                                          "recovery_exhausted": exhausted}, ToolError(
                    "GUI_RECOVERY_EXHAUSTED" if exhausted else "GUI_NAVIGATION_RECOVERY_REQUIRED",
                    "Recovery is locked to the observed X11 display; no sequence was sent."))
            key = _screen_key(backend, display, gui_url, token_env)
            progress = screens[key]
            if backend == "x11" and progress.navigation_recovery_required and any(
                not (action.get("type") == "scroll"
                     or (action.get("type") == "key" and str(action.get("key", "")).casefold() in _RECOVERY_KEYS))
                for action in actions
            ):
                exhausted = progress.unsuccessful_recovery()
                return ToolResult(False, {"action_applied": False, "steps_completed": 0,
                                          "navigation_recovery_required": True,
                                          "recovery_attempts": progress.recovery_attempts,
                                          "recovery_exhausted": exhausted}, ToolError(
                    "GUI_RECOVERY_EXHAUSTED" if exhausted else "GUI_NAVIGATION_RECOVERY_REQUIRED",
                    "Pointer actions are unavailable until keyboard or scroll navigation visibly changes the screen.",
                ))
            for action in actions:
                if (action.get("wait_sec", 0) > 3 or len(action.get("text", "")) > 2000
                        or any(action.get(k, 0) > 8191 for k in ("x", "y", "to_x", "to_y"))
                        or _validate_action_dict(action)):
                    return ToolResult.failure("INVALID_ACTION_SEQUENCE", "Sequence validation failed; no actions ran.")
                try:
                    mapped_action, norm_point, _, norm_ok = _map_norm_action(progress, action)
                    if not norm_ok:
                        if backend == "x11":
                            bad_pt = norm_point if (norm_point and None not in norm_point) else None
                            repeated_invalid = progress.repeated_invalid_point(bad_pt)
                            if repeated_invalid:
                                progress.navigation_recovery_required = True
                                recovery_display[0] = display
                            return ToolResult(False, {"action_applied": False, "steps_completed": 0,
                                                      "navigation_recovery_required": progress.navigation_recovery_required,
                                                      "valid_bounds": {"x": [0, 1000], "y": [0, 1000]}}, ToolError(
                                "GUI_REPEATED_CLICK" if repeated_invalid else "GUI_OUT_OF_BOUNDS",
                                "Sequence normalized coordinates must be within 0..1000; no actions ran."))
                        return ToolResult(False, {"action_applied": False, "steps_completed": 0,
                                                  "valid_bounds": {"x": [0, 1000], "y": [0, 1000]}}, ToolError(
                            "GUI_OUT_OF_BOUNDS",
                            "Sequence normalized coordinates must be within 0..1000; no actions ran."))
                    normalized, _ = _normalize_action_coordinates(mapped_action)
                    if not progress.in_bounds(normalized):
                        point = ((normalized.get("x"), normalized.get("y"))
                                 if action.get("type") in {"click", "double_click", "right_click", "drag"}
                                 else None)
                        if backend == "x11":
                            repeated_invalid = progress.repeated_invalid_point(point)
                            if repeated_invalid:
                                progress.navigation_recovery_required = True
                                recovery_display[0] = display
                            return ToolResult(False, {"action_applied": False, "steps_completed": 0,
                                                      "navigation_recovery_required": progress.navigation_recovery_required,
                                                      "valid_bounds": ({"x": [0, 1000], "y": [0, 1000]} if normalized_coords
                                                                       else {"x": [0, progress.width - 1],
                                                                             "y": [0, progress.height - 1]})}, ToolError(
                                "GUI_REPEATED_CLICK" if repeated_invalid else "GUI_OUT_OF_BOUNDS",
                                "Sequence coordinates exceed the latest screenshot; no actions ran."))
                        return ToolResult(False, {"action_applied": False, "steps_completed": 0,
                                                  "valid_bounds": ({"x": [0, 1000], "y": [0, 1000]} if normalized_coords
                                                                   else {"x": [0, progress.width - 1],
                                                                         "y": [0, progress.height - 1]})}, ToolError(
                            "GUI_OUT_OF_BOUNDS",
                            "Sequence coordinates exceed the latest screenshot; no actions ran."))
                except (TypeError, ValueError) as exc:
                    return ToolResult.failure("INVALID_ACTION_SEQUENCE", f"Sequence validation failed; no actions ran: {exc}")
            completed = 0
            final = None
            for index, action in enumerate(actions):
                is_last = index == len(actions) - 1
                if backend == "gui_http":
                    should_observe = is_last
                else:
                    should_observe = (is_last or action["type"] in {
                        "click", "double_click", "right_click", "drag", "scroll",
                    } or (action["type"] == "key" and str(action.get("key", "")).casefold() in {
                        "tab", "shift+tab", "next", "prior", "pagedown", "page_down", "pageup", "page_up", "home", "end",
                        "left", "right", "up", "down",
                    }))
                step_args: dict[str, Any] = {
                    "backend": backend,
                    "display": display,
                    "action_url": action_url,
                    "gui_url": gui_url,
                    "token_env": token_env,
                    "action": {**action, "verify_after": should_observe},
                }
                result = await _perform_action_core(step_args, annotate=is_last)
                if not result.ok:
                    images = list(result.images)
                    definitely_blocked = result.data.get("action_applied") is False
                    if not images and (completed or not definitely_blocked):
                        shot = await capture_screen(ctx, backend=backend, display=display,
                                                    gui_url=gui_url, token_env=token_env)
                        images = list(shot.get("images", [])) if shot.get("ok") else []
                        progress.observe(images)
                        images = _maybe_annotate(progress, images)
                    elif images and not is_last:
                        images = _maybe_annotate(progress, images)
                    return ToolResult(ok=False, data={"steps_completed": completed,
                                                      "action_applied": bool(completed) or not definitely_blocked},
                                      error=ToolError(result.error.code if result.error else "action_failed",
                                                      f"Sequence stopped after {completed} completed actions: "
                                                      f"{result.error.message if result.error else 'action failed'}"),
                                      images=images)
                completed += 1
                final = result
            images = list(final.images if final else [])
            if not images:
                shot = await capture_screen(ctx, backend=backend, display=display,
                                            gui_url=gui_url, token_env=token_env)
                images = list(shot.get("images", [])) if shot.get("ok") else []
                progress.observe(images)
                images = _maybe_annotate(progress, images)
            final_data = final.data if final else {}
            data = {"steps_completed": completed, "save_confirmed": bool(final_data.get("save_confirmed")),
                    "screen_changed": final_data.get("screen_changed"),
                    "verification_text": final_data.get("verification_text", ""),
                    "state_note": final_data.get("state_note", ""), "action_applied": bool(completed)}
            if progress.width is not None and progress.height is not None:
                data["screen_width"] = progress.width
                data["screen_height"] = progress.height
            if not images:
                return ToolResult(False, data, ToolError("VERIFY_CAPTURE_FAILED", "Actions ran, but no fresh final screenshot is available."))
            return ToolResult(True, data, images=images)

        tools.append(ToolSpec(
            name="desktop_action_sequence",
            description=("Run 1 to 8 validated GUI actions serially on backend 'x11' (default) or 'gui_http'. "
                         + ("Coordinates x, y are normalized 0..1000 (0,0 top-left; 1000,1000 bottom-right) "
                            "matching the overlaid grid; the tool maps them to actual pixels automatically. "
                            if normalized_coords else "")
                         + "Use only controls and focus order already observed on screen; keep save/submit as "
                         "the final action. For 'drag', pass start (x, y) and end (to_x, to_y) — never from_x/from_y. "
                         "Stops at the first failure and reports completed steps. Returns "
                         "a fresh final screenshot."),
            parameters={
                "type": "object",
                "properties": {
                    "backend": {
                        "type": "string",
                        "enum": sorted(SUPPORTED_BACKENDS),
                        "description": "Desktop backend: 'x11' (default) or 'gui_http'.",
                    },
                    "display": {"type": "string"},
                    "action_url": {"type": "string"},
                    "gui_url": {"type": "string"},
                    "token_env": {"type": "string"},
                    "visual_notes": {"type": "object", "properties": {
                        "policy": {"type": "string", "maxLength": 4000},
                        "progress": {"type": "string", "maxLength": 3000},
                    }, "additionalProperties": False},
                    "actions": {"type": "array", "minItems": 1, "maxItems": 8, "items": {
                        "type": "object", "properties": {
                            "type": {"type": "string", "enum": sorted(SUPPORTED_ACTIONS)},
                            "x": {"type": "integer", "minimum": 0, "maximum": 8191},
                            "y": {"type": "integer", "minimum": 0, "maximum": 8191},
                            "to_x": {"type": "integer", "minimum": 0, "maximum": 8191},
                            "to_y": {"type": "integer", "minimum": 0, "maximum": 8191},
                            "text": {"type": "string", "maxLength": 2000},
                            "key": {"type": "string", "maxLength": 80},
                            "delta": {"type": "integer", "minimum": -10, "maximum": 10},
                            "wait_sec": {"type": "number", "exclusiveMinimum": 0, "maximum": 3},
                        }, "required": ["type"], "additionalProperties": False,
                    }},
                },
                "required": ["actions"], "additionalProperties": False,
            },
            handler=_handle_action_sequence, timeout_sec=60.0,
        ))
    if zoom_and_calc:
        async def _handle_zoom_region(args: dict[str, Any]) -> ToolResult:
            backend = str(args["backend"])
            display = str(args.get("display", ":99"))
            if recovery_display[0] is not None and (backend != "x11" or display != recovery_display[0]):
                progress = screens[("x11", recovery_display[0])]
                exhausted = progress.unsuccessful_recovery()
                return ToolResult(False, {"action_applied": False, "navigation_recovery_required": True,
                                          "recovery_attempts": progress.recovery_attempts,
                                          "recovery_exhausted": exhausted}, ToolError(
                    "GUI_RECOVERY_EXHAUSTED" if exhausted else "GUI_NAVIGATION_RECOVERY_REQUIRED",
                    "Recovery is locked to the observed X11 display; cannot zoom an alternate screen."))
            gui_url = str(args.get("gui_url", SCREENSHOT_URL))
            token_env = str(args.get("token_env", "GUI_HTTP_TOKEN"))
            key = _screen_key(backend, display, gui_url, token_env)
            progress = screens[key]
            if progress.last_raw_image is None:
                shot = await capture_screen(ctx, backend=backend, display=display,
                                            gui_url=gui_url, token_env=token_env)
                if not shot.get("ok"):
                    return ToolResult.failure(
                        str(shot.get("error_code", "capture_failed")),
                        str(shot.get("message", "Could not capture screen before zooming.")),
                    )
                progress.observe(list(shot.get("images", [])))
            if progress.last_raw_image is None:
                return ToolResult.failure("NO_SCREEN_IMAGE", "No screenshot is available to zoom.")
            if progress.last_decoded is None:
                try:
                    raw_bytes = base64.b64decode(progress.last_raw_image.data_base64)
                except Exception:
                    return ToolResult.failure("INVALID_SCREEN_IMAGE", "Latest screenshot is not valid base64 PNG.")
                progress.last_decoded = decode_png(raw_bytes)
            if progress.last_decoded is None:
                return ToolResult.failure("INVALID_SCREEN_IMAGE", "Latest screenshot is not a supported PNG image.")
            try:
                zoomed_img, meta = zoom_region(
                    progress.last_raw_image,
                    x1=int(args["x1"]), y1=int(args["y1"]),
                    x2=int(args["x2"]), y2=int(args["y2"]),
                    last_click=progress.last_click,
                    decoded=progress.last_decoded,
                    coord_space=coord_space,
                    click_label=progress.last_click_label,
                )
            except ValueError as exc:
                return ToolResult.failure("INVALID_ZOOM_REGION", str(exc))
            if backend == "x11" and progress.navigation_recovery_required and recovery_display[0] in {None, display}:
                progress.reset_unchanged_navigation()
                progress.clear_navigation_recovery()
                recovery_display[0] = None
                meta["recovery_cleared"] = True
            elif backend != "x11":
                progress.reset_unchanged_navigation()
                meta["recovery_cleared"] = True
            progress.consecutive_scrolls = 0
            return ToolResult(True, meta, images=[zoomed_img])

        async def _handle_calculate(args: dict[str, Any]) -> ToolResult:
            try:
                result = evaluate_calculations(list(args["expressions"]))
            except ValueError as exc:
                return ToolResult.failure("INVALID_CALCULATION", str(exc))
            return ToolResult(True, result)

        tools.append(ToolSpec(
            name="desktop_zoom_region",
            description=("Crop a rectangular region of the latest screenshot, upscale 2x when compact, "
                         "and overlay a fine 25/50-unit grid labeled in ORIGINAL full-screen "
                         + ("normalized 0..1000 coordinates (0,0 top-left; 1000,1000 bottom-right). "
                            if normalized_coords else "pixel coordinates. ")
                         + "Use when a button, link, cell, or input is small or a click missed. Coordinates read "
                         "from the zoomed image can be passed directly to desktop_perform_action. Calling this "
                         "on X11 also clears pointer recovery lock so you can retry with accurate coordinates."),
            parameters={
                "type": "object",
                "properties": {
                    "backend": {"type": "string", "enum": sorted(SUPPORTED_BACKENDS)},
                    "x1": {"type": "integer", "minimum": 0, "maximum": 8191},
                    "y1": {"type": "integer", "minimum": 0, "maximum": 8191},
                    "x2": {"type": "integer", "minimum": 0, "maximum": 8191},
                    "y2": {"type": "integer", "minimum": 0, "maximum": 8191},
                    "display": {"type": "string"},
                    "gui_url": {"type": "string"},
                    "token_env": {"type": "string"},
                },
                "required": ["backend", "x1", "y1", "x2", "y2"],
                "additionalProperties": False,
            },
            handler=_handle_zoom_region,
            timeout_sec=30.0,
        ))
        tools.append(ToolSpec(
            name="desktop_calculate",
            description=("Evaluate 1 to 30 exact Decimal arithmetic expressions (supports variable assignment, "
                         "+, -, *, /, //, %, **, comparisons, ternary a if cond else b, lists/tuples, and safe "
                         "functions: Decimal, round (ROUND_HALF_UP), floor, ceil, int, abs, min, max, sum, len). "
                         "Pure math expressions on Decimal/numbers/lists/tuples only — no attribute access, methods, "
                         "datetime objects, or imports. "
                         "Use for all sums, taxes, percentages, rounding, and numeric checks instead of mental math."),
            parameters={
                "type": "object",
                "properties": {
                    "expressions": {
                        "type": "array",
                        "minItems": 1,
                        "maxItems": 30,
                        "items": {"type": "string", "minLength": 1, "maxLength": 500},
                    },
                },
                "required": ["expressions"],
                "additionalProperties": False,
            },
            handler=_handle_calculate,
            timeout_sec=2.0,
        ))
    return tools
