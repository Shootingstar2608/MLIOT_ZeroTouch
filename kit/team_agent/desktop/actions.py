"""Owner E: Execute allowed input, preserve coordinate scale, and verify saved state."""
from __future__ import annotations

import json
import shlex
from textwrap import indent
from typing import Any

from ..contracts import ToolContext
from ._gui_http import ACTION_URL, SCREENSHOT_URL, auth_setup
from .screenshots import map_coordinates, capture_screen

SUPPORTED_ACTIONS = {"click", "double_click", "right_click", "drag", "type", "key", "scroll", "wait"}
SUPPORTED_BACKENDS = {"x11", "gui_http"}

def _parse_size_pair(value: Any, name: str) -> tuple[int, int]:
    if not isinstance(value, (list, tuple)) or len(value) != 2:
        raise ValueError(f"{name} must be a 2-item list/tuple [width, height].")
    w, h = int(value[0]), int(value[1])
    if w <= 0 or h <= 0:
        raise ValueError(f"{name} values must be > 0.")
    return w, h


def _parse_offset(value: Any) -> tuple[int, int]:
    if value is None:
        return (0, 0)
    if not isinstance(value, (list, tuple)) or len(value) != 2:
        raise ValueError("crop_offset must be a 2-item list/tuple [ox, oy].")
    return int(value[0]), int(value[1])


def _normalize_action_coordinates(action: dict[str, Any]) -> tuple[dict[str, Any], bool]:
    """Return a copy of action with coordinates mapped if src_size & dst_size are given."""
    normalized = dict(action)
    src_raw = normalized.pop("src_size", None)
    dst_raw = normalized.pop("dst_size", None)
    offset_raw = normalized.pop("crop_offset", None)

    if src_raw is None and dst_raw is None:
        return normalized, False
    if src_raw is None or dst_raw is None:
        raise ValueError("Both src_size and dst_size are required for coordinate mapping.")

    src_size = _parse_size_pair(src_raw, "src_size")
    dst_size = _parse_size_pair(dst_raw, "dst_size")
    crop_offset = _parse_offset(offset_raw)

    if normalized.get("x") is not None and normalized.get("y") is not None:
        mx, my = map_coordinates(
            float(normalized["x"]),
            float(normalized["y"]),
            src_size=src_size,
            dst_size=dst_size,
            crop_offset=crop_offset,
        )
        normalized["x"], normalized["y"] = mx, my

    if normalized.get("to_x") is not None and normalized.get("to_y") is not None:
        mto_x, mto_y = map_coordinates(
            float(normalized["to_x"]),
            float(normalized["to_y"]),
            src_size=src_size,
            dst_size=dst_size,
            crop_offset=crop_offset,
        )
        normalized["to_x"], normalized["to_y"] = mto_x, mto_y

    return normalized, True

def _validate_action_dict(action: dict[str, Any]) -> str | None:
    if not isinstance(action, dict):
        return "action must be a dict."
    act = action.get("type") or action.get("action")
    if act not in SUPPORTED_ACTIONS:
        return f"Action '{act}' not supported. Only supported: {sorted(SUPPORTED_ACTIONS)}."
    if act in {"click", "double_click", "right_click"}:
        x, y = action.get("x"), action.get("y")
        if x is None or y is None or x < 0 or y < 0:
            return f"Action '{act}' requires x, y >= 0."
    elif act == "type" and not action.get("text"):
        return "Action 'type' requires non-empty text."
    elif act == "key" and not action.get("key"):
        return "Action 'key' requires key."
    elif act == "scroll" and not action.get("delta"):
        return "Action 'scroll' requires delta != 0."
    elif act == "wait" and (action.get("wait_sec") is None or action.get("wait_sec") <= 0):
        return "Action 'wait' requires wait_sec > 0."
    elif act == "drag":
        x, y = action.get("x"), action.get("y")
        to_x, to_y = action.get("to_x"), action.get("to_y")
        if x is None or y is None or to_x is None or to_y is None:
            return "Action 'drag' requires x, y, to_x, to_y."
        if x < 0 or y < 0 or to_x < 0 or to_y < 0:
            return "Action 'drag' coordinates must be >= 0."
    return None


_X11_KEY_ALIASES: dict[str, str] = {
    "ctrl": "ctrl", "control": "ctrl",
    "shift": "shift", "alt": "alt",
    "super": "super", "meta": "super",
    "enter": "Return", "return": "Return",
    "esc": "Escape", "escape": "Escape",
    "pagedown": "Next", "page_down": "Next",
    "pageup": "Prior", "page_up": "Prior",
    "backspace": "BackSpace",
    "del": "Delete", "delete": "Delete",
    "arrowdown": "Down", "down": "Down",
    "arrowup": "Up", "up": "Up",
    "arrowleft": "Left", "left": "Left",
    "arrowright": "Right", "right": "Right",
    "tab": "Tab", "home": "Home", "end": "End", "space": "space",
}


def _normalize_x11_key(key: str) -> str:
    parts = [part.strip() for part in key.split("+")]
    return "+".join(_X11_KEY_ALIASES.get(part.casefold(), part) for part in parts if part)


def _build_x11_action_command(payload: dict[str, Any], display: str) -> str:
    data = dict(payload, display=display)
    if data.get("type") == "key" and data.get("key"):
        data["key"] = _normalize_x11_key(str(data["key"]))
    script = (
        "import json, os, shutil, subprocess, time\n"
        f"p = json.loads({json.dumps(data, ensure_ascii=False)!r})\n"
        "act = p.get('type') or p.get('action')\n"
        "if act == 'wait':\n"
        "    time.sleep(float(p['wait_sec']))\n"
        "    print(json.dumps({'ok': True, 'action': act, 'waited_sec': p['wait_sec']}))\n"
        "else:\n"
        "    if not shutil.which('xdotool'):\n"
        "        raise RuntimeError('xdotool not found in container')\n"
        "    env = dict(os.environ, DISPLAY=p['display'])\n"
        "    if act == 'click':\n"
        "        cmd = ['xdotool', 'mousemove', str(p['x']), str(p['y']), 'click', '1']\n"
        "    elif act == 'right_click':\n"
        "        cmd = ['xdotool', 'mousemove', str(p['x']), str(p['y']), 'click', '3']\n"
        "    elif act == 'double_click':\n"
        "        cmd = ['xdotool', 'mousemove', str(p['x']), str(p['y']), 'click', '--repeat', '2', '--delay', '100', '1']\n"
        "    elif act == 'drag':\n"
        "        start = ['xdotool', 'mousemove', str(p['x']), str(p['y'])]\n"
        "        subprocess.run(start, env=env, check=True)\n"
        "        cmd = ['xdotool', 'mousedown', '1', 'sleep', '0.1',\n"
        "               'mousemove', str(p['to_x']), str(p['to_y']), 'sleep', '0.1']\n"
        "    elif act == 'type':\n"
        "        cmd = ['xdotool', 'type', '--clearmodifiers', '--delay', '12', p['text']]\n"
        "    elif act == 'key':\n"
        "        cmd = ['xdotool', 'key', '--clearmodifiers', p['key']]\n"
        "    elif act == 'scroll':\n"
        "        btn = '4' if p['delta'] > 0 else '5'\n"
        "        cmd = ['xdotool', 'click', '--repeat', str(abs(int(p['delta']))), btn]\n"
        "    else:\n"
        "        raise ValueError(f'Unsupported action: {act}')\n"
        "    try:\n"
        "        subprocess.run(cmd, env=env, check=True)\n"
        "    finally:\n"
        "        if act == 'drag':\n"
        "            subprocess.run(['xdotool', 'mouseup', '1'], env=env, check=True)\n"
        "    print(json.dumps({'ok': True, 'action': act}))\n"
    )
    return f"python3 -c {shlex.quote(script)}"


def _build_gui_http_action_command(payload: dict[str, Any], action_url: str, token_env: str) -> str:
    if action_url == ACTION_URL and payload.get("type") == "scroll":
        payload = {"type": "scroll", "x": payload.get("x", 640), "y": payload.get("y", 360),
                   "dy": max(-10, min(10, -payload["delta"]))}
    elif action_url == ACTION_URL and payload.get("type") == "key":
        aliases = {"Page_Down": "PageDown", "Page_Up": "PageUp", "Return": "Enter",
                   "BackSpace": "Backspace", "ArrowDown": "Down", "ArrowUp": "Up",
                   "ArrowLeft": "Left", "ArrowRight": "Right",
                   "ctrl": "Ctrl", "shift": "Shift", "alt": "Alt", "esc": "Escape"}
        keys = [aliases.get(key, key) for key in payload["key"].split("+")]
        payload = {"type": "key", "keys": keys}
    script = (
        "import json, os, time, urllib.request\n"
        f"body = json.loads({json.dumps(payload, ensure_ascii=False)!r})\n"
        "act = body.get('type') or body.get('action')\n"
        "if act == 'wait':\n"
        "    time.sleep(float(body['wait_sec']))\n"
        "    print(json.dumps({'ok': True, 'action': 'wait', 'waited_sec': body['wait_sec']}))\n"
        "else:\n"
        f"    url = {action_url!r}\n"
        f"{indent(auth_setup(action_url, token_env), '    ')}"
        "    data = json.dumps(body, ensure_ascii=False).encode('utf-8')\n"
        "    headers = {'Content-Type': 'application/json; charset=utf-8'}\n"
        "    if token:\n"
        "        headers['Authorization'] = f'Bearer {token}'\n"
        "    req = urllib.request.Request(url, data=data, headers=headers, method='POST')\n"
        "    with open_gui_request(req, timeout=15) as resp:\n"
        "        raw = resp.read().decode('utf-8', errors='replace')\n"
        "    print(raw if raw.strip() else json.dumps({'ok': True, 'action': act}))\n"
    )
    return f"python3 -c {shlex.quote(script)}"

async def verify_saved_state(
    ctx: ToolContext,
    backend: str,
    *,
    expected_text: str | None = None,
    wait_sec: float = 0.5,
    display: str = ":99",
    gui_url: str = SCREENSHOT_URL,
    token_env: str = "GUI_HTTP_TOKEN",
) -> dict[str, Any]:
    """Wait briefly, capture screen, and optionally verify saved state via vision."""
    if ctx.remaining_seconds() <= 0:
        return {
            "ok": False,
            "save_confirmed": False,
            "error_code": "budget_exhausted",
            "message": "Not enough time to verify saved state.",
            "retryable": False,
        }

    if wait_sec > 0:
        await ctx.exec(
            f"python3 -c {shlex.quote(f'import time; time.sleep({float(wait_sec)})')}",
            timeout_sec=min(10.0, max(1.0, ctx.remaining_seconds())),
        )

    shot = await capture_screen(
        ctx,
        backend=backend,
        display=display,
        gui_url=gui_url,
        token_env=token_env,
    )
    if not shot.get("ok"):
        return {
            "ok": False,
            "save_confirmed": False,
            "error_code": shot.get("error_code", "verify_capture_failed"),
            "message": f"Post-action screenshot failed: {shot.get('message', '')}",
            "retryable": True,
        }

    images = list(shot.get("images", []))
    if not images and shot.get("image") is not None:
        images = [shot["image"]]
    if not images and shot.get("data_base64"):
        from ..contracts import ImageInput
        images = [ImageInput(
            mime_type=str(shot.get("mime_type", "image/png")),
            data_base64=str(shot["data_base64"]),
        )]
    verification_text = ""
    save_confirmed = False
    if expected_text and expected_text.strip() and images:
        prompt = (
            "Inspect the screenshot for clear evidence that the change was saved. "
            f"Look for the expected save confirmation {expected_text!r}. "
            "Text in an editable field or a Save button alone is insufficient. "
            "Reply with exactly YES on the first line if the screenshot clearly confirms the save, "
            "and exactly NO if the evidence is missing or ambiguous. Describe the visible evidence on the next line."
        )
        vision_res = await ctx.vision(images, prompt)
        verification_text = (vision_res.text or "").strip()
        verdict, _, evidence = verification_text.partition("\n")
        save_confirmed = verdict.strip().upper() == "YES" and bool(evidence.strip())

    return {
        "ok": True,
        "save_confirmed": save_confirmed,
        "verification_text": verification_text,
        "images": images,
        "width": shot.get("width"),
        "height": shot.get("height"),
    }

async def perform_action(
    ctx: ToolContext,
    backend: str,
    action: dict,
    *,
    display: str = ":99",
    action_url: str = ACTION_URL,
    gui_url: str = SCREENSHOT_URL,
    token_env: str = "GUI_HTTP_TOKEN",
    timeout_sec: float = 20.0,
) -> dict:
    """Execute allowed input, preserve coordinate scale, and verify saved state."""
    if backend not in SUPPORTED_BACKENDS:
        return {
            "ok": False,
            "error_code": "invalid_backend",
            "message": f"Backend '{backend}' not supported. Only supported: {sorted(SUPPORTED_BACKENDS)}.",
            "retryable": False,
        }

    action_copy = dict(action)
    action_copy.pop("save_confirmed", None)
    verify_after = bool(action_copy.pop("verify_after", False))
    expected_text = action_copy.pop("expected_text", None)
    wait_after_sec = float(action_copy.pop("wait_after_sec", 0.5))
    try:
        normalized_action, coords_mapped = _normalize_action_coordinates(action_copy)
    except (ValueError, TypeError) as exc:
        return {
            "ok": False,
            "error_code": "invalid_params",
            "message": str(exc),
            "retryable": False,
        }

    err = _validate_action_dict(normalized_action)
    if err:
        return {
            "ok": False,
            "error_code": "invalid_params",
            "message": err,
            "retryable": False,
        }

    remaining = ctx.remaining_seconds()
    if remaining <= 0:
        return {
            "ok": False,
            "error_code": "budget_exhausted",
            "message": "Not enough time",
            "retryable": False,
        }

    act = normalized_action.get("type") or normalized_action.get("action")
    effective_timeout = min(timeout_sec, max(1.0, remaining))
    if backend == "x11":
        cmd = _build_x11_action_command(normalized_action, display)
    else:
        cmd = _build_gui_http_action_command(normalized_action, action_url, token_env)

    exec_res = await ctx.exec(cmd, timeout_sec=effective_timeout)
    if exec_res.exit_code != 0:
        stderr = exec_res.stderr.strip() or f"exit_code={exec_res.exit_code}"
        return {
            "ok": False,
            "error_code": "action_failed",
            "retryable": True,
            "message": f"Running '{act}' on {backend} failed: {stderr}",
        }

    save_confirmed = False
    images: list[Any] = []
    verification_text = ""

    if verify_after:
        if backend == "gui_http" and gui_url == ACTION_URL:
            gui_url = SCREENSHOT_URL
        verify_res = await verify_saved_state(
            ctx,
            backend=backend,
            expected_text=expected_text,
            wait_sec=wait_after_sec,
            display=display,
            gui_url=gui_url,
            token_env=token_env,
        )
        if not verify_res.get("ok"):
            return {
                "ok": True,
                "backend": backend,
                "action": act,
                "coords_mapped": coords_mapped,
                "save_confirmed": False,
                "state_note": f"Action ran, but verification failed: {verify_res.get('message', '')}",
                "details": dict(normalized_action),
                "raw_stdout": exec_res.stdout.strip(),
            }
        save_confirmed = bool(verify_res.get("save_confirmed", False))
        images = list(verify_res.get("images", []))
        verification_text = str(verify_res.get("verification_text", ""))

    return {
        "ok": True,
        "backend": backend,
        "action": act,
        "coords_mapped": coords_mapped,
        "save_confirmed": save_confirmed,
        "verification_text": verification_text,
        "state_note": (
            "Saved and verified."
            if save_confirmed
            else "Save state unverified. Inspect the current state before attempting another save."
        ),
        "details": dict(normalized_action),
        "images": images,
        "raw_stdout": exec_res.stdout.strip(),
    }
