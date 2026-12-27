"""Reconcile expense vouchers into accounting periods in an XLSX template."""
from ..contracts import ToolContext
from ..model_client import VNPTModelClient
from ._runtime import run_script
from .grouped_revenue import classify_notes
from .xlsx_cells import XLSX_CELLS


def supports_monthly_expenses(instruction: str) -> bool:
    text = instruction.casefold()
    return all(part in text for part in (
        "sheet `sổ chi`", "nhật ký chi", "chốt sổ ngày 25", "số ct",
        "phiếu hủy", "ngày trước, tháng sau", "tạm ứng chưa quyết toán", "chi hộ",
    ))


_SCRIPT = XLSX_CELLS + r'''
import re
from datetime import date, timedelta


def posted_day(value, date_1904):
    if isinstance(value, Decimal):
        serial = int(value)
        if date_1904:
            return date(1904, 1, 1) + timedelta(days=serial)
        return date(1899, 12, 30) + timedelta(days=serial + (0 < serial < 60))
    value = value.strip()
    if re.fullmatch(r"\d{4}-\d\d-\d\d", value):
        return date.fromisoformat(value)
    day, month, year = map(int, re.split("[-/]", value))
    return date(year, month, day)


def amount(value):
    if isinstance(value, Decimal):
        return value
    if value is None or value.strip() in ("", "-"):
        return Decimal(0)
    return Decimal(re.sub(r"[.\s]", "", value.casefold()).removesuffix("đ"))


def voucher(value):
    return re.sub(r"[\s-]+", "", value).upper()


def main(args):
    with ZipFile(task_path(args["source"])) as archive:
        workbook = XlsxCells(archive)
        sheet = workbook.worksheet("Sổ chi")
        rows = list(workbook.rows(sheet, "ABCDEFG"))
        header, = (i for i, row in rows if row[:2] == ("Ngày", "Số CT") and row[6] == "Ghi chú")
        periods = {label: i for i, (label, *_) in rows if 1 < i < header
                   and isinstance(label, str) and re.fullmatch(r"\d\d/\d{4}", label)}
        if not periods:
            raise ValueError("Missing accounting periods")
        journal = [row for i, row in rows if i > header and any(value is not None for value in row)]
        notes = sorted({str(row[6]).strip() for row in journal if row[1] and row[6]})
        if "classifications" not in args:
            return {"notes": notes}
        classifications = args["classifications"]
        if set(classifications) != set(notes) or not set(classifications.values()) <= {"cong", "bo"}:
            raise ValueError("Invalid expense note classifications")
        cancelled = set()
        for _, ref, *rest in journal:
            if isinstance(ref, str) and ref.strip():
                continue
            match = re.search(r"\bPC\s*-?\s*\d+\b", str(rest[4]), re.I)
            if match is None:
                raise ValueError("Cancellation does not identify a voucher")
            cancelled.add(voucher(match[0]))
        totals = {label: [Decimal(0)] * 4 for label in periods}
        seen = {}
        for when, ref, *rest in journal:
            if not isinstance(ref, str) or not ref.strip():
                continue
            code = voucher(ref)
            if code in cancelled or classifications.get(str(rest[4]).strip()) == "bo":
                continue
            day = posted_day(when, workbook.date_1904)
            normalized = (day, tuple(amount(v) for v in rest[:4]))
            if code in seen:
                if normalized != seen[code]:
                    raise ValueError("Duplicate voucher has conflicting normalized values")
                continue
            seen[code] = normalized
            month, year = day.month, day.year
            if day.day > 25:
                month, year = (1, year + 1) if month == 12 else (month + 1, year)
            label = f"{month:02}/{year}"
            if label in totals:
                totals[label] = [a + b for a, b in zip(totals[label], normalized[1])]
        values = {i: dict(zip("CDEF", totals[label])) for label, i in periods.items()}
        output = task_path(args["output"], write=True)
        with atomic_target(output) as temporary:
            workbook.save_numbers("Sổ chi", sheet, values, temporary)
            with ZipFile(temporary) as output_archive:
                verified = XlsxCells(output_archive)
                actual = {row: dict(zip("CDEF", cells)) for row, cells in
                          verified.rows(verified.worksheet("Sổ chi"), "CDEF") if row in values}
                if actual != values or verified.paths != workbook.paths:
                    raise ValueError("Saved expense workbook failed verification")
        return {"periods": len(periods), "vouchers": len(seen), "distinct_notes": len(notes)}
'''


async def run_monthly_expenses(ctx: ToolContext, model: VNPTModelClient,
                               paths: tuple[str, str]) -> dict:
    source, output = paths
    args = {"source": source, "output": output}
    notes = (await run_script(ctx, _SCRIPT, args))["notes"]
    classifications = await classify_notes(
        model, notes,
        "Phân loại ghi chú phiếu chi. bo = khoản trả hộ/chi hộ người khác hoặc ứng trước còn chờ "
        "hoàn ứng/chưa quyết toán, không phải chi phí của đơn vị. cong = mọi khoản còn lại, gồm "
        "đã hoàn ứng/quyết toán, không phải chi hộ, hoặc chỉ bổ sung hồ sơ/thanh toán.",
        ("cong", "bo"),
    )
    return await run_script(ctx, _SCRIPT, {**args, "classifications": classifications})
