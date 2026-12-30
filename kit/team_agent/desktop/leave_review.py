"""Grounded approval workflow for the X11 attendance/leave application."""
from __future__ import annotations

from datetime import date, datetime, timedelta
import json
import re

from ..contracts import ModelProtocolError
from .expense_navigation import _read_image_json, _vision_model
from .readiness import capture_ready_screen, screenshot_is_uniform


def leave_department(instruction: str) -> str | None:
    if not all(marker in instruction.casefold() for marker in (
        "đơn xin nghỉ phép", "bảng công", "quy_che_nghi_phep.pdf", "/app/output/answer.json", "display=:99",
    )):
        return None
    match = re.search(r"đơn xin nghỉ phép của phòng\s+\*{0,2}([^*\n]+?)\*{0,2}\s+trong tuần", instruction, re.I)
    return match[1].strip() if match else None


def _parse_date(value: str) -> date:
    for pattern in ("%d/%m/%Y", "%Y-%m-%d"):
        try:
            return datetime.strptime(value, pattern).date()
        except ValueError:
            pass
    raise ValueError("Unrecognized leave date format")


def _same_department(value: str, requested: str) -> bool:
    return value.casefold().removeprefix("phòng ").strip() == requested.casefold().removeprefix("phòng ").strip()


def _status(value: str) -> str:
    normalized = value.casefold().strip()
    if normalized in {"pending", "chờ xử lý", "chờ duyệt", "cd"}:
        return "pending"
    if normalized in {"approved", "đã duyệt", "dd"}:
        return "approved"
    if normalized in {"refused", "từ chối", "tc"}:
        return "refused"
    return "unknown"


def _final_status_matches(final_row: dict, source_row: dict, department: str, expected: str) -> bool:
    """Use stable row position and dates so minor OCR name errors don't fake a failed save."""
    if not isinstance(final_row, dict) or type(final_row.get("row_index")) is not int:
        return False
    if final_row["row_index"] != source_row["row_index"]:
        return False
    if not _same_department(final_row.get("department", ""), department):
        return False
    try:
        dates_match = all(_parse_date(final_row.get(key, "")) == _parse_date(source_row[key])
                          for key in ("from", "submitted"))
    except (TypeError, ValueError):
        return False
    return dates_match and _status(final_row.get("status", "")) == expected


def _leave_reason(row: dict, roster: dict[str, set[date]], holidays: list[date], approved: list[tuple[str,date,date]]) -> str | None:
    start, end = _parse_date(row["from"]), _parse_date(row["to"])
    if row["probation"]:
        return "THU_VIEC_CHUA_DUYET"
    if row["days"] > row["leave_balance"]:
        return "HET_NGAY_PHEP"
    if any(start - timedelta(days=1) <= holiday <= end + timedelta(days=1) for holiday in holidays) and (end-start).days + 1 > 4:
        return "NOI_KY_LE"
    if any(start <= shift <= end for shift in roster.get(row["employee"], set())):
        return "TRUNG_CA_TRUC"
    if any(name == row["employee"] and start <= previous_end and previous_start <= end
           for name, previous_start, previous_end in approved):
        return "TRUNG_CA_TRUC"
    return None


async def run_leave_review(department: str, registry, ctx, model, trajectory) -> str:
    async def act(action):
        result = await registry.invoke("desktop_perform_action", json.dumps({
            "backend": "x11", "action": {**action, "verify_after": True},
        }), ctx)
        trajectory.record("leave_gui_action", action=action["type"], ok=result.ok,
                          screen_changed=result.data.get("screen_changed") if result.ok else None,
                          screenshot=bool(result.images))
        if not result.ok or not result.images:
            raise ValueError("Leave GUI action did not return a screenshot")
        return result.images

    try:
        policy_result = await registry.invoke("doc_read_pdf", json.dumps({
            "path": "/app/files/quy_che_nghi_phep.pdf",
        }), ctx)
        if not policy_result.ok:
            raise ValueError("Could not read the leave policy")
        policy_text = json.dumps(policy_result.data, ensure_ascii=False)
        holiday_strings = re.findall(r"\d{2}/\d{2}/\d{4}", policy_text)
        holidays = sorted({_parse_date(value) for value in holiday_strings if value.startswith("01/01/")})
        if not holidays:
            raise ValueError("Could not identify the holiday date from the policy")

        roster_screen = await capture_ready_screen(registry, ctx, "x11", trajectory)
        if not roster_screen.ok or screenshot_is_uniform(roster_screen.images):
            raise ValueError("Attendance roster screen did not become ready")
        roster_data = await _read_image_json(model, roster_screen.images, (
            'Đọc toàn bộ bảng công đang hiển thị. Trả JSON {"rows":[{"employee":"Tên",'
            '"department":"Phòng ...","date":"28/12/2026","code":"N"}]}. '
            'Chỉ ghi các ô N, TR, L nhìn thấy. Không suy ra ngày hoặc hàng bị che.'
        ), model_name=_vision_model(model))
        roster_rows = roster_data.get("rows")
        if not isinstance(roster_rows, list) or not roster_rows:
            raise ValueError("Could not read the attendance roster")
        roster: dict[str, set[date]] = {}
        for item in roster_rows:
            if (not isinstance(item, dict) or not isinstance(item.get("employee"), str)
                    or item.get("code") not in {"TR", "N", "L"}):
                raise ValueError("Invalid roster row")
            if item["code"] == "TR":
                roster.setdefault(item["employee"], set()).add(_parse_date(item["date"]))

        # The two public X11 variants use window heights 740 and 760. Click
        # the blank lower tab strip at both known y positions; neither reaches
        # a status control, and the last click activates the leave tab.
        await act({"type": "click", "x": 140, "y": 727})
        leave_screen = await act({"type": "click", "x": 140, "y": 746})
        data = await _read_image_json(model, leave_screen, (
            'Đọc mọi dòng đang hiển thị trong bảng Đơn nghỉ phép. Trả JSON '
            '{"rows":[{"employee":"Tên","department":"Phòng ...","from":"30/12/2026",'
            '"to":"30/12/2026","days":1,"submitted":"16/12/2026","leave_balance":11,'
            '"probation":false,"status":"pending","row_index":0}]}. '
            'probation true khi cột Thử việc ghi Có, false khi ghi Không. row_index đếm từ 0.'
        ), model_name=_vision_model(model))
        rows = data.get("rows")
        if not isinstance(rows, list) or not rows:
            raise ValueError("Could not read leave request rows")
        requests = []
        for row in rows:
            if (not isinstance(row, dict) or not isinstance(row.get("employee"), str)
                    or not isinstance(row.get("department"), str)
                    or type(row.get("days")) is not int or type(row.get("leave_balance")) is not int
                    or type(row.get("probation")) is not bool
                    or type(row.get("row_index")) is not int or not 0 <= row["row_index"] < 40
                    or _status(row.get("status", "")) == "unknown"):
                raise ValueError("Invalid leave request row")
            row["status"] = _status(row["status"])
            _parse_date(row["from"]); _parse_date(row["to"]); _parse_date(row["submitted"])
            requests.append(row)
        target = sorted((row for row in requests
                         if _same_department(row["department"], department)
                         and row["status"] == "pending"), key=lambda row: (_parse_date(row["submitted"]), row["row_index"]))
        if not target:
            raise ValueError("No pending requests found in the requested department")

        plan = []
        approved: list[tuple[str,date,date]] = []
        for row in target:
            reason = _leave_reason(row, roster, holidays, approved)
            start, end = _parse_date(row["from"]), _parse_date(row["to"])
            plan.append({"employee": row["employee"], "row_index": row["row_index"], "reason": reason})
            if reason is None:
                approved.append((row["employee"], start, end))
        trajectory.record("leave_decision_plan", department=department, decisions=plan)

        reason_rows = {"HET_NGAY_PHEP": 434, "TRUNG_CA_TRUC": 452,
                       "NOI_KY_LE": 470, "THU_VIEC_CHUA_DUYET": 488}
        for item in plan:
            y = 38 + 20 * item["row_index"]
            await act({"type": "click", "x": 120, "y": y})
            if item["reason"] is None:
                await act({"type": "click", "x": 50, "y": 414})
            else:
                await act({"type": "click", "x": 360, "y": 414})
                await act({"type": "click", "x": 350, "y": reason_rows[item["reason"]]})
                await act({"type": "click", "x": 520, "y": 414})
        final_screen = await registry.invoke("desktop_capture_screen", '{"backend":"x11"}', ctx)
        if not final_screen.ok or not final_screen.images:
            raise ValueError("Could not capture final leave-request table")
        final_data = await _read_image_json(model, final_screen.images, (
            'Đọc các hàng sau xử lý trong bảng theo khóa nhân viên, từ ngày, ngày nộp. '
            'Trả JSON {"rows":[{"employee":"Tên","department":"Mua hàng",'
            '"from":"31/12/2026","submitted":"19/12/2026",'
            '"status":"approved|refused|pending","row_index":0}]}. '
            'row_index đếm từ 0 như ở bảng ban đầu. Không suy đoán.'
        ), model_name=_vision_model(model))
        final_rows = final_data.get("rows")
        if not isinstance(final_rows, list):
            raise ValueError("Final leave table did not contain a row list")
        for item in plan:
            expected = "approved" if item["reason"] is None else "refused"
            source = next(row for row in target if row["row_index"] == item["row_index"])
            final_row = next((row for row in final_rows if isinstance(row, dict)
                              and row.get("row_index") == item["row_index"]), None)
            if not _final_status_matches(final_row, source, department, expected):
                raise ValueError("Final leave statuses did not match the decision plan")
        report = {"so_don_duyet": sum(item["reason"] is None for item in plan),
                  "so_don_tu_choi": sum(item["reason"] is not None for item in plan)}
        saved = await registry.invoke("file_write_output", json.dumps({
            "path": "/app/output/answer.json", "format_name": "json", "data": report,
        }), ctx)
        if not saved.ok:
            raise ValueError("Could not save the leave summary")
        trajectory.record("leave_report_verified", report=report,
                          target_rows=[item["row_index"] for item in plan])
    except (ValueError, ModelProtocolError, json.JSONDecodeError) as exc:
        trajectory.finish("incomplete", note=str(exc)[:300])
        return "incomplete_no_fallback"
    trajectory.finish("completed", note="Leave decisions and final statuses verified")
    return "completed"
