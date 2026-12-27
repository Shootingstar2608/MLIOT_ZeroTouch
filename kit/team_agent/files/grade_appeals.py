"""Read unique appeal statuses before applying a sequential workbook edit."""
from ..contracts import ToolContext
from ..model_client import VNPTModelClient
from ._runtime import run_script
from .grouped_revenue import classify_notes
from .xlsx_cells import XLSX_CELLS


def supports_grade_appeals(instruction: str) -> bool:
    return all(token in instruction.casefold() for token in (
        "phiếu phúc khảo", "kt45", "ngày muộn nhất", "lần lượt theo đúng thứ tự",
    ))


_SCRIPT = XLSX_CELLS + r'''
def main(args):
    with ZipFile(task_path(args["source"])) as archive:
        workbook = XlsxCells(archive)
        sheet = workbook.worksheet("Phiếu phúc khảo")
        rows = list(workbook.rows(sheet, "D"))
        if not rows or rows[0] != (1, ("Trạng thái",)):
            raise ValueError("Missing appeal status column")
        return {"notes": sorted({value for row, (value,) in rows if row > 1 and isinstance(value, str) and value})}
'''


async def read_appeal_statuses(ctx: ToolContext, model: VNPTModelClient, source: str) -> dict:
    notes = (await run_script(ctx, _SCRIPT, {"source": source}))["notes"]
    return await classify_notes(
        model, notes,
        "Phân loại trạng thái hiệu lực của phiếu phúc khảo. ap_dung: đã được duyệt, chấp thuận, "
        "đã ký đồng ý, giữ hiệu lực điều chỉnh, hoặc yêu cầu hủy bị bác và việc sửa điểm được chấp thuận. "
        "bo: còn chờ, chỉ đề nghị, chưa đủ chữ ký, tạm hoãn, bị từ chối, yêu cầu sửa điểm bị bác, "
        "rút đơn, trả lại hoặc đã hủy. Xác định đối tượng bị bác là yêu cầu sửa điểm hay yêu cầu hủy.",
        ("ap_dung", "bo"),
    )
