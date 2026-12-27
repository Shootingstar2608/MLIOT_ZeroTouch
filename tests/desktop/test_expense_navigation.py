import json

import pytest

from team_agent.contracts import ImageInput, ToolResult
from team_agent.model_client import Completion
from team_agent.desktop.expense_navigation import (
    expense_department, prepare_expense_screen, run_expense_review,
)


async def test_expense_startup_opens_policy_and_filters_requested_department():
    instruction = ("Xử lý **tất cả phiếu chi của Phòng Kế toán** đang chờ duyệt trên Chromium. "
                   "Đọc quy chế và ghi /app/output/answer.json.")
    department = expense_department(instruction)
    assert department == "Phòng Kế toán"
    assert expense_department("Xử lý một GUI khác.") is None
    actions = []
    screen = ImageInput("image/png", "fake", 1280, 720)

    class Registry:
        async def invoke(self, name, arguments, context):
            if name == "desktop_capture_screen":
                return ToolResult(True, images=[screen])
            action = json.loads(arguments)["action"]
            actions.append(action)
            return ToolResult(True, images=[screen] if action["verify_after"] else [])

    class Trace:
        def record(self, event, **fields):
            assert event == "gui_preflight_action"

    policy_images, current_screen = await prepare_expense_screen(department, Registry(), None, Trace())
    assert [action["type"] for action in actions] == ["click", "scroll", "click", "click", "key", "type", "click"]
    assert actions[-2]["text"] == department
    assert policy_images == [screen, screen]
    assert current_screen == [screen]


@pytest.mark.parametrize("after_status", ["pending", "refused", "wrong_confirmation"])
async def test_expense_report_requires_visible_state_change_after_rejection(monkeypatch, after_status):
    screen = ImageInput("image/png", "fake", 1280, 720)
    department = "Phòng Kinh doanh"
    identity = {"id": "PC-111", "department": department}
    observations = iter([
        {"limit": 1000, "reason_priority": [{"kind": "over_limit", "code": "OVER"}]},
        {"complete": True, "rows": [{"id": "PC-111", "y": 330}]},
        {**identity, "pending": True},
        {**identity, "pending": True, "amount": 2000, "controls_match": True},
        {"id": "PC-222" if after_status == "wrong_confirmation" else "PC-111",
         "decision": "refuse", "reason": "OVER", "confirm_button_visible": True},
        {**identity, "status": after_status, "reason": "OVER"},
        {"complete": True, "rows": []},
    ])

    class Model:
        async def complete(self, messages, **kwargs):
            assert kwargs == {"purpose": "vision", "json_response": True}
            return Completion("test", {"content": json.dumps(next(observations))}, "stop")

    class Registry:
        def __init__(self):
            self.writes = []
            self.actions = []

        async def invoke(self, name, arguments, context):
            args = json.loads(arguments)
            if name == "file_write_output":
                self.writes.append(args["data"])
                return ToolResult(True)
            self.actions.append(args["action"])
            return ToolResult(True, images=[screen])

    class Trace:
        def record(self, event, **fields):
            pass

        def finish(self, status, **fields):
            pass

    async def prepare(*args):
        return [screen], [screen]

    monkeypatch.setattr("team_agent.desktop.expense_navigation.prepare_expense_screen", prepare)
    registry = Registry()
    status = await run_expense_review(department, registry, None, Model(), Trace())
    assert sum(a.get("y") == 496 for a in registry.actions) == 1
    assert sum(a.get("y") == 245 for a in registry.actions) == (after_status != "wrong_confirmation")
    if after_status != "refused":
        assert status == "incomplete" and not registry.writes
    else:
        assert status == "completed" and registry.writes[0]["tu_choi"] == {"PC-111": "OVER"}
