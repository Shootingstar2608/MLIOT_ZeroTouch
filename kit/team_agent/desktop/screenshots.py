"""Owner E: Capture X11 or gui.local runtime screen, with original dimensions."""
from __future__ import annotations

import base64
from hashlib import sha256
import json
import shlex
from typing import Any

from ..contracts import ImageInput, ToolContext
from ._gui_http import SCREENSHOT_URL, auth_setup


def screen_fingerprint(image: ImageInput) -> bytes:
    """Compare PNG display data while ignoring nonvisual metadata such as timestamps."""
    raw = base64.b64decode(image.data_base64)
    png = b"\x89PNG\r\n\x1a\n"
    if raw.startswith(png):
        digest = sha256()
        offset = len(png)
        while offset + 12 <= len(raw):
            length = int.from_bytes(raw[offset:offset + 4], "big")
            end = offset + length + 12
            if end > len(raw):
                break
            kind = raw[offset + 4:offset + 8]
            if kind in {b"IHDR", b"PLTE", b"tRNS", b"IDAT"}:
                digest.update(raw[offset + 4:end - 4])
            if kind == b"IEND":
                return digest.digest()
            offset = end
    return sha256(raw).digest()


def _build_x11_command(display: str) -> str:
    script = (
        "import base64, json, os, shutil, subprocess, struct, tempfile\n"
        f"env = dict(os.environ, DISPLAY={display!r})\n"
        "with tempfile.NamedTemporaryFile(suffix='.png', delete=False) as f:\n"
        "    path = f.name\n"
        "try:\n"
        "    if shutil.which('import'):\n"
        "        subprocess.run(['import', '-window', 'root', path], env=env, check=True)\n"
        "    elif shutil.which('scrot'):\n"
        "        subprocess.run(['scrot', path], env=env, check=True)\n"
        "    else:\n"
        "        raise RuntimeError('No X11 capture tool found (import/scrot)')\n"
        "    raw = open(path, 'rb').read()\n"
        "    if raw[:8] != b'\\x89PNG\\r\\n\\x1a\\n':\n"
        "        raise RuntimeError('Captured file is not a valid PNG')\n"
        "    w, h = struct.unpack('>II', raw[16:24])\n"
        "    print(json.dumps({\n"
        "        'mime_type': 'image/png',\n"
        "        'width': w,\n"
        "        'height': h,\n"
        "        'data_base64': base64.b64encode(raw).decode('ascii'),\n"
        "    }))\n"
        "finally:\n"
        "    if os.path.exists(path):\n"
        "        os.remove(path)\n"
    )
    return f"python3 -c {shlex.quote(script)}"


def _build_gui_http_command(url: str, token_env: str) -> str:
    script = (
        "import base64, json, os, struct, urllib.request\n"
        f"url = {url!r}\n"
        f"{auth_setup(url, token_env)}"
        "headers = {'Authorization': f'Bearer {token}'} if token else {}\n"
        "req = urllib.request.Request(url, headers=headers, method='GET')\n"
        "with open_gui_request(req, timeout=15) as resp:\n"
        "    raw = resp.read()\n"
        "    ctype = resp.headers.get('Content-Type', 'image/png').split(';')[0].strip()\n"
        "if ctype == 'image/png' and raw[:8] == b'\\x89PNG\\r\\n\\x1a\\n':\n"
        "    width, height = struct.unpack('>II', raw[16:24])\n"
        "else:\n"
        "    raise RuntimeError(f'Unsupported or invalid image response: {ctype}')\n"
        "print(json.dumps({\n"
        "    'mime_type': ctype,\n"
        "    'width': width,\n"
        "    'height': height,\n"
        "    'data_base64': base64.b64encode(raw).decode('ascii'),\n"
        "}))\n"
    )
    return f"python3 -c {shlex.quote(script)}"


def map_coordinates(
    x: float,
    y: float,
    *,
    src_size: tuple[int, int],
    dst_size: tuple[int, int],
    crop_offset: tuple[int, int] = (0, 0),
) -> tuple[int, int]:
    """Map coordinates from a resized/cropped image back to the original screen."""
    src_w, src_h = src_size
    dst_w, dst_h = dst_size
    if src_w <= 0 or src_h <= 0 or dst_w <= 0 or dst_h <= 0:
        raise ValueError("Dimensions must be positive")
    ox, oy = crop_offset
    return round(x * (dst_w / src_w) + ox), round(y * (dst_h / src_h) + oy)


async def capture_screen(
    ctx: ToolContext,
    backend: str,
    *,
    display: str = ":99",
    gui_url: str = SCREENSHOT_URL,
    token_env: str = "GUI_HTTP_TOKEN",
    timeout_sec: float = 30.0,
) -> dict[str, Any]:
    """Capture X11 or gui.local runtime screen, with original dimensions."""
    if backend == "x11":
        cmd = _build_x11_command(display)
    elif backend == "gui_http":
        cmd = _build_gui_http_command(gui_url, token_env)
    else:
        return {
            "ok": False,
            "error_code": "invalid_backend",
            "message": f"Unsupported backend: {backend}",
            "retryable": False,
        }

    if ctx.remaining_seconds() <= 0:
        return {
            "ok": False,
            "error_code": "budget_exhausted",
            "message": "Execution budget exhausted",
            "retryable": False,
        }

    effective_timeout = min(timeout_sec, max(1.0, ctx.remaining_seconds()))
    res = await ctx.exec(cmd, timeout_sec=effective_timeout)

    if res.exit_code != 0:
        return {
            "ok": False,
            "error_code": "capture_failed",
            "message": res.stderr.strip() or "Screenshot capture failed",
            "retryable": True,
        }

    try:
        payload: dict[str, Any] = json.loads(res.stdout)
        image = ImageInput(
            mime_type=str(payload["mime_type"]),
            data_base64=str(payload["data_base64"]),
            width=int(payload["width"]),
            height=int(payload["height"]),
        )
    except (json.JSONDecodeError, KeyError, TypeError, ValueError) as exc:
        return {
            "ok": False,
            "error_code": "invalid_capture_payload",
            "message": f"Invalid screenshot payload: {exc}",
            "retryable": False,
        }

    return {
        "ok": True,
        "backend": backend,
        "width": image.width,
        "height": image.height,
        "mime_type": image.mime_type,
        "display": display if backend == "x11" else None,
        "source_url": gui_url if backend == "gui_http" else None,
        "images": [image],
    }
