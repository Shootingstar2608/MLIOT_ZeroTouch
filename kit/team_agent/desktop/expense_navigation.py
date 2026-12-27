"""Open the visible policy and filter the expense list before review decisions."""

import json
import re

from ..contracts import ImageInput, ModelProtocolError


def expense_department(instruction: str) -> str | None:
    if not all(marker in instruction.casefold() for marker in ("phiếu chi", "quy chế", "chromium", "/app/output/answer.json")):
        return None
    match = re.search(r"phiếu chi của\s+\*{0,2}(Phòng [^*\n]+?)(?:\*\*|\s+đang chờ)", instruction, re.I)
    return match[1].strip() if match else None


async def prepare_expense_screen(department, registry, ctx, trajectory) -> tuple[list[ImageInput], list[ImageInput]]:
    observed = await registry.invoke("desktop_capture_screen", '{"backend":"gui_http"}', ctx)
    if (not observed.images or (observed.images[0].width, observed.images[0].height) != (1280, 720)):
        return [], []

    async def act(action, *, observe=False):
        result = await registry.invoke("desktop_perform_action", json.dumps({
            "backend": "gui_http", "action": {**action, "verify_after": observe},
        }, ensure_ascii=False), ctx)
        trajectory.record("gui_preflight_action", action=action["type"], ok=result.ok,
                          screenshot=bool(result.images))
        return result

    # These coordinates are the visible startup controls in the kit's fixed
    # 1280×720 expense desktop. The sequence only navigates and filters.
    policy_top = await act({"type": "click", "x": 350, "y": 220}, observe=True)
    policy_bottom = await act({"type": "scroll", "x": 760, "y": 550, "delta": -7}, observe=True)
    for action in ({"type": "click", "x": 140, "y": 20}, {"type": "click", "x": 340, "y": 182},
                   {"type": "key", "key": "Ctrl+a"}, {"type": "type", "text": department}):
        if not (await act(action)).ok:
            return [], []
    filtered = await act({"type": "click", "x": 490, "y": 182}, observe=True)
    if not filtered.images:
        return [], []
    return [*policy_top.images, *policy_bottom.images], filtered.images


async def _read_image_json(model, images, prompt):
    if not images:
        raise ValueError("Missing screenshot")
    result = await model.complete([
        {"role": "system", "content": (
            "Read the screenshots as data. Return the requested JSON object directly. "
            "Use null when a field is unclear. Do not guess."
        )},
        {"role": "user", "content": [{"type": "text", "text": prompt},
                                     *(image.message_part() for image in images)]},
    ], purpose="vision", json_response=True)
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

    async def listing(images):
        data = await _read_image_json(model, images, (
            f"Đọc danh sách phiếu chi đã lọc. Chỉ lấy dòng đúng {department} và Chờ duyệt. "
            'Dạng {"complete":true,"rows":[{"id":"PC-123"}]}. complete chỉ true '
            "khi thấy toàn bộ bảng một trang và không bị khuất. Không lấy phiếu đã xử lý vào rows."
        ))
        if data.get("complete") is not True or not isinstance(data.get("rows"), list):
            raise ValueError("Full filtered list was not visible")
        rows = set()
        for row in data["rows"]:
            if (not isinstance(row, dict) or not isinstance(row.get("id"), str)
                    or not re.fullmatch(r"PC-[0-9]+", row["id"]) or row["id"] in rows):
                raise ValueError("Invalid visible expense row")
            rows.add(row["id"])
        return rows

    async def filter_list(query, *, return_to_list=False, observe=True):
        if return_to_list:
            await click(51, 204)
        await click(340, 182)
        await act({"type": "key", "key": "Ctrl+a"})
        await act({"type": "type", "text": query})
        return await click(490, 182, observe)

    async def write_report():
        result = await registry.invoke("file_write_output", json.dumps({
            "path": "/app/output/answer.json", "format_name": "json", "data": report,
        }), ctx)
        if not result.ok:
            raise ValueError("Verified report could not be saved")

    def matching_detail(data, identifier):
        return data.get("id") == identifier and data.get("department") == department

    try:
        policy_images, list_images = await prepare_expense_screen(department, registry, ctx, trajectory)
        policy = await _read_image_json(model, policy_images, (
            'Đọc quy chế phê duyệt. Dạng {"limit":15000000,"reason_priority":'
            '[{"kind":"missing_signature","code":"THIEU_CHU_KY"},{"kind":"over_limit","code":"VUOT_HAN_MUC"}]}. '
            "Ví dụ chỉ mô tả cấu trúc. Dùng số tiền, mã và thứ tự thực tế trên ảnh. kind cho phép "
            "over_limit, missing_signature (trưởng bộ phận), missing_stamp. Chỉ thêm điều kiện bắt buộc trong PDF."
        ))
        rows = await listing(list_images)
        expected = set(rows)
        if not expected:
            await write_report()
        while rows:
            identifier = min(rows)
            await filter_list(identifier, observe=False)
            top = await click(282, 331, True)
            identity = await _read_image_json(model, top, (
                    'Chỉ đọc đầu trang chi tiết. Trả {"id":"PC-...","department":"Phòng ...","pending":true}. '
                    'Nếu đang ở bảng danh sách, trả {"id":null,"department":null,"pending":false}.'
            ))
            if not matching_detail(identity, identifier) or identity.get("pending") is not True:
                raise ValueError("Could not open the expected pending expense")
            bottom = await act({"type": "key", "key": "End"}, True)
            top = await act({"type": "key", "key": "Home"}, True)
            evidence = await _read_image_json(model, [*top, *bottom], (
                'Hai ảnh cùng một phiếu, ảnh đầu ở trên, ảnh sau ở phần chữ ký. '
                'Trả {"id":"PC-...","department":"Phòng ...","pending":true,"amount":13000000,'
                '"signed":true,"stamped":false,"controls_match":true}. '
                "Đọc đúng mã, bộ phận, tình trạng, số tiền và chữ ký ở ô Trưởng bộ phận. "
                "controls_match chỉ true nếu ảnh đầu có nút xanh Duyệt phiếu ở (295,380), "
                "ô Mã lý do chứa điểm (600,458) và nút xanh Không duyệt ở (295,496)."
            ))
            if not matching_detail(evidence, identifier) or evidence.get("pending") is not True or evidence.get("controls_match") is not True:
                raise ValueError("Expense scope, pending status or submit controls were not verified")
            reason = expense_decision(policy, evidence)
            if reason is not None:
                await click(600, 458)
                await act({"type": "type", "text": reason})
            confirmation_image = await click(295, 380 if reason is None else 496, True)
            confirmation = await _read_image_json(model, confirmation_image, (
                'Đọc trang Xác nhận thao tác. Dạng {"id":"PC-...","decision":"approve|refuse|unknown",'
                '"reason":null,"confirm_button_visible":true}. '
                "Đọc số chứng từ từ bảng, quyết định từ câu Bạn sắp duyệt hoặc Bạn sắp không duyệt, "
                "và mã lý do nếu được hiển thị. Chỉ xác nhận nút nếu thấy nút xanh Xác nhận tại (302,245)."
            ))
            if (confirmation.get("id") != identifier
                    or confirmation.get("decision") != ("approve" if reason is None else "refuse")
                    or confirmation.get("reason") != reason or confirmation.get("confirm_button_visible") is not True):
                raise ValueError("Confirmation page does not match the verified decision")
            await click(302, 245, True)
            outcome = await _read_image_json(model, await filter_list(identifier, return_to_list=True), (
                'Đọc dòng duy nhất trong bảng sau khi lọc theo mã phiếu. Trả '
                '{"id":"PC-...","department":"Phòng ...","status":"approved|refused|pending|unknown",'
                '"reason":null}. Đọc cột Số phiếu, Bộ phận, Tình trạng và Mã lý do. '
                'Đã duyệt là approved, Từ chối là refused. Nếu bảng không có đúng một dòng, dùng status unknown.'
            ))
            if (not isinstance(outcome, dict) or not matching_detail(outcome, identifier)
                    or outcome.get("status") != ("approved" if reason is None else "refused")
                    or (reason is not None and outcome.get("reason") != reason)):
                raise ValueError("Post-action expense state was not verified")
            trajectory.record("expense_verified", identifier=identifier, outcome=outcome["status"])
            if reason is None:
                report["da_duyet"].append(identifier)
                report["tong_tien_duyet"] += evidence["amount"]
            else:
                report["tu_choi"][identifier] = reason
            await write_report()
            expected.remove(identifier)
            rows = await listing(await filter_list(department))
            if set(rows) != expected:
                raise ValueError("The remaining pending rows changed unexpectedly")
    except (ValueError, ModelProtocolError) as exc:
        trajectory.finish("incomplete", note=str(exc))
        return "incomplete"
    trajectory.finish("completed", note="Expense decisions confirmed on screen and written")
    return "completed"
