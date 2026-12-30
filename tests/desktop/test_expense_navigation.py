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

    class Model:
        def __init__(self):
            self.responses = iter([
                {"layout": "classic"},
                {"is_policy_document": True},
            ])

        async def complete(self, messages, **kwargs):
            return Completion("test", {"content": json.dumps(next(self.responses))}, "stop")

    policy_images, current_screen, layout = await prepare_expense_screen(department, Registry(), None, Model(), Trace())
    assert layout == "classic"
    assert [action["type"] for action in actions] == ["click", "scroll", "key"]
    assert actions[0]["x"] == 110 and actions[0]["y"] == 201
    assert policy_images == [screen, screen]
    assert current_screen == [screen]


@pytest.mark.parametrize("after_status", ["pending", "refused", "wrong_id"])
async def test_expense_report_requires_visible_state_change_after_rejection(monkeypatch, after_status):
    screen = ImageInput("image/png", "fake", 1280, 720)
    department = "Phòng Kinh doanh"
    identity = {"id": "PC-111", "department": department}
    observations = iter([
        {"limit": 1000, "reason_priority": [{"kind": "over_limit", "code": "OVER"}]},
        {"at_bottom": True, "rows": [{"id": "PC-111", "row_index": 3, "status": "pending", "x": 240, "y": 330}]},
        {**identity, "pending": True},
        {**identity, "pending": True, "amount": 2000,
         "controls_visible": True},
        {"id": "PC-222" if after_status == "wrong_id" else "PC-111",
         "department": department, "status": after_status if after_status != "wrong_id" else "refused",
         "reason": "OVER"},
        {"at_bottom": True, "rows": [{"id": "PC-111", "row_index": 3, "status": "refused", "x": 240, "y": 330}]},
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
        return [screen], [screen], "classic"

    monkeypatch.setattr("team_agent.desktop.expense_navigation.prepare_expense_screen", prepare)
    registry = Registry()
    status = await run_expense_review(department, registry, None, Model(), Trace())
    assert sum(a.get("y") == 340 for a in registry.actions) == 2
    assert sum(a.get("x") == 38 and a.get("y") == 103 for a in registry.actions) == (after_status == "refused")
    if after_status != "refused":
        assert status == "incomplete" and not registry.writes
    else:
        assert status == "completed" and registry.writes[0]["tu_choi"] == {"PC-111": "OVER"}


async def test_expense_skips_rows_that_detail_confirms_are_already_processed(monkeypatch):
    screen = ImageInput("image/png", "fake", 1280, 720)
    department = "Phòng Kinh doanh"
    observations = iter([
        {"limit": 1000, "reason_priority": [{"kind": "over_limit", "code": "OVER"}]},
        {"at_bottom": True, "rows": [{"id": "PC-111", "row_index": 2, "status": "pending", "x": 240, "y": 330}]},
        {"id": "PC-111", "department": department, "pending": False},
        {"at_bottom": True, "rows": []},
    ])

    class Model:
        async def complete(self, messages, **kwargs):
            return Completion("test", {"content": json.dumps(next(observations))}, "stop")

    class Registry:
        def __init__(self):
            self.writes = []

        async def invoke(self, name, arguments, context):
            args = json.loads(arguments)
            if name == "file_write_output":
                self.writes.append(args["data"])
                return ToolResult(True)
            return ToolResult(True, images=[screen])

    class Trace:
        def record(self, event, **fields):
            pass

        def finish(self, status, **fields):
            pass

    async def prepare(*args):
        return [screen], [screen], "classic"

    monkeypatch.setattr("team_agent.desktop.expense_navigation.prepare_expense_screen", prepare)
    registry = Registry()
    status = await run_expense_review(department, registry, None, Model(), Trace())
    assert status == "completed"
    assert registry.writes[-1] == {"da_duyet": [], "tu_choi": {}, "tong_tien_duyet": 0}
