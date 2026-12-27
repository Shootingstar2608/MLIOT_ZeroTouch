"""Calculate payroll from a supported policy and the task's attendance workbook."""
import re

from ..contracts import ToolContext
from ..documents.pdf_reader import read_pdf
from ._runtime import run_script
from .xlsx_cells import XLSX_CELLS


def payroll_month(instruction: str) -> str | None:
    if not all(fragment in instruction for fragment in (
        "/app/files/cham_cong.xlsx", "/app/files/quy_che_luong.pdf", "/app/output/bang_luong.xlsx",
    )):
        return None
    match = re.search(r"bảng lương tháng (\d{2}/\d{4})", instruction, re.I)
    return match[1] if match else None


_SCRIPT = XLSX_CELLS + r'''
from calendar import monthrange
from datetime import date
from fractions import Fraction
from xml.etree import ElementTree as ET


def data(book, sheet, columns):
    return list(book.rows(book.worksheet(sheet), columns))


def column(index):
    result = ""
    while index:
        index, digit = divmod(index - 1, 26)
        result = chr(65 + digit) + result
    return result


def round_vnd(value):
    return int(value + Fraction(1, 2))


def progressive_tax(value, brackets):
    floor = 0
    tax = 0
    for ceiling, rate in brackets:
        top = min(value, ceiling) if ceiling is not None else value
        tax += max(top - floor, 0) * Fraction(rate, 100)
        if top == value:
            break
        floor = ceiling
    return round_vnd(tax)


def write_xlsx(path, rows):
    sheet = ET.Element("worksheet", xmlns=_SHEET_NS)
    grid = ET.SubElement(sheet, "sheetData")
    for index, row in enumerate(rows, 1):
        item = ET.SubElement(grid, "row", r=str(index))
        for col, value in enumerate(row, 1):
            cell = ET.SubElement(item, "c", r=f"{column(col)}{index}")
            if isinstance(value, str):
                cell.set("t", "inlineStr")
                ET.SubElement(ET.SubElement(cell, "is"), "t").text = value
            else:
                ET.SubElement(cell, "v").text = str(value)
    relationships = "http://schemas.openxmlformats.org/package/2006/relationships"
    with ZipFile(path, "w") as archive:
        archive.writestr("[Content_Types].xml",
            '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
            '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
            '<Default Extension="xml" ContentType="application/xml"/>'
            '<Override PartName="/xl/workbook.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml"/>'
            '<Override PartName="/xl/worksheets/sheet1.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml"/>'
            '</Types>')
        archive.writestr("_rels/.rels",
            f'<Relationships xmlns="{relationships}"><Relationship Id="rId1" '
            f'Type="{_REL_NS}/officeDocument" Target="xl/workbook.xml"/></Relationships>')
        archive.writestr("xl/_rels/workbook.xml.rels",
            f'<Relationships xmlns="{relationships}"><Relationship Id="rId1" '
            f'Type="{_REL_NS}/worksheet" Target="worksheets/sheet1.xml"/></Relationships>')
        archive.writestr("xl/workbook.xml",
            f'<workbook xmlns="{_SHEET_NS}" xmlns:r="{_REL_NS}"><sheets>'
            '<sheet name="Bảng lương" sheetId="1" r:id="rId1"/></sheets></workbook>')
        archive.writestr("xl/worksheets/sheet1.xml", ET.tostring(sheet, encoding="utf-8"))


def main(args):
    p = args["policy"]
    month, year = map(int, args["month"].split("/"))
    days = [date(year, month, day) for day in range(1, monthrange(year, month)[1] + 1)]
    weekdays = sum(day.weekday() < 5 for day in days)
    holidays = {tuple(entry) for entry in p["holidays"]}
    is_holiday = [(day.day, month) in holidays for day in days]
    holiday_paid = sum(flag and day.weekday() < 5 for flag, day in zip(is_holiday, days))
    with ZipFile(task_path("/app/files/cham_cong.xlsx")) as archive:
        book = XlsxCells(archive)
        if data(book, "Thông tin", ("A", "B"))[0] != (1, ("Bảng chấm công tháng", args["month"])):
            raise ValueError("Workbook month differs from the task")
        attendance_columns = [column(i) for i in range(1, len(days) + 8)]
        overtime_columns = [column(i) for i in range(1, len(days) + 3)]
        attendance = data(book, "Chấm công", attendance_columns)
        overtime = data(book, "Làm thêm giờ", overtime_columns)
    if (attendance[0][1][:6] != ("Mã NV", "Họ tên", "Chức danh", "Loại hợp đồng", "Lương cơ bản", "Số người phụ thuộc")
            or attendance[0][1][-1] != "Số lần đi muộn"
            or attendance[0][1][6:-1] != tuple(range(1, len(days) + 1))
            or overtime[0][1][2:] != tuple(range(1, len(days) + 1))):
        raise ValueError("Unsupported attendance workbook layout")
    hours = {}
    for row, (employee, _, *items) in overtime:
        if row <= 2 or not employee:
            continue
        if employee in hours:
            raise ValueError("Duplicate overtime record")
        hours[employee] = [Fraction(item or 0) for item in items]
    rows = [("Mã NV", "Lương theo công", "Làm thêm", "Phụ cấp", "Khấu trừ", "Thực lĩnh")]
    employees = set()
    probation_ratio = Fraction(p["probation_rate"], 100)
    for row, (employee, _, title, contract, salary, dependents, *marks_and_late) in attendance:
        if row <= 2 or not employee:
            continue
        if employee in employees or contract not in {"Thử việc", "Chính thức"}:
            raise ValueError("Duplicate employee or unsupported contract")
        employees.add(employee)
        *marks, late = marks_and_late
        if not set(marks) <= {"X", "P", "KL", "L", None}:
            raise ValueError("Unsupported attendance code")
        present, paid_leave = marks.count("X"), marks.count("P")
        probation = contract == "Thử việc"
        salary = Fraction(salary)
        hourly = salary / weekdays / p["hours_per_day"]
        rate = probation_ratio if probation else 1
        salary_due = round_vnd(salary * (present + paid_leave + holiday_paid) * rate / weekdays)
        over = hours[employee]
        regular, weekend, holiday = p["overtime_rates"]
        overtime_due = round_vnd(hourly * rate * sum(
            h * Fraction(holiday if flag else weekend if day.weekday() >= 5 else regular, 100)
            for h, flag, day in zip(over, is_holiday, days)
        ))
        responsibility = p["responsibility"] if (
            not probation and title == "Trưởng nhóm" and
            (present + paid_leave) * 100 >= p["responsibility_threshold"] * weekdays
        ) else 0
        allowance = p["meal"] * present + responsibility
        gross = salary_due + overtime_due + allowance
        if probation:
            insurance = 0
            withholding = round_vnd(Fraction(gross * p["probation_tax_rate"], 100)) if gross >= p["probation_tax_floor"] else 0
        else:
            insurance = round_vnd(salary * Fraction(p["insurance"]) / 100)
            taxable = (salary_due + hourly * sum(over) + responsibility - insurance -
                       p["personal_deduction"] - p["dependent_deduction"] * int(dependents))
            withholding = progressive_tax(taxable, p["brackets"])
        deduction = max(0, int(late) - p["free_late"]) * p["late_charge"] + insurance + withholding
        rows.append((employee, salary_due, overtime_due, allowance, deduction, gross - deduction))
    if not employees or employees != hours.keys():
        raise ValueError("Payroll and overtime contain different employees")
    target = task_path("/app/output/bang_luong.xlsx", write=True)
    with atomic_target(target) as temporary:
        write_xlsx(temporary, rows)
        with ZipFile(temporary) as archive:
            checked = [row for _, row in data(XlsxCells(archive), "Bảng lương", "ABCDEF")]
        if checked != rows:
            raise ValueError("Payroll workbook did not reopen correctly")
    return {"employees": len(employees), "month": args["month"]}
'''


def _parse_policy(text: str, month: str) -> dict:
    text = re.sub(r"\[Trang \d+ \| text_layer\]", "", text)
    text = " ".join(text.split())
    for required in (
        "từ thứ Hai đến thứ Sáu", "phụ cấp ăn trưa không tính vào thu nhập chịu thuế",
        "phần tiền làm thêm chịu thuế là đơn giá một giờ × tổng số giờ làm thêm",
        "riêng phần tiền làm thêm chịu thuế để nguyên giá trị chưa làm tròn",
        "từ 0,5 đồng trở lên làm tròn lên", "chỉ áp dụng cho nhân viên chính thức",
    ):
        if required not in text:
            raise ValueError("Unsupported payroll policy wording")

    def groups(pattern):
        match = re.search(pattern, text, re.I)
        if not match:
            raise ValueError("Missing numeric parameters in payroll policy")
        return match.groups()

    def integer(pattern):
        return int(groups(pattern)[0].replace(".", ""))

    year, dates = groups(r"ngày nghỉ lễ trong năm (\d{4}): ([\d/ ,]+)\.")
    if year != month.split("/")[1]:
        raise ValueError("Policy holiday calendar is for a different year")
    rates = groups(r"ngày thường (\d+)%, ngày nghỉ hằng tuần \(thứ Bảy, Chủ nhật\) (\d+)%, ngày nghỉ lễ (\d+)%")
    bracket_text, = groups(r"biểu lũy tiến từng phần theo tháng: (.+?)\. Điều 8")
    brackets = [(int(top) * 1_000_000, int(rate))
                for top, rate in re.findall(r"đến (\d+) triệu(?: đồng)? (\d+)%", bracket_text)]
    last = re.search(r"trên (\d+) triệu (\d+)%\s*$", bracket_text)
    if not brackets or not last or brackets[-1][0] != int(last[1]) * 1_000_000:
        raise ValueError("Unrecognized progressive tax scale")
    return {
        "holidays": [tuple(map(int, value.split("/"))) for value in dates.split(",")],
        "hours_per_day": integer(r"lương cơ bản / ngày công chuẩn / (\d+)"),
        "overtime_rates": tuple(map(int, rates)),
        "probation_rate": integer(r"thử việc hưởng (\d+)% lương theo công"),
        "meal": integer(r"phụ cấp ăn trưa ([\d.]+) đồng"),
        "responsibility": integer(r"phụ cấp trách nhiệm ([\d.]+) đồng/tháng"),
        "responsibility_threshold": integer(r"trong tháng đạt ít nhất (\d+)% ngày công chuẩn"),
        "free_late": integer(r"đi muộn: (\d+) lần đầu"),
        "late_charge": integer(r"mỗi lần trừ ([\d.]+) đồng"),
        "insurance": groups(r"phần người lao động đóng: ([\d,]+)%")[0].replace(",", "."),
        "probation_tax_rate": integer(r"nhân viên thử việc: khấu trừ (\d+)% tổng thu nhập"),
        "probation_tax_floor": integer(r"nếu tổng này từ ([\d.]+) đồng"),
        "personal_deduction": integer(r"giảm trừ bản thân ([\d.]+) đồng"),
        "dependent_deduction": integer(r"([\d.]+) đồng cho mỗi người phụ thuộc"),
        "brackets": [*brackets, (None, int(last[2]))],
    }


async def run_payroll(ctx: ToolContext, month: str) -> dict:
    policy = await read_pdf(ctx, "/app/files/quy_che_luong.pdf")
    if policy["unread_count"] or policy["uncertain_fields"] or any(
        page["methods"] != ["text_layer"] for page in policy["pages"]
    ):
        raise ValueError("Payroll policy must have a complete readable text layer")
    return await run_script(ctx, _SCRIPT, {"month": month, "policy": _parse_policy(policy["text"], month)})
