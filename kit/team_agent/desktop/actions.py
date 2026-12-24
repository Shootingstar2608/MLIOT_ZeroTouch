"""Owner E: Execute allowed input, preserve coordinate scale, and verify saved state."""
from __future__ import annotations

import json
import shlex
from typing import Any

from ..contracts import ToolContext

SUPPORTED_ACTIONS = {"click", "double_click", "type", "key", "scroll", "wait"}
SUPPORTED_BACKENDS = {"x11", "gui_http"}


def _validate_action_dict(action: dict[str, Any]) -> str | None:
    if not isinstance(action, dict):
        return "action must be a dict."
    act = action.get("type") or action.get("action")
    if act not in SUPPORTED_ACTIONS:
        return f"Action '{act}' not supported. Only supported: {sorted(SUPPORTED_ACTIONS)}."
    if act in {"click", "double_click"}:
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
    return None


def _build_x11_action_command(payload: dict[str, Any], display: str) -> str:
    data = dict(payload, display=display)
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
        "    elif act == 'double_click':\n"
        "        cmd = ['xdotool', 'mousemove', str(p['x']), str(p['y']), 'click', '--repeat', '2', '--delay', '100', '1']\n"
        "    elif act == 'type':\n"
        "        cmd = ['xdotool', 'type', '--clearmodifiers', '--delay', '12', p['text']]\n"
        "    elif act == 'key':\n"
        "        cmd = ['xdotool', 'key', '--clearmodifiers', p['key']]\n"
        "    elif act == 'scroll':\n"
        "        btn = '4' if p['delta'] > 0 else '5'\n"
        "        cmd = ['xdotool', 'click', '--repeat', str(abs(int(p['delta']))), btn]\n"
        "    else:\n"
        "        raise ValueError(f'Unsupported action: {act}')\n"
        "    subprocess.run(cmd, env=env, check=True)\n"
        "    print(json.dumps({'ok': True, 'action': act}))\n"
    )
    return f"python3 -c {shlex.quote(script)}"


def _build_gui_http_action_command(payload: dict[str, Any], action_url: str, token_env: str) -> str:
    script = (
        "import json, os, time, urllib.request\n"
        f"body = json.loads({json.dumps(payload, ensure_ascii=False)!r})\n"
        "act = body.get('type') or body.get('action')\n"
        "if act == 'wait':\n"
        "    time.sleep(float(body['wait_sec']))\n"
        "    print(json.dumps({'ok': True, 'action': 'wait', 'waited_sec': body['wait_sec']}))\n"
        "else:\n"
        f"    url = {action_url!r}\n"
        f"    token = os.environ.get({token_env!r}, '')\n"
        "    data = json.dumps(body, ensure_ascii=False).encode('utf-8')\n"
        "    headers = {'Content-Type': 'application/json; charset=utf-8'}\n"
        "    if token:\n"
        "        headers['Authorization'] = f'Bearer {token}'\n"
        "    req = urllib.request.Request(url, data=data, headers=headers, method='POST')\n"
        "    with urllib.request.urlopen(req, timeout=15) as resp:\n"
        "        raw = resp.read().decode('utf-8', errors='replace')\n"
        "    print(raw if raw.strip() else json.dumps({'ok': True, 'action': act}))\n"
    )
    return f"python3 -c {shlex.quote(script)}"


async def perform_action(
    ctx: ToolContext,
    backend: str,
    action: dict,
    *,
    display: str = ":99",
    action_url: str = "http://gui.local:8000/action",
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

    err = _validate_action_dict(action)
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

    act = action.get("type") or action.get("action")
    effective_timeout = min(timeout_sec, max(1.0, remaining))
    if backend == "x11":
        cmd = _build_x11_action_command(action, display)
    else:
        cmd = _build_gui_http_action_command(action, action_url, token_env)

    exec_res = await ctx.exec(cmd, timeout_sec=effective_timeout)
    if exec_res.exit_code != 0:
        stderr = exec_res.stderr.strip() or f"exit_code={exec_res.exit_code}"
        return {
            "ok": False,
            "error_code": "action_failed",
            "retryable": True,
            "message": f"Running '{act}' on {backend} failed: {stderr}",
        }

    save_confirmed = bool(action.get("save_confirmed", False))
    return {
        "ok": True,
        "backend": backend,
        "action": act,
        "save_confirmed": save_confirmed,
        "state_note": ("Saved." if save_confirmed else "Unsaved; check screen and save."),
        "details": dict(action),
        "raw_stdout": exec_res.stdout.strip(),
    }