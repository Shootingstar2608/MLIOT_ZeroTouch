"""Execute fixed data helpers in the task container; never read task files on host."""
from __future__ import annotations

import json
import shlex

from ..contracts import ToolContext


# Injected alongside fixed provider code. The only dynamic input is JSON argv.
_PRELUDE = '''
import json
import os
import stat
import sys
import tempfile
from contextlib import contextmanager
from pathlib import Path, PurePosixPath

_ROOT = Path("/app")
_READ_ROOTS = {"files", "output", "chia_se", "logs", "backup", "config",
               "ho_so", "du_lieu_cu"}

def task_path(raw, *, write=False):
    if not isinstance(raw, str) or not raw or "\\x00" in raw or "\\\\" in raw:
        raise ValueError("Expected an absolute POSIX task path")
    logical = PurePosixPath(raw)
    parts = logical.parts
    if (len(parts) < 3 or parts[:2] != ("/", "app") or ".." in parts
            or parts[2] not in _READ_ROOTS):
        raise ValueError("Path is outside supported task data directories")
    if write and (parts[2] != "output" or len(parts) < 4):
        raise ValueError("Writes are limited to files/subdirectories under /app/output")
    path = _ROOT
    if path.is_symlink():
        raise ValueError("Task root must not be a symlink")
    for i, part in enumerate(parts[2:]):
        path = path / part
        if path.is_symlink():
            raise ValueError("Symlink paths are not supported")
        try:
            mode = path.stat().st_mode
        except FileNotFoundError:
            continue
        if not (stat.S_ISREG(mode) or stat.S_ISDIR(mode)):
            raise ValueError("Special files are not supported")
        if i < len(parts[2:]) - 1 and not stat.S_ISDIR(mode):
            raise ValueError("A path parent is not a directory")
    return path

@contextmanager
def atomic_target(path):
    # Callers must obtain path through task_path(..., write=True).
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, raw = tempfile.mkstemp(prefix=".file-tool-", suffix=path.suffix,
                               dir=path.parent)
    os.close(fd)
    temp = Path(raw)
    try:
        yield temp
        os.replace(temp, path)
    finally:
        temp.unlink(missing_ok=True)

def ensure_xlsx_dependencies():
    # This runs inside the task, not in the Python environment hosting the agent.
    import importlib
    import subprocess

    try:
        importlib.import_module("et_xmlfile")
        importlib.import_module("openpyxl")
        return
    except ModuleNotFoundError as exc:
        if exc.name not in {"et_xmlfile", "openpyxl"}:
            raise
    try:
        result = subprocess.run(
            [sys.executable, "-m", "pip", "install", "--disable-pip-version-check",
             "--no-input", "--retries", "0", "--timeout", "8",
             "openpyxl==3.1.5", "et-xmlfile==2.0.0"],
            capture_output=True, timeout=18, check=False,
        )
    except subprocess.TimeoutExpired as exc:
        raise RuntimeError("XLSX dependency installation timed out in the task") from exc
    if result.returncode != 0:
        raise RuntimeError(f"XLSX dependency install failed (pip exit {result.returncode}); "
                           "check the task's allowed package index")
    importlib.invalidate_caches()
    importlib.import_module("et_xmlfile")
    importlib.import_module("openpyxl")
'''


async def run_script(ctx: ToolContext, source: str, args: dict, *,
                     timeout_sec: float = 30.0) -> dict:
    """Run a fixed helper with a JSON payload; reject invalid/non-object output."""
    payload = json.dumps(args, ensure_ascii=True, allow_nan=False, separators=(",", ":"))
    if len(payload) > 100_000:
        raise ValueError("Data tool arguments too large; use a smaller range or shell processing")
    script = (_PRELUDE + "\n" + source + '''
try:
    result = main(json.loads(sys.argv[1]))
    print(json.dumps(result, ensure_ascii=True, allow_nan=False))
except Exception as exc:
    # Some runtimes do not capture stderr; keep an explicit stdout diagnostic.
    print(json.dumps({"__file_tool_error__": type(exc).__name__ + ": " + str(exc)[:500]},
                     ensure_ascii=True))
    sys.exit(1)
''')
    command = shlex.join(["python3", "-c", script, payload])
    if len(command.encode("utf-8")) > 120_000:
        raise ValueError("Task command too large; request a smaller operation")
    result = await ctx.exec(command, timeout_sec=timeout_sec)
    if result.exit_code != 0:
        detail = result.stderr.strip()
        if not detail and len(result.stdout) <= 10_000:
            try:
                data = json.loads(result.stdout)
                if isinstance(data, dict):
                    detail = str(data.get("__file_tool_error__", ""))
            except ValueError:
                pass
        message = f"Task data operation failed (exit {result.exit_code})"
        raise ValueError(message + (": " + detail[:600] if detail else ""))
    if len(result.stdout) > 100_000:
        raise ValueError("Task data response too large; request a narrower range")
    try:
        data = json.loads(result.stdout)
    except ValueError as exc:
        raise ValueError("Task helper returned invalid JSON") from exc
    if not isinstance(data, dict):
        raise ValueError("Task helper must return a JSON object")
    return data
