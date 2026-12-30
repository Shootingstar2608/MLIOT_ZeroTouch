"""Bounded workflow for the classic editable expense table."""
from __future__ import annotations

import json
import re

from ..contracts import ModelProtocolError
from .expense_navigation import _read_image_json, _vision_model


async def run_spreadsheet_expense_review(department, registry, ctx, model, trajectory, initial_images):
    report = {"da_duyet": [], "tu_choi": {}, "tong_tien_duyet": 0}
    list_url = "http://erp.local:8080/erp?m=chi"
    status_map = {"CD": "pending", "DD": "approved", "TC": "refused"}

    async def act(action):
        result = await registry.invoke("desktop_perform_action", json.dumps({
            "backend": "gui_http", "action": {**action, "verify_after": True},
        }, ensure_ascii=False), ctx)
        trajectory.record("expense_sheet_action", action=action["type"], ok=result.ok,
                          screenshot=bool(result.images))
        if not result.ok or not result.images:
            raise ValueError("Spreadsheet voucher action did not return a screenshot")
        return result.images

    async def apply_department_filter():
        for action in ({"type": "click", "x": 140, "y": 264},
                       {"type": "key", "key": "Ctrl+a"},
                       {"type": "type", "text": department}):
            await act(action)
        return await act({"type": "click", "x": 300, "y": 264})

    async def return_to_filtered_list():
        for action in ({"type": "key", "key": "Ctrl+l"},
                       {"type": "type", "text": list_url},
                       {"type": "key", "key": "Return"},
                       {"type": "wait", "wait_sec": 0.5}):
            await act(action)
        return await apply_department_filter()

    async def read_rows(images, *, require_complete=True):
        data = await _read_image_json(model, images, (
            f'Đọc toàn bộ các dòng đang hiện sau khi lọc theo {department}. Trả JSON '
            '{"all_rows_visible":true,"rows":[{"id":"PC-4526",'
            '"department":"Phòng Kế toán","amount":12500000,"status":"CD",'
            '"reason_code":null,"row_index":0}]}. status chỉ CD, DD hoặc TC. '
            'row_index đếm từ 0 ở dòng đầu tiên dưới tiêu đề. all_rows_visible=true chỉ khi '
            'toàn bộ kết quả lọc nằm trong ảnh và trang cuối đã hiện; nếu còn trang hoặc dòng bị '
            'khuất thì false. Mã lý do rỗng thì null. Không đoán.'
        ), model_name=_vision_model(model))
        source = data.get("rows")
        if ((require_complete and data.get("all_rows_visible") is not True)
                or not isinstance(source, list) or not source):
            raise ValueError("Filtered spreadsheet voucher rows are incomplete")
        rows, indices = [], set()
        for row in source:
            if (not isinstance(row, dict) or not isinstance(row.get("id"), str)
                    or not re.fullmatch(r"PC-[0-9]+", row["id"])
                    or not isinstance(row.get("department"), str)
                    or type(row.get("amount")) is not int or row["amount"] < 0
                    or row.get("status") not in status_map
                    or type(row.get("row_index")) is not int or not 0 <= row["row_index"] < 40
                    or row["row_index"] in indices):
                raise ValueError("Invalid filtered spreadsheet voucher row")
            if row["department"].casefold().strip() != department.casefold().strip():
                raise ValueError("Department filter returned an out-of-scope voucher")
            if row.get("reason_code") is not None and not isinstance(row["reason_code"], str):
                raise ValueError("Invalid spreadsheet voucher reason code")
            indices.add(row["row_index"])
            rows.append({**row, "status": status_map[row["status"]]})
        return rows

    try:
        policy_screen = await act({"type": "click", "x": 180, "y": 220})
        policy = await _read_image_json(model, policy_screen, (
            'Đọc quy chế phê duyệt phiếu chi đang mở. Trả JSON '
            '{"limit":20000000,"director_threshold":10000000,'
            '"reason_priority":["THIEU_CHU_KY","THIEU_DUYET_GD","VUOT_HAN_MUC"]}. '
            'Ghi đúng hạn mức, ngưỡng cần chữ ký Giám đốc và thứ tự mã lý do trong PDF. '
            'Chỉ dùng các mã THIEU_CHU_KY, THIEU_DUYET_GD, VUOT_HAN_MUC. Không chép ví dụ.'
        ), model_name=_vision_model(model))
        priorities = policy.get("reason_priority")
        allowed = {"THIEU_CHU_KY", "THIEU_DUYET_GD", "VUOT_HAN_MUC"}
        if (type(policy.get("limit")) is not int or policy["limit"] <= 0
                or type(policy.get("director_threshold")) is not int or policy["director_threshold"] < 0
                or not isinstance(priorities, list) or not priorities
                or any(code not in allowed for code in priorities)
                or len(set(priorities)) != len(priorities)):
            raise ValueError("Expense policy could not be normalized from the visible PDF")
        trajectory.record("expense_sheet_policy_verified", policy=policy)
        await act({"type": "key", "key": "Ctrl+w"})

        rows = await read_rows(await apply_department_filter())
        targets = sorted((row for row in rows if row["status"] == "pending"),
                         key=lambda row: row["row_index"])
        if not targets:
            raise ValueError("No pending in-scope spreadsheet vouchers found")

        plan = []
        for row in targets:
            detail = await act({"type": "click", "x": 55, "y": 381 + 32 * row["row_index"]})
            evidence = await _read_image_json(model, detail, (
                f'Đọc ảnh chứng từ phiếu {row["id"]}. Trả JSON '
                '{"id":"PC-4526","department":"Phòng Kế toán","amount":12500000,'
                '"manager_signed":true,"director_signed":false,"director_stamped":false}. '
                'Đọc chữ ký ở đúng ô Trưởng bộ phận, chữ ký và con dấu ở ô Giám đốc. '
                'true/false chỉ khi vùng tương ứng rõ; null nếu chưa rõ. Không suy đoán.'
            ), model_name=_vision_model(model))
            if (evidence.get("id") != row["id"] or evidence.get("department") != department
                    or evidence.get("amount") != row["amount"]
                    or type(evidence.get("manager_signed")) is not bool):
                raise ValueError(f"Required voucher evidence could not be verified for {row['id']}")
            if row["amount"] > policy["director_threshold"] and (
                    type(evidence.get("director_signed")) is not bool
                    or type(evidence.get("director_stamped")) is not bool):
                raise ValueError(f"Director signature or stamp is unclear for {row['id']}")
            checks = {
                "THIEU_CHU_KY": not evidence["manager_signed"],
                "THIEU_DUYET_GD": row["amount"] > policy["director_threshold"] and
                                  (not evidence["director_signed"] or not evidence["director_stamped"]),
                "VUOT_HAN_MUC": row["amount"] > policy["limit"],
            }
            reason = next((code for code in priorities if checks[code]), None)
            plan.append({**row, "reason": reason})
            if row is not targets[-1]:
                await return_to_filtered_list()

        # Commit only after the complete filtered list and all target evidence are known.
        rows = await read_rows(await return_to_filtered_list(), require_complete=False)
        current = {row["id"]: row for row in rows}
        if any(current.get(row["id"], {}).get("status") != "pending" for row in plan):
            raise ValueError("A pending voucher changed before spreadsheet commit")
        for row in plan:
            y = 381 + 32 * row["row_index"]
            await act({"type": "click", "x": 982, "y": y})
            await act({"type": "key", "key": "Down"})
            if row["reason"] is not None:
                await act({"type": "key", "key": "Down"})
            await act({"type": "key", "key": "Return"})
            if row["reason"] is not None:
                await act({"type": "click", "x": 1105, "y": y})
                await act({"type": "key", "key": "Ctrl+a"})
                await act({"type": "type", "text": row["reason"]})
        saved = await act({"type": "click", "x": 65, "y": 311})
        verified = await read_rows(saved, require_complete=False)
        final = {row["id"]: row for row in verified}
        for row in plan:
            expected_status = "approved" if row["reason"] is None else "refused"
            actual = final.get(row["id"])
            if not actual or actual["status"] != expected_status:
                raise ValueError(f"Saved state for {row['id']} did not match the plan")
            if row["reason"] is not None and actual.get("reason_code") != row["reason"]:
                raise ValueError(f"Saved rejection code for {row['id']} did not match the plan")
        report = {"da_duyet": [row["id"] for row in plan if row["reason"] is None],
                  "tu_choi": {row["id"]: row["reason"] for row in plan if row["reason"] is not None},
                  "tong_tien_duyet": sum(row["amount"] for row in plan if row["reason"] is None)}
        written = await registry.invoke("file_write_output", json.dumps({
            "path": "/app/output/answer.json", "format_name": "json", "data": report,
        }), ctx)
        if not written.ok:
            raise ValueError("Verified spreadsheet report could not be saved")
        trajectory.record("expense_sheet_report_verified", report=report, final_rows=verified)
    except (ValueError, ModelProtocolError, json.JSONDecodeError) as exc:
        trajectory.finish("incomplete", note=str(exc)[:300])
        return "incomplete_no_fallback"
    trajectory.finish("completed", note="Spreadsheet voucher decisions and final statuses verified")
    return "completed"
