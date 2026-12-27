from datetime import date
from types import SimpleNamespace
from zipfile import ZipFile
import json

import pytest

from team_agent.files.monthly_expenses import run_monthly_expenses


async def test_monthly_expenses_normalizes_dates_and_cancels_vouchers_without_touching_source(task_ctx):
    openpyxl = pytest.importorskip("openpyxl")
    source = task_ctx.root / "files" / "costs.xlsx"
    output = task_ctx.root / "output" / "costs.xlsx"
    books = openpyxl.Workbook()
    sheet = books.active
    sheet.title = "Sổ chi"
    sheet.append(["Kỳ", "Ngày chốt", "Văn phòng phẩm", "Đi lại", "Tiếp khách", "Đào tạo"])
    sheet.append(["03/2026", date(2026, 3, 25)])
    sheet.append(["04/2026", date(2026, 4, 25)])
    sheet.append(["Ngày", "Số CT", "Văn phòng phẩm", "Đi lại", "Tiếp khách", "Đào tạo", "Ghi chú"])
    sheet.append([date(2026, 3, 25), " PC-01 ", "1.100 đ", "-", None, 50])
    sheet.append(["25/03/2026", "pc01", 1100, 0, 0, "50 đ"])
    sheet.append(["26-03-2026", "PC02", 1000, 10, 20, 30])
    sheet.append(["26/03/2026", "PC03", 40, 50, 60, 70, "Trả hộ đơn vị khác"])
    sheet.append(["01/04/2026", None, 1000, 10, 20, 30, "Hủy PC-02"])
    books.create_sheet("Giữ nguyên")["A1"] = "=1+1"
    books.save(source)
    original = source.read_bytes()

    class Model:
        async def complete(self, messages, **kwargs):
            assert json.loads(messages[1]["content"]) == {"0": "Trả hộ đơn vị khác"}
            return SimpleNamespace(message={"content": '{"0":"bo"}'})

    result = await run_monthly_expenses(task_ctx, Model(), ("/app/files/costs.xlsx", "/app/output/costs.xlsx"))
    written = openpyxl.load_workbook(output)
    assert result == {"periods": 2, "vouchers": 1, "distinct_notes": 1}
    assert [cell.value for cell in written["Sổ chi"][2][2:6]] == [1100, 0, 0, 50]
    assert [cell.value for cell in written["Sổ chi"][3][2:6]] == [0, 0, 0, 0]
    assert written["Giữ nguyên"]["A1"].value == "=1+1"
    assert source.read_bytes() == original
    with ZipFile(source) as before, ZipFile(output) as after:
        assert before.namelist() == after.namelist()
        assert all(before.read(name) == after.read(name)
                   for name in before.namelist() if name != "xl/worksheets/sheet1.xml")
