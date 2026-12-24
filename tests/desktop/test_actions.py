import pytest
from team_agent.contracts import ExecResult, ImageInput, ImageResult
from team_agent.desktop.actions import perform_action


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
    assert "Unsaved" in res["state_note"]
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
    assert "gui.local:8000/action" in ctx.commands[0]

    res_scroll = await perform_action(
        ctx,
        backend="gui_http",
        action={"type": "scroll", "delta": -5},
    )
    assert res_scroll["ok"] is True
    assert res_scroll["details"]["delta"] == -5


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