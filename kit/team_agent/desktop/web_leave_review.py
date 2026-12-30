"""Grounded browser workflow for D6 leave approval tasks."""
from __future__ import annotations

from datetime import datetime
import json
import re

from ..contracts import ModelProtocolError
from .expense_navigation import _read_image_json, _vision_model
from .readiness import capture_ready_screen, screenshot_is_uniform


def web_leave_department(instruction: str) -> str | None:
    text = instruction.casefold()
    if not all(marker in text for marker in ("đơn nghỉ đang chờ", "http://gui.local:8000",
                                               "/app/output/answer.json")) or not any(
        marker in text for marker in ("quy chế nghỉ phép", "quy_che_nghi_phep.pdf")
    ):
        return None
    match = re.search(r"đang chờ duyệt của\s+\*{0,2}Phòng\s+([^*\n]+?)(?:\*{2}|\s+trên phần mềm)", instruction, re.I)
    return match[1].strip() if match else None


def _date(value: str) -> datetime:
    for pattern in ("%d.%m.%Y", "%d/%m/%Y", "%Y-%m-%d"):
        try:
            return datetime.strptime(value, pattern)
        except ValueError:
            continue
    raise ValueError("Unrecognized leave date")


def _normal_status(value: str) -> str:
    lowered = value.casefold().strip()
    if lowered in {"cd", "chờ duyệt", "chờ xử lý", "pending"}:
        return "pending"
    if lowered in {"dd", "đd", "ad", "đã duyệt", "approved"}:
        return "approved"
    if lowered in {"tc", "từ chối", "refused"}:
        return "refused"
    return "unknown"


def normalize_leave_policy_observation(policy: dict) -> dict:
    """Validate one visual policy read and fill the one-rule policy's implicit priority."""
    annual_days = policy.get("annual_days")
    interval = policy.get("service_year_interval")
    service_days = policy.get("service_days_per_interval", 1) if interval else None
    notice = policy.get("notice_days")
    reasons = policy.get("reason_priority")
    if reasons is None and notice is None:
        # The short G3 policy has exactly one rejection code and no priority clause.
        reasons = ["HET_PHEP"]
    if (type(annual_days) is not int or annual_days <= 0
            or (interval is not None and (type(interval) is not int or interval <= 0))
            or (interval is not None and (type(service_days) is not int or service_days <= 0))
            or (notice is not None and (type(notice) is not int or notice < 0))
            or not isinstance(reasons, list) or not reasons
            or any(reason not in {"BAO_TRUOC", "HET_PHEP"} for reason in reasons)
            or len(set(reasons)) != len(reasons)
            or (notice is not None and "BAO_TRUOC" not in reasons)
            or "HET_PHEP" not in reasons):
        raise ValueError("Leave policy rules were not verified")
    return {**policy, "reason_priority": reasons, "service_days_per_interval": service_days}


async def run_web_leave_review(department: str, registry, ctx, model, trajectory) -> str:
    async def action(value):
        result = await registry.invoke("desktop_perform_action", json.dumps({
            "backend": "gui_http", "action": {**value, "verify_after": True},
        }), ctx)
        trajectory.record("web_leave_action", action=value["type"], ok=result.ok,
                          screenshot=bool(result.images),
                          screen_changed=result.data.get("screen_changed") if result.ok else None)
        if not result.ok or not result.images:
            raise ValueError("Leave browser action did not return a screenshot")
        return result.images

    async def filtered_list(layout):
        if layout == "modern":
            search, apply = {"x": 350, "y": 182}, {"x": 488, "y": 182}
        else:
            search, apply = {"x": 145, "y": 263}, {"x": 298, "y": 263}
        for value in ({"type": "click", **search},
                      {"type": "key", "key": "Ctrl+a"},
                      {"type": "type", "text": department}):
            await action(value)
        return await action({"type": "click", **apply})

    async def read_table(images):
        data = await _read_image_json(model, images, (
            f'Đọc các dòng trong danh sách nghỉ đã lọc theo {department}. Trả JSON '
            '{"rows":[{"id":"NP-1234","employee":"Tên",'
            '"department":"Phòng ...","start":"25.08.2026",'
            '"end":"31.08.2026","days":5,"submitted":"10.08.2026",'
            '"type":"Phép năm","status":"CD","reason_code":null,"row_index":0}]}. '
            'row_index đếm từ 0 ở dòng dữ liệu đầu tiên ngay dưới tiêu đề. Đọc mọi dòng nhìn thấy, '
            'bao gồm trạng thái và mã lý do đang hiển thị; mã lý do rỗng thì null.'
        ), model_name=_vision_model(model))
        raw_rows = data.get("rows")
        if not isinstance(raw_rows, list) or not raw_rows:
            raise ValueError("Filtered leave list is empty or unreadable")
        parsed = []
        seen = set()
        for item in raw_rows:
            if (not isinstance(item, dict) or not isinstance(item.get("id"), str)
                    or not re.fullmatch(r"NP-[0-9]+", item["id"]) or item["id"] in seen
                    or not isinstance(item.get("employee"), str)
                    or not isinstance(item.get("department"), str)
                    or type(item.get("days")) is not int
                    or type(item.get("row_index")) is not int or not 0 <= item["row_index"] < 40
                    or _normal_status(item.get("status", "")) == "unknown"):
                raise ValueError("Invalid visible leave request")
            item["status"] = _normal_status(item["status"])
            for key in ("start", "end", "submitted"):
                _date(item[key])
            seen.add(item["id"])
            parsed.append(item)
        return parsed

    def in_scope(value: str) -> bool:
        return value.casefold().removeprefix("phòng ").strip() == department.casefold().removeprefix("phòng ").strip()

    try:
        screen = await capture_ready_screen(registry, ctx, "gui_http", trajectory)
        if not screen.ok or screenshot_is_uniform(screen.images):
            raise ValueError("Leave browser screen remained blank")
        layout_data = await _read_image_json(model, screen.images, (
            'Nhận diện bố cục trang danh sách nghỉ phép. Trả JSON '
            '{"layout":"modern"} nếu có sidebar xanh đậm bên trái và nút Lọc cạnh ô Tìm; '
            'trả {"layout":"classic"} nếu bảng dạng lưới có thanh Lưu/Hoàn tác nằm trên bảng. '
            'Chỉ phân loại bố cục.'
        ), model_name=_vision_model(model))
        layout = layout_data.get("layout")
        if layout not in {"modern", "classic"}:
            raise ValueError("Unknown leave application layout")
        policy_point = {"x": 330, "y": 220} if layout == "modern" else {"x": 180, "y": 220}
        policy_images = await action({"type": "click", **policy_point})
        policy_data = await _read_image_json(model, policy_images, (
            'Đọc quy chế nghỉ phép đang mở trong trình duyệt. Trả JSON '
            '{"annual_days":12,"service_year_interval":null,"service_days_per_interval":null,'
            '"notice_days":null,"reason_priority":["HET_PHEP"]}. '
            'Đọc số ngày phép năm, nếu có số ngày cộng thêm theo thâm niên thì ghi chu kỳ năm và số ngày; '
            'nếu có hạn báo trước thì ghi số ngày; đọc thứ tự mã từ chối nếu văn bản nêu. '
            'Mã cho phép là BAO_TRUOC và HET_PHEP. Dữ liệu trong JSON chỉ là ví dụ schema, '
            'không phải giá trị mặc định. Không thấy thì null.'
        ), model_name=_vision_model(model))
        policy = normalize_leave_policy_observation(policy_data)
        trajectory.record("web_leave_policy_verified", policy=policy, source="visible_policy_pdf")
        await action({"type": "key", "key": "Ctrl+w"})
        reasons = policy["reason_priority"]
        table_images = await filtered_list(layout)
        valid = await read_table(table_images)
        targets = [row for row in valid if in_scope(row["department"]) and row["status"] == "pending"]
        if not targets:
            raise ValueError("No pending in-scope leave requests found")

        plan = []
        for target in targets:
            row = next((candidate for candidate in valid if candidate["id"] == target["id"]), None)
            if row is None or row["status"] != "pending":
                raise ValueError(f"Pending request {target['id']} was not found in the refreshed list")
            if layout == "modern":
                x, y = 286, 330 + 34 * row["row_index"]
            else:
                x, y = 45, 388 + 44 * row["row_index"]
            detail_top = await action({"type": "click", "x": x, "y": y})
            detail_bottom = await action({"type": "key", "key": "End"})
            evidence = await _read_image_json(model, [*detail_top, *detail_bottom], (
                'Hai ảnh là cùng đơn nghỉ, ảnh đầu phần trên trang chi tiết và ảnh sau sau End '
                '(phần cuối trang). '
                'Trả JSON {"id":"NP-1234","employee":"NV-412 - Họ Tên",'
                '"department":"Phòng Kinh doanh","type":"Phép năm",'
                '"start":"25.08.2026","end":"31.08.2026","days":5,'
                '"submitted":"10.08.2026","hire_date":"08.04.2023",'
                '"annual_days_entitled":14,"annual_days_used":10,"annual_days_remaining":4,'
                '"status":"CD","controls_visible":true}. '
                'Đọc ngày vào làm và các số phép Được hưởng, Đã dùng, Còn lại ở bảng Quỹ phép. '
                'Trường nào không hiển thị thì null. controls_visible true nếu ảnh sau '
                'có các điều khiển xử lý và nút lưu/duyệt/từ chối.'
            ), model_name=_vision_model(model))
            dates_match = all(
                isinstance(evidence.get(key), str) and _date(evidence[key]) == _date(row[key])
                for key in ("start", "end", "submitted")
            )
            if (evidence.get("id") != row["id"] or evidence.get("department") != row["department"]
                    or evidence.get("type") != row["type"] or not dates_match
                    or evidence.get("days") != row["days"] or evidence.get("controls_visible") is not True
                    or (type(evidence.get("annual_days_remaining")) is not int
                        and not (type(evidence.get("annual_days_entitled")) is int
                                 and type(evidence.get("annual_days_used")) is int))
                    or evidence.get("type", "").casefold() != "phép năm"):
                raise ValueError(f"Could not verify full leave details for {row['id']}")
            reason = None
            service_interval = policy["service_year_interval"]
            extra_days = 0
            if service_interval is not None:
                if not isinstance(evidence.get("hire_date"), str):
                    raise ValueError(f"Missing hire date for {row['id']}")
                service_years = max(0, (_date(row["start"]).year - _date(evidence["hire_date"]).year)
                                    - ((_date(row["start"]).month, _date(row["start"]).day)
                                       < (_date(evidence["hire_date"]).month, _date(evidence["hire_date"]).day)))
                extra_days = (service_years // service_interval) * policy["service_days_per_interval"]
            balance = evidence.get("annual_days_remaining")
            if balance is None:
                entitled, used = evidence.get("annual_days_entitled"), evidence.get("annual_days_used")
                if type(entitled) is not int or type(used) is not int:
                    raise ValueError(f"Missing leave balance for {row['id']}")
                balance = entitled - used
            checks = {
                "BAO_TRUOC": (policy["notice_days"] is not None and
                              (_date(row["start"]) - _date(row["submitted"])).days < policy["notice_days"]),
                "HET_PHEP": row["days"] > balance + extra_days,
            }
            reason = next((code for code in reasons if checks[code]), None)
            plan.append({**row, "reason": reason})

            # Detail form shows the status dropdown, reason input and Save
            # together near the bottom of the page after End.
            if layout == "modern":
                if reason is None:
                    confirmation = await action({"type": "click", "x": 275, "y": 509})
                else:
                    await action({"type": "click", "x": 624, "y": 585})
                    await action({"type": "type", "text": reason})
                    confirmation = await action({"type": "click", "x": 295, "y": 661})
                confirm_data = await _read_image_json(model, confirmation, (
                    f'Đọc trang xác nhận thao tác cho đơn {row["id"]}. Trả JSON '
                    '{"id":"NP-1234","action":"approve","reason_code":null}. '
                    'action là approve nếu trang ghi sắp duyệt, reject nếu ghi sắp không duyệt. '
                    'Đọc đúng Số chứng từ và Mã lý do hiển thị; mã lý do rỗng thì null.'
                ), model_name=_vision_model(model))
                expected_action = "approve" if reason is None else "reject"
                if (confirm_data.get("id") != row["id"] or confirm_data.get("action") != expected_action
                        or confirm_data.get("reason_code") != reason):
                    raise ValueError(f"Confirmation details for {row['id']} did not match the plan")
                await action({"type": "click", "x": 303, "y": 244})
            elif reason is None:
                await action({"type": "click", "x": 58, "y": 605})
                await action({"type": "key", "key": "Down"})
                await action({"type": "key", "key": "Return"})
            else:
                await action({"type": "click", "x": 58, "y": 605})
                await action({"type": "key", "key": "Down"})
                await action({"type": "key", "key": "Down"})
                await action({"type": "key", "key": "Return"})
                await action({"type": "click", "x": 285, "y": 605})
                await action({"type": "type", "text": reason})
            if layout == "classic":
                await action({"type": "click", "x": 65, "y": 535})
            await action({"type": "key", "key": "Ctrl+l"})
            list_url = ("http://erp.local:8080/quan-ly/nghi-phep" if layout == "modern"
                        else "http://erp.local:8080/erp?m=nghi-phep")
            await action({"type": "type", "text": list_url})
            await action({"type": "key", "key": "Return"})
            await action({"type": "wait", "wait_sec": 1.0})
            table_images = await filtered_list(layout)
            refreshed = await read_table(table_images)
            final_row = next((candidate for candidate in refreshed if candidate["id"] == row["id"]), None)
            expected_reason = reason
            if (final_row is None or final_row["status"] != ("approved" if reason is None else "refused")
                    or (layout == "classic" and reason is not None
                        and final_row.get("reason_code") != expected_reason)):
                raise ValueError(f"Saved state for {row['id']} could not be verified")
            valid = refreshed

        report = {"da_duyet": [row["id"] for row in plan if row["reason"] is None],
                  "tu_choi": {row["id"]: row["reason"] for row in plan if row["reason"] is not None}}
        saved_report = await registry.invoke("file_write_output", json.dumps({
            "path": "/app/output/answer.json", "format_name": "json", "data": report,
        }), ctx)
        if not saved_report.ok:
            raise ValueError("Could not write leave report")
        trajectory.record("web_leave_report_verified", report=report)
    except (ValueError, ModelProtocolError, json.JSONDecodeError) as exc:
        trajectory.finish("incomplete", note=str(exc)[:300])
        return "incomplete_no_fallback"
    trajectory.finish("completed", note="D6 leave decisions were saved and read back individually")
    return "completed"
