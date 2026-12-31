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


async def test_unchanged_screen_blocks_nearby_cluster_and_new_screen_allows_click(monkeypatch):
    def screen(label):
        return ImageInput("image/png", base64.b64encode(label).decode(), 1280, 720)

    original, next_screen = screen(b"original"), screen(b"next")
    captures = iter([original, next_screen])
    actions = []

    async def capture(*args, **kwargs):
        return {"ok": True, "images": [next(captures)]}

    async def perform(ctx, backend, action, **kwargs):
        actions.append(dict(action))
        return {"ok": True, "images": [original if len(actions) <= 3 else next_screen]}

    monkeypatch.setattr("team_agent.desktop.capture_screen", capture)
    monkeypatch.setattr("team_agent.desktop.perform_action", perform)
    tools = {t.name: t.handler for t in build_tools(FakeToolContext(ExecResult(0)))}
    args = {"backend": "x11"}
    click = {**args, "action": {"type": "click", "x": 100, "y": 200, "verify_after": True}}
    await tools["desktop_capture_screen"](args)
    first = await tools["desktop_perform_action"](click)
    second = await tools["desktop_perform_action"](click)
    third = await tools["desktop_perform_action"](click)
    blocked = await tools["desktop_perform_action"]({**args, "action": {"type": "click", "x": 105, "y": 205,
                                                                          "verify_after": True}})
    assert first.ok and first.data["screen_changed"] is False
    assert second.ok and third.ok and "navigation_hint" in second.data
    assert not blocked.ok and blocked.error.code == "GUI_REPEATED_CLICK"
    assert blocked.data["action_applied"] is False and len(actions) == 3

    await tools["desktop_capture_screen"](args)
    assert (await tools["desktop_perform_action"](click)).ok
    assert len(actions) == 4


async def test_same_coordinates_remain_available_when_action_changes_screen(monkeypatch):
    counter = 0

    async def perform(*args, **kwargs):
        nonlocal counter
        counter += 1
        image = ImageInput("image/png", base64.b64encode(bytes([counter])).decode(), 1280, 720)
        return {"ok": True, "images": [image]}

    monkeypatch.setattr("team_agent.desktop.perform_action", perform)
    tools = {t.name: t.handler for t in build_tools(FakeToolContext(ExecResult(0)))}
    click = {"backend": "gui_http", "action": {"type": "click", "x": 100, "y": 200, "verify_after": True}}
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
    click = {"backend": "gui_http", "action": {"type": "click", "x": 100, "y": 200, "verify_after": True}}
    assert "navigation_hint" not in (await tools["desktop_perform_action"](click)).data
    assert "navigation_hint" not in (await tools["desktop_perform_action"](click)).data
    repeated = await tools["desktop_perform_action"](click)
    assert repeated.ok and repeated.data["screen_changed"] is True
    assert "repeated an earlier transition" in repeated.data["navigation_hint"]
    assert (await tools["desktop_perform_action"](click)).ok
    assert (await tools["desktop_perform_action"](click)).error.code == "GUI_REPEATED_TRANSITION"


async def test_screen_only_actions_request_a_screenshot_by_default(monkeypatch):
    flags = []

    async def perform(ctx, backend, action, **kwargs):
        flags.append(action.get("verify_after"))
        return {"ok": True}

    monkeypatch.setattr("team_agent.desktop.perform_action", perform)
    tools = {t.name: t.handler for t in build_tools(FakeToolContext(ExecResult(0)), observe_actions=True)}
    action = {"type": "click", "x": 100, "y": 200}
    await tools["desktop_perform_action"]({"backend": "gui_http", "action": action})
    await tools["desktop_perform_action"]({"backend": "gui_http", "action": {**action, "verify_after": False}})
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


async def test_x11_action_sequence_validates_before_side_effects_and_stops_on_failure(monkeypatch):
    calls = []

    async def perform(ctx, backend, action, **kwargs):
        calls.append(dict(action))
        if len(calls) == 2:
            return {"ok": False, "error_code": "action_failed", "message": "focus lost"}
        return {"ok": True, "images": []}

    async def capture(*args, **kwargs):
        return {"ok": True, "images": [ImageInput("image/png", base64.b64encode(b"screen").decode(), 1280, 720)]}

    monkeypatch.setattr("team_agent.desktop.perform_action", perform)
    monkeypatch.setattr("team_agent.desktop.capture_screen", capture)
    tool = {item.name: item.handler for item in build_tools(
        FakeToolContext(ExecResult(0)), action_sequences=True)}["desktop_action_sequence"]
    invalid = await tool({"actions": [{"type": "click", "x": 1, "y": 2}, {"type": "wait", "wait_sec": 4}]})
    assert not invalid.ok and not calls
    stopped = await tool({"actions": [{"type": "click", "x": 1, "y": 2}, {"type": "click", "x": 3, "y": 4},
                                        {"type": "type", "text": "must not run"}]})
    assert not stopped.ok and stopped.data["steps_completed"] == 1
    assert len(calls) == 2 and stopped.images


async def test_x11_out_of_bounds_click_is_blocked_and_keeps_bounds(monkeypatch):
    image = ImageInput("image/png", base64.b64encode(b"screen").decode(), 1280, 800)
    actions = []

    async def capture(*args, **kwargs):
        return {"ok": True, "images": [image], "width": 1280, "height": 800}

    async def perform(ctx, backend, action, **kwargs):
        actions.append(dict(action))
        return {"ok": True, "images": [image]}

    monkeypatch.setattr("team_agent.desktop.capture_screen", capture)
    monkeypatch.setattr("team_agent.desktop.perform_action", perform)
    tools = {t.name: t.handler for t in build_tools(FakeToolContext(ExecResult(0)), observe_actions=True)}
    await tools["desktop_capture_screen"]({"backend": "x11"})
    blocked = await tools["desktop_perform_action"]({"backend": "x11", "action": {"type": "click", "x": 850, "y": 945}})
    assert not blocked.ok and blocked.data["action_applied"] is False
    assert blocked.data["valid_bounds"] == {"x": [0, 1279], "y": [0, 799]}
    assert not blocked.data["navigation_recovery_required"] and not actions
    valid = await tools["desktop_perform_action"]({
        "backend": "x11", "action": {"type": "click", "x": 230, "y": 750},
    })
    assert valid.ok and len(actions) == 1
    repeated = await tools["desktop_perform_action"]({
        "backend": "x11", "action": {"type": "click", "x": 850, "y": 945},
    })
    assert not repeated.ok and repeated.data["navigation_recovery_required"]
    assert repeated.error.code == "GUI_REPEATED_CLICK" and len(actions) == 1


async def test_x11_unchanged_click_cluster_requires_another_modality_then_resets(monkeypatch):
    image = ImageInput("image/png", base64.b64encode(b"same").decode(), 1280, 800)
    changed_image = ImageInput("image/png", base64.b64encode(b"changed").decode(), 1280, 800)
    actions = []

    async def capture(*args, **kwargs):
        return {"ok": True, "images": [image]}

    async def perform(ctx, backend, action, **kwargs):
        actions.append(dict(action))
        return {"ok": True, "images": [changed_image if action.get("key") == "Tab" else image]}

    monkeypatch.setattr("team_agent.desktop.capture_screen", capture)
    monkeypatch.setattr("team_agent.desktop.perform_action", perform)
    tools = {t.name: t.handler for t in build_tools(FakeToolContext(ExecResult(0)), observe_actions=True)}
    await tools["desktop_capture_screen"]({"backend": "x11"})
    for y in (10, 40, 85):
        assert (await tools["desktop_perform_action"]({
            "backend": "x11", "action": {"type": "click", "x": 850, "y": y},
        })).ok
    blocked = await tools["desktop_perform_action"]({
        "backend": "x11", "action": {"type": "click", "x": 855, "y": 95},
    })
    assert not blocked.ok and blocked.data["action_applied"] is False
    assert len(actions) == 3
    alternate = await tools["desktop_perform_action"]({
        "backend": "x11", "display": ":100", "action": {"type": "key", "key": "Tab"},
    })
    assert not alternate.ok and alternate.data["action_applied"] is False
    assert (await tools["desktop_perform_action"]({
        "backend": "x11", "action": {"type": "scroll", "delta": -2},
    })).ok
    still_blocked = await tools["desktop_perform_action"]({
        "backend": "x11", "action": {"type": "click", "x": 855, "y": 95},
    })
    assert not still_blocked.ok
    assert (await tools["desktop_perform_action"]({
        "backend": "x11", "action": {"type": "key", "key": "Tab"},
    })).ok
    assert (await tools["desktop_perform_action"]({
        "backend": "x11", "action": {"type": "click", "x": 855, "y": 95},
    })).ok
    assert len(actions) == 6


async def test_x11_first_out_of_bounds_sequence_does_not_latch_recovery(monkeypatch):
    image = ImageInput("image/png", base64.b64encode(b"same").decode(), 1280, 800)
    actions = []

    async def capture(*args, **kwargs):
        return {"ok": True, "images": [image]}

    async def perform(ctx, backend, action, **kwargs):
        actions.append(dict(action))
        return {"ok": True, "images": [image]}

    monkeypatch.setattr("team_agent.desktop.capture_screen", capture)
    monkeypatch.setattr("team_agent.desktop.perform_action", perform)
    tools = {t.name: t.handler for t in build_tools(
        FakeToolContext(ExecResult(0)), observe_actions=True, action_sequences=True)}
    await tools["desktop_capture_screen"]({"backend": "x11"})
    invalid = await tools["desktop_action_sequence"]({
        "actions": [{"type": "click", "x": 230, "y": 945}],
    })
    assert not invalid.ok and invalid.data["action_applied"] is False
    valid = await tools["desktop_perform_action"]({
        "backend": "x11", "action": {"type": "click", "x": 230, "y": 750},
    })
    assert valid.ok and len(actions) == 1


async def test_x11_action_sequence_uses_same_cluster_guard_and_returns_fresh_screen(monkeypatch):
    image = ImageInput("image/png", base64.b64encode(b"same").decode(), 1280, 800)
    actions = []

    async def capture(*args, **kwargs):
        return {"ok": True, "images": [image]}

    async def perform(ctx, backend, action, **kwargs):
        actions.append(dict(action))
        return {"ok": True, "images": [image]}

    monkeypatch.setattr("team_agent.desktop.capture_screen", capture)
    monkeypatch.setattr("team_agent.desktop.perform_action", perform)
    tools = {t.name: t.handler for t in build_tools(
        FakeToolContext(ExecResult(0)), observe_actions=True, action_sequences=True)}
    await tools["desktop_capture_screen"]({"backend": "x11"})
    result = await tools["desktop_action_sequence"]({"actions": [
        {"type": "click", "x": 850, "y": 10}, {"type": "click", "x": 850, "y": 40},
        {"type": "click", "x": 850, "y": 80}, {"type": "click", "x": 850, "y": 100},
    ]})
    assert not result.ok and result.data == {"steps_completed": 3, "action_applied": True}
    assert result.error.code == "GUI_REPEATED_CLICK" and result.images and len(actions) == 3


async def test_x11_recovery_exhausts_after_three_no_change_scrolls(monkeypatch):
    image = ImageInput("image/png", base64.b64encode(b"same").decode(), 1280, 800)
    actions = []

    async def capture(*args, **kwargs):
        return {"ok": True, "images": [image]}

    async def perform(ctx, backend, action, **kwargs):
        actions.append(dict(action))
        return {"ok": True, "images": [image]}

    monkeypatch.setattr("team_agent.desktop.capture_screen", capture)
    monkeypatch.setattr("team_agent.desktop.perform_action", perform)
    tools = {t.name: t.handler for t in build_tools(FakeToolContext(ExecResult(0)), observe_actions=True)}
    await tools["desktop_capture_screen"]({"backend": "x11"})
    for y in (10, 40, 85):
        assert (await tools["desktop_perform_action"]({
            "backend": "x11", "action": {"type": "click", "x": 850, "y": y},
        })).ok
    assert not (await tools["desktop_perform_action"]({
        "backend": "x11", "action": {"type": "click", "x": 855, "y": 95},
    })).ok
    for _ in range(2):
        assert (await tools["desktop_perform_action"]({
            "backend": "x11", "action": {"type": "scroll", "delta": -1},
        })).ok
    exhausted = await tools["desktop_perform_action"]({
        "backend": "x11", "action": {"type": "scroll", "delta": -1},
    })
    assert not exhausted.ok and exhausted.error.code == "GUI_RECOVERY_EXHAUSTED"
    assert exhausted.data["recovery_exhausted"] is True and len(actions) == 6


async def test_annotate_grid_preserves_raw_fingerprint_invariant(monkeypatch):
    from team_agent.desktop.visual_grounding import encode_png
    rows = [bytearray(b"\xf5\xf5\xf5" * 300) for _ in range(200)]
    raw_b64 = base64.b64encode(encode_png(300, 200, rows)).decode("ascii")
    raw_img = ImageInput("image/png", raw_b64, 300, 200)

    async def capture(*args, **kwargs):
        return {"ok": True, "images": [raw_img]}

    async def perform(*args, **kwargs):
        # Always return the exact same raw screenshot bytes
        return {"ok": True, "images": [raw_img]}

    monkeypatch.setattr("team_agent.desktop.capture_screen", capture)
    monkeypatch.setattr("team_agent.desktop.perform_action", perform)
    tools = {t.name: t.handler for t in build_tools(
        FakeToolContext(ExecResult(0)), observe_actions=True, annotate_grid=True)}
    cap = await tools["desktop_capture_screen"]({"backend": "gui_http"})
    assert cap.ok and cap.images[0].data_base64 != raw_b64
    c1 = await tools["desktop_perform_action"]({"backend": "gui_http", "action": {"type": "click", "x": 80, "y": 80}})
    c2 = await tools["desktop_perform_action"]({"backend": "gui_http", "action": {"type": "click", "x": 200, "y": 140}})
    # Crosshair moved, yet raw screen didn't change -> MUST report screen_changed=False!
    assert c1.data["screen_changed"] is False and c1.data["last_click"] == [80, 80]
    assert c2.data["screen_changed"] is False and c2.data["last_click"] == [200, 140]
    assert c1.images[0].data_base64 != c2.images[0].data_base64


async def test_zoom_region_clears_x11_recovery_and_calculate_tool(monkeypatch):
    from team_agent.desktop.visual_grounding import encode_png
    rows = [bytearray(b"\xee\xee\xee" * 400) for _ in range(300)]
    raw_img = ImageInput("image/png", base64.b64encode(encode_png(400, 300, rows)).decode("ascii"), 400, 300)
    actions = []

    async def capture(*args, **kwargs):
        return {"ok": True, "images": [raw_img]}

    async def perform(ctx, backend, action, **kwargs):
        actions.append(dict(action))
        return {"ok": True, "images": [raw_img]}

    monkeypatch.setattr("team_agent.desktop.capture_screen", capture)
    monkeypatch.setattr("team_agent.desktop.perform_action", perform)
    tools = {t.name: t.handler for t in build_tools(
        FakeToolContext(ExecResult(0)), observe_actions=True, annotate_grid=True, zoom_and_calc=True)}
    await tools["desktop_capture_screen"]({"backend": "x11"})
    for y in (50, 70, 90):
        assert (await tools["desktop_perform_action"]({
            "backend": "x11", "action": {"type": "click", "x": 150, "y": y},
        })).ok
    blocked = await tools["desktop_perform_action"]({
        "backend": "x11", "action": {"type": "click", "x": 155, "y": 95},
    })
    assert not blocked.ok and blocked.error.code == "GUI_REPEATED_CLICK"

    zoomed = await tools["desktop_zoom_region"]({
        "backend": "x11", "x1": 100, "y1": 40, "x2": 240, "y2": 160,
    })
    assert zoomed.ok and zoomed.data["recovery_cleared"] is True and zoomed.images
    assert zoomed.data["crop"] == [100, 40, 240, 160] and zoomed.data["scale"] == 2

    retried = await tools["desktop_perform_action"]({
        "backend": "x11", "action": {"type": "click", "x": 155, "y": 95},
    })
    assert retried.ok and len(actions) == 4

    calc = await tools["desktop_calculate"]({"expressions": ["a = 120000", "a * 1.08"]})
    assert calc.ok and calc.data["result"] == "129600" and calc.data["result_int"] == 129600


async def test_gui_http_action_sequence_observes_only_final_step(monkeypatch):
    from team_agent.desktop.visual_grounding import encode_png
    rows = [bytearray(b"\xfa\xfa\xfa" * 300) for _ in range(200)]
    raw_img = ImageInput("image/png", base64.b64encode(encode_png(300, 200, rows)).decode("ascii"), 300, 200)
    calls = []

    async def perform(ctx, backend, action, **kwargs):
        calls.append((backend, action["type"], action.get("verify_after")))
        return {"ok": True, "images": [raw_img] if action.get("verify_after") else []}

    monkeypatch.setattr("team_agent.desktop.perform_action", perform)
    tools = {t.name: t.handler for t in build_tools(
        FakeToolContext(ExecResult(0)), observe_actions=True, action_sequences=True, annotate_grid=True)}
    res = await tools["desktop_action_sequence"]({
        "backend": "gui_http",
        "actions": [
            {"type": "click", "x": 50, "y": 50},
            {"type": "type", "text": "hello"},
            {"type": "key", "key": "Return"},
        ],
    })
    assert res.ok and res.data["steps_completed"] == 3 and res.images
    assert calls == [
        ("gui_http", "click", False),
        ("gui_http", "type", False),
        ("gui_http", "key", True),
    ]


async def test_normalized_coords_map_to_pixels_and_preserve_gui_http_repeated_click_flag(monkeypatch):
    from team_agent.desktop.visual_grounding import encode_png
    rows = [bytearray(b"\xfa\xfa\xfa" * 1280) for _ in range(720)]
    raw_img = ImageInput("image/png", base64.b64encode(encode_png(1280, 720, rows)).decode("ascii"), 1280, 720)
    sent = []

    async def capture(*args, **kwargs):
        return {"ok": True, "images": [raw_img]}

    async def perform(ctx, backend, action, **kwargs):
        sent.append((backend, action.get("type"), action.get("x"), action.get("y")))
        return {"ok": True, "images": [raw_img]}

    monkeypatch.setattr("team_agent.desktop.capture_screen", capture)
    monkeypatch.setattr("team_agent.desktop.perform_action", perform)
    tools = {t.name: t.handler for t in build_tools(
        FakeToolContext(ExecResult(0)),
        observe_actions=True, action_sequences=True, annotate_grid=True,
        zoom_and_calc=True, normalized_coords=True,
    )}
    cap = await tools["desktop_capture_screen"]({"backend": "gui_http"})
    assert cap.ok and cap.data["coord_space"] == "0..1000"

    oob = await tools["desktop_perform_action"]({
        "backend": "gui_http", "action": {"type": "click", "x": 1050, "y": 300},
    })
    assert not oob.ok and oob.error.code == "GUI_OUT_OF_BOUNDS"
    assert oob.data["valid_bounds"] == {"x": [0, 1000], "y": [0, 1000]}
    assert oob.data["action_applied"] is False

    c1 = await tools["desktop_perform_action"]({
        "backend": "gui_http", "action": {"type": "click", "x": 150, "y": 300},
    })
    assert c1.ok and c1.data["last_click"] == [150, 300]
    assert sent[0] == ("gui_http", "click", 192, 216)

    c2 = await tools["desktop_perform_action"]({
        "backend": "gui_http", "action": {"type": "click", "x": 150, "y": 300},
    })
    assert c2.ok and c2.data["screen_changed"] is False
    blocked = await tools["desktop_perform_action"]({
        "backend": "gui_http", "action": {"type": "click", "x": 150, "y": 300},
    })
    assert not blocked.ok and blocked.error.code == "GUI_REPEATED_CLICK"
    assert blocked.data["action_applied"] is False

    seq = await tools["desktop_action_sequence"]({
        "backend": "gui_http",
        "actions": [{"type": "click", "x": 250, "y": 500}],
    })
    assert seq.ok and sent[-1] == ("gui_http", "click", 320, 360)

    z = await tools["desktop_zoom_region"]({
        "backend": "gui_http", "x1": 100, "y1": 200, "x2": 300, "y2": 400,
    })
    assert z.ok and z.data["coord_space"] == "0..1000"
    assert z.data["crop"] == [100, 200, 300, 400]
    assert z.data["pixel_crop"] == [128, 144, 384, 288]


async def test_repeated_unchanged_key_warns_blocks_and_resets(monkeypatch):
    def screen(tag):
        return ImageInput("image/png", base64.b64encode(tag).decode(), 1280, 720)

    same, changed = screen(b"same"), screen(b"changed")
    next_shot = [same]

    async def capture(*args, **kwargs):
        return {"ok": True, "images": [same]}

    async def perform(*args, **kwargs):
        return {"ok": True, "images": [next_shot[0]]}

    monkeypatch.setattr("team_agent.desktop.capture_screen", capture)
    monkeypatch.setattr("team_agent.desktop.perform_action", perform)
    tools = {t.name: t.handler for t in build_tools(
        FakeToolContext(ExecResult(0)), observe_actions=True,
    )}
    await tools["desktop_capture_screen"]({"backend": "gui_http"})
    down = {"backend": "gui_http", "action": {"type": "key", "key": "Down"}}
    r1 = await tools["desktop_perform_action"](down)
    r2 = await tools["desktop_perform_action"](down)
    r3 = await tools["desktop_perform_action"](down)
    r4 = await tools["desktop_perform_action"](down)
    assert r1.ok and "navigation_hint" not in r1.data
    assert r2.ok and "navigation_hint" in r2.data
    assert r3.ok and "navigation_hint" in r3.data
    assert not r4.ok and r4.error.code == "GUI_REPEATED_KEY" and r4.data["action_applied"] is False

    # A click resets the repeated-key counter
    assert (await tools["desktop_perform_action"]({
        "backend": "gui_http", "action": {"type": "click", "x": 10, "y": 10},
    })).ok
    assert (await tools["desktop_perform_action"](down)).ok

    # Screen change also resets it
    next_shot[0] = changed
    assert (await tools["desktop_perform_action"](down)).ok
    next_shot[0] = changed
    assert (await tools["desktop_perform_action"](down)).ok


async def test_visual_notes_limits_and_consecutive_scroll_guard(monkeypatch):
    from team_agent.desktop.visual_grounding import encode_png
    rows = [bytearray(b"\xfa\xfa\xfa" * 200) for _ in range(150)]
    raw_img = ImageInput("image/png", base64.b64encode(encode_png(200, 150, rows)).decode("ascii"), 200, 150)
    rows2 = [bytearray(b"\xee\xee\xee" * 200) for _ in range(150)]
    changed_img = ImageInput("image/png", base64.b64encode(encode_png(200, 150, rows2)).decode("ascii"), 200, 150)
    next_img = [raw_img]

    async def capture(*args, **kwargs):
        return {"ok": True, "images": [raw_img]}

    async def perform(*args, **kwargs):
        return {"ok": True, "images": [next_img[0]]}

    monkeypatch.setattr("team_agent.desktop.capture_screen", capture)
    monkeypatch.setattr("team_agent.desktop.perform_action", perform)
    specs = {t.name: t for t in build_tools(
        FakeToolContext(ExecResult(0)), observe_actions=True, action_sequences=True, zoom_and_calc=True,
    )}
    assert specs["desktop_perform_action"].parameters["properties"]["visual_notes"]["properties"]["policy"]["maxLength"] == 4000
    assert specs["desktop_perform_action"].parameters["properties"]["visual_notes"]["properties"]["progress"]["maxLength"] == 3000
    assert specs["desktop_action_sequence"].parameters["properties"]["visual_notes"]["properties"]["policy"]["maxLength"] == 4000
    assert specs["desktop_action_sequence"].parameters["properties"]["visual_notes"]["properties"]["progress"]["maxLength"] == 3000

    tools = {name: spec.handler for name, spec in specs.items()}
    await tools["desktop_capture_screen"]({"backend": "gui_http"})
    scroll = {"backend": "gui_http", "action": {"type": "scroll", "delta": -1}}
    results = [await tools["desktop_perform_action"](scroll) for _ in range(5)]
    assert all(r.ok for r in results)
    assert "navigation_hint" not in results[1].data
    assert "navigation_hint" in results[2].data
    blocked = await tools["desktop_perform_action"](scroll)
    assert not blocked.ok and blocked.error.code == "GUI_REPEATED_SCROLL" and blocked.data["action_applied"] is False

    # Unchanged click on blank space MUST NOT reset scroll counter
    assert (await tools["desktop_perform_action"]({
        "backend": "gui_http", "action": {"type": "click", "x": 100, "y": 100},
    })).ok
    still_blocked = await tools["desktop_perform_action"](scroll)
    assert not still_blocked.ok and still_blocked.error.code == "GUI_REPEATED_SCROLL"

    # A click that changes the screen resets the scroll counter
    next_img[0] = changed_img
    assert (await tools["desktop_perform_action"]({
        "backend": "gui_http", "action": {"type": "click", "x": 120, "y": 120},
    })).ok
    assert (await tools["desktop_perform_action"](scroll)).ok
