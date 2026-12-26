"""Run fixed task scripts against synthetic temporary files, not BTC inputs."""
import os
import shlex
import subprocess
import sys

import pytest

from team_agent.contracts import ExecResult


class FakeTaskContext:
    def __init__(self, root):
        self.root = root
        self.commands = []
        for folder in ("files", "logs", "backup", "config", "chia_se",
                       "ho_so", "du_lieu_cu", "output"):
            (root / folder).mkdir(parents=True)

    def remaining_seconds(self):
        return 120.0

    async def exec(self, command, timeout_sec=30.0):
        self.commands.append((command, timeout_sec))
        argv = shlex.split(command)
        assert argv[:2] == ["python3", "-c"] and len(argv) == 4
        # The sole test-only change remaps /app to a temporary synthetic task.
        assert argv[2].count('_ROOT = Path("/app")') == 1
        argv[2] = argv[2].replace('_ROOT = Path("/app")',
                                  f"_ROOT = Path({str(self.root)!r})")
        result = subprocess.run([sys.executable, *argv[1:]],
                                cwd=self.root, capture_output=True, text=True,
                                timeout=timeout_sec, check=False,
                                env={"PATH": os.environ.get("PATH", ""),
                                     "PYTHONPATH": os.environ.get("PYTHONPATH", ""),
                                     "PYTHONUTF8": "1"})
        return ExecResult(result.returncode, result.stdout, result.stderr)


@pytest.fixture
def task_ctx(tmp_path):
    return FakeTaskContext(tmp_path / "task")
