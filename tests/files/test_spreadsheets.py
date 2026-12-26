from datetime import datetime
import hashlib
import json

import pytest
import openpyxl
from openpyxl.chart import BarChart, Reference

from team_agent.files.spreadsheets import inspect_workbook


def workbook_fixture(task_ctx):
    path = task_ctx.root / "files" / "book.xlsx"
    path.parent.mkdir(parents=True, exist_ok=True)
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "Dữ liệu"
    ws["A1"] = "000123"
    ws["B1"] = 0
    ws["D1"] = "Nguyễn Văn A"
    ws["A2"] = "=B1+1"
    ws["B2"] = 12.5
    ws["B2"].number_format = "0.00"
    ws["C2"] = datetime(2026, 12, 24, 9, 30)
    ws.merge_cells("A4:B4")
    ws["A4"] = "Gộp"
    ws["F100"] = 1
    wb.create_sheet("Metadata")["A1"] = True
    wb.save(path)
    wb.close()
    return path


@pytest.fixture
def workbook_with_chart_sheet(task_ctx):
    path = task_ctx.root / "files" / "chart.xlsx"
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "Dữ liệu"
    ws["A1"] = 42
    chart = BarChart()
    chart.add_data(Reference(ws, min_col=1, min_row=1, max_row=1))
    wb.create_chartsheet("Biểu đồ", index=0).add_chart(chart)
    wb.create_sheet("Tóm tắt")["A1"] = 43
    wb.create_sheet("Kiểm tra")["A1"] = 44
    wb.create_sheet("Lưu trữ")["A1"] = 45
    wb.save(path)
    wb.close()
    return path


async def test_inspect_workbook_types_ranges_and_source_unchanged(task_ctx):
    path = workbook_fixture(task_ctx)
    before = hashlib.sha256(path.read_bytes()).digest()
    result = await inspect_workbook(task_ctx, "/app/files/book.xlsx")
    assert result["path"] == "/app/files/book.xlsx"
    assert result["sheet_count"] == 2
    first, second = result["sheets"]
    assert first["name"] == "Dữ liệu"
    assert (first["max_row"], first["max_column"]) == (100, 6)
    assert first["preview"][0][:4] == ["000123", 0, None, "Nguyễn Văn A"]
    assert first["cell_types"][0][:4] == ["s", "n", "empty", "s"]
    assert first["preview"][1][:3] == ["=B1+1", 12.5, "2026-12-24T09:30:00"]
    assert first["cell_types"][1][0] == "f"
    assert first["number_formats"]["B2"] == "0.00"
    assert first["merged_ranges"] == ["A4:B4"]
    assert result["truncated"]
    assert second["preview"] == [[True]]
    assert before == hashlib.sha256(path.read_bytes()).digest()


async def test_inspect_selected_range_and_bounds(task_ctx):
    workbook_fixture(task_ctx)
    result = await inspect_workbook(
        task_ctx, "/app/files/book.xlsx", sheet="Dữ liệu",
        cell_range="B1:D2", max_rows=1, max_columns=2,
    )
    assert len(result["sheets"]) == 1
    first = result["sheets"][0]
    assert first["preview"] == [[0, None]]
    assert first["preview_range"] == "B1:C1"
    assert first["truncated"]
    with pytest.raises(ValueError):
        await inspect_workbook(task_ctx, "/app/files/book.xlsx", sheet="Dữ liệu", cell_range="A:A")
    with pytest.raises(ValueError):
        await inspect_workbook(task_ctx, "/app/files/book.xlsx", sheet="Dữ liệu", cell_range="XFE1:XFE2")
    with pytest.raises(ValueError):
        await inspect_workbook(task_ctx, "/app/files/book.xlsx", sheet="Unknown")


async def test_chart_sheet_keeps_workbook_order_and_worksheet_previews(task_ctx, workbook_with_chart_sheet):
    before = workbook_with_chart_sheet.read_bytes()
    result = await inspect_workbook(task_ctx, "/app/files/chart.xlsx")

    assert result["sheet_count"] == 5
    assert [sheet["name"] for sheet in result["sheets"]] == [
        "Biểu đồ", "Dữ liệu", "Tóm tắt", "Kiểm tra", "Lưu trữ",
    ]
    chart, *worksheets = result["sheets"]
    assert chart["sheet_type"] == "chartsheet"
    assert chart["max_row"] is None and chart["max_column"] is None
    assert chart["preview"] == [] and chart["preview_range"] is None
    assert chart["truncated"] is False
    assert [sheet["preview"] for sheet in worksheets] == [[[42]], [[43]], [[44]], []]
    assert worksheets[-1]["truncated"] and result["truncated"]
    assert workbook_with_chart_sheet.read_bytes() == before


async def test_selecting_chart_sheet_returns_metadata_and_rejects_cell_ranges(task_ctx, workbook_with_chart_sheet):
    result = await inspect_workbook(task_ctx, "/app/files/chart.xlsx", sheet="Biểu đồ")

    assert result["sheet_count"] == 5
    chart, = result["sheets"]
    assert chart["name"] == "Biểu đồ"
    assert chart["sheet_type"] == "chartsheet"
    assert chart["preview"] == []
    with pytest.raises(ValueError, match="cell_range requires a worksheet with cells"):
        await inspect_workbook(task_ctx, "/app/files/chart.xlsx", sheet="Biểu đồ", cell_range="A1:B2")


async def test_inspection_rejects_limits_before_execution(task_ctx):
    with pytest.raises(ValueError):
        await inspect_workbook(task_ctx, "/app/files/book.xlsx", max_rows=51)
    with pytest.raises(ValueError):
        await inspect_workbook(task_ctx, "/app/files/book.xlsx", max_columns=0)
    with pytest.raises(ValueError):
        await inspect_workbook(task_ctx, "/app/files/book.xlsx", cell_range="A1:B2")
    assert not task_ctx.commands


async def test_inspection_caps_long_values_and_total_preview(task_ctx):
    path = task_ctx.root / "files" / "large.xlsx"
    wb = openpyxl.Workbook()
    ws = wb.active
    for row in range(1, 31):
        ws.cell(row, 1, "x" * 1000)
        ws.cell(row, 2, "y" * 1000)
    wb.save(path)
    wb.close()
    result = await inspect_workbook(
        task_ctx, "/app/files/large.xlsx", max_rows=50, max_columns=30,
    )
    first = result["sheets"][0]
    assert result["truncated"] and first["truncated"]
    assert 0 < len(first["preview"]) < 30
    assert len(first["preview"][0][0]) == 160
    assert len(json.dumps(result, ensure_ascii=False)) < 16000


async def test_missing_or_unsupported_workbook(task_ctx):
    # The missing-path check is independent of openpyxl.
    with pytest.raises(ValueError):
        await inspect_workbook(task_ctx, "/app/files/missing.xlsx")
    with pytest.raises(ValueError):
        await inspect_workbook(task_ctx, "/etc/passwd")
