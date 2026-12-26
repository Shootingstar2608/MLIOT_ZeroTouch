"""Validated JSON, CSV and XLSX output; all writes occur in the task."""
from ..contracts import ToolContext
from ._runtime import run_script

_WRITE = r'''
import csv
import math
import re

def keys(value, required, optional=()):
    if not isinstance(value, dict) or not set(required) <= value.keys() or (
        value.keys() - set(required) - set(optional)
    ):
        raise ValueError("Invalid fields: expected " + ", ".join(required))

def scalar(value):
    if not (value is None or isinstance(value, (str, bool, int, float))):
        raise ValueError("Table values must be JSON scalars")
    if isinstance(value, float) and not math.isfinite(value):
        raise ValueError("Non-finite numbers are not supported")
    return value

def write_json(path, data):
    with path.open("w", encoding="utf-8") as stream:
        json.dump(data, stream, ensure_ascii=False, indent=2, allow_nan=False)
        stream.write("\n")
    with path.open(encoding="utf-8") as stream:
        if json.load(stream) != data:
            raise ValueError("JSON verification failed")
    return {}

def write_csv(path, data):
    keys(data, ("headers", "rows"), ("delimiter", "encoding"))
    headers, rows = data["headers"], data["rows"]
    if not isinstance(headers, list) or not headers or not all(
            isinstance(h, str) for h in headers):
        raise ValueError("headers must be a nonempty list of strings")
    if not isinstance(rows, list) or any(
            not isinstance(row, list) or len(row) != len(headers) for row in rows):
        raise ValueError("All CSV rows must match the header width")
    delimiter = data.get("delimiter", ",")
    encoding = data.get("encoding", "utf-8")
    if not isinstance(delimiter, str) or len(delimiter) != 1 or delimiter in ('\r', '\n', '"', '\x00'):
        raise ValueError("Invalid CSV delimiter")
    if encoding not in ("utf-8", "utf-8-sig"):
        raise ValueError("CSV encoding must be utf-8 or utf-8-sig")
    expected = [[("" if item is None else str(scalar(item))) for item in row] for row in rows]
    with path.open("w", encoding=encoding, newline="") as stream:
        writer = csv.writer(stream, delimiter=delimiter)
        writer.writerow(headers)
        writer.writerows(expected)
    with path.open(encoding=encoding, newline="") as stream:
        if list(csv.reader(stream, delimiter=delimiter)) != [headers, *expected]:
            raise ValueError("CSV verification failed")
    return {"rows": len(rows), "columns": len(headers)}

def write_xlsx(path, data, target):
    keys(data, ("updates",), ("source_path", "sheets"))
    ensure_xlsx_dependencies()
    from openpyxl import Workbook, load_workbook
    from openpyxl.utils.cell import coordinate_to_tuple

    updates = data["updates"]
    if not isinstance(updates, list) or len(updates) > 2000:
        raise ValueError("updates must be a list of at most 2000 cells")
    source = data.get("source_path")
    expected = {}

    def validate_sheet(name):
        if (not isinstance(name, str) or not name or len(name) > 31 or
                any(char in name for char in "[]:*?/\\") or name.startswith("'") or name.endswith("'")):
            raise ValueError("Invalid Excel sheet name")

    for update in updates:
        keys(update, ("sheet", "cell", "value"), ("formula",))
        name, coordinate = update["sheet"], update["cell"]
        validate_sheet(name)
        if not isinstance(coordinate, str) or not re.fullmatch(r"[A-Za-z]{1,3}[1-9][0-9]{0,6}", coordinate):
            raise ValueError("Expected a single A1-style cell coordinate")
        coordinate = coordinate.upper()
        row, col = coordinate_to_tuple(coordinate)
        if row > 1048576 or col > 16384:
            raise ValueError("Cell coordinate outside Excel limits")
        if (name, coordinate) in expected:
            raise ValueError("Duplicate cell update")
        value = scalar(update["value"])
        if isinstance(value, str) and len(value) > 32767:
            raise ValueError("Cell text exceeds Excel limit")
        formula = update.get("formula", False)
        if type(formula) is not bool or (formula and (
                not isinstance(value, str) or not value.startswith("=") or len(value) <= 1)):
            raise ValueError("formula=true requires an Excel formula string")
        # Excel reloads a literal empty string as an empty cell.
        if value == "":
            value = None
        expected[name, coordinate] = (value, formula)

    if source is not None:
        if "sheets" in data:
            raise ValueError("sheets is only allowed when creating a workbook")
        source_path = task_path(source)
        if not source_path.is_file() or source_path.suffix.lower() != ".xlsx" or source_path == target:
            raise ValueError("Expected a separate existing .xlsx source")
        if target.exists() and source_path.samefile(target):
            raise ValueError("Output must not overwrite source")
        workbook = load_workbook(source_path, data_only=False)
    else:
        sheets = data.get("sheets", list(dict.fromkeys(name for name, _ in expected)) or ["Sheet1"])
        if not isinstance(sheets, list) or not sheets:
            raise ValueError("sheets must be a nonempty list")
        for sheet in sheets:
            validate_sheet(sheet)
        if len({s.casefold() for s in sheets}) != len(sheets):
            raise ValueError("Duplicate sheet name")
        workbook = Workbook()
        workbook.remove(workbook.active)
        for sheet in sheets:
            workbook.create_sheet(sheet)

    try:
        sheet_names = workbook.sheetnames
        for (name, coordinate), (value, formula) in expected.items():
            if name not in sheet_names:
                raise ValueError("Update refers to unknown sheet")
            cell = workbook[name][coordinate]
            cell.value = value
            if isinstance(value, str) and not formula:
                # Prevent automatic conversion of text beginning '=' or '#N/A'.
                cell.data_type = "s"
        workbook.save(path)
    finally:
        workbook.close()

    # Load with a file handle because the atomic temporary path may lack .xlsx suffix.
    with path.open("rb") as stream:
        checked = load_workbook(stream, data_only=False)
        try:
            if checked.sheetnames != sheet_names:
                raise ValueError("Workbook sheet verification failed")
            for (name, coordinate), (value, formula) in expected.items():
                cell = checked[name][coordinate]
                if (cell.value != value or (cell.data_type == "f") != formula or
                        isinstance(cell.value, bool) != isinstance(value, bool)):
                    raise ValueError("Workbook cell verification failed")
        finally:
            checked.close()
    return {"sheet_count": len(sheet_names), "written_cells": len(expected)}

def main(args):
    format_name = args["format_name"]
    data = args["data"]
    target = task_path(args["path"], write=True)
    if format_name not in ("json", "csv", "xlsx") or target.suffix.lower() != "." + format_name:
        raise ValueError("Output path extension must match json, csv or xlsx")
    if not isinstance(data, dict):
        raise ValueError("data must be a JSON object")
    with atomic_target(target) as temporary:
        if format_name == "json":
            metadata = write_json(temporary, data)
        elif format_name == "csv":
            metadata = write_csv(temporary, data)
        else:
            metadata = write_xlsx(temporary, data, target)
    return {
        "path": args["path"],
        "format": format_name,
        "validation": {"exists": True, "readable": True, **metadata},
    }
'''


async def write_output(ctx: ToolContext, path: str, format_name: str, data: dict) -> dict:
    """Create/verify output, or update explicitly addressed XLSX template cells."""
    if format_name not in {"json", "csv", "xlsx"}:
        raise ValueError("Unsupported output format")
    return await run_script(ctx, _WRITE, {"path": path, "format_name": format_name, "data": data})
