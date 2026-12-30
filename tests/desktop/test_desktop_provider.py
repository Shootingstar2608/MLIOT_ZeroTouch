import base64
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


async def test_unchanged_screen_blocks_third_click_and_new_screen_allows_same_point(
    monkeypatch,
):
    def screen(label):
        return ImageInput("image/png", base64.b64encode(label).decode(), 1280, 720)

    original, next_screen = screen(b"original"), screen(b"next")
    captures = iter([original, next_screen])
    actions = []

    async def capture(*args, **kwargs):
        return {"ok": True, "images": [next(captures)]}

    async def perform(ctx, backend, action, **kwargs):
        actions.append(dict(action))
        return {"ok": True, "images": [original if len(actions) < 3 else next_screen]}

    monkeypatch.setattr("team_agent.desktop.capture_screen", capture)
    monkeypatch.setattr("team_agent.desktop.perform_action", perform)
    tools = {t.name: t.handler for t in build_tools(FakeToolContext(ExecResult(0)))}
    args = {"backend": "gui_http"}
    click = {
        **args,
        "action": {"type": "click", "x": 100, "y": 200, "verify_after": True},
    }
    await tools["desktop_capture_screen"](args)
    first = await tools["desktop_perform_action"](click)
    second = await tools["desktop_perform_action"](click)
    blocked = await tools["desktop_perform_action"](click)
    assert first.ok and first.data["screen_changed"] is False
    assert second.ok and "navigation_hint" in second.data
    assert blocked.error.code == "GUI_REPEATED_CLICK"
    assert len(actions) == 2

    await tools["desktop_capture_screen"](args)
    assert (await tools["desktop_perform_action"](click)).ok
    assert len(actions) == 3


async def test_same_coordinates_remain_available_when_action_changes_screen(
    monkeypatch,
):
    counter = 0

    async def perform(*args, **kwargs):
        nonlocal counter
        counter += 1
        image = ImageInput(
            "image/png", base64.b64encode(bytes([counter])).decode(), 1280, 720
        )
        return {"ok": True, "images": [image]}

    monkeypatch.setattr("team_agent.desktop.perform_action", perform)
    tools = {t.name: t.handler for t in build_tools(FakeToolContext(ExecResult(0)))}
    click = {
        "backend": "gui_http",
        "action": {"type": "click", "x": 100, "y": 200, "verify_after": True},
    }
    for _ in range(5):
        assert (await tools["desktop_perform_action"](click)).ok
    assert counter == 5


async def test_repeated_transition_warns_without_blocking_a_changed_screen(monkeypatch):
    def image(label):
        return ImageInput("image/png", base64.b64encode(label).decode(), 1280, 720)

    screenshots = iter([image(b"B"), image(b"A"), image(b"B"), image(b"A")])

    async def capture(*args, **kwargs):
        return {"ok": True, "images": [image(b"A")]}

    async def perform(*args, **kwargs):
        return {"ok": True, "images": [next(screenshots)]}

    monkeypatch.setattr("team_agent.desktop.capture_screen", capture)
    monkeypatch.setattr("team_agent.desktop.perform_action", perform)
    tools = {t.name: t.handler for t in build_tools(FakeToolContext(ExecResult(0)))}
    await tools["desktop_capture_screen"]({"backend": "gui_http"})
    click = {
        "backend": "gui_http",
        "action": {"type": "click", "x": 100, "y": 200, "verify_after": True},
    }
    assert "navigation_hint" not in (await tools["desktop_perform_action"](click)).data
    assert "navigation_hint" not in (await tools["desktop_perform_action"](click)).data
    repeated = await tools["desktop_perform_action"](click)
    assert repeated.ok and repeated.data["screen_changed"] is True
    assert "repeated an earlier transition" in repeated.data["navigation_hint"]
    assert (await tools["desktop_perform_action"](click)).ok
    assert (
        await tools["desktop_perform_action"](click)
    ).error.code == "GUI_REPEATED_TRANSITION"


async def test_screen_only_actions_request_a_screenshot_by_default(monkeypatch):
    flags = []

    async def perform(ctx, backend, action, **kwargs):
        flags.append(action.get("verify_after"))
        return {"ok": True}

    monkeypatch.setattr("team_agent.desktop.perform_action", perform)
    tools = {
        t.name: t.handler
        for t in build_tools(FakeToolContext(ExecResult(0)), observe_actions=True)
    }
    action = {"type": "click", "x": 100, "y": 200}
    await tools["desktop_perform_action"]({"backend": "gui_http", "action": action})
    await tools["desktop_perform_action"](
        {"backend": "gui_http", "action": {**action, "verify_after": False}}
    )
    assert flags == [True, False]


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
    fake_stdout = json.dumps(
        {
            "mime_type": "image/png",
            "width": 1280,
            "height": 800,
            "data_base64": "iVBORw0KGgo=",
        }
    )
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

    res = await tool.handler(
        {
            "backend": "gui_http",
            "action": {"type": "click", "x": 100, "y": 200, "save_confirmed": True},
        }
    )
    assert res.ok is True
    assert res.error is None
    assert res.data["backend"] == "gui_http"
    assert res.data["save_confirmed"] is False
    assert "save_confirmed" not in res.data["details"]
    assert "save_confirmed" not in ctx.commands[0]

    bad = await tool.handler(
        {
            "backend": "x11",
            "action": {"type": "click", "x": 100},  # thiếu y
        }
    )
    assert bad.ok is False
    assert bad.error is not None
    assert bad.error.code == "invalid_params"
