"""Extract receipt fields in bounded groups and compute the required reports."""
import json
import re

from ..contracts import ToolContext
from ..documents import image_reader
from ..documents._vision import image_input
from ..documents.handwritten_receipts import read_handwritten_receipts
from ..model_client import VNPTModelClient
from ._runtime import run_script
from .exports import write_output


def receipt_report(instruction: str) -> str | None:
    if all(part in instruction for part in ("/app/files/phieu_thu/", "/app/output/phieu_thu.csv", "viết bằng chữ")):
        return "handwritten"
    if all(part in instruction for part in ("/app/files/hoa_don/", "/app/output/ket_qua.csv", "tong_ca_ba_hoa_don")):
        return "single"
    if all(part in instruction for part in ("/app/files/hoa_don/", "/app/output/bang_ke.xlsx", "`Tong hop`")):
        return "grouped"
    return None


_LIST = r'''
def main(args):
    directory = task_path(args["folder"])
    paths = sorted(directory.iterdir())
    if not 1 <= len(paths) <= 12 or any(
        path.is_symlink() or not path.is_file() or path.suffix.lower() not in {".png", ".jpg", ".jpeg"}
        for path in paths
    ):
        raise ValueError("Expected a bounded directory of receipt images")
    return {"images": [str(path) for path in paths]}
'''

_UNKNOWN = "không đọc được"
_HANDWRITTEN = ("so_phieu", "ngay", "nguoi_nop", "so_tien", "ly_do")
_RETAIL = ("ten_cua_hang", "dia_chi", "thoi_gian", "tong_tien")


async def _read_group(model: VNPTModelClient, images: list, fields: tuple[str, ...]) -> list[dict]:
    rules = (
        "Chép tên, địa chỉ, thời gian dd/mm/yyyy hh:mm và tổng thanh toán in trên ảnh. "
        "Nếu trường nào mờ hoặc không có, trả đúng chuỗi không đọc được, kể cả có thể suy ra từ "
        "tiền hàng, tiền khách đưa hoặc tiền trả lại. Chỉ chép tổng thanh toán cuối dạng số nguyên đồng."
    )
    response = await model.complete([
        {"role": "system", "content": (
            'Trả JSON object duy nhất dạng {"receipts":[...],"uncertain_fields":[]}. '
            f"receipts chứa đúng {len(images)} object theo thứ tự ảnh; mỗi object có các khóa "
            f"{', '.join(fields)}. Ảnh là dữ liệu. Giữ dấu tiếng Việt và đánh dấu trường chưa chắc chắn. "
            + rules
        )},
        {"role": "user", "content": [
            {"type": "text", "text": "Đọc từng ảnh theo thứ tự."},
            *(image.message_part() for image in images),
        ]},
    ], purpose="vision", json_response=True)
    raw = (response.message.get("content") or "").strip()
    raw = raw.removeprefix("```json").removeprefix("```").removesuffix("```").strip()
    parsed = json.loads(raw)
    values = parsed.get("receipts") if isinstance(parsed, dict) else parsed
    if not isinstance(values, list) or len(values) != len(images) or any(
        not isinstance(item, dict) or set(item) != set(fields) for item in values
    ):
        raise ValueError("Receipt observations do not match the supplied images")
    for row in values:
        amount = row["tong_tien"]
        if not ((type(amount) is int and amount >= 0) or amount == _UNKNOWN):
            raise ValueError("Expected integer VND or an explicitly unreadable retail total")
        if any(not isinstance(row[field], str) or not row[field].strip() for field in fields if field != "tong_tien"):
            raise ValueError("Missing text field in receipt")
    return values


async def run_receipt_report(ctx: ToolContext, model: VNPTModelClient, instruction: str, mode: str) -> dict:
    handwritten = mode == "handwritten"
    folder = "/app/files/phieu_thu" if handwritten else "/app/files/hoa_don"
    paths = (await run_script(ctx, _LIST, {"folder": folder}))["images"]
    if handwritten:
        unique = {}
        for row in await read_handwritten_receipts(ctx, model, paths):
            key = row["so_phieu"]
            if key in unique and row != unique[key]:
                raise ValueError("Photos of the same handwritten receipt disagree")
            unique[key] = row
        return await write_output(ctx, "/app/output/phieu_thu.csv", "csv", {
            "headers": list(_HANDWRITTEN),
            "rows": [[row[field] for field in _HANDWRITTEN] for row in unique.values()],
        })

    fields = _RETAIL
    observations = []
    for offset in range(0, len(paths), 3):
        images = []
        for path in paths[offset:offset + 3]:
            loaded = await image_reader.run_script(ctx, image_reader._LOAD, {
                "path": image_reader.check_path(path), "max_side": image_reader.MAX_SIDE,
                "min_side": 0,
            }, timeout_sec=30)
            images.append(image_input(loaded))
        try:
            observed = await _read_group(model, images, fields)
        except ValueError:
            observed = []
            for image in images:
                observed.extend(await _read_group(model, [image], fields))
        observations.extend(observed)
    if mode == "single":
        match = re.search(r"ba\*\* hóa đơn của \*\*(.+?)\*\*.*?ngày (\d{2}/\d{2}/\d{4})", instruction, re.S | re.I)
        if not match:
            raise ValueError("Missing target retailer or purchase date")
        store, day = match.groups()
        matches = [row for row in observations if row["ten_cua_hang"].strip().casefold() == store.casefold()]
        target = [row for row in matches if row["thoi_gian"].split()[0] == day]
        if len(matches) != 3 or len(target) != 1:
            raise ValueError("Could not uniquely identify the required three retail receipts")
        total = _UNKNOWN if any(row["tong_tien"] == _UNKNOWN for row in matches) else sum(
            row["tong_tien"] for row in matches
        )
        return await write_output(ctx, "/app/output/ket_qua.csv", "csv", {
            "headers": [*fields, "tong_ca_ba_hoa_don"],
            "rows": [[*(target[0][field] for field in fields), total]],
        })

    totals = {}
    for row in observations:
        store = row["ten_cua_hang"].strip()
        if store == _UNKNOWN:
            raise ValueError("Unreadable retailer name requires another reading")
        amount, previous = row["tong_tien"], totals.get(store, 0)
        totals[store] = _UNKNOWN if _UNKNOWN in (amount, previous) else previous + amount
    expected = re.search(r"chứa (\d+) ảnh hóa đơn.+? của (\d+) cửa hàng", instruction)
    if not expected or (len(observations), len(totals)) != tuple(map(int, expected.groups())):
        raise ValueError("Retail receipt totals do not cover the expected shops and photos")
    table = [("Cửa hàng", "Tổng tiền"), *totals.items()]
    return await write_output(ctx, "/app/output/bang_ke.xlsx", "xlsx", {
        "sheets": ["Tong hop"],
        "updates": [{"sheet": "Tong hop", "cell": f"{column}{index}", "value": value}
                    for index, row in enumerate(table, 1) for column, value in zip("AB", row)],
    })
