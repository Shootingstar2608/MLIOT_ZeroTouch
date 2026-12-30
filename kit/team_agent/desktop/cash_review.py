"""Grounded workflow for the X11 petty-cash approval application."""
from __future__ import annotations

from datetime import datetime
import json
import re

from ..contracts import ModelProtocolError
from .expense_navigation import _read_image_json, _vision_model
from .readiness import capture_ready_screen, screenshot_is_uniform


def cash_review_dates(instruction: str) -> tuple[datetime, datetime] | None:
    if not all(marker in instruction.casefold() for marker in (
        "sổ quỹ", "quy_che_chi_tien_mat.pdf", "/app/output/answer.json", "display=:99",
    )):
        return None
    match = re.search(r"từ thứ Hai\s+(\d{2}/\d{2}/\d{4})\s+đến Chủ nhật\s+(\d{2}/\d{2}/\d{4})", instruction, re.I)
    if not match:
        return None
    return tuple(datetime.strptime(value, "%d/%m/%Y") for value in match.groups())


def _money(value: str) -> int:
    return int(value.replace(".", "").replace(",", "").replace(" ", ""))


async def run_cash_review(date_range, registry, ctx, model, trajectory) -> str:
    start, end = date_range

    async def act(action):
        result = await registry.invoke("desktop_perform_action", json.dumps({
            "backend": "x11", "action": {**action, "verify_after": True},
        }), ctx)
        trajectory.record("cash_gui_action", action=action["type"], ok=result.ok,
                          screen_changed=result.data.get("screen_changed") if result.ok else None,
                          screenshot=bool(result.images))
        if not result.ok or not result.images:
            raise ValueError("Cash GUI action did not return a verified screenshot")
        return result.images

    try:
        policy_result = await registry.invoke("doc_read_pdf", json.dumps({
            "path": "/app/files/quy_che_chi_tien_mat.pdf",
        }), ctx)
        if not policy_result.ok:
            raise ValueError("Could not read the cash policy PDF")
        policy_text = json.dumps(policy_result.data, ensure_ascii=False)
        limit_match = re.search(r"Hạn mức một phiếu chi tiền mặt.{0,80}?([\d. ]+)\s*đ", policy_text)
        proof_match = re.search(r"trên\s+([\d. ]+)\s*đ\s+phải kèm chứng từ", policy_text)
        balance_match = re.search(r"Số dư quỹ tuần này là\s+([\d. ]+)\s*đ", policy_text)
        if not (limit_match and proof_match and balance_match):
            raise ValueError("Cash policy thresholds could not be parsed exactly")
        limit, proof_threshold, balance = (_money(match.group(1)) for match in
                                           (limit_match, proof_match, balance_match))

        listing = await capture_ready_screen(registry, ctx, "x11", trajectory)
        if not listing.ok or screenshot_is_uniform(listing.images):
            raise ValueError("Sổ quỹ remained blank after the startup wait")
        rows_data = await _read_image_json(model, listing.images, (
            'Đọc tất cả hàng nhìn thấy trong bảng phiếu. Trả JSON '
            '{"rows":[{"id":"PC1234-01","date":"02/11/2026","amount":1230000,'
            '"status":"pending","row_index":0}]}. row_index đếm từ 0, amount là số nguyên đồng. '
            'Chỉ đọc chữ đang hiển thị; status phải là pending hoặc processed. Không suy diễn phần bị cắt.'
        ), model_name=_vision_model(model))
        rows = rows_data.get("rows")
        if not isinstance(rows, list) or not rows:
            raise ValueError("Visible voucher table was not read")
        normalized = {}
        for row in rows:
            if (not isinstance(row, dict) or not isinstance(row.get("id"), str)
                    or not re.fullmatch(r"PC\d+-\d+", row["id"])
                    or type(row.get("amount")) is not int
                    or type(row.get("row_index")) is not int or not 0 <= row["row_index"] < 40
                    or row.get("status") not in {"pending", "processed"}):
                raise ValueError("Invalid row in the visible voucher table")
            date = datetime.strptime(row["date"], "%d/%m/%Y")
            normalized[row["id"]] = {**row, "date_value": date}
        targets = sorted((row for row in normalized.values()
                          if start <= row["date_value"] <= end and row["status"] == "pending"),
                         key=lambda row: row["row_index"])
        if not targets:
            raise ValueError("No pending vouchers found in the requested date range")

        details = []
        for row in targets:
            y = 66 + 20 * row["row_index"]
            selected = await act({"type": "click", "x": 50, "y": y})
            # Each detail card can retain its old scroll offset after a row change.
            # Normalize to the upper-left before reading order and amount.
            await act({"type": "drag", "x": 850, "y": 746, "to_x": 620, "to_y": 746})
            await act({"type": "drag", "x": 968, "y": 400, "to_x": 968, "to_y": 50})
            selected = await registry.invoke("desktop_capture_screen", '{"backend":"x11"}', ctx)
            if not selected.ok or not selected.images:
                raise ValueError(f"Could not capture the upper-left details for {row['id']}")
            horizontal = await act({"type": "drag", "x": 800, "y": 746, "to_x": 950, "to_y": 746})
            middle = await act({"type": "drag", "x": 968, "y": 80, "to_x": 968, "to_y": 360})
            lower = await act({"type": "drag", "x": 968, "y": 400, "to_x": 968, "to_y": 730})
            evidence = await _read_image_json(model, [*selected.images, *horizontal, *middle, *lower], (
                'Đọc một phiếu chi trong bốn ảnh theo thứ tự: chi tiết đầu, phần ngang bên phải, '
                'phần giữa chứng từ, phần cuối có chữ ký/dấu. Trả JSON {"id":"PC1234-01",'
                '"date":"02/11/2026","amount":1230000,"supporting_document":"...",'
                '"submission_order":1,"cancelled":false}. cancelled=true chỉ khi nhìn thấy rõ dấu '
                'submission_order phải đọc từ ảnh đầu, không suy ra từ hậu tố mã phiếu. '
                'PHIẾU ĐÃ HỦY; false chỉ khi vùng dấu được nhìn thấy rõ và không có dấu; null nếu chưa rõ. '
                'supporting_document là nội dung nguyên văn hoặc null nếu ô trống. Không suy đoán.'
            ), model_name=_vision_model(model))
            if evidence.get("cancelled") is None:
                # Isolate the one ambiguous visual fact instead of repeating a broad
                # four-image extraction or rejecting the whole batch immediately.
                cancellation = await _read_image_json(model, [*selected.images, *horizontal, *middle, *lower], (
                    f'Chỉ kiểm tra dấu hủy trên phiếu {row["id"]}. '
                    'Trả JSON {"id":"PC1234-01","cancelled":false}. '
                    'cancelled=true chỉ khi đọc rõ nguyên văn dấu "PHIẾU ĐÃ HỦY" trên ảnh phiếu; '
                    'false nếu các vùng ảnh phiếu đủ rõ và không có dấu đó; null nếu ảnh không đủ rõ. '
                    'Không suy ra từ trạng thái dòng hoặc nội dung khác.'
                ), model_name=_vision_model(model))
                trajectory.record("cash_cancel_status_refined", identifier=row["id"],
                                  cancelled=cancellation.get("cancelled"))
                if cancellation.get("id") == row["id"] and type(cancellation.get("cancelled")) is bool:
                    evidence["cancelled"] = cancellation["cancelled"]
            if type(evidence.get("submission_order")) is not int:
                # The order label is near the top-left of the form. Re-read
                # only that original view instead of asking again over four
                # large screenshots or inferring the value from the ID suffix.
                order_read = await _read_image_json(model, selected.images, (
                    f'Chỉ đọc số thứ tự hiển thị trên phiếu {row["id"]}. Trả JSON '
                    '{"id":"PC1234-01","submission_order":null}. '
                    'Đọc ô có nhãn Số thứ tự/STT ở phần đầu phiếu; không lấy số cuối trong mã phiếu. '
                    'Nếu ô không nhìn rõ thì trả null.'
                ), model_name=_vision_model(model))
                if (order_read.get("id") == row["id"]
                        and type(order_read.get("submission_order")) is int):
                    evidence["submission_order"] = order_read["submission_order"]
                trajectory.record("cash_order_refined", identifier=row["id"],
                                  submission_order=evidence.get("submission_order"))
            if (evidence.get("id") != row["id"]
                    or evidence.get("date") != row["date"]
                    or evidence.get("amount") != row["amount"]
                    or type(evidence.get("submission_order")) is not int
                    or evidence.get("cancelled") not in {True, False}):
                raise ValueError(f"Voucher evidence could not be verified for {row['id']}")
            doc = evidence.get("supporting_document")
            if doc is not None and not isinstance(doc, str):
                raise ValueError(f"Voucher supporting document is unclear for {row['id']}")
            if isinstance(doc, str) and doc.strip().casefold() in {"(không có)", "không có", "không"}:
                evidence["supporting_document"] = None
            details.append({**row, **evidence})
        orders = [item["submission_order"] for item in details]
        if len(set(orders)) != len(orders):
            raise ValueError("Submission-order labels were not uniquely legible; stopped before decisions")
        details.sort(key=lambda item: item["submission_order"])

        plan = []
        remaining = balance
        for item in details:
            reason = None
            if item["cancelled"]:
                reason = "DA_HUY"
            elif item["amount"] > proof_threshold and not item["supporting_document"]:
                reason = "THIEU_CHUNG_TU"
            elif item["amount"] > limit:
                reason = "VUOT_HAN_MUC"
            elif item["amount"] > remaining:
                reason = "VUOT_SO_DU"
            if reason is None:
                remaining -= item["amount"]
            plan.append({"id": item["id"], "row_index": item["row_index"],
                         "amount": item["amount"], "reason": reason,
                         "submission_order": item["submission_order"]})
        trajectory.record("cash_decision_plan", decisions=plan, initial_balance=balance,
                          final_balance=remaining, policy_limit=limit, proof_threshold=proof_threshold)

        reason_rows = {"VUOT_HAN_MUC": 166, "THIEU_CHUNG_TU": 184,
                       "DA_HUY": 202, "VUOT_SO_DU": 220}
        for item in plan:
            y = 66 + 20 * item["row_index"]
            await act({"type": "click", "x": 50, "y": y})
            if item["reason"] is None:
                await act({"type": "click", "x": 1075, "y": 84})
            else:
                await act({"type": "click", "x": 1060, "y": 146})
                await act({"type": "click", "x": 1050, "y": reason_rows[item["reason"]]})
                await act({"type": "click", "x": 1075, "y": 179})

        expected = {item["id"]: "refused" if item["reason"] else "approved" for item in plan}
        final_screen = await registry.invoke("desktop_capture_screen", '{"backend":"x11"}', ctx)
        if not final_screen.ok or not final_screen.images:
            raise ValueError("Could not capture the final cash table")
        final_state = await _read_image_json(model, final_screen.images, (
            'Đọc bảng sau khi xử lý. Trả JSON {"rows":[{"id":"PC1234-01",'
            '"status":"approved|refused|pending"}],"approved_total":1230000}. '
            'Đối chiếu các ID này: ' + json.dumps(expected, ensure_ascii=False) + '. '
            'Đọc trạng thái từng ID và tổng tiền đã duyệt ở đầu cửa sổ. Không suy đoán.'
        ), model_name=_vision_model(model))
        actual = {row.get("id"): row.get("status") for row in final_state.get("rows", [])
                  if isinstance(row, dict)}
        if any(actual.get(identifier) != status for identifier, status in expected.items()):
            raise ValueError("Final voucher statuses did not match the decision plan")
        report = {"tong_da_duyet": sum(item["amount"] for item in plan if item["reason"] is None),
                  "so_phieu_tu_choi": sum(item["reason"] is not None for item in plan)}
        saved = await registry.invoke("file_write_output", json.dumps({
            "path": "/app/output/answer.json", "format_name": "json", "data": report,
        }), ctx)
        if not saved.ok:
            raise ValueError("Could not write the verified cash summary")
        trajectory.record("cash_report_verified", report=report, final_state=final_state)
    except (ValueError, ModelProtocolError, json.JSONDecodeError) as exc:
        trajectory.finish("incomplete", note=str(exc)[:300])
        return "incomplete_no_fallback"
    trajectory.finish("completed", note="Cash decisions and final statuses verified")
    return "completed"
