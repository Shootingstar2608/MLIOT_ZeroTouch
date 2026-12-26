"""Run fixed document helpers in the task container; never open task files on host."""
from __future__ import annotations

import json
from pathlib import PurePosixPath
import shlex
from typing import Any

from ..contracts import ToolContext

# Attachments saved by the web tools live in /tmp; task data lives in /app.
TASK_ROOTS: tuple[str, ...] = ("/app", "/tmp")
MAX_STDOUT_CHARS = 8_000_000


class DocumentError(ValueError):
    """An expected failure with a stable code for ToolResult.failure."""

    def __init__(self, code: str, message: str, *, retryable: bool = False):
        super().__init__(message)
        self.code = code
        self.retryable = retryable


# Everything below runs with the task's own Python, so it is stdlib-only and
# avoids recent syntax. Dynamic values arrive as JSON, never as code.
_PRELUDE = r'''
import base64, io, json, os, shutil, struct, subprocess, sys

DEPS = "/tmp/team_agent_doc_deps"

class Fail(Exception):
    def __init__(self, code, message):
        Exception.__init__(self, message)
        self.code = code

def task_file(raw, roots, max_bytes):
    real = os.path.realpath(raw)
    allowed = [os.path.realpath(r) for r in roots]
    if not any(real.startswith(r.rstrip("/") + "/") for r in allowed):
        raise Fail("PATH_NOT_ALLOWED", "Path resolves outside the task data directories")
    if not os.path.exists(real):
        raise Fail("FILE_NOT_FOUND", "File does not exist: " + raw)
    if not os.path.isfile(real):
        raise Fail("NOT_A_FILE", "Path is not a regular file: " + raw)
    if os.path.getsize(real) > max_bytes:
        raise Fail("FILE_TOO_LARGE", "File exceeds %d bytes" % max_bytes)
    return real

def need(module, requirement):
    """Import a decoding library, else install it from the task's pip index."""
    import importlib
    if DEPS not in sys.path:
        sys.path.append(DEPS)
    try:
        return importlib.import_module(module)
    except ImportError:
        pass
    try:
        done = subprocess.run(
            [sys.executable, "-m", "pip", "install", "--disable-pip-version-check",
             "--no-input", "--retries", "0", "--timeout", "8", "--target", DEPS, requirement],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=25)
        ok = done.returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        ok = False
    if not ok:
        raise Fail("DEPENDENCY_MISSING", "The task has no %s and pip could not install it" % module)
    importlib.invalidate_caches()
    return importlib.import_module(module)

def sniff(raw):
    """Return (mime, width, height) from content; file extensions are not trusted."""
    if raw[:8] == b"\x89PNG\r\n\x1a\n" and len(raw) >= 24:
        return ("image/png",) + struct.unpack(">II", raw[16:24])
    if raw[:2] == b"\xff\xd8":
        i = 2
        while i + 9 < len(raw):
            if raw[i] != 0xFF:
                break
            marker = raw[i + 1]
            if marker == 0xFF:
                i += 1
                continue
            if 0xC0 <= marker <= 0xCF and marker not in (0xC4, 0xC8, 0xCC):
                h, w = struct.unpack(">HH", raw[i + 5:i + 9])
                return "image/jpeg", w, h
            i += 2 + struct.unpack(">H", raw[i + 2:i + 4])[0]
    return None, 0, 0

def packed(raw, **extra):
    mime, width, height = sniff(raw)
    if mime is None or width <= 0 or height <= 0:
        raise Fail("INVALID_IMAGE", "Could not produce a valid PNG/JPEG")
    out = {"mime_type": mime, "width": width, "height": height,
           "data_base64": base64.b64encode(raw).decode("ascii")}
    out.update(extra)
    return out
'''

_EPILOGUE = r'''
try:
    print(json.dumps(main(json.loads(sys.argv[1])), ensure_ascii=True))
except Fail as exc:
    print(json.dumps({"error": {"code": exc.code, "message": str(exc)[:500]}}))
except Exception as exc:
    print(json.dumps({"error": {"code": "DOCUMENT_ERROR",
          "message": (type(exc).__name__ + ": " + str(exc))[:500]}}))
'''


def check_path(path: str) -> str:
    """Reject bad paths early; the container re-checks after resolving symlinks."""
    pure = PurePosixPath(path) if isinstance(path, str) and "\x00" not in path else None
    if pure is None or not pure.is_absolute() or ".." in pure.parts:
        raise DocumentError("INVALID_PATH", "Use an absolute task path without '..'")
    if not any(pure.is_relative_to(root) and pure != PurePosixPath(root) for root in TASK_ROOTS):
        raise DocumentError("PATH_NOT_ALLOWED", f"Path must be under {', '.join(TASK_ROOTS)}")
    return str(pure)


async def run_script(ctx: ToolContext, source: str, args: dict[str, Any], *,
                     timeout_sec: float) -> dict[str, Any]:
    payload = json.dumps({**args, "roots": list(TASK_ROOTS)}, ensure_ascii=True)
    command = shlex.join(["python3", "-c", _PRELUDE + source + _EPILOGUE, payload])
    result = await ctx.exec(command, timeout_sec=timeout_sec)
    if result.exit_code != 0:
        detail = result.stderr.strip()[-400:] or "no diagnostic"
        raise DocumentError("TASK_COMMAND_FAILED",
                            f"Document helper exited {result.exit_code}: {detail}")
    if len(result.stdout) > MAX_STDOUT_CHARS:
        raise DocumentError("RESPONSE_TOO_LARGE", "Image is too large; use a smaller crop")
    try:
        data = json.loads(result.stdout)
        if not isinstance(data, dict):
            raise ValueError("not an object")
    except ValueError as exc:
        raise DocumentError("INVALID_HELPER_OUTPUT", "Document helper returned invalid JSON") from exc
    if error := data.get("error"):
        raise DocumentError(str(error["code"]), str(error["message"]))
    return data
