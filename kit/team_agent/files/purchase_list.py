"""Filter a text-layer purchase list while preserving product names verbatim."""
import re

from ..contracts import ToolContext
from ..documents.pdf_reader import read_pdf
from ._runtime import run_script


def purchase_list_filter(instruction: str) -> tuple[int, int, int] | None:
    if not all(value in instruction for value in (
        "/app/files/danh_sach.pdf", "/app/output/ket_qua.csv", "ma,ten,gia", "Không cần dòng tiêu đề",
    )):
        return None
    match = re.search(r"ngày mua trong tháng (\d{1,2})/(\d{4}) và số lượng từ (\d+) trở lên", instruction, re.I)
    return tuple(map(int, match.groups())) if match else None


_ROW = re.compile(r"^\s*(\S+)\s+(.+?)\s{2,}(\d+)\s+(\d{2})/(\d{2})/(\d{4})\s+([\d.]+)\s*đ\s*$")


def filter_purchase_rows(text: str, criteria: tuple[int, int, int]) -> list[list]:
    month, year, minimum = criteria
    records = []
    pages = 0
    headers = 0
    for line in text.splitlines():
        if not line.strip():
            continue
        if re.fullmatch(r"\[Trang \d+ \| text_layer\]", line):
            pages += 1
            continue
        if all(label in line for label in ("Mã", "Tên hàng", "Số lượng", "Ngày mua", "Thành tiền")):
            headers += 1
            continue
        if line.strip().startswith("DANH SÁCH HÀNG HÓA MUA SẮM NĂM ") or re.fullmatch(r"\s*Trang \d+\s*", line):
            continue
        match = _ROW.fullmatch(line)
        if not match:
            raise ValueError("Unsupported or incomplete purchase list row")
        code, name, quantity, _, item_month, item_year, amount = match.groups()
        if (int(item_month), int(item_year)) == (month, year) and int(quantity) >= minimum:
            records.append([code, name, int(amount.replace(".", ""))])
    if not headers or not pages:
        raise ValueError("Purchase list table header is missing")
    return records


_WRITE = r'''
import csv

def main(args):
    rows = args["rows"]
    with atomic_target(task_path("/app/output/ket_qua.csv", write=True)) as target:
        with target.open("w", encoding="utf-8", newline="") as handle:
            csv.writer(handle).writerows(rows)
        with target.open(encoding="utf-8", newline="") as handle:
            if list(csv.reader(handle)) != [[str(value) for value in row] for row in rows]:
                raise ValueError("Purchase list CSV failed reopening")
    return {"rows": len(rows)}
'''


async def run_purchase_list(ctx: ToolContext, criteria: tuple[int, int, int]) -> dict:
    document = await read_pdf(ctx, "/app/files/danh_sach.pdf")
    if document["unread_count"] or document["uncertain_fields"] or any(
        page["methods"] != ["text_layer"] for page in document["pages"]
    ):
        raise ValueError("Purchase list must have a complete readable text layer")
    rows = filter_purchase_rows(document["text"], criteria)
    return await run_script(ctx, _WRITE, {"rows": rows})
