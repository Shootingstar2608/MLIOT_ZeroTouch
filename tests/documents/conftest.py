"""Run the provider's real task helpers locally; only the model is faked."""
import importlib.util
import os
import shlex
import shutil
import subprocess
import sys

import pytest

from team_agent.contracts import ExecResult, ImageResult
from team_agent.documents import _runtime

HAS_POPPLER = all(shutil.which(t) for t in ("pdfinfo", "pdftotext", "pdftoppm", "pdfimages"))
HAS_PIL = importlib.util.find_spec("PIL") is not None
HAS_PDFIUM = importlib.util.find_spec("pypdfium2") is not None and HAS_PIL


class FakeTaskContext:
    """A temporary folder stands in for /app. No Docker, gateway or BTC data."""

    def __init__(self, root):
        self.root = root
        self.commands = []
        self.vision_calls = []
        self.replies = []
        self.remaining = 500.0
        self.path_env = os.environ.get("PATH", "")

    def add(self, name, content):
        target = self.root / name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(content)
        return str(target)

    def remaining_seconds(self):
        return self.remaining

    async def exec(self, command, timeout_sec=30.0):
        self.commands.append(command)
        argv = shlex.split(command)
        assert argv[:2] == ["python3", "-c"] and len(argv) == 4
        # PIP_NO_INDEX keeps the suite offline when an optional library is absent.
        done = subprocess.run([sys.executable, *argv[1:]], capture_output=True, text=True,
                              timeout=timeout_sec, check=False,
                              env={"PATH": self.path_env, "PIP_NO_INDEX": "1", "PYTHONUTF8": "1",
                                   "PYTHONPATH": os.environ.get("PYTHONPATH", "")})
        return ExecResult(done.returncode, done.stdout, done.stderr)

    async def vision(self, images, prompt):
        self.vision_calls.append((images, prompt))
        reply = self.replies.pop(0) if self.replies else ImageResult("nội dung ảnh")
        if isinstance(reply, Exception):
            raise reply
        return reply


@pytest.fixture
def task(tmp_path, monkeypatch):
    root = tmp_path / "app"
    root.mkdir()
    monkeypatch.setattr(_runtime, "TASK_ROOTS", (str(root),))
    return FakeTaskContext(root)


@pytest.fixture(params=["poppler", "pypdfium2"])
def pdf_task(request, task, tmp_path):
    """The same behavior is required from either backend found in a container."""
    if request.param == "poppler":
        if not HAS_POPPLER:
            pytest.skip("poppler-utils is not installed on this machine")
    else:
        if not HAS_PDFIUM:
            pytest.skip("pypdfium2 and pillow are not installed on this machine")
        task.path_env = str(tmp_path / "no-tools")
    task.backend = request.param
    return task
