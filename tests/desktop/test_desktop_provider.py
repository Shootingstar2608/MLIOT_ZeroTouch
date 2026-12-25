import json
import pytest
from team_agent.contracts import ExecResult, ImageInput, ImageResult
from team_agent.desktop import build_tools


class FakeToolContext:
    def __init__(self, result: ExecResult, remaining: float = 60.0) -> None:
        self._result = result
        self._remaining = remaining
        self.commands: list[str] = []

    async def exec(self, command: str, timeout_sec: float = 30.0) -> ExecResult:
        self.commands.append(command)
        return self._result

    async def upload_file(self, local_path: str, task_path: str) -> None: ...
    async def download_file(self, task_path: str, local_path: str) -> None: ...
    async def vision(self, images: list[ImageInput], prompt: str) -> ImageResult:
        return ImageResult(text="")

    def remaining_seconds(self) -> float:
        return self._remaining


def test_build_tools_metadata_and_schema():
    ctx = FakeToolContext(ExecResult(exit_code=0))
    tools = build_tools(ctx)
    names = [t.name for t in tools]

    assert names == ["desktop_capture_screen", "desktop_perform_action"]
    for spec in tools:
        assert spec.name.startswith("desktop_")
        assert spec.timeout_sec > 0
        assert spec.parameters["type"] == "object"
        assert "required" in spec.parameters
        assert spec.parameters["additionalProperties"] is False


@pytest.mark.asyncio
async def test_capture_screen_tool_handler_success_and_failure():
    fake_stdout = json.dumps({
        "mime_type": "image/png",
        "width": 1280,
        "height": 800,
        "data_base64": "iVBORw0KGgo=",
    })
    ctx = FakeToolContext(ExecResult(exit_code=0, stdout=fake_stdout))
    tool = {t.name: t for t in build_tools(ctx)}["desktop_capture_screen"]

    res = await tool.handler({"backend": "x11"})
    assert res.ok is True
    assert res.error is None
    assert res.data["width"] == 1280
    assert "data_base64" not in res.data
    assert len(res.images) == 1

    bad = await tool.handler({"backend": "invalid"})
    assert bad.ok is False
    assert bad.error is not None
    assert bad.error.code == "invalid_backend"


@pytest.mark.asyncio
async def test_perform_action_tool_handler_success_and_failure():
    ctx = FakeToolContext(ExecResult(exit_code=0, stdout='{"ok": true}'))
    tool = {t.name: t for t in build_tools(ctx)}["desktop_perform_action"]

    res = await tool.handler({
        "backend": "gui_http",
        "action": {"type": "click", "x": 100, "y": 200, "save_confirmed": True},
    })
    assert res.ok is True
    assert res.error is None
    assert res.data["backend"] == "gui_http"
    assert res.data["save_confirmed"] is False
    assert "save_confirmed" not in res.data["details"]
    assert "save_confirmed" not in ctx.commands[0]

    bad = await tool.handler({
        "backend": "x11",
        "action": {"type": "click", "x": 100},  # thiếu y
    })
    assert bad.ok is False
    assert bad.error is not None
    assert bad.error.code == "invalid_params"
