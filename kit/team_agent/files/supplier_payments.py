"""Reconcile supplier requests, evidence and amendments under the task's policy."""
import re

from ..contracts import ToolContext
from ..documents.pdf_reader import read_pdf
from ._runtime import run_script
from .xlsx_cells import XLSX_CELLS


def supports_supplier_payments(instruction: str) -> bool:
    return all(value in instruction for value in (
        "quy_che_thanh_toan.pdf", "de_nghi_tt.xlsx", "hop_thu/", "/app/output/ket_qua.csv",
        "TAM_GIU_CONG_NO", "HOA_DON_KHONG_HOP_LE", "THIEU_NGHIEM_THU",
    ))


_SCRIPT = XLSX_CELLS + r'''
import csv
import re
from collections import defaultdict
from datetime import datetime


def day(value):
    return datetime.strptime(value, "%d/%m/%Y").date()


def table(book, name, columns, header):
    rows = [row for _, row in book.rows(book.worksheet(name), columns)]
    if not rows or rows[0] != header:
        raise ValueError(f"Unexpected header in {name}")
    return rows[1:]


def emails(folder, request_by_contract):
    delegates = []
    by_request = defaultdict(list)
    for file in sorted(folder.iterdir()):
        if file.is_symlink() or not file.is_file() or file.suffix != ".txt" or file.stat().st_size > 50000:
            raise ValueError("Unsupported payment correspondence")
        message = file.read_text(encoding="utf-8-sig")
        header, separator, body = message.partition("\n\n")
        fields = dict(line.split(": ", 1) for line in header.splitlines())
        sent, sender, topic = day(fields["Ngày"]), fields["Từ"], fields["Tiêu đề"].casefold()
        body = body.casefold()
        role = sender.rsplit(" (", 1)[-1].removesuffix(")").casefold()
        if "ủy quyền" in topic and role == "giám đốc":
            match = re.search(r"ủy quyền cho (.+? \(phó giám đốc\))", body)
            interval = re.findall(r"\d{2}/\d{2}/\d{4}", body)
            if not separator or not match or len(interval) != 2:
                raise ValueError("Ambiguous delegation")
            delegates.append((match[1], sent, *map(day, interval)))
            continue
        requests = set(re.findall(r"\bDN\d+\b", message.upper()))
        contracts = set(re.findall(r"\bHD-\d+-\d+\b", message.upper()))
        requests.update(request_by_contract[code] for code in contracts if code in request_by_contract)
        if not requests:
            continue
        if len(requests) != 1:
            raise ValueError("Multiple requests in the same email")
        request, = requests
        action = None
        if role == "kế toán thanh toán":
            if topic.startswith("tạm giữ") or topic.startswith("giải tỏa"):
                action = "release" if topic.startswith("giải tỏa") else "hold"
            elif topic.startswith("hóa đơn thay thế") and "đã kiểm tra hợp lệ" in body:
                action = "invoice"
            else:
                raise ValueError("Unrecognized payment-accountant update")
        elif role == "trưởng ban quản lý dự án":
            if "thu hồi xác nhận" in body:
                action = "revoke"
            elif topic.startswith("xác nhận nghiệm thu") and "đã hoàn tất nghiệm thu" in body:
                action = "accept"
            else:
                raise ValueError("Unrecognized handover update")
        elif role in ("giám đốc", "phó giám đốc") and topic.startswith("miễn phạt"):
            action = "waive"
        if action:
            by_request[request].append((sent, action, role, sender.casefold()))
    return delegates, by_request


def main(args):
    with ZipFile(task_path("/app/files/de_nghi_tt.xlsx")) as archive:
        book = XlsxCells(archive)
        proposals = table(book, "Đề nghị", "ABCDEF", (
            "Mã đề nghị", "Số hợp đồng", "Nhà cung cấp", "Giá trị đợt (VND)", "Đã tạm ứng (VND)", "Ngày thanh toán"))
        contracts = {key: (kind, due, actual) for key, kind, due, actual in table(
            book, "Hợp đồng", "ABCD", ("Số hợp đồng", "Loại hợp đồng", "Hạn giao hàng", "Ngày giao thực tế"))}
        accepted = {key for key, state in table(
            book, "Nghiệm thu", "AB", ("Số hợp đồng", "Biên bản nghiệm thu")) if state == "Đủ"}
        invoiced = {key for _, key, state in table(
            book, "Hóa đơn", "ABC", ("Số hóa đơn", "Số hợp đồng", "Trạng thái hóa đơn")) if state == "Hợp lệ"}
    by_contract = {key: request for request, key, *_ in proposals}
    if not proposals or len(by_contract) != len(proposals) or len(set(by_contract.values())) != len(proposals):
        raise ValueError("Expected distinct requests and contract numbers")
    delegates, updates = emails(task_path("/app/files/hop_thu"), by_contract)
    header = ("Mã đề nghị", "Quyết định", "Số tiền duyệt", "Mã lý do")
    rows = [header]
    for request, contract, _, amount, advance, due in proposals:
        paid = day(due)
        held = waived = False
        has_invoice = contract in invoiced
        has_acceptance = contract in accepted
        for sent, action, role, sender in sorted(updates[request]):
            if action in ("hold", "release"):
                held = action == "hold"
            elif action in ("accept", "revoke"):
                has_acceptance = action == "accept" or contract in accepted
            elif action == "invoice":
                has_invoice = True
            elif sent <= paid and (role == "giám đốc" or (
                amount <= args["delegate_cap"] and any(
                    deputy == sender and appointed <= sent and start <= sent <= end
                    for deputy, appointed, start, end in delegates
                )
            )):
                waived = True
        if held:
            reason = "TAM_GIU_CONG_NO"
        elif not has_invoice:
            reason = "HOA_DON_KHONG_HOP_LE"
        elif not has_acceptance:
            reason = "THIEU_NGHIEM_THU"
        else:
            reason = None
        if reason:
            rows.append((request, "TU_CHOI", "0", reason))
            continue
        kind, planned, actual = contracts[contract]
        excess = (day(actual) - day(planned)).days
        daily, cap = args["rates"][kind]
        percentage = min(excess * daily, cap) if excess > args["grace"] and not waived else 0
        value = max(0, int(amount * (100 - percentage) / 100 - advance))
        rows.append((request, "DUYET", str(value), "DUYET_KHAU_TRU" if percentage or advance else "DUYET_DU"))
    with atomic_target(task_path("/app/output/ket_qua.csv", write=True)) as target:
        with target.open("w", encoding="utf-8", newline="") as stream:
            csv.writer(stream).writerows(rows)
        with target.open(encoding="utf-8", newline="") as stream:
            if [tuple(row) for row in csv.reader(stream)] != rows:
                raise ValueError("Payment CSV failed reopening")
    return {"requests": len(proposals), "approved": sum(row[1] == "DUYET" for row in rows)}
'''


async def run_supplier_payments(ctx: ToolContext) -> dict:
    policy = await read_pdf(ctx, "/app/files/quy_che_thanh_toan.pdf")
    if policy["unread_count"] or policy["uncertain_fields"] or any(
        page["methods"] != ["text_layer"] for page in policy["pages"]
    ):
        raise ValueError("Payment policy must have a complete readable text layer")
    text = " ".join(policy["text"].split())
    for marker in (
        "thư sau đó của Kế toán thanh toán xác nhận đã giải tỏa",
        "Kế toán thanh toán xác nhận nhà cung cấp đã xuất hóa đơn thay thế hợp lệ",
        "thư đính chính thu hồi xác nhận sau đó",
        "trước hoặc đúng ngày thanh toán",
        "tính trên toàn bộ số ngày trễ",
        "làm tròn xuống đồng nguyên",
    ):
        if marker not in text:
            raise ValueError("Unsupported supplier-payment policy wording")
    rates = {name: (int(daily), int(cap)) for name, daily, cap in re.findall(
        r'"([^"]+)" phạt (\d+)%/ngày \(tối đa (\d+)%\)', text)}
    grace = re.search(r"đến (\d+) ngày không bị phạt", text)
    delegated = re.search(r"không quá ([\d.]+) đồng", text)
    if len(rates) != 2 or not grace or not delegated:
        raise ValueError("Missing supplier-payment policy limits")
    return await run_script(ctx, _SCRIPT, {
        "rates": rates, "grace": int(grace[1]), "delegate_cap": int(delegated[1].replace(".", "")),
    })
