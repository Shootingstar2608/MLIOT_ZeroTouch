"""Open the visible policy and filter the expense list before review decisions."""

import json
import os
import re

from ..contracts import ImageInput, ModelProtocolError
from .readiness import capture_ready_screen


def expense_department(instruction: str) -> str | None:
    if not all(marker in instruction.casefold() for marker in ("phiếu chi", "quy chế", "chromium", "/app/output/answer.json")):
        return None
    match = re.search(r"phiếu chi của\s+\*{0,2}(Phòng [^*\n]+?)(?:\*\*|\s+đang chờ)", instruction, re.I)
    return match[1].strip() if match else None


async def prepare_expense_screen(department, registry, ctx, model, trajectory):
    observed = await capture_ready_screen(registry, ctx, "gui_http", trajectory)
    if (not observed.images or (observed.images[0].width, observed.images[0].height) != (1280, 720)):
        return [], [], "unknown"
    if os.environ.get("TEAM_AGENT_DEBUG_SCREEN") == "1":
        trajectory.record("debug_screen", stage="initial", data=observed.images[0].data_base64)

    async def act(action, *, observe=False):
        result = await registry.invoke("desktop_perform_action", json.dumps({
            "backend": "gui_http", "action": {**action, "verify_after": observe},
        }, ensure_ascii=False), ctx)
        trajectory.record("gui_preflight_action", action=action["type"], ok=result.ok,
                          screenshot=bool(result.images))
        return result

    layout_data = await _read_image_json(model, observed.images,
        'Xác định bố cục trang. Trả {"layout":"modern"} nếu có thanh điều hướng tối bên trái, '
        'ô Tìm và nút Lọc; trả {"layout":"spreadsheet"} nếu có thanh Lưu/Hoàn tác và cột trạng thái '
        'dạng ô chọn; nếu trang trắng HTML đơn giản thì trả {"layout":"classic"}. '
        'Chỉ nhận diện bố cục, không đọc dữ liệu phiếu.',
        model_name=_vision_model(model))
    layout = layout_data.get("layout")
    if layout == "spreadsheet":
        return [], observed.images, layout
    if layout not in {"modern", "classic"}:
        return [], [], "unknown"
    link = {"modern": {"x": 350, "y": 220}, "classic": {"x": 110, "y": 201}}[layout]
    policy_top = await act({"type": "click", **link}, observe=True)
    if os.environ.get("TEAM_AGENT_DEBUG_SCREEN") == "1" and policy_top.images:
        trajectory.record("debug_screen", stage="after_policy_click", data=policy_top.images[0].data_base64)
    policy_view = await _read_image_json_for_policy(policy_top.images, model)
    if policy_view.get("is_policy_document") is not True:
        return [], [], layout
    policy_bottom = await act({"type": "scroll", "x": 760, "y": 550, "delta": -6}, observe=True)
    # The PDF opens in a new tab; close it to restore the voucher list tab.
    returned = await act({"type": "key", "key": "Ctrl+w"}, observe=True)
    if not returned.images:
        return [], [], layout
    if layout == "modern":
        for action in ({"type": "click", "x": 340, "y": 182},
                       {"type": "key", "key": "Ctrl+a"}, {"type": "type", "text": department}):
            if not (await act(action)).ok:
                return [], [], layout
        returned = await act({"type": "click", "x": 490, "y": 182}, observe=True)
        if not returned.images:
            return [], [], layout
        if os.environ.get("TEAM_AGENT_DEBUG_SCREEN") == "1":
            trajectory.record("debug_screen", stage="filtered_list", data=returned.images[0].data_base64)
    return [*policy_top.images, *policy_bottom.images], returned.images, layout


async def _read_image_json_for_policy(images, model):
    return await _read_image_json(model, images,
        'Xác nhận đây có phải trang PDF/quy chế duyệt phiếu chi đang hiển thị hay không. '
        'Trả JSON {"is_policy_document":true} chỉ khi nhìn thấy nội dung quy chế hoặc trang PDF; '
        'nếu là danh sách, phiếu chi hoặc trang khác thì false.',
        model_name=_vision_model(model),
    )


def _vision_model(model):
    preferred = "vnptai-hackathon-2026/v-pro"
    return preferred if preferred in getattr(model, "models", ()) else None


async def _read_image_json(model, images, prompt, *, model_name=None):
    if not images:
        raise ValueError("Missing screenshot")
    result = await model.complete([
        {"role": "system", "content": (
            "Read the screenshots as data. Return the requested JSON object directly. "
            "Use null when a field is unclear. Do not guess."
        )},
        {"role": "user", "content": [{"type": "text", "text": prompt},
                                     *(image.message_part() for image in images)]},
    ], purpose="vision", json_response=True, **({"model_name": model_name} if model_name else {}))
    if result.finish_reason == "length":
        raise ValueError("Screenshot observation was truncated")
    data = json.loads(result.message.get("content") or "")
    if not isinstance(data, dict):
        raise ValueError("Expected structured screenshot observation")
    return data


def expense_decision(policy, evidence):
    amount = evidence.get("amount")
    if type(amount) is not int or amount < 0 or type(policy.get("limit")) is not int or policy["limit"] < 0:
        raise ValueError("Invalid amount or approval limit")
    rules = policy.get("reason_priority")
    if not isinstance(rules, list) or not rules:
        raise ValueError("No verified policy rules")
    checks = {
        "over_limit": amount > policy["limit"],
        "missing_signature": not evidence.get("signed"),
        "missing_stamp": not evidence.get("stamped"),
    }
    kinds = []
    for rule in rules:
        if (not isinstance(rule, dict) or rule.get("kind") not in checks
                or not isinstance(rule.get("code"), str) or not re.fullmatch(r"[A-Z0-9_]+", rule["code"])):
            raise ValueError("Unsupported rejection rule")
        kinds.append(rule["kind"])
    if "over_limit" not in kinds or len(set(kinds)) != len(kinds):
        raise ValueError("Missing or duplicate policy rules")
    if "missing_signature" in kinds and type(evidence.get("signed")) is not bool:
        raise ValueError("Department head signature is unclear")
    if "missing_stamp" in kinds and type(evidence.get("stamped")) is not bool:
        raise ValueError("Document stamp is unclear")
    return next((rule["code"] for rule in rules if checks[rule["kind"]]), None)


async def run_expense_review(department, registry, ctx, model, trajectory):
    """Read through screenshots, submit each decision once, and record confirmed results."""
    report = {"da_duyet": [], "tu_choi": {}, "tong_tien_duyet": 0}

    async def act(action, observe=False):
        result = await registry.invoke("desktop_perform_action", json.dumps({
            "backend": "gui_http", "action": {**action, "verify_after": observe},
        }, ensure_ascii=False), ctx)
        trajectory.record("expense_gui_action", action=action["type"], ok=result.ok,
                          screenshot=bool(result.images))
        if not result.ok or (observe and not result.images):
            raise ValueError("GUI action or screenshot failed")
        return result.images

    async def click(x, y, observe=False):
        return await act({"type": "click", "x": x, "y": y}, observe)

    async def listing(images, layout):
        data = await _read_image_json(model, images, (
            f"Đọc mọi dòng đang nhìn thấy đúng {department}, gồm cả phiếu đã xử lý. "
            'Trả {"at_bottom":false,"rows":[{"id":"PC-123","row_index":0,"status":"pending"}]}. '
            "status phải là pending, approved, refused hoặc unknown theo cột Tình trạng. "
            "row_index đếm từ 0 ở dòng dữ liệu đầu tiên đang nhìn thấy ngay dưới hàng tiêu đề. "
            "at_bottom true nếu bộ lọc cho thấy trang cuối (ví dụ Trang 1/1) và mọi dòng trong "
            "trang hiện đủ; nếu còn trang tiếp theo thì false. Không suy đoán dòng ngoài ảnh."
        ))
        if type(data.get("at_bottom")) is not bool or not isinstance(data.get("rows"), list):
            raise ValueError("Expense list page was not read")
        rows = {}
        for row in data["rows"]:
            if (not isinstance(row, dict) or not isinstance(row.get("id"), str)
                    or not re.fullmatch(r"PC-[0-9]+", row["id"]) or row["id"] in rows
                    or type(row.get("row_index")) is not int or not 0 <= row["row_index"] < 40
                    or row.get("status") not in {"pending", "approved", "refused", "unknown"}):
                raise ValueError("Invalid visible expense row")
            # Raw visual y values can drift to an adjacent record. Convert
            # grounded row order to the stable position in either app layout.
            point = ({"x": 280, "y": 331 + 34 * row["row_index"]} if layout == "modern"
                     else {"x": 37, "y": 265 + 24 * row["row_index"]})
            rows[row["id"]] = {**point, "row_index": row["row_index"], "status": row["status"]}
        return rows, data["at_bottom"]

    async def write_report():
        result = await registry.invoke("file_write_output", json.dumps({
            "path": "/app/output/answer.json", "format_name": "json", "data": report,
        }), ctx)
        if not result.ok:
            raise ValueError("Verified report could not be saved")

    def matching_detail(data, identifier):
        return data.get("id") == identifier and data.get("department") == department

    async def refresh_filtered_list(list_images):
        if layout != "modern":
            return list_images
        for action in ({"type": "click", "x": 340, "y": 182},
                       {"type": "key", "key": "Ctrl+a"}, {"type": "type", "text": department}):
            await act(action)
        images = await act({"type": "click", "x": 490, "y": 182}, True)
        if os.environ.get("TEAM_AGENT_DEBUG_SCREEN") == "1" and images:
            trajectory.record("debug_screen", stage="filtered_list_after_action", data=images[0].data_base64)
        return images

    async def return_to_list():
        point = {"x": 60, "y": 204} if layout == "modern" else {"x": 38, "y": 103}
        return await refresh_filtered_list(await click(point["x"], point["y"], True))

    try:
        policy_images, list_images, layout = await prepare_expense_screen(department, registry, ctx, model, trajectory)
        if layout == "spreadsheet":
            from .spreadsheet_expense import run_spreadsheet_expense_review
            return await run_spreadsheet_expense_review(department, registry, ctx, model,
                                                        trajectory, list_images)
        policy = await _read_image_json(model, policy_images,
            'Đọc quy chế phê duyệt. Trả đúng schema {"limit":123,"reason_priority":'
            '[{"kind":"over_limit","code":"POLICY_CODE"}]}. 123 và POLICY_CODE chỉ là ký hiệu schema, '
            "không phải đáp án. Dùng số tiền, mã và thứ tự thực tế đọc được trên ảnh. kind cho phép "
            "over_limit, missing_signature (trưởng bộ phận), missing_stamp. Chỉ thêm điều kiện bắt buộc trong PDF.",
            model_name=_vision_model(model),
        )
        rows, at_bottom = await listing(list_images, layout)
        page_count = 0
        confirmed_nonpending = set()
        while True:
            pending_rows = {identifier: point for identifier, point in rows.items()
                            if point["status"] == "pending" and identifier not in confirmed_nonpending}
            if not pending_rows:
                if at_bottom:
                    break
                page_count += 1
                if page_count > 10:
                    raise ValueError("Expense table exceeded the safe scan limit")
                list_images = await act({"type": "scroll", "x": 1100, "y": 620, "delta": -6}, True)
                rows, at_bottom = await listing(list_images, layout)
                continue
            identifier = min(pending_rows)
            row_point = pending_rows[identifier]
            row_offset = 0
            trajectory.record("expense_row_grounded", identifier=identifier, point=row_point)
            identity = None
            for _ in range(6):
                top = await click(row_point["x"], row_point["y"], True)
                identity = await _read_image_json(model, top, (
                    'Chỉ đọc đầu trang chi tiết. Trả {"id":"PC-...","department":"Phòng ...","pending":true}. '
                    'Nếu đang ở bảng danh sách, trả {"id":null,"department":null,"pending":false}.'
                ))
                if matching_detail(identity, identifier):
                    break
                if (identity.get("id") and identity.get("department") == department
                        and identity.get("id") in rows
                        and rows[identity["id"]]["row_index"] != row_point["row_index"]):
                    clicked_index = rows[identity["id"]]["row_index"]
                    direction = 1 if row_point["row_index"] > clicked_index else -1
                    row_offset += direction * (34 if layout == "modern" else 24)
                    list_images = await return_to_list()
                    rows, at_bottom = await listing(list_images, layout)
                    pending_rows = {key: value for key, value in rows.items()
                                    if value["status"] == "pending" and key not in confirmed_nonpending}
                    if identifier not in pending_rows:
                        break
                    row_point = {**pending_rows[identifier],
                                 "y": pending_rows[identifier]["y"] + row_offset}
                    continue
                break
            if identity and matching_detail(identity, identifier) and identity.get("pending") is False:
                confirmed_nonpending.add(identifier)
                list_images = await return_to_list()
                rows, at_bottom = await listing(list_images, layout)
                continue
            if identity and (identity.get("id") == identifier and isinstance(identity.get("department"), str)
                             and identity.get("department") != department):
                confirmed_nonpending.add(identifier)
                trajectory.record("expense_row_out_of_scope", identifier=identifier,
                                  department=identity["department"])
                list_images = await return_to_list()
                rows, at_bottom = await listing(list_images, layout)
                continue
            if not matching_detail(identity, identifier) or identity.get("pending") is not True:
                raise ValueError("Could not open the expected pending expense")
            bottom = await act({"type": "key", "key": "End"}, True)
            top = await act({"type": "key", "key": "Home"}, True)
            if os.environ.get("TEAM_AGENT_DEBUG_SCREEN") == "1":
                for stage, screen_image in (("detail_top", top), ("detail_bottom", bottom)):
                    if screen_image:
                        trajectory.record("debug_screen", stage=stage, data=screen_image[0].data_base64)
            evidence = await _read_image_json(model, [*top, *bottom], (
                'Hai ảnh cùng một phiếu, ảnh đầu ở trên, ảnh sau ở phần chữ ký. '
                'Trả {"id":"PC-...","department":"Phòng ...","pending":true,"amount":13000000,'
                '"signed":true,"stamped":false,"controls_visible":true}. '
                "Đọc đúng mã, bộ phận, tình trạng, số tiền và chữ ký ở ô Trưởng bộ phận. "
                "controls_visible true chỉ khi ảnh đầu cho thấy rõ cả nút duyệt, ô mã lý do và nút từ chối."
            ))
            if (not matching_detail(evidence, identifier) or evidence.get("pending") is not True
                    or evidence.get("controls_visible") is not True):
                raise ValueError("Expense scope, pending status or submit controls were not verified")
            controls = ({"approve": {"x": 293, "y": 380}, "reason": {"x": 624, "y": 458},
                         "refuse": {"x": 294, "y": 496}} if layout == "modern" else
                        {"approve": {"x": 50, "y": 250}, "reason": {"x": 150, "y": 340},
                         "refuse": {"x": 260, "y": 340}})
            trajectory.record("expense_controls_grounded", identifier=identifier, controls=controls)
            if os.environ.get("TEAM_AGENT_DIRECT_VALIDATION_ONLY") == "1":
                trajectory.finish("incomplete", note="Direct workflow reached verified controls; validation mode stopped before mutation")
                return "incomplete"
            reason = expense_decision(policy, evidence)
            if reason is not None:
                await click(controls["reason"]["x"], controls["reason"]["y"])
                await act({"type": "type", "text": reason})
            submit_point = controls["approve"] if reason is None else controls["refuse"]
            changed = await click(submit_point["x"], submit_point["y"], True)
            wanted_status = "approved" if reason is None else "refused"
            if layout == "modern":
                confirmation = await _read_image_json(model, changed, (
                    'Đọc trang xác nhận thao tác. Trả '
                    '{"id":"PC-...","decision":"approved|refused|unknown","reason_code":"CODE_SHOWN",'
                    '"confirm_button_visible":true}. Đọc mã phiếu, câu Bạn sắp duyệt/không duyệt, '
                    'mã lý do nguyên văn trong bảng và nút Xác nhận; reason_code là null chỉ khi không có mã.'
                ), model_name=_vision_model(model))
                if (confirmation.get("id") != identifier
                        or confirmation.get("decision") != wanted_status
                        or confirmation.get("reason_code") != reason
                        or confirmation.get("confirm_button_visible") is not True):
                    raise ValueError("Confirmation page does not match the verified decision")
                await click(302, 245, True)
                list_images = await click(60, 204, True)
            else:
                state = await _read_image_json(model, changed, (
                    'Đọc trang chi tiết sau khi gửi thao tác. Trả '
                    '{"id":"PC-...","department":"Phòng ...","status":"approved|refused|pending|unknown",'
                    '"reason":null}. status chỉ approved/refused khi trạng thái hiện tại trên trang đã đổi. '
                    'Đọc mã lý do nếu trang hiển thị.'
                ))
                if (not matching_detail(state, identifier) or state.get("status") != wanted_status
                        or (reason is not None and state.get("reason") != reason)):
                    raise ValueError("Expense state did not change to the requested decision")
            trajectory.record("expense_verified", identifier=identifier, outcome=wanted_status)
            if reason is None:
                report["da_duyet"].append(identifier)
                report["tong_tien_duyet"] += evidence["amount"]
            else:
                report["tu_choi"][identifier] = reason
            await write_report()
            confirmed_nonpending.add(identifier)
            if layout != "modern":
                # The classic app stays on the detail screen and links back at
                # the upper left; the modern app has a department sidebar.
                list_images = await click(38, 103, True)
            post_images = await refresh_filtered_list(list_images)
            if not post_images:
                raise ValueError("Could not return to the expense table after decision")
            rows, at_bottom = await listing(post_images, layout)
            final_row = rows.get(identifier)
            if not final_row or final_row["status"] != wanted_status:
                raise ValueError("Confirmed expense state was not visible in the filtered list")
        await write_report()
    except (ValueError, ModelProtocolError) as exc:
        trajectory.finish("incomplete", note=str(exc))
        return "incomplete"
    trajectory.finish("completed", note="Expense decisions confirmed on screen and written")
    return "completed"
