import csv
import json

import pytest
import openpyxl

from team_agent.files.exports import write_output


async def test_json_roundtrip_preserves_nested_and_scalar_values(task_ctx):
    data = {
        "mã": "000123", "zero": 0, "blank": None, "boolean": False,
        "list": [1, "Nguyễn Văn A", {"empty": []}],
    }
    result = await write_output(task_ctx, "/app/output/report.json", "json", data)
    assert result["path"] == "/app/output/report.json"
    assert result["validation"] == {"exists": True, "readable": True}
    path = task_ctx.root / "output" / "report.json"
    assert json.loads(path.read_text(encoding="utf-8")) == data
    assert "Nguyễn" in path.read_text(encoding="utf-8")


async def test_csv_roundtrip_quoting_unicode_and_empty(task_ctx):
    data = {
        "headers": ["ID", "Tên", "Số tiền"],
        "rows": [["00012", 'Nguyễn, "A"', 0], ["00013", "Dòng\nmới", None]],
        "encoding": "utf-8-sig",
    }
    result = await write_output(task_ctx, "/app/output/data.csv", "csv", data)
    assert result["validation"]["rows"] == 2
    path = task_ctx.root / "output" / "data.csv"
    assert path.read_bytes().startswith(b"\xef\xbb\xbf")
    with path.open(encoding="utf-8-sig", newline="") as stream:
        assert list(csv.reader(stream)) == [
            ["ID", "Tên", "Số tiền"], ["00012", 'Nguyễn, "A"', "0"],
            ["00013", "Dòng\nmới", ""],
        ]


async def test_invalid_export_preserves_existing_output_and_sources(task_ctx):
    output = task_ctx.root / "output" / "report.csv"
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text("original", encoding="utf-8")
    with pytest.raises(ValueError):
        await write_output(task_ctx, "/app/output/report.csv", "csv", {
            "headers": ["a", "b"], "rows": [[1]],
        })
    assert output.read_text(encoding="utf-8") == "original"
    with pytest.raises(ValueError):
        await write_output(task_ctx, "/app/output/report.csv", "json", {"x": 1})
    with pytest.raises(ValueError):
        await write_output(task_ctx, "/app/files/source.json", "json", {"x": 1})
    with pytest.raises(ValueError):
        await write_output(task_ctx, "/app/output/report.json", "json", {"x": float("nan")})
    assert not (task_ctx.root / "output" / "report.json").exists()
    assert not (task_ctx.root / "files" / "source.json").exists()


async def test_xlsx_create_and_formula_explicit(task_ctx):
    result = await write_output(task_ctx, "/app/output/new.xlsx", "xlsx", {
        "sheets": ["Dữ liệu", "Khác"],
        "updates": [
            {"sheet": "Dữ liệu", "cell": "A1", "value": "000123"},
            {"sheet": "Dữ liệu", "cell": "A2", "value": "=123"},
            {"sheet": "Dữ liệu", "cell": "A3", "value": "=1+2", "formula": True},
            {"sheet": "Dữ liệu", "cell": "A4", "value": 0},
            {"sheet": "Dữ liệu", "cell": "A5", "value": None},
            {"sheet": "Dữ liệu", "cell": "A6", "value": False},
            {"sheet": "Dữ liệu", "cell": "A7", "value": ""},
        ],
    })
    assert result["validation"]["sheet_count"] == 2
    assert result["validation"]["written_cells"] == 7
    wb = openpyxl.load_workbook(task_ctx.root / "output" / "new.xlsx", data_only=False)
    assert wb.sheetnames == ["Dữ liệu", "Khác"]
    ws = wb["Dữ liệu"]
    assert ws["A1"].value == "000123"
    assert ws["A2"].value == "=123" and ws["A2"].data_type == "s"
    assert ws["A3"].data_type == "f"
    assert ws["A4"].value == 0 and ws["A5"].value is None
    assert ws["A6"].value is False and ws["A7"].value is None
    wb.close()


async def test_xlsx_update_only_requested_cells_and_source_unchanged(task_ctx):
    source = task_ctx.root / "files" / "template.xlsx"
    source.parent.mkdir(parents=True, exist_ok=True)
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "Sheet1"
    ws["A1"] = "000123"
    ws["B1"] = "=1+2"
    ws["C1"] = 12.5
    ws["C1"].number_format = "0.00"
    ws.merge_cells("A3:B3")
    ws["A3"] = "merged"
    wb.create_sheet("Keep")["A1"] = "untouched"
    wb.save(source)
    wb.close()
    before = source.read_bytes()
    await write_output(task_ctx, "/app/output/new.xlsx", "xlsx", {
        "source_path": "/app/files/template.xlsx",
        "updates": [{"sheet": "Sheet1", "cell": "D1", "value": "Đã cập nhật"}],
    })
    assert source.read_bytes() == before
    checked = openpyxl.load_workbook(task_ctx.root / "output" / "new.xlsx", data_only=False)
    ws = checked["Sheet1"]
    assert checked.sheetnames == ["Sheet1", "Keep"]
    assert [ws[c].value for c in ("A1", "B1", "C1", "D1", "A3")] == [
        "000123", "=1+2", 12.5, "Đã cập nhật", "merged",
    ]
    assert ws["C1"].number_format == "0.00"
    assert str(next(iter(ws.merged_cells.ranges))) == "A3:B3"
    assert checked["Keep"]["A1"].value == "untouched"
    checked.close()

    result_file = task_ctx.root / "output" / "new.xlsx"
    saved = result_file.read_bytes()
    with pytest.raises(ValueError):
        await write_output(task_ctx, "/app/output/new.xlsx", "xlsx", {
            "source_path": "/app/files/template.xlsx",
            "updates": [{"sheet": "Sheet1", "cell": "B3", "value": "bad"}],
        })
    assert result_file.read_bytes() == saved


@pytest.mark.parametrize("update", [
    {"sheet": "Sheet1", "cell": "A0", "value": "invalid"},
    {"sheet": "Sheet1", "cell": "XFE1", "value": 2},
    {"sheet": "Sheet1", "cell": "A1048577", "value": 2},
    {"sheet": "Sheet1", "cell": "A1", "value": "text", "formula": True},
    {"sheet": "Unknown", "cell": "A1", "value": 2},
])
async def test_xlsx_rejects_invalid_updates(task_ctx, update):
    with pytest.raises(ValueError):
        await write_output(task_ctx, "/app/output/bad.xlsx", "xlsx", {
            "sheets": ["Sheet1"], "updates": [update],
        })
    assert not (task_ctx.root / "output" / "bad.xlsx").exists()
