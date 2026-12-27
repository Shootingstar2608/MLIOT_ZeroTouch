"""Bounded, read-only workbook inspection through the task environment."""
import re

from ..contracts import ToolContext
from ._runtime import run_script


def workbook_edit_paths(instruction: str) -> tuple[str, str] | None:
    """Select single-workbook editing tasks with an explicit sheet preservation rule."""
    lowered = instruction.casefold()
    if (re.search(r"https?://|display\s*[:=]|(?:\.pdf|\.png|\.jpe?g|\.docx)\b", lowered)
            or not re.search(r"không\s+thêm\s+sheet|do not add sheets", lowered)):
        return None
    sources = set(re.findall(r"/app/files/[^`\s]+?\.xlsx\b", instruction, re.I))
    outputs = set(re.findall(r"/app/output/[^`\s]+?\.xlsx\b", instruction, re.I))
    if len(sources) == len(outputs) == 1:
        return next(iter(sources)), next(iter(outputs))
    return None


_INSPECT = r'''
from datetime import date, datetime, time, timedelta
from math import isfinite

def display_value(value):
    if isinstance(value, (datetime, date, time)):
        return value.isoformat(), False
    if isinstance(value, timedelta):
        return str(value), False
    if isinstance(value, float) and not isfinite(value):
        return str(value), False
    if value is None or isinstance(value, (bool, int, float)):
        return value, False
    # Keep the observation bounded even for cells containing huge strings.
    value = str(value)
    return value[:160], len(value) > 160

def main(args):
    path = task_path(args["path"])
    if path.suffix.lower() != ".xlsx" or not path.is_file():
        raise ValueError("Expected an existing .xlsx workbook")
    ensure_xlsx_dependencies()
    from openpyxl import load_workbook
    from openpyxl.chartsheet import Chartsheet
    from openpyxl.utils.cell import get_column_letter, range_boundaries

    workbook = load_workbook(path, data_only=False)
    try:
        sheet_names = workbook.sheetnames
        selected = args["sheet"]
        if selected is not None and selected not in sheet_names:
            raise ValueError("Unknown workbook sheet")
        if args["cell_range"]:
            if selected is None:
                raise ValueError("cell_range requires a sheet")
            if isinstance(workbook[selected], Chartsheet):
                raise ValueError("cell_range requires a worksheet with cells")
            bounds = range_boundaries(args["cell_range"])
            if (any(x is None for x in bounds) or
                    not (1 <= bounds[0] <= bounds[2] <= 16384 and
                         1 <= bounds[1] <= bounds[3] <= 1048576)):
                raise ValueError("Expected a bounded A1-style cell range")
        else:
            bounds = None

        names = [selected] if selected is not None else sheet_names[:50]
        result = {
            "path": args["path"],
            "sheet_count": len(sheet_names),
            "sheets": [],
            "truncated": selected is None and len(names) < len(sheet_names),
        }
        cells_left = 300
        text_left = 9000
        previews_left = 3
        for name in names:
            ws = workbook[name]
            info = {
                "name": name,
                "max_row": None,
                "max_column": None,
                "merged_ranges": [],
                "merged_ranges_truncated": False,
                "preview": [],
                "cell_types": [],
                "number_formats": {},
                "preview_range": None,
                "truncated": False,
            }
            result["sheets"].append(info)
            if isinstance(ws, Chartsheet):
                info["sheet_type"] = "chartsheet"
                continue

            merges = sorted(str(r) for r in ws.merged_cells.ranges)
            info.update(
                max_row=ws.max_row,
                max_column=ws.max_column,
                merged_ranges=merges[:15],
                merged_ranges_truncated=len(merges) > 15,
            )
            # Return dimensions for additional worksheets; callers can select one.
            if previews_left <= 0 or cells_left <= 0 or text_left <= 0:
                info["truncated"] = True
                result["truncated"] = True
                continue
            previews_left -= 1
            c1, r1, c2, r2 = bounds or (1, 1, ws.max_column, ws.max_row)
            end_col = min(c2, c1 + args["max_columns"] - 1, c1 + cells_left - 1)
            end_row = min(r2, r1 + args["max_rows"] - 1)
            width = end_col - c1 + 1
            clipped = end_col < c2 or end_row < r2
            for row in ws.iter_rows(min_row=r1, max_row=end_row,
                                    min_col=c1, max_col=end_col):
                if cells_left < width:
                    clipped = True
                    break
                values, types, formats = [], [], {}
                for cell in row:
                    value, shortened = display_value(cell.value)
                    clipped |= shortened
                    values.append(value)
                    types.append("empty" if value is None else cell.data_type)
                    if cell.number_format != "General":
                        formats[cell.coordinate] = cell.number_format[:100]
                cost = len(json.dumps([values, types, formats], ensure_ascii=False))
                if cost > text_left:
                    clipped = True
                    break
                info["preview"].append(values)
                info["cell_types"].append(types)
                info["number_formats"].update(formats)
                cells_left -= width
                text_left -= cost
            if info["preview"]:
                info["preview_range"] = (
                    f"{get_column_letter(c1)}{r1}:"
                    f"{get_column_letter(end_col)}{r1 + len(info['preview']) - 1}"
                )
            info["truncated"] = clipped or info["merged_ranges_truncated"]
            result["truncated"] |= info["truncated"]
        return result
    finally:
        workbook.close()
'''


async def inspect_workbook(
    ctx: ToolContext,
    path: str,
    *,
    sheet: str | None = None,
    cell_range: str | None = None,
    max_rows: int = 8,
    max_columns: int = 10,
) -> dict:
    """Return sheet metadata, a bounded preview and original cell types."""
    if type(max_rows) is not int or not 1 <= max_rows <= 50:
        raise ValueError("max_rows must be between 1 and 50")
    if type(max_columns) is not int or not 1 <= max_columns <= 30:
        raise ValueError("max_columns must be between 1 and 30")
    if cell_range is not None and (not cell_range or sheet is None):
        raise ValueError("A nonempty cell_range requires a sheet")
    return await run_script(ctx, _INSPECT, {
        "path": path, "sheet": sheet, "cell_range": cell_range,
        "max_rows": max_rows, "max_columns": max_columns,
    })
