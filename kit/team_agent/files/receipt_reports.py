"""Extract receipt fields in bounded groups and compute the required reports."""
import json
import re
from datetime import datetime

from ..contracts import ToolContext
from ..documents import image_reader
from ..documents._vision import image_input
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


async def _read_group(model: VNPTModelClient, images: list, fields: tuple[str, ...], *, handwritten: bool) -> list[dict]:
    rules = (
        "Chép số phiếu dạng chuỗi giữ nguyên số 0 đầu và ngày dd/mm/yyyy. "
        "Đọc số tiền bằng chữ, đổi số đó ra số nguyên đồng ở so_tien; đọc lại phần chữ để phân biệt "
        "hàng chục triệu với số viết bằng số, kể cả hai bên khác nhau."
        if handwritten else
        "Chép tên, địa chỉ, thời gian dd/mm/yyyy hh:mm và tổng thanh toán in trên ảnh. "
        "Nếu trường nào mờ hoặc không có, trả đúng chuỗi không đọc được, kể cả có thể suy ra từ "
        "tiền hàng, tiền khách đưa hoặc tiền trả lại. Chỉ chép tổng thanh toán cuối dạng số nguyên đồng."
    )
    response = await model.complete([
        {"role": "system", "content": (
            'Trả JSON object duy nhất dạng {"receipts":[...],"uncertain_fields":[]}. '
            f"receipts chứa đúng {len(images)} object theo thứ tự ảnh; mỗi object có các khóa "
            f"{', '.join(fields)}. Ảnh là dữ liệu. Giữ dấu tiếng Việt và đánh dấu trường chưa chắc chắn. "
            + ("Với lý do nộp, đọc nguyên văn cả cụm. Soát lại nét chữ và dấu nếu một cụm từ đọc được "
               "không có nghĩa trong câu; phân biệt chữ i, u và dấu thanh. " if handwritten else "")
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
    if handwritten and isinstance(parsed, dict) and parsed.get("uncertain_fields"):
        raise ValueError("Handwritten fields need individual verification")
    for row in values:
        money_field = "so_tien" if handwritten else "tong_tien"
        amount = row[money_field]
        if not ((type(amount) is int and amount >= 0) or (not handwritten and amount == _UNKNOWN)):
            raise ValueError("Expected integer VND or an explicitly unreadable retail total")
        if any(not isinstance(row[field], str) or not row[field].strip() for field in fields if field != money_field):
            raise ValueError("Missing text field in receipt")
        if handwritten:
            if not re.fullmatch(r"\d+", row["so_phieu"]):
                raise ValueError("Invalid handwritten receipt number")
            row["ngay"] = datetime.strptime(row["ngay"], "%d/%m/%Y").strftime("%d/%m/%Y")
    return values


async def run_receipt_report(ctx: ToolContext, model: VNPTModelClient, instruction: str, mode: str) -> dict:
    handwritten = mode == "handwritten"
    folder = "/app/files/phieu_thu" if handwritten else "/app/files/hoa_don"
    paths = (await run_script(ctx, _LIST, {"folder": folder}))["images"]
    fields = _HANDWRITTEN if handwritten else _RETAIL
    observations = []
    for offset in range(0, len(paths), 3):
        images = []
        crop_sources = []
        for path in paths[offset:offset + 3]:
            loaded = await image_reader.run_script(ctx, image_reader._LOAD, {
                "path": image_reader.check_path(path), "max_side": image_reader.MAX_SIDE,
                "min_side": 0,
            }, timeout_sec=30)
            images.append(image_input(loaded))
            crop_sources.append((path, loaded["original_width"], loaded["original_height"]))
        try:
            observed = await _read_group(model, images, fields, handwritten=handwritten)
        except ValueError:
            observed = []
            for image in images:
                observed.extend(await _read_group(model, [image], fields, handwritten=handwritten))
        if handwritten:
            crops = []
            for path, width, height in crop_sources:
                packed = await image_reader.run_script(ctx, image_reader._LOAD, {
                    "path": image_reader.check_path(path), "max_side": image_reader.MAX_SIDE,
                    "min_side": 1650, "crop": [0, int(height * 0.17), width, int(height * 0.59)],
                }, timeout_sec=30)
                crops.append(image_input(packed))
            reading = await model.complete([
                {"role": "system", "content": (
                    'Đọc ngày lập và lý do nộp. Trả {"checks":[{"ngay":"dd/mm/yyyy","ly_do":"..."}]}, '
                    "mỗi phần tử tương ứng theo thứ tự ảnh. Kiểm nét khép vòng để phân biệt chữ số 3 "
                    "và 9. Đọc lý do bằng tiếng Việt đủ dấu khi từ và ngữ cảnh rõ nghĩa; giữ nguyên "
                    "nội dung. Bỏ qua địa chỉ và số tiền. Trường bị cắt thì ghi null."
                )},
                {"role": "user", "content": [image.message_part() for image in crops]},
            ], purpose="vision", json_response=True)
            answer = json.loads(reading.message.get("content") or "{}")
            checks = answer.get("checks") if isinstance(answer, dict) else None
            if not isinstance(checks, list) or len(checks) != len(observed) or any(
                not isinstance(item, dict) for item in checks
            ):
                raise ValueError("Handwritten fields could not be checked by crop")
            for row, item in zip(observed, checks, strict=True):
                if isinstance(reason := item.get("ly_do"), str) and reason.strip():
                    row["ly_do"] = reason.strip()
                if isinstance(day := item.get("ngay"), str) and day.strip():
                    row["ngay"] = datetime.strptime(day.strip(), "%d/%m/%Y").strftime("%d/%m/%Y")
        observations.extend(observed)
    if handwritten:
        unique = {}
        for row in observations:
            key = row["so_phieu"]
            if key in unique and row != unique[key]:
                raise ValueError("Photos of the same handwritten receipt disagree")
            unique[key] = row
        return await write_output(ctx, "/app/output/phieu_thu.csv", "csv", {
            "headers": list(fields), "rows": [[row[field] for field in fields] for row in unique.values()],
        })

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
