import json
import pytest
from team_agent.contracts import ExecResult, ImageInput, ImageResult
from team_agent.desktop.screenshots import capture_screen, map_coordinates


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

    assert res["ok"] is True
    assert res["width"] == 1280
    assert res["height"] == 800
    assert "data_base64" not in res
    assert len(res["images"]) == 1
    assert res["images"][0].width == 1280


@pytest.mark.asyncio
async def test_capture_screen_invalid_backend():
    ctx = FakeToolContext(ExecResult(exit_code=0))
    res = await capture_screen(ctx, backend="unknown")

    assert res["ok"] is False
    assert res["error_code"] == "invalid_backend"


@pytest.mark.asyncio
async def test_capture_screen_gui_http_success():
    fake_stdout = json.dumps({
        "mime_type": "image/png",
        "width": 1280,
        "height": 720,
        "data_base64": "iVBORw0KGgo=",
    })
    ctx = FakeToolContext(ExecResult(exit_code=0, stdout=fake_stdout))

    res = await capture_screen(
        ctx,
        backend="gui_http",
        token_env="GUI_HTTP_TOKEN",
    )

    assert res["ok"] is True
    assert res["backend"] == "gui_http"
    assert res["width"] == 1280
    assert res["height"] == 720
    assert res["source_url"] == "http://gui.local:8000/v1/screenshot"
    assert res["display"] is None
    assert "data_base64" not in res
    assert len(res["images"]) == 1
    assert "gui.local:8000/v1/screenshot" in ctx.commands[0]
    assert "/app/.gui_token" in ctx.commands[0]
    assert "GUI_HTTP_TOKEN" in ctx.commands[0]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "width,height",
    [(1280, 800), (1280, 720), (1920, 1080), (800, 600)],
)
async def test_capture_screen_various_resolutions(width: int, height: int):
    fake_stdout = json.dumps({
        "mime_type": "image/png",
        "width": width,
        "height": height,
        "data_base64": "iVBORw0KGgo=",
    })
    ctx = FakeToolContext(ExecResult(exit_code=0, stdout=fake_stdout))

    res = await capture_screen(ctx, backend="x11")

    assert res["ok"] is True
    assert res["width"] == width
    assert res["height"] == height
    assert res["images"][0].width == width
    assert res["images"][0].height == height


@pytest.mark.asyncio
async def test_capture_screen_exec_failure_is_retryable():
    ctx = FakeToolContext(ExecResult(exit_code=1, stdout="", stderr="No X11 capture tool found"))

    res = await capture_screen(ctx, backend="x11")

    assert res["ok"] is False
    assert res["error_code"] == "capture_failed"
    assert res["retryable"] is True
    assert "No X11 capture tool found" in res["message"]


@pytest.mark.asyncio
async def test_capture_screen_budget_exhausted():
    ctx = FakeToolContext(ExecResult(exit_code=0), remaining=0.0)

    res = await capture_screen(ctx, backend="x11")

    assert res["ok"] is False
    assert res["error_code"] == "budget_exhausted"
    assert ctx.commands == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "bad_stdout",
    [
        "not json at all",
        json.dumps({"mime_type": "image/png", "width": 1280}),
        json.dumps({"mime_type": "image/bmp", "width": 1280, "height": 800, "data_base64": "abc"}),
        json.dumps({"mime_type": "image/png", "width": 0, "height": 800, "data_base64": "abc"}),
    ],
)
async def test_capture_screen_invalid_payload(bad_stdout: str):
    ctx = FakeToolContext(ExecResult(exit_code=0, stdout=bad_stdout))

    res = await capture_screen(ctx, backend="x11")

    assert res["ok"] is False
    assert res["error_code"] == "invalid_capture_payload"


def test_map_coordinates_resize_and_crop():
    orig_x, orig_y = map_coordinates(
        160,
        100,
        src_size=(320, 200),
        dst_size=(640, 400),
        crop_offset=(100, 50),
    )
    assert (orig_x, orig_y) == (420, 250)
