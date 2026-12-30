import os
import shlex
import subprocess
import sys

import pytest

from team_agent.contracts import ExecResult, ImageInput, ImageResult
from team_agent.desktop._gui_http import ACTION_URL, SCREENSHOT_URL
from team_agent.desktop.actions import _build_gui_http_action_command, perform_action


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
async def test_type_vietnamese_not_confirmed_saved():
    ctx = FakeToolContext(ExecResult(exit_code=0, stdout='{"ok": true, "action": "type"}'))
    res = await perform_action(
        ctx,
        backend="x11",
        action={"type": "type", "text": "Nguyễn Văn Á — Hóa đơn tháng 12"},
    )

    assert res["ok"] is True
    assert res["action"] == "type"
    assert res["save_confirmed"] is False
    assert "unverified" in res["state_note"]
    assert res["details"]["text"] == "Nguyễn Văn Á — Hóa đơn tháng 12"


@pytest.mark.asyncio
async def test_double_click_and_scroll_gui_http():
    ctx = FakeToolContext(ExecResult(exit_code=0, stdout='{"ok": true}'))

    res_click = await perform_action(
        ctx,
        backend="gui_http",
        action={"type": "double_click", "x": 320, "y": 240},
    )
    assert res_click["ok"] is True
    assert res_click["backend"] == "gui_http"
    assert "gui.local:8000/v1/action" in ctx.commands[0]
    assert "/app/.gui_token" in ctx.commands[0]

    res_scroll = await perform_action(
        ctx,
        backend="gui_http",
        action={"type": "scroll", "delta": -5},
    )
    assert res_scroll["ok"] is True
    assert res_scroll["details"]["delta"] == -5


def test_v1_keyboard_and_scroll_use_the_gui_wire_format():
    scroll = shlex.split(_build_gui_http_action_command(
        {"type": "scroll", "x": 760, "y": 500, "delta": -200}, ACTION_URL, "GUI_HTTP_TOKEN",))[2]
    key = shlex.split(_build_gui_http_action_command(
        {"type": "key", "key": "Page_Down"}, ACTION_URL, "GUI_HTTP_TOKEN",))[2]
    bs = shlex.split(_build_gui_http_action_command(
        {"type": "key", "key": "BackSpace"}, ACTION_URL, "GUI_HTTP_TOKEN",))[2]
    down = shlex.split(_build_gui_http_action_command(
        {"type": "key", "key": "ArrowDown"}, ACTION_URL, "GUI_HTTP_TOKEN",))[2]
    assert '{"type": "scroll", "x": 760, "y": 500, "dy": 10}' in scroll
    assert '{"type": "key", "keys": ["PageDown"]}' in key
    assert '{"type": "key", "keys": ["Backspace"]}' in bs
    assert '{"type": "key", "keys": ["Down"]}' in down


@pytest.mark.parametrize("raw,expected", [
    ("Ctrl+a", "ctrl+a"),
    ("Shift+End", "shift+End"),
    ("Enter", "Return"),
    ("PageDown", "Next"),
    ("PageUp", "Prior"),
    ("Esc", "Escape"),
    ("Backspace", "BackSpace"),
    ("ArrowDown", "Down"),
    ("del", "Delete"),
    ("F5", "F5"),
])
def test_x11_key_normalization(raw, expected):
    from team_agent.desktop.actions import _build_x11_action_command, _normalize_x11_key
    assert _normalize_x11_key(raw) == expected
    cmd = shlex.split(_build_x11_action_command({"type": "key", "key": raw}, ":99"))[2]
    assert f'"key": "{expected}"' in cmd


@pytest.mark.asyncio
async def test_gui_action_returns_screenshot_when_given_the_action_url_for_verification():
    ctx = FakeToolContext(ExecResult(
        exit_code=0,
        stdout='{"mime_type":"image/png","width":1280,"height":720,"data_base64":"fake"}',
    ))
    result = await perform_action(
        ctx, backend="gui_http", gui_url=ACTION_URL,
        action={"type": "click", "x": 1, "y": 2, "verify_after": True, "wait_after_sec": 0},
    )
    assert result["ok"] is True
    assert len(result["images"]) == 1
    assert len(ctx.commands) == 2
    assert ACTION_URL in ctx.commands[0]
    assert SCREENSHOT_URL in ctx.commands[1]


@pytest.mark.asyncio
async def test_button_not_ready_or_exec_failure():
    ctx = FakeToolContext(ExecResult(exit_code=1, stderr="Button not clickable / not ready"))
    res = await perform_action(
        ctx,
        backend="x11",
        action={"type": "click", "x": 100, "y": 200},
    )

    assert res["ok"] is False
    assert res["error_code"] == "action_failed"
    assert res["retryable"] is True


@pytest.mark.asyncio
async def test_action_budget_exhausted():
    ctx = FakeToolContext(ExecResult(exit_code=0), remaining=0.0)
    res = await perform_action(
        ctx,
        backend="x11",
        action={"type": "click", "x": 10, "y": 20},
    )

    assert res["ok"] is False
    assert res["error_code"] == "budget_exhausted"
    assert ctx.commands == []


@pytest.mark.asyncio
async def test_invalid_params_rejected():
    ctx = FakeToolContext(ExecResult(exit_code=0))
    res = await perform_action(
        ctx,
        backend="x11",
        action={"type": "click", "x": 10, "y": None},
    )

    assert res["ok"] is False
    assert res["error_code"] == "invalid_params"

@pytest.fixture
def x11_script_runtime(tmp_path):
    trace = tmp_path / "xdotool.log"
    xdotool = tmp_path / "xdotool"
    xdotool.write_text(
        '#!/bin/sh\n'
        'printf "%s\\n" "$DISPLAY $*" >> "$XDOTOOL_TRACE"\n'
        'if [ "$FAIL_DRAG" = 1 ] && [ "$1" = mousedown ]; then exit 1; fi\n',
        encoding="utf-8",
    )
    xdotool.chmod(0o755)

    class ScriptContext(FakeToolContext):
        fail_drag = False

        async def exec(self, command: str, timeout_sec: float = 30.0) -> ExecResult:
            self.commands.append(command)
            argv = shlex.split(command)
            assert argv[:2] == ["python3", "-c"]
            result = subprocess.run(
                [sys.executable, *argv[1:]],
                env={
                    **os.environ,
                    "PATH": os.pathsep.join((str(tmp_path), os.environ.get("PATH", ""))),
                    "XDOTOOL_TRACE": str(trace),
                    "FAIL_DRAG": "1" if self.fail_drag else "0",
                },
                capture_output=True,
                text=True,
                timeout=timeout_sec,
            )
            return ExecResult(result.returncode, result.stdout, result.stderr)

    return ScriptContext(ExecResult(exit_code=0)), trace


@pytest.mark.asyncio
async def test_right_click_x11(x11_script_runtime):
    ctx, trace = x11_script_runtime
    res = await perform_action(
        ctx,
        backend="x11",
        action={"type": "right_click", "x": 150, "y": 250},
    )

    assert res["ok"] is True
    assert res["action"] == "right_click"
    assert res["coords_mapped"] is False
    assert trace.read_text(encoding="utf-8").splitlines() == [":99 mousemove 150 250 click 3"]


@pytest.mark.asyncio
async def test_drag_with_coordinate_mapping(x11_script_runtime):
    ctx, trace = x11_script_runtime
    res = await perform_action(
        ctx,
        backend="x11",
        action={
            "type": "drag",
            "x": 100,
            "y": 50,
            "to_x": 200,
            "to_y": 150,
            "src_size": [320, 200],
            "dst_size": [640, 400],
            "crop_offset": [100, 50],
        },
    )

    assert res["ok"] is True
    assert res["action"] == "drag"
    assert res["coords_mapped"] is True
    # (100, 50) -> (300, 150), (200, 150) -> (500, 350)
    assert res["details"]["x"] == 300
    assert res["details"]["y"] == 150
    assert res["details"]["to_x"] == 500
    assert res["details"]["to_y"] == 350
    assert trace.read_text(encoding="utf-8").splitlines() == [
        ":99 mousemove 300 150",
        ":99 mousedown 1 sleep 0.1 mousemove 500 350 sleep 0.1",
        ":99 mouseup 1",
    ]


@pytest.mark.asyncio
async def test_drag_releases_button_when_movement_fails(x11_script_runtime):
    ctx, trace = x11_script_runtime
    ctx.fail_drag = True
    res = await perform_action(
        ctx,
        backend="x11",
        action={"type": "drag", "x": 10, "y": 20, "to_x": 100, "to_y": 200},
    )

    assert res["ok"] is False
    assert res["error_code"] == "action_failed"
    assert trace.read_text(encoding="utf-8").splitlines()[-1] == ":99 mouseup 1"


@pytest.mark.asyncio
async def test_drag_missing_destination_rejected():
    ctx = FakeToolContext(ExecResult(exit_code=0))
    res = await perform_action(
        ctx,
        backend="x11",
        action={"type": "drag", "x": 10, "y": 20},
    )

    assert res["ok"] is False
    assert res["error_code"] == "invalid_params"

class SequenceFakeToolContext:
    """FakeToolContext trả về lần lượt từng ExecResult và câu trả lời vision."""
    def __init__(
        self,
        results: list[ExecResult],
        vision_text: str = "YES\nThe form shows Saved.",
        remaining: float = 60.0,
    ) -> None:
        self._results = list(results)
        self._vision_text = vision_text
        self._remaining = remaining
        self.commands: list[str] = []

    async def exec(self, command: str, timeout_sec: float = 30.0) -> ExecResult:
        self.commands.append(command)
        return self._results.pop(0)

    async def upload_file(self, local_path: str, task_path: str) -> None: ...
    async def download_file(self, task_path: str, local_path: str) -> None: ...
    async def vision(self, images: list[ImageInput], prompt: str) -> ImageResult:
        return ImageResult(text=self._vision_text)

    def remaining_seconds(self) -> float:
        return self._remaining


@pytest.mark.asyncio
async def test_gui_save_flow_verified_success():
    fake_shot = (
        '{"mime_type": "image/png", "width": 1280, "height": 720, "data_base64": "iVBORw0KGgo="}'
    )
    ctx = SequenceFakeToolContext(
        results=[
            ExecResult(exit_code=0, stdout='{"ok": true, "action": "type"}'),   # gõ text
            ExecResult(exit_code=0, stdout='{"ok": true, "action": "key"}'),    # ctrl+s
            ExecResult(exit_code=0, stdout=""),                                 # wait_after
            ExecResult(exit_code=0, stdout=fake_shot),                          # screenshot xác minh
        ],
        vision_text="YES\nThe banner says 'Đã lưu thành công'.",
    )

    step1 = await perform_action(
        ctx,
        backend="x11",
        action={"type": "type", "text": "Hóa đơn 25/12"},
    )
    assert step1["ok"] is True
    assert step1["save_confirmed"] is False

    step2 = await perform_action(
        ctx,
        backend="x11",
        action={
            "type": "key",
            "key": "ctrl+s",
            "verify_after": True,
            "expected_text": "Đã lưu",
            "wait_after_sec": 0.1,
        },
    )
    assert step2["ok"] is True
    assert step2["save_confirmed"] is True
    assert "Saved and verified" in step2["state_note"]
    assert len(step2["images"]) == 1


@pytest.mark.asyncio
async def test_gui_save_flow_unconfirmed_when_vision_says_no():
    fake_shot = (
        '{"mime_type": "image/png", "width": 1280, "height": 720, "data_base64": "iVBORw0KGgo="}'
    )
    ctx = SequenceFakeToolContext(
        results=[
            ExecResult(exit_code=0, stdout='{"ok": true, "action": "click"}'),
            ExecResult(exit_code=0, stdout=""),
            ExecResult(exit_code=0, stdout=fake_shot),
        ],
        vision_text="NO\nThe save button is still disabled.",
    )

    res = await perform_action(
        ctx,
        backend="x11",
        action={
            "type": "click",
            "x": 500,
            "y": 400,
            "verify_after": True,
            "expected_text": "Saved",
        },
    )
    assert res["ok"] is True
    assert res["save_confirmed"] is False
    assert "unverified" in res["state_note"]

@pytest.mark.asyncio
@pytest.mark.parametrize("vision_text", [
    "NO\nI do not see 'Đã lưu' anywhere on the screen.",
    "YES, the draft is visible, but the app still shows unsaved changes.",
    "YES",
])
async def test_gui_save_flow_requires_an_affirmative_verdict_with_evidence(vision_text):
    fake_shot = (
        '{"mime_type": "image/png", "width": 1280, "height": 720, "data_base64": "iVBORw0KGgo="}'
    )
    ctx = SequenceFakeToolContext(
        results=[
            ExecResult(exit_code=0, stdout='{"ok": true, "action": "click"}'),
            ExecResult(exit_code=0, stdout=""),
            ExecResult(exit_code=0, stdout=fake_shot),
        ],
        vision_text=vision_text,
    )

    res = await perform_action(
        ctx,
        backend="x11",
        action={
            "type": "click",
            "x": 500,
            "y": 400,
            "verify_after": True,
            "expected_text": "Đã lưu",
        },
    )
    assert res["ok"] is True
    assert res["save_confirmed"] is False
    assert "unverified" in res["state_note"]
