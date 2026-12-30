"""Pure decision functions for Task E's G4, G5 and G6 GUI workflows.

These functions consume facts transcribed from visible UI screens. They never
read task databases or hidden application files.
"""
from __future__ import annotations

from datetime import date, datetime
from decimal import Decimal, ROUND_CEILING
import json
import re

from .expense_navigation import _read_image_json, _vision_model
from .readiness import capture_ready_screen


def _money(value, label: str) -> int:
    if type(value) is int and value >= 0:
        return value
    if isinstance(value, str) and re.fullmatch(r"[0-9][0-9., ]*", value.strip()):
        digits = re.sub(r"[., ]", "", value)
        return int(digits)
    raise ValueError(f"Invalid {label}")


def _package_count(value) -> int:
    if type(value) is int and value > 0:
        return value
    if isinstance(value, str):
        match = re.fullmatch(r"\s*(\d+)\s*(?:(?:chiếc\s*/\s*kiện)|kiện|gói|thùng)?\s*", value, re.I)
        if match:
            return int(match.group(1))
    raise ValueError("Invalid package quantity")


def _integer_fact(value, label: str) -> int:
    if type(value) is int:
        return value
    if isinstance(value, str):
        match = re.fullmatch(r"\s*(\d+)\s*(?:ngày(?:\s*giao\s*hàng)?)?\s*", value, re.I)
        if match:
            return int(match.group(1))
    raise ValueError(f"Invalid {label}")


def _day(value: str) -> date:
    if not isinstance(value, str):
        raise ValueError("Date is missing")
    for fmt in ("%d-%m-%Y", "%d/%m/%Y", "%Y-%m-%d", "%d.%m.%Y"):
        try:
            return datetime.strptime(value, fmt).date()
        except ValueError:
            pass
    raise ValueError("Unrecognized date")


def _datetime(value: str) -> datetime:
    if not isinstance(value, str):
        raise ValueError("Order date is missing")
    for fmt in ("%d-%m-%Y %H:%M", "%d/%m/%Y %H:%M", "%Y-%m-%d %H:%M", "%Y-%m-%dT%H:%M:%S"):
        try:
            return datetime.strptime(value, fmt)
        except ValueError:
            pass
    raise ValueError("Unrecognized order datetime")


def credit_review_plan(orders: list[dict], customers: dict[str, dict], as_of: str,
                       *, overdue_days: int = 15) -> list[dict]:
    """Plan credit decisions in order, accounting only for earlier approvals."""
    assessed = _day(as_of)
    if type(overdue_days) is not int or overdue_days < 0:
        raise ValueError("Invalid overdue threshold")
    if not isinstance(orders, list) or not orders or not isinstance(customers, dict):
        raise ValueError("Credit evidence is incomplete")
    normalized = []
    seen = set()
    for row in orders:
        ident, customer_id = row.get("id"), row.get("customer_id")
        if not isinstance(ident, str) or ident in seen or customer_id not in customers:
            raise ValueError("Invalid or duplicate pending order")
        if row.get("status") != "pending":
            raise ValueError("Refusing to plan a non-pending order")
        amount = _money(row.get("amount"), "order amount")
        placed = _datetime(row.get("placed_at"))
        seen.add(ident)
        normalized.append({**row, "amount_value": amount, "placed_value": placed})
    normalized.sort(key=lambda row: (row["placed_value"], row["id"]))

    balances: dict[str, int] = {}
    overdue: dict[str, bool] = {}
    limits: dict[str, int] = {}
    for customer_id, data in customers.items():
        limit = _money(data.get("limit"), "credit limit")
        invoices = data.get("invoices")
        payments = data.get("payments")
        if not isinstance(invoices, list) or not isinstance(payments, list):
            raise ValueError("Invoice or payment evidence is incomplete")
        remaining = {}
        due_dates = {}
        for invoice in invoices:
            ident = invoice.get("id")
            if not isinstance(ident, str) or ident in remaining:
                raise ValueError("Invalid or duplicate invoice evidence")
            amount = _money(invoice.get("amount"), "invoice amount")
            remaining[ident] = amount
            due_dates[ident] = _day(invoice.get("due_date"))
        for payment in payments:
            if payment.get("status") not in {"received", "đã ghi nhận", "da ghi nhan"}:
                raise ValueError("Payment status was not verified")
            invoice_id = payment.get("invoice_id")
            amount = _money(payment.get("amount"), "payment amount")
            if invoice_id not in remaining or amount > remaining[invoice_id]:
                raise ValueError("Payment allocation does not match a visible invoice")
            remaining[invoice_id] -= amount
        balances[customer_id] = sum(remaining.values())
        overdue[customer_id] = any(
            amount > 0 and (assessed - due_dates[invoice_id]).days > overdue_days
            for invoice_id, amount in remaining.items()
        )
        limits[customer_id] = limit

    approved_exposure = {customer_id: 0 for customer_id in customers}
    plan = []
    for row in normalized:
        customer_id = row["customer_id"]
        reason = None
        if overdue[customer_id]:
            reason = "NO_QUA_HAN"
        elif balances[customer_id] + approved_exposure[customer_id] + row["amount_value"] > limits[customer_id]:
            reason = "VUOT_HAN_MUC"
        else:
            approved_exposure[customer_id] += row["amount_value"]
        plan.append({"id": row["id"], "customer_id": customer_id,
                     "amount": row["amount_value"], "decision": "reject" if reason else "approve",
                     "reason_code": reason})
    return plan


def supplier_quote_total(quote: dict, warehouse_quantities: dict[str, int]) -> int:
    """Calculate whole-package goods and delivery costs independently per warehouse."""
    package_qty = _package_count(quote.get("package_qty"))
    package_price = _money(quote.get("package_price"), "package price")
    discount_from = quote.get("discount_from_packages")
    discount_pct = quote.get("discount_percent", 0)
    shipping_fee = _money(quote.get("shipping_fee_per_warehouse"), "shipping fee")
    free_threshold = quote.get("free_shipping_threshold")
    if ((discount_from is not None and (type(discount_from) is not int or discount_from <= 0))
            or type(discount_pct) not in (int, float) or not 0 <= discount_pct <= 100
            or (free_threshold is not None and (type(free_threshold) is not int or free_threshold < 0))
            or not isinstance(warehouse_quantities, dict) or not warehouse_quantities):
        raise ValueError("Invalid package, discount, shipping or warehouse data")
    total = 0
    for quantity in warehouse_quantities.values():
        if type(quantity) is not int or quantity < 0:
            raise ValueError("Invalid warehouse quantity")
        packs = (quantity + package_qty - 1) // package_qty
        gross = packs * package_price
        if discount_from is not None and packs >= discount_from:
            gross = int((Decimal(gross) * (Decimal(100) - Decimal(str(discount_pct))
                          ) / Decimal(100)).quantize(Decimal("1"), rounding=ROUND_CEILING))
        shipping = 0 if free_threshold is not None and gross >= free_threshold else shipping_fee
        total += gross + shipping
    return total


def supplier_decision(quotes: list[dict], warehouse_quantities: dict[str, int], as_of: str,
                      max_delivery_days: int, rejection_priority: list[str]) -> dict:
    """Choose the cheapest valid quote and preserve policy-defined reject priority."""
    assessed = _day(as_of)
    allowed = {"HET_HIEU_LUC", "THIEU_DAU_CHU_KY", "QUA_HAN_GIAO"}
    if (type(max_delivery_days) is not int or max_delivery_days < 0
            or not isinstance(rejection_priority, list) or set(rejection_priority) != allowed
            or len(rejection_priority) != len(allowed)):
        raise ValueError("Supplier policy was not fully verified")
    valid = []
    rejected = {}
    seen = set()
    for quote in quotes:
        supplier = quote.get("supplier")
        if not isinstance(supplier, str) or supplier in seen:
            raise ValueError("Invalid or duplicate supplier quote")
        seen.add(supplier)
        checks = {
            "HET_HIEU_LUC": _day(quote.get("valid_until")) < assessed,
            "THIEU_DAU_CHU_KY": not (quote.get("signed") is True and quote.get("stamped") is True),
            "QUA_HAN_GIAO": type(quote.get("delivery_days")) is not int
                            or quote["delivery_days"] > max_delivery_days,
        }
        reason = next((code for code in rejection_priority if checks[code]), None)
        if reason:
            rejected[supplier] = reason
        else:
            valid.append((supplier, supplier_quote_total(quote, warehouse_quantities)))
    if not valid:
        raise ValueError("No supplier quote satisfies the visible policy")
    supplier, total = min(valid, key=lambda item: (item[1], item[0]))
    return {"de_xuat": supplier, "tong_gia_tri": total, "bi_loai": rejected}


def customer_document_decision(current_mst: str, certificate_mst: str | None,
                               red_seal: bool | None, new_address: str | None) -> dict:
    """Apply the task's visible seal-first rule to one latest customer request."""
    if not isinstance(current_mst, str) or not current_mst.strip():
        raise ValueError("Current customer tax ID is missing")
    if type(red_seal) is not bool:
        raise ValueError("Certificate seal could not be verified")
    if not red_seal:
        return {"ket_qua": "TU_CHOI", "reason_code": "THIEU_DAU", "dia_chi_moi": None}
    if not isinstance(certificate_mst, str) or not certificate_mst.strip():
        raise ValueError("Certificate tax ID could not be verified")
    if re.sub(r"\D", "", current_mst) != re.sub(r"\D", "", certificate_mst):
        return {"ket_qua": "TU_CHOI", "reason_code": "SAI_MST", "dia_chi_moi": None}
    if not isinstance(new_address, str) or not new_address.strip():
        raise ValueError("Accepted certificate address is missing")
    return {"ket_qua": "CHAP_NHAN", "reason_code": None, "dia_chi_moi": new_address.strip()}


def supplier_task(instruction: str) -> bool:
    text = instruction.casefold()
    return all(marker in text for marker in ("nhà cung cấp hợp lệ", "báo giá", "bi_loai", "gui.local:8000"))


async def run_supplier_selection(registry, ctx, model, trajectory) -> str:
    """Read visible procurement mail and quotes, calculate, submit one verified reply."""
    actions = 0

    async def act(value):
        nonlocal actions
        actions += 1
        if actions > 64:
            raise ValueError("Supplier GUI action budget reached")
        result = await registry.invoke("desktop_perform_action", json.dumps({
            "backend": "gui_http", "action": {**value, "verify_after": True},
        }, ensure_ascii=False), ctx)
        trajectory.record("e_supplier_action", action=value, ok=result.ok,
                          screen_changed=result.data.get("screen_changed") if result.ok else None,
                          screenshot=bool(result.images))
        if not result.ok or not result.images:
            raise ValueError("Supplier mail action did not return a screenshot")
        return result.images

    async def read(images, prompt):
        return await _read_image_json(model, images, prompt, model_name=_vision_model(model))

    async def open_mail(row: dict):
        return await act({"type": "click", "x": 440, "y": row["row_y"]})

    async def back_to_mail_list():
        await act({"type": "key", "key": "Alt+Left"})
        await act({"type": "click", "x": 40, "y": 203})
        return await act({"type": "scroll", "x": 1200, "y": 650, "delta": 20})

    last_mail_rows_complete = False

    async def read_mail_rows(images):
        nonlocal last_mail_rows_complete
        data = await read(images, (
            'Đọc các hàng thư đang nhìn thấy trong hộp thư hiện tại. Trả JSON '
            '{"layout":"modern|classic","all_rows_visible":true,'
            '"rows":[{"id":"M-501","row_y":null,"subject":"...","sender":"..."}]}. '
            'layout=classic nếu có sidebar xanh đậm bên trái và bảng thư dạng cột; modern nếu trang '
            'Hộp thư sáng có nút + Soạn thư ở góc trên phải. '
            'row_y là tâm hàng trên screenshot 1280x720. Chỉ ghi hàng đang nhìn thấy đầy đủ, '
            'không dự đoán hàng nằm ngoài màn hình. all_rows_visible=true chỉ khi tổng số thư '
            'và mọi hàng đều hiện trên trang này; false nếu có cuộn hoặc trang khác.'
        ))
        last_mail_rows_complete = data.get("all_rows_visible") is True
        raw = data.get("rows")
        if not isinstance(raw, list) or not raw:
            raise ValueError("Supplier mailbox rows were not verified")
        found = {}
        classic_row_centers = (307, 362, 416, 472, 528)
        for index, row in enumerate(raw):
            if (not isinstance(row, dict) or not isinstance(row.get("id"), str)
                    or not re.fullmatch(r"M-[0-9]+", row["id"])):
                continue
            if data.get("layout") == "classic":
                if index >= len(classic_row_centers):
                    continue
                # On the legacy page, vision row coordinates drift down the
                # table. Rows are fixed-height and start at y=307 after Ctrl+Home.
                row = {**row, "row_y": classic_row_centers[index]}
            # Vision occasionally reports a partially clipped row below the
            # viewport. Ignore it here and discover it after scrolling instead
            # of rejecting the otherwise readable mailbox.
            if type(row.get("row_y")) is not int or not 70 <= row["row_y"] <= 700:
                continue
            if row["id"] in found:
                raise ValueError("Duplicate visible supplier mail row")
            found[row["id"]] = row
        if not found:
            raise ValueError("No complete supplier mail rows were visible")
        return found

    try:
        images = await capture_ready_screen(registry, ctx, "gui_http", trajectory)
        if not images.ok or not images.images:
            raise ValueError("Supplier inbox could not be captured")
        # The public app opens at its landing page on some task seeds and at
        # the mail table on others. This visible navigation item is safe in both.
        images = await act({"type": "click", "x": 40, "y": 203})
        images = await act({"type": "key", "key": "Ctrl+Home"})
        normalized = await read_mail_rows(images)
        initial_rows_complete = last_mail_rows_complete
        request_candidates = [r for r in normalized.values()
                              if "yêu cầu" in str(r.get("subject", "")).casefold()
                              and "báo giá" in str(r.get("subject", "")).casefold()]
        if len(request_candidates) != 1:
            raise ValueError("Could not identify exactly one quote request mail")
        request_row = request_candidates[0]
        request_images = await open_mail(request_row)
        request = await read(request_images, (
            'Đọc nội dung thư yêu cầu mua sắm đang hiển thị. Trả JSON '
            '{"id":null,"sender_email":null,"request_date":null,'
            '"max_delivery_days":null,"warehouse_quantities":{}}. '
            'Chép mã thư, email người gửi, ngày xét, số ngày giao tối đa và số lượng từng kho '
            'đúng từ thư. Không lấy số minh họa hay suy đoán.'
        ))
        if (type(request.get("max_delivery_days")) is not int
                or not isinstance(request.get("warehouse_quantities"), dict)
                or not request.get("warehouse_quantities")):
            focused = await read(request_images, (
                'Chỉ đọc câu nêu thời hạn giao tối đa và câu nêu số lượng cho từng kho. '
                'Trả JSON {"max_delivery_days":null,"warehouse_quantities":{}} bằng đúng '
                'các con số nhìn thấy trong thư. Không dùng ví dụ và không suy đoán.'
            ))
            request.update({key: value for key, value in focused.items() if value is not None})
        if (request.get("id") != request_row["id"]
                or not isinstance(request.get("sender_email"), str)
                or not isinstance(request.get("request_date"), str)
                or type(request.get("max_delivery_days")) is not int
                or not isinstance(request.get("warehouse_quantities"), dict)
                or not request.get("warehouse_quantities")):
            raise ValueError("Request mail facts are incomplete")
        link = await read(request_images, (
            'Trong ảnh thư, tìm dòng metadata có nhãn "Tệp kèm". Trả JSON '
            '{"attachment_name":null,"x":null,"y":null}. '
            'x,y là tâm chính giữa chữ liên kết tên tệp trong dòng Tệp kèm, theo ảnh 1280x720. '
            'Bỏ qua các liên kết hoặc nút khác; nếu dòng Tệp kèm không thấy rõ thì trả null.'
        ))
        policy_link = link
        if (not isinstance(policy_link, dict) or type(policy_link.get("x")) is not int
                or type(policy_link.get("y")) is not int
                or not (0 <= policy_link["x"] < 1280 and 0 <= policy_link["y"] < 720)):
            raise ValueError("Visible procurement policy link was not located")
        policy_prompt = (
            'Đọc trang hiện tại. Trả JSON {"page":null,"review_date":null,'
            '"max_delivery_days":null,"rejection_priority":[],"whole_packages_per_warehouse":null,'
            '"discount_applies_per_warehouse":null,"shipping_once_per_warehouse":null,'
            '"vat_included":null}. page="policy_pdf" chỉ khi tiêu đề PDF quy chế mua sắm hiện rõ; '
            'page="mail_thread" nếu vẫn đang xem thư. Chỉ chép điều khoản nhìn rõ trong PDF.'
        )
        policy_images = await act({"type": "click", "x": policy_link["x"], "y": policy_link["y"]})
        policy = await read(policy_images, policy_prompt)
        def policy_opened(data):
            return data.get("page") == "policy_pdf" or (
                isinstance(data.get("review_date"), str)
                and isinstance(data.get("rejection_priority"), list)
                and len(data["rejection_priority"]) == 3
                and all(type(data.get(key)) is bool for key in (
                    "whole_packages_per_warehouse", "discount_applies_per_warehouse",
                    "shipping_once_per_warehouse", "vat_included")))
        if not policy_opened(policy):
            # Coordinate models can be vertically offset. If the first click
            # leaves the email open, try nearby points on the same attachment
            # row and verify the PDF title before reading policy data.
            candidates = [(policy_link["x"], policy_link["y"] - 40),
                          (policy_link["x"] + 100, policy_link["y"]),
                          (policy_link["x"], policy_link["y"] - 140),
                          (policy_link["x"] + 100, policy_link["y"] - 140),
                          (policy_link["x"], policy_link["y"] - 160),
                          (policy_link["x"] + 100, policy_link["y"] - 160),
                          (policy_link["x"] - 100, policy_link["y"]),
                          (policy_link["x"], policy_link["y"] + 160),
                          (policy_link["x"] + 100, policy_link["y"] + 160)]
            for candidate_x, candidate_y in candidates:
                if not (0 <= candidate_x < 1280 and 0 <= candidate_y < 720):
                    continue
                policy_images = await act({"type": "click", "x": candidate_x, "y": candidate_y})
                retry_policy = await read(policy_images, policy_prompt)
                if policy_opened(retry_policy):
                    policy = retry_policy
                    break
            if not policy_opened(policy):
                raise ValueError("Procurement policy PDF did not open from the visible attachment")
        policy_lower_images = await act({"type": "key", "key": "Ctrl+End"})
        terms = await read(policy_lower_images, (
            'Chỉ đọc Điều 4 của quy chế mua sắm đang hiển thị. Trả JSON '
            '{"rejection_priority":[],"whole_packages_per_warehouse":null,'
            '"discount_applies_per_warehouse":null,"shipping_once_per_warehouse":null,'
            '"vat_included":null}. '
            'rejection_priority là thứ tự ba mã lý do xuất hiện trong Điều 1, Điều 2, Điều 3. '
            'Các boolean chỉ true khi Điều 4 nói rõ từng quy tắc. Trả đủ năm trường hoặc null. '
            'Nếu Điều 4 không hiện rõ trong ảnh này, trả null; không lấy số lượng kho từ thư.'
        ))
        policy.update({key: value for key, value in terms.items() if value is not None})
        policy_incomplete = (
            not isinstance(policy.get("review_date"), str)
            or not isinstance(policy.get("rejection_priority"), list)
            or len(policy.get("rejection_priority", [])) != 3
            or any(policy.get(key) is not True for key in (
                "whole_packages_per_warehouse", "discount_applies_per_warehouse",
                "shipping_once_per_warehouse", "vat_included")))
        if policy_incomplete:
            # PDF viewers sometimes report the prior page immediately after
            # opening an attachment. Re-read its top and lower section after
            # explicit navigation and a short render wait, only when needed.
            policy_top_images = await act({"type": "key", "key": "Ctrl+Home"})
            policy_top_images = await act({"type": "wait", "wait_sec": 0.5})
            retry_policy = await read(policy_top_images, (
                'Đọc phần đầu của PDF quy chế mua sắm đang hiển thị. Trả JSON '
                '{"review_date":null,"max_delivery_days":null,"rejection_priority":[]}. '
                'Chỉ chép ngày xét, số ngày giao tối đa và thứ tự mã lý do nhìn rõ trong PDF.'
            ))
            policy.update({key: value for key, value in retry_policy.items()
                           if value is not None and value != []})
            policy_bottom_images = await act({"type": "key", "key": "Ctrl+End"})
            policy_bottom_images = await act({"type": "wait", "wait_sec": 0.5})
            retry_terms = await read(policy_bottom_images, (
                'Đọc Điều 4 của PDF quy chế mua sắm đang hiển thị. Trả JSON '
                '{"rejection_priority":[],"whole_packages_per_warehouse":null,'
                '"discount_applies_per_warehouse":null,"shipping_once_per_warehouse":null,'
                '"vat_included":null}. Chỉ ghi điều khoản nhìn rõ.'
            ))
            policy.update({key: value for key, value in retry_terms.items()
                           if value is not None and value != []})
        try:
            date_mismatch = _day(policy.get("review_date")) != _day(request.get("request_date"))
            policy["max_delivery_days"] = _integer_fact(policy.get("max_delivery_days"), "policy delivery limit")
            request["max_delivery_days"] = _integer_fact(request.get("max_delivery_days"), "request delivery limit")
        except ValueError:
            date_mismatch = True
        if date_mismatch or policy.get("max_delivery_days") != request.get("max_delivery_days"):
            focused_request = await read(request_images, (
                'Đọc lại đúng hai giá trị trong thư đang mở: ngày xét báo giá và số ngày giao tối đa. '
                'Trả JSON {"request_date":null,"max_delivery_days":null}; chép theo ảnh, '
                'không dựa vào dữ liệu mẫu hoặc trang PDF.'
            ))
            request.update({key: value for key, value in focused_request.items() if value is not None})
        try:
            policy["max_delivery_days"] = _integer_fact(policy.get("max_delivery_days"), "policy delivery limit")
            request["max_delivery_days"] = _integer_fact(request.get("max_delivery_days"), "request delivery limit")
            dates_match = _day(policy.get("review_date")) == _day(request.get("request_date"))
        except ValueError:
            dates_match = False
        if (not dates_match
                or policy.get("max_delivery_days") != request.get("max_delivery_days")
                or policy.get("whole_packages_per_warehouse") is not True
                or policy.get("discount_applies_per_warehouse") is not True
                or policy.get("shipping_once_per_warehouse") is not True
                or policy.get("vat_included") is not True):
            raise ValueError("Visible policy and request disagree or policy is incomplete")
        priority = policy.get("rejection_priority")
        if not isinstance(priority, list) or set(priority) != {"HET_HIEU_LUC", "THIEU_DAU_CHU_KY", "QUA_HAN_GIAO"}:
            raise ValueError("Supplier rejection priority is unclear")
        await act({"type": "key", "key": "Ctrl+w"})
        current_list_images = await back_to_mail_list()
        # Read the lower portion once so rows clipped at the bottom of the
        # initial viewport are included without trusting guessed coordinates.
        all_rows = dict(normalized)
        if not initial_rows_complete:
            lower_images = await act({"type": "scroll", "x": 1000, "y": 650, "delta": -6})
            all_rows.update(await read_mail_rows(lower_images))
        current_list_images = await act({"type": "scroll", "x": 1000, "y": 650, "delta": 20})
        quote_ids = [ident for ident in all_rows if ident != request_row["id"]]
        quotes = []
        for mail_id in quote_ids:
            row = normalized.get(mail_id)
            if row is None:
                for _ in range(4):
                    current_rows = await read_mail_rows(current_list_images)
                    row = current_rows.get(mail_id)
                    if row is not None:
                        break
                    current_list_images = await act({"type": "scroll", "x": 1000, "y": 650, "delta": -5})
            if row is None:
                raise ValueError(f"Supplier mail {mail_id} could not be brought into view")
            quote_top = await open_mail(row)
            quote = await read(quote_top, (
                'Đọc thư báo giá và bảng ảnh đính kèm đang hiển thị. Trả JSON '
                '{"mail_id":"M-505","supplier":"NCC-D","package_qty":8,'
                '"package_price":12160000,"discount_from_packages":3,'
                '"discount_percent":10,"shipping_fee_per_warehouse":900000,'
                '"free_shipping_threshold":24000000,"delivery_days":9,'
                '"valid_until":"25/05/2026","signed":true,"stamped":true}. '
                'package_qty và discount_from_packages chỉ ghi số kiện dạng số nguyên, bỏ đơn vị; '
                'số tiền là số nguyên đồng. '
                'supplier phải là mã NCC-... in trong tiêu đề bảng, không trả tên công ty. '
                'signed=true nếu nhìn rõ chữ ký hoặc dấu xác nhận có chữ ĐÃ KÝ; stamped=true nếu nhìn '
                'rõ dấu đỏ. False chỉ khi vùng tương ứng thấy rõ nhưng không có; null nếu bị khuất. '
                'Không lấy dữ liệu từ tên file.'
            ))
            if quote.get("mail_id") != row["id"] or not isinstance(quote.get("supplier"), str):
                raise ValueError("Supplier quote identity did not match the selected mail")
            if quote.get("delivery_days") is not None:
                quote["delivery_days"] = _integer_fact(quote["delivery_days"], "delivery days")
            missing_top = [key for key in (
                "package_qty", "package_price", "discount_from_packages", "discount_percent",
                "shipping_fee_per_warehouse", "free_shipping_threshold", "valid_until")
                if quote.get(key) is None]
            if missing_top:
                schema = {key: None for key in missing_top}
                labels = {
                    "package_qty": 'ô dưới tiêu đề "Quy cách" (chỉ lấy số đứng trước chiếc/kiện)',
                    "package_price": 'ô dưới "Giá đã VAT" (số nguyên đồng cho một kiện)',
                    "discount_from_packages": 'ngưỡng "Giảm theo kho" tính bằng số kiện',
                    "discount_percent": 'phần trăm giảm trong cột "Giảm theo kho"',
                    "shipping_fee_per_warehouse": 'phí trong cột "Phí giao" tính bằng đồng mỗi kho',
                    "free_shipping_threshold": 'ngưỡng trong cột "Miễn phí giao" tính bằng đồng mỗi kho',
                    "valid_until": 'ngày hết hiệu lực ở dòng dưới bảng',
                }
                focus = "; ".join(f'{key}: {labels[key]}' for key in missing_top)
                focused_quote = await read(quote_top, (
                    'Chỉ phóng sự chú ý vào bảng báo giá đang mở và đọc đúng các ô sau: '
                    + focus + '. Trả JSON ' + json.dumps(schema, ensure_ascii=False) + '. '
                    'Các giá trị tiền và số lượng phải là số nguyên không kèm đơn vị; ngày giữ nguyên '
                    'như hiển thị. Không suy luận từ email khác.'
                ))
                for key in missing_top:
                    value = focused_quote.get(key)
                    if value is None:
                        continue
                    try:
                        if key == "package_qty":
                            value = _package_count(value)
                        elif key in {"package_price", "shipping_fee_per_warehouse", "free_shipping_threshold"}:
                            value = _money(value, key)
                        elif key in {"discount_from_packages", "discount_percent"}:
                            value = _integer_fact(value, key)
                    except ValueError:
                        continue
                    quote[key] = value
            if (quote.get("delivery_days") is None or quote.get("valid_until") is None
                    or quote.get("package_qty") is None
                    or quote.get("signed") is not True or quote.get("stamped") is not True):
                # Delivery terms and signature marks can be below the first
                # viewport. Read the lower region before applying policy.
                marks_images = await act({"type": "scroll", "x": 1000, "y": 650, "delta": -6})
                marks = await read(marks_images, (
                    'Đọc phần dưới của bảng báo giá đang hiển thị. Trả JSON '
                    '{"package_qty":null,"valid_until":null,"delivery_days":null,'
                    '"signed":null,"stamped":null,"visible_mark_text":null}. '
                    'Đọc số kiện, ngày hiệu lực và số ngày giao nếu thấy rõ. signed=true chỉ khi '
                    'thấy chữ ký hoặc cụm ĐÃ KÝ; false chỉ khi vùng xác nhận hiện rõ mà không có; '
                    'nếu bị khuất thì null. stamped=true chỉ khi thấy dấu đỏ; false chỉ khi vùng đó '
                    'hiện rõ mà không có; nếu bị khuất thì null. Không suy đoán.'
                ))
                for key in ("package_qty", "delivery_days"):
                    if marks.get(key) is not None:
                        try:
                            quote[key] = _package_count(marks[key]) if key == "package_qty" else _integer_fact(marks[key], key)
                        except ValueError:
                            pass
                if isinstance(marks.get("valid_until"), str):
                    quote["valid_until"] = marks["valid_until"]
                if isinstance(marks.get("visible_mark_text"), str) and "đã ký" in marks["visible_mark_text"].casefold():
                    marks["signed"] = True
                if (quote.get("delivery_days") is None
                        or type(marks.get("signed")) is not bool
                        or type(marks.get("stamped")) is not bool):
                    marks_images = await act({"type": "scroll", "x": 1000, "y": 650, "delta": -6})
                    more_marks = await read(marks_images, (
                        'Chỉ kiểm tra vùng thấp hơn của ảnh báo giá đang hiển thị. Trả JSON '
                        '{"delivery_days":null,"signed":null,"stamped":null,"visible_mark_text":null}. '
                        'Đọc số ngày giao hàng nếu dòng đó hiện rõ. Xác định chữ ký/ghi chú ĐÃ KÝ '
                        'và dấu đỏ chỉ khi nhìn thấy trực tiếp; nếu vùng chưa hiện thì trả null.'
                    ))
                    for key in ("package_qty", "delivery_days"):
                        if more_marks.get(key) is not None:
                            try:
                                quote[key] = _package_count(more_marks[key]) if key == "package_qty" else _integer_fact(more_marks[key], key)
                            except ValueError:
                                pass
                    if isinstance(more_marks.get("valid_until"), str):
                        quote["valid_until"] = more_marks["valid_until"]
                    marks.update({key: value for key, value in more_marks.items() if value is not None})
                mark_text = marks.get("visible_mark_text")
                if isinstance(mark_text, str) and "đã ký" in mark_text.casefold():
                    quote["signed"] = True
                elif type(marks.get("signed")) is bool:
                    quote["signed"] = marks["signed"]
                if type(marks.get("stamped")) is bool:
                    quote["stamped"] = marks["stamped"]
            if type(quote.get("signed")) is not bool or type(quote.get("stamped")) is not bool:
                raise ValueError(f"Signature or stamp is unclear for {quote['supplier']}")
            quotes.append(quote)
            current_list_images = await back_to_mail_list()
        decision = supplier_decision(quotes, request["warehouse_quantities"],
                                     request["request_date"], request["max_delivery_days"], priority)
        excluded = ", ".join(decision["bi_loai"]) if decision["bi_loai"] else "Không"
        body = (f"Nhà cung cấp đề xuất: {decision['de_xuat']}\n"
                f"Tổng giá trị: {decision['tong_gia_tri']} đồng\n"
                f"Báo giá bị loại: {excluded}")
        # Return explicitly to the inbox. The legacy layout has an inline
        # compose form near the bottom; the modern layout has a top button.
        await act({"type": "click", "x": 40, "y": 203})
        compose_images = await act({"type": "key", "key": "Ctrl+Home"})
        compose_state = await read(compose_images, (
            'Nhận diện cách mở form soạn thư trên trang hộp thư hiện tại. Trả JSON '
            '{"layout":"classic|modern","compose_button_visible":false,"x":null,"y":null,'
            '"compose_form_visible":false}. modern có nút "+ Soạn thư" ở đầu trang; classic '
            'có tiêu đề/form Soạn thư nằm dưới bảng thư. Chỉ ghi các thành phần thấy rõ.'
        ))
        form = compose_state
        if compose_state.get("layout") == "classic":
            # The classic page can expose only the form heading at the top
            # edge after Ctrl+Home; scroll to the complete inline form even
            # when that heading was recognized as a visible form.
            for _ in range(6):
                compose_images = await act({"type": "scroll", "x": 1200, "y": 650, "delta": -6})
        elif compose_state.get("compose_form_visible") is not True:
            if compose_state.get("layout") == "modern":
                button = compose_state
                if (button.get("compose_button_visible") is not True
                        or type(button.get("x")) is not int or type(button.get("y")) is not int):
                    compose_images = await act({"type": "wait", "wait_sec": 0.5})
                    button = await read(compose_images, (
                        'Tìm nút "+ Soạn thư" ở đầu hộp thư hiện tại. Trả JSON '
                        '{"compose_button_visible":false,"x":null,"y":null}; nếu thấy nút, '
                        'trả true và tọa độ tâm nút trên ảnh 1280x720.'
                    ))
                # The modern app's screenshot-verified + Soạn thư control is
                # at the top-right. Its visual grounding output can land on the
                # page title, so use the measured control center and verify.
                compose_images = await act({"type": "click", "x": 1155, "y": 178})
        form = await read(compose_images, (
            'Xác nhận biểu mẫu Soạn thư đang hiển thị sau khi mở nút. Trả JSON '
            '{"compose_form_visible":true,"recipient_label_visible":true,'
            '"subject_label_visible":true,"reply_to_label_visible":true,'
            '"body_label_visible":true,"send_button_visible":true}. '
            'Chỉ true cho nhãn/nút nhìn rõ trong ảnh hiện tại.'
        ))
        if form.get("compose_form_visible") is not True and compose_state.get("layout") == "modern":
            compose_images = await act({"type": "click", "x": 1155, "y": 178})
            form = await read(compose_images, (
                'Xác nhận biểu mẫu Soạn thư sau khi bấm nút góc trên phải. Trả JSON '
                '{"compose_form_visible":true,"recipient_label_visible":true,'
                '"subject_label_visible":true,"reply_to_label_visible":true,'
                '"body_label_visible":true,"send_button_visible":true}. '
                'Chỉ true khi nhãn và nút nhìn thấy rõ.'
            ))
        if any(form.get(key) is not True for key in (
            "compose_form_visible", "recipient_label_visible", "subject_label_visible",
            "reply_to_label_visible", "body_label_visible", "send_button_visible",
        )):
            raise ValueError("Reply form was not visible after scrolling")
        # These are the measured centers from the 1280x720 form screenshot;
        # button position is independently checked in the confirmation step.
        if compose_state.get("layout") == "modern":
            points = {"to": (640, 246), "subject": (640, 315),
                      "reply_to": (640, 382), "body": (640, 490)}
            send_point = (853, 601)
        else:
            points = {"to": (615, 404), "subject": (615, 447),
                      "reply_to": (615, 484), "body": (615, 587)}
            send_point = (280, 661)
        values = {"to": request["sender_email"], "subject": "Tờ trình lựa chọn nhà cung cấp",
                  "reply_to": request_row["id"], "body": body}
        form_images = compose_images
        for key, value in values.items():
            x, y = points[key]
            await act({"type": "click", "x": x, "y": y})
            await act({"type": "key", "key": "Ctrl+a"})
            form_images = await act({"type": "type", "text": value})
        prepared = await read(form_images, (
            'Đọc lại nội dung đang nằm trong các ô của form Soạn thư, trước khi gửi. Trả JSON '
            '{"recipient":null,"subject":null,"reply_to":null,"body":null}. Chép nguyên văn '
            'các giá trị hiện thấy trong từng ô; nếu ô nào không đọc được thì trả null. Không lấy '
            'giá trị từ thư nguồn hoặc suy luận.'
        ))
        if (prepared.get("recipient") != values["to"]
                or prepared.get("subject") != values["subject"]
                or prepared.get("reply_to") != values["reply_to"]
                or (not isinstance(prepared.get("body"), str)
                    or " ".join(prepared["body"].split()) != " ".join(body.split()))):
            raise ValueError("Prepared reply did not match the visible compose fields")
        sent_images = await act({"type": "click", "x": send_point[0], "y": send_point[1]})
        if compose_state.get("layout") == "modern":
            # The modern mail app sends immediately and navigates to its outbox;
            # verify the actual sent row and message body instead of expecting a
            # confirmation modal (which does not exist in this layout).
            sent_images = await act({"type": "wait", "wait_sec": 0.5})
            sent_rows_images = await act({"type": "click", "x": 1050, "y": 178})
            sent_rows = await read(sent_rows_images, (
                'Đọc các thư trong bảng Thư đã gửi. Trả JSON '
                '{"all_rows_visible":true,"rows":[{"recipient":null,"subject":null,'
                '"reply_to":null,"row_y":null}]}. Chỉ chép nội dung từng hàng nhìn thấy; '
                'không đoán nội dung hoặc thư nào vừa gửi.'
            ))
            matches = [row for row in sent_rows.get("rows", [])
                       if row.get("reply_to") == request_row["id"]]
            if sent_rows.get("all_rows_visible") is not True or len(matches) != 1:
                raise ValueError("Sent reply row was not uniquely visible in the outbox")
            sent_row = matches[0]
            if (sent_row.get("recipient") != request["sender_email"]
                    or sent_row.get("subject") != values["subject"]):
                raise ValueError("Sent reply headers do not match the prepared reply")
            row_y = sent_row.get("row_y")
            if type(row_y) is not int or not 275 <= row_y <= 680:
                if len(sent_rows.get("rows", [])) == 1:
                    # The single visible sent row is directly under the table
                    # header in this fixed 1280x720 layout.
                    row_y = 330
                else:
                    raise ValueError("Sent reply row position was not visible")
            sent = {"sent_reply_count": 1,
                    "recipient": sent_row.get("recipient"),
                    "reply_to": sent_row.get("reply_to"),
                    "body_contains_required_lines": all(line in prepared["body"] for line in body.splitlines()),
                    "subject": sent_row.get("subject")}
        else:
            confirmation = await read(sent_images, (
                'Đọc trang xác nhận gửi thư đang hiển thị. Trả JSON '
                '{"page":null,"recipient":null,"subject":null,"reply_to":null,"body":null}. '
                'Chỉ chép giá trị đang hiện rõ trong bảng xác nhận; không lấy ví dụ hay suy luận.'
            ))
            page_text = str(confirmation.get("page") or "").casefold()
            if (not (page_text == "confirm_send" or "xác nhận" in page_text)
                    or confirmation.get("recipient") != request["sender_email"]
                    or confirmation.get("subject") != values["subject"]
                    or confirmation.get("reply_to") != request_row["id"]
                    or (not isinstance(confirmation.get("body"), str)
                        or " ".join(confirmation["body"].split()) != " ".join(body.split()))):
                raise ValueError("Send confirmation does not match the prepared reply")
            sent_images = await act({"type": "click", "x": 303, "y": 244})
            sent = await read(sent_images, (
                f'Kiểm tra danh sách thư đã gửi sau khi gửi tờ trình trả lời {request_row["id"]}. '
                'Trả JSON {"sent_reply_count":1,"reply_to":null,"recipient":null,"subject":null,'
                '"body_contains_required_lines":false}. Chỉ xác nhận thư xuất hiện trong bảng Thư đã gửi; '
                'nếu chưa thấy thì count 0.'
            ))
            # The legacy outbox only exposes headers; the body was read back
            # from the compose fields immediately before the confirmed send.
            sent["subject"] = prepared["subject"]
            sent["body_contains_required_lines"] = all(
                line in prepared["body"] for line in body.splitlines())
        if (sent.get("sent_reply_count") != 1 or sent.get("reply_to") != request_row["id"]
                or sent.get("recipient") != request["sender_email"]
                or sent.get("body_contains_required_lines") is not True
                or sent.get("subject") != values["subject"]):
            raise ValueError("Sent reply was not verified in the mail UI")
        output = {**decision}
        saved = await registry.invoke("file_write_output", json.dumps({
            "path": "/app/output/answer.json", "format_name": "json", "data": output,
        }, ensure_ascii=False), ctx)
        if not saved.ok:
            raise ValueError("Supplier answer.json could not be written and reopened")
        trajectory.record("e_supplier_completed", decisions=output, mail_id=request_row["id"],
                          verified_reply=sent)
        trajectory.finish("completed", note="Quote decision calculated and one reply verified")
        return "completed"
    except Exception as exc:
        trajectory.finish("incomplete", steps=actions, note=f"Supplier workflow stopped safely: {str(exc)[:220]}")
        return "incomplete"
