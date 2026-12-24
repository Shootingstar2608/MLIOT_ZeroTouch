import json 
import pytest
from team_agent.contracts import ExecResult, ImageInput, ImageResult
from team_agent.desktop.screenshots import capture_screen

class FakeToolContext:
    def __init__(self, result:ExecResult, remaining: float=60.0) -> None:
        self._result = result
        self._remaining = remaining
        self.commands: list[str] = []

    async def exec(self, command: str, timeout_sec:float=30.0) -> ExecResult:
        self.commands.append(command)
        return self._result

    async def vision(self, images:list[ImageInput], prompt:str) -> ImageResult:
        return ImageResult(text="")

    def remaining_seconds(self) -> float:
        return self._remaining


@pytest.mark.asyncio
async def test_capture_screen_x11_success():
    fake_stdout = json.dumps({
        "mime_type": "image/png",
        "width": 1280,
        "height": 800,
        "data_base64": "iVBORw0KGgo=",
    })
    ctx = FakeToolContext(ExecResult(exit_code=0, stdout=fake_stdout))

    res = await capture_screen(ctx, backend="x11")

    assert res.ok is True
    assert res.error is None
    assert res.data["width"] == 1280
    assert res.data["height"] == 800
    assert "data_base64" not in res.data
    assert len(res.images) == 1
    assert res.images[0].width == 1280


@pytest.mark.asyncio
async def test_capture_screen_invalid_backend():
    ctx = FakeToolContext(ExecResult(exit_code=0))
    res = await capture_screen(ctx, backend="unknown")

    assert res.ok is False
    assert res.error is not None
    assert res.error.code == "invalid_backend"