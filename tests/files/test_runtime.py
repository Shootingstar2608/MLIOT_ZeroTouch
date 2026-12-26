import pytest

from team_agent.contracts import ExecResult
from team_agent.files._runtime import run_script


class StubContext:
    def __init__(self, result):
        self.result = result
        self.calls = 0

    async def exec(self, command, timeout_sec=30.0):
        self.calls += 1
        return self.result


@pytest.mark.parametrize("result", [
    ExecResult(1, '{"fake":true}', "execution failed"),
    ExecResult(0, "not JSON"),
    ExecResult(0, '["not object"]'),
    ExecResult(0, "x" * 100_001),
])
async def test_runtime_never_treats_invalid_execution_as_success(result):
    ctx = StubContext(result)
    with pytest.raises(ValueError):
        await run_script(ctx, "def main(args): return {}", {})
    assert ctx.calls == 1


async def test_oversize_and_nonfinite_arguments_fail_before_exec():
    ctx = StubContext(ExecResult(0, "{}"))
    for args in ({"text": "x" * 100_001}, {"text": "'" * 40_000}, {"number": float("nan")}):
        with pytest.raises(ValueError):
            await run_script(ctx, "def main(args): return {}", args)
    assert ctx.calls == 0


_DEPENDENCY_PROBE = '''
def main(args):
    import importlib
    import subprocess
    from types import SimpleNamespace

    installed = not args["missing"]
    installs = []

    def import_module(name):
        if not installed:
            raise ModuleNotFoundError("missing", name=name)
        return object()

    def install(argv, **kwargs):
        nonlocal installed
        installs.append(argv[1:])
        assert kwargs["timeout"] == 18
        if args.get("failure") == "timeout":
            raise subprocess.TimeoutExpired(argv, kwargs["timeout"])
        if args.get("failure") == "pip":
            return SimpleNamespace(returncode=7)
        installed = True
        return SimpleNamespace(returncode=0)

    importlib.import_module = import_module
    importlib.invalidate_caches = lambda: None
    subprocess.run = install
    ensure_xlsx_dependencies()
    ensure_xlsx_dependencies()
    return {"installs": installs}
'''


async def test_xlsx_dependencies_reuse_existing_installation(task_ctx):
    result = await run_script(task_ctx, _DEPENDENCY_PROBE, {"missing": False})
    assert result["installs"] == []


async def test_xlsx_dependencies_install_pinned_packages_once(task_ctx):
    result = await run_script(task_ctx, _DEPENDENCY_PROBE, {"missing": True})
    assert len(result["installs"]) == 1
    argv = result["installs"][0]
    assert argv[:3] == ["-m", "pip", "install"]
    assert argv[-2:] == ["openpyxl==3.1.5", "et-xmlfile==2.0.0"]
    assert "--retries" in argv and argv[argv.index("--retries") + 1] == "0"


@pytest.mark.parametrize(("failure", "message"), [
    ("pip", "pip exit 7"),
    ("timeout", "installation timed out"),
])
async def test_xlsx_dependency_failure_is_reported_without_stderr(task_ctx, failure, message):
    with pytest.raises(ValueError, match=message):
        await run_script(task_ctx, _DEPENDENCY_PROBE, {"missing": True, "failure": failure})


async def test_runtime_reports_structured_stdout_error_when_stderr_empty():
    ctx = StubContext(ExecResult(1, '{"__file_tool_error__":"Missing dependency"}', ""))
    with pytest.raises(ValueError, match="exit 1.*Missing dependency"):
        await run_script(ctx, "def main(args): return {}", {})
