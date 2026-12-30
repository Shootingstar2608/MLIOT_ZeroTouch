"""Extract receipt fields in bounded groups and compute the required reports."""
import json
import re
import unicodedata
from datetime import datetime
from difflib import SequenceMatcher
from itertools import product

from ..contracts import ModelProtocolError, ToolContext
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
_HANDWRITTEN_LINES = {
    "so_phieu": (.18, .32),
    "ngay": (.18, .32),
    "nguoi_nop": (.26, .39),
    "ly_do": (.40, .55),
    "so_tien": (.50, .74),
}
_RECEIPT_PHRASES = (
    "thu tiền", "nộp tiền", "hoàn lại tiền", "hoàn trả tiền", "chi phí", "tiền mặt",
    "tiền bán máy", "tiền bán hàng", "đặt cọc", "văn phòng phẩm",
)
_DIGITS = {
    "không": 0, "một": 1, "mốt": 1, "hai": 2, "ba": 3, "bốn": 4, "tư": 4,
    "năm": 5, "lăm": 5, "sáu": 6, "bảy": 7, "bẩy": 7, "tám": 8, "chín": 9,
}
_SCALES = {
    "tỷ": 10**9, "tỉ": 10**9, "triệu": 10**6, "triều": 10**6, "trieu": 10**6,
    "nghìn": 1000, "ngàn": 1000,
}
_COMMON_NAME_MARKS = {"ngoc": "Ngọc", "thi": "Thị"}


def _restore_common_name_marks(value: str) -> str:
    words = value.split()
    return " ".join(_COMMON_NAME_MARKS.get(word.casefold(), word) for word in words)


def _name_key(value: str) -> tuple[str, ...]:
    decomposed = unicodedata.normalize("NFD", value.casefold().replace("đ", "d"))
    return tuple("".join(char for char in word if not unicodedata.combining(char))
                 for word in decomposed.split())


def _known_name_mark(value: str) -> bool:
    folded = value.casefold()
    return folded in _COMMON_NAME_MARKS or folded in {mark.casefold() for mark in _COMMON_NAME_MARKS.values()}


def _confirmed_crop_day(primary: object, confirmation: object,
                        contextual_confirmation: object = None) -> int | None:
    """Resolve crop reads without trusting an unconfirmed disagreement."""
    if type(primary) is not int or not 1 <= primary <= 31:
        return None
    if confirmation == primary or type(confirmation) is not int or not 1 <= confirmation <= 31:
        return primary
    if contextual_confirmation == primary:
        return primary
    return None


def _merge_name_crop(initial: str, checked: str, reading: str,
                     confirming_reading: str | None = None) -> str:
    candidates = [initial.split(), checked.split(), reading.split()]
    if confirming_reading:
        candidates.append(confirming_reading.split())
    if len(candidates[0]) < 3 or len({len(words) for words in candidates}) != 1:
        return checked
    keys = [list(map(_name_key, words)) for words in candidates]
    if any(row[0] != keys[0][0] for row in keys[1:]):
        return checked
    merged = []
    for index in range(len(candidates[0])):
        tokens = [words[index] for words in candidates]
        normalized = [row[index] for row in keys]
        if normalized[0] == normalized[1]:
            chosen = tokens[2] if _known_name_mark(tokens[2]) else tokens[0]
        elif confirming_reading and normalized[-2] == normalized[-1]:
            chosen = tokens[-1]
        elif normalized[2] == normalized[0]:
            chosen = tokens[0]
        elif normalized[2] == normalized[1]:
            chosen = tokens[1]
        else:
            chosen = tokens[0]
            if confirming_reading and normalized[2] == normalized[3]:
                chosen = tokens[2]
        if _known_name_mark(tokens[2]) and not confirming_reading:
            chosen = tokens[2]
        merged.append(chosen)
    return _restore_common_name_marks(" ".join(merged))


def _name_crop_needs_confirmation(initial: str, checked: str, crop: str) -> bool:
    first, second, focused = map(_name_key, (initial, checked, crop))
    return len(first) == len(second) == len(focused) and any(
        focused[index] not in {first[index], second[index]}
        for index in range(len(first))
    )


def _retail_total_is_uncertain(fields, position: int, group_size: int) -> bool:
    """Honor model-marked uncertainty for a retail total, including indexed group fields."""
    for field in fields:
        value = str(field).casefold().replace("tổng", "tong")
        if not any(marker in value for marker in ("tong_tien", "tong tien", "total", "amount")):
            continue
        ordinals = []
        for first, second in re.findall(
            r"(?:hóa đơn|receipt)\s*(?:thứ\s*)?(\d+)|thứ\s+(\d+)", value
        ):
            if first or second:
                ordinals.append(int(first or second))
        if not ordinals or position + 1 in ordinals:
            return True
    return False


def _amount_from_words(value):
    if not isinstance(value, str):
        raise ValueError("Missing handwritten amount in words")
    value = unicodedata.normalize("NFC", value.casefold())
    value = re.sub(r"\s+(?:đồng(?: chẵn)?|vnđ|vnd)\s*[.,]?$", "", value.strip())
    tokens = value.split()
    if not tokens:
        raise ValueError("Empty handwritten amount")
    total, group, last_scale = 0, [], float("inf")

    def read_group(words):
        digits = []
        for word in words:
            if word in _DIGITS:
                digits.append(str(_DIGITS[word]))
            elif word in ("trăm", "mươi", "mười", "lẻ", "linh"):
                digits.append(word)
            else:
                raise ValueError("Unrecognized amount word")
        match = re.fullmatch(r"(?:(\d) trăm(?: (?:lẻ|linh))? ?)?(?:(?:(\d) mươi|(mười)) ?)?(\d)?",
                             " ".join(digits))
        if not match or not any(match.groups()):
            raise ValueError("Unsupported amount group")
        hundreds, tens, teen, units = match.groups()
        return int(hundreds or 0) * 100 + (10 if teen else 10 * int(tens or 0)) + int(units or 0)

    for token in tokens:
        if token in _SCALES:
            scale = _SCALES[token]
            if scale >= last_scale:
                raise ValueError("Amount scales are out of order")
            total += read_group(group) * scale
            group, last_scale = [], scale
        else:
            group.append(token)
    return total + (read_group(group) if group else 0)


def _reconcile_reason(initial: str, checked: str, focused: str) -> str:
    readings = [text.split() for text in (focused, checked, initial)]
    if len({len(words) for words in readings}) != 1:
        base = max(readings, key=len)
        if max(map(len, readings)) - min(map(len, readings)) > 2:
            return focused
        aligned = []
        for words in readings:
            values = [""] * len(base)
            for tag, a, b, c, d in SequenceMatcher(
                None, [word.casefold() for word in base], [word.casefold() for word in words],
                autojunk=False,
            ).get_opcodes():
                if tag == "insert" or d - c > b - a:
                    return focused
                if tag in ("equal", "replace"):
                    values[b-(d-c):b] = words[c:d]
            aligned.append(values)
        readings = aligned
    choices = [tuple({word.casefold(): word for word in reversed(words)}.values())
               for words in zip(*readings, strict=True)]
    if sum(len(words) > 1 for words in choices) > 3:
        return focused

    def score(words):
        phrase = " " + " ".join(word for word in words if word).casefold() + " "
        return sum(f" {term} " in phrase for term in _RECEIPT_PHRASES)

    candidates = list(product(*choices))
    best = max(map(score, candidates))
    winners = [words for words in candidates if score(words) == best]
    if best > score(readings[0]):
        for text, words in zip((focused, checked, initial), readings, strict=True):
            if score(words) == best:
                return text
        if len(winners) == 1:
            return " ".join(word for word in winners[0] if word)
    return focused


async def _read_group(model: VNPTModelClient, images: list, fields: tuple[str, ...], *,
                      handwritten: bool, model_name: str | None = None,
                      return_uncertain: bool = False) -> list[dict] | tuple[list[dict], set[str]]:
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
    ], purpose="vision", json_response=True, **({"model_name": model_name} if model_name else {}))
    raw = (response.message.get("content") or "").strip()
    raw = raw.removeprefix("```json").removeprefix("```").removesuffix("```").strip()
    parsed = json.loads(raw)
    values = parsed.get("receipts") if isinstance(parsed, dict) else parsed
    uncertain = parsed.get("uncertain_fields", []) if isinstance(parsed, dict) else []
    if isinstance(values, list):
        for item in values:
            if isinstance(item, dict) and "ly_do_nop" in item and "ly_do" not in item:
                item["ly_do"] = item.pop("ly_do_nop")
    if not isinstance(values, list) or len(values) != len(images) or any(
        not isinstance(item, dict) or set(item) != set(fields) for item in values
    ):
        raise ValueError("Receipt observations do not match the supplied images")
    if not isinstance(uncertain, list) or any(not isinstance(field, str) for field in uncertain):
        raise ValueError("Invalid receipt uncertainty fields")
    if handwritten and len(images) > 1 and uncertain:
        raise ValueError("Handwritten fields need individual verification")
    for row in values:
        money_field = "so_tien" if handwritten else "tong_tien"
        amount = row[money_field]
        if handwritten and isinstance(amount, str) and re.fullmatch(r"[0-9]{1,15}", amount.strip()):
            amount = row[money_field] = int(amount)
        if not ((type(amount) is int and amount >= 0) or (not handwritten and amount == _UNKNOWN)):
            raise ValueError("Expected integer VND or an explicitly unreadable retail total")
        if any(not isinstance(row[field], str) or not row[field].strip() for field in fields if field != money_field):
            raise ValueError("Missing text field in receipt")
        if handwritten:
            if not re.fullmatch(r"\d+", row["so_phieu"]):
                raise ValueError("Invalid handwritten receipt number")
            row["ngay"] = datetime.strptime(row["ngay"], "%d/%m/%Y").strftime("%d/%m/%Y")
    return (values, set(uncertain)) if return_uncertain else values


async def _verify_handwritten(model, initial, close, source, *, read_crop=None,
                              uncertain_fields=frozenset()):
    try:
        (checked_rows, checked_uncertain) = await _read_group(
            model, [source], _HANDWRITTEN, handwritten=True,
            model_name="vnptai-hackathon-2026/v-pro", return_uncertain=True,
        )
        checked, = checked_rows
    except (ValueError, ModelProtocolError):
        checked, checked_uncertain = await _read_group(
            model, [source], _HANDWRITTEN, handwritten=True, return_uncertain=True,
        )
        checked, = checked
    confirmed = set()
    uncertain_fields = set(uncertain_fields) | checked_uncertain
    if read_crop is not None and (
        checked["so_phieu"] != initial["so_phieu"] or "so_phieu" in uncertain_fields
    ):
        number_crop = await read_crop(.18, .32)

        async def read_number(model_name):
            response = await model.complete([
                {"role": "system", "content": (
                    'Đọc riêng đúng số phiếu viết tay ở đầu ảnh cắt. Giữ đủ số 0 đầu. '
                    'Trả {"so_phieu":"dddd"}; chỉ ghi các chữ số nhìn thấy, không đoán.'
                )},
                {"role": "user", "content": [number_crop.message_part()]},
            ], purpose="vision", json_response=True, retry_until_deadline=True,
               model_name=model_name)
            try:
                value = json.loads(response.message.get("content") or "{}").get("so_phieu")
            except (AttributeError, ValueError):
                return None
            return value if isinstance(value, str) and re.fullmatch(r"\d{3,8}", value) else None

        crop_number = await read_number("vnptai-hackathon-2026/v-flash")
        if crop_number in (initial["so_phieu"], checked["so_phieu"]):
            checked["so_phieu"] = crop_number
            confirmed.add("so_phieu")
        elif crop_number:
            confirmation_number = await read_number("vnptai-hackathon-2026/v-pro")
            if confirmation_number == crop_number:
                checked["so_phieu"] = crop_number
                confirmed.add("so_phieu")
    check_name = (read_crop is not None or checked["nguoi_nop"] != initial["nguoi_nop"]
                  or "nguoi_nop" in uncertain_fields)
    if read_crop is not None:
        amount = await read_crop(.51, .73)
        parts = [{"type": "text", "text": "Ảnh 1: dòng Viết bằng chữ."}, amount.message_part()]
        if check_name:
            payer = await read_crop(.265, .345, left=.22, right=.85)
            parts += [{"type": "text", "text": "Ảnh 2: dòng Họ và tên người nộp."}, payer.message_part()]
            parts += [
                {"type": "text", "text": "Ảnh 3: toàn phiếu để đối chiếu nét chữ của người nộp."},
                source.message_part(),
                {"type": "text", "text": "Hai cách đọc họ tên cần đối chiếu từng chữ theo nét ảnh: "
                 + json.dumps([initial["nguoi_nop"], checked["nguoi_nop"]], ensure_ascii=False)},
            ]
        day_image = await read_crop(.19, .29, left=.28, right=.47)
        parts += [
            {"type": "text", "text": "Ảnh cuối: chỉ đọc ngày trong tháng ngay sau chữ Ngày."},
            day_image.message_part(),
        ]
        focused = await model.complete([
            {"role": "system", "content": (
                'Trả JSON {"so_tien_chu":"...","nguoi_nop":"...","day":9}. Với ảnh 1 chép NGUYÊN VĂN '
                'dòng số tiền viết bằng chữ, đi theo nét mực, giữ nguyên thứ tự các từ chỉ hàng chục '
                'và đơn vị. Bỏ qua dãy số in/viết bằng chữ số và các nhãn. Không chuyển ra số. '
                'Chỉ khi ảnh có nhãn dòng Họ tên người nộp, chép đầy đủ họ tên có dấu. '
                'day là ngày trong tháng từ ảnh cuối. Phân biệt 9 có vòng kín và đuôi với 3 hở bên trái. '
                'Trường không đọc được hoặc không có ảnh ghi null.'
            )},
            {"role": "user", "content": parts},
        ], purpose="vision", json_response=True, retry_until_deadline=True,
           model_name="vnptai-hackathon-2026/v-pro")
        try:
            value = json.loads(focused.message.get("content") or "{}")
        except ValueError:
            value = {}
        if isinstance(value, dict):
            day = value.get("day")
            observed_days = {
                datetime.strptime(row["ngay"], "%d/%m/%Y").day
                for row in (initial, checked)
            }
            if type(day) is int and day in observed_days:
                try:
                    date = datetime.strptime(initial["ngay"], "%d/%m/%Y").replace(day=day)
                except ValueError:
                    pass
                else:
                    checked["ngay"] = date.strftime("%d/%m/%Y")
                    confirmed.add("ngay")
            elif type(day) is int and 1 <= day <= 31 and read_crop is not None:
                day_crop = await read_crop(.19, .29, left=.28, right=.47)
                day_answer = await model.complete([
                    {"role": "system", "content": (
                        'Đọc riêng ngày trong tháng ngay sau chữ in "Ngày". Trả {"day": số nguyên}; '
                        'chữ 9 có vòng kín phía trên và đuôi, chữ 3 hở bên trái.'
                    )},
                    {"role": "user", "content": [day_crop.message_part()]},
                ], purpose="vision", json_response=True, retry_until_deadline=True,
                   model_name="vnptai-hackathon-2026/v-pro")
                try:
                    day_check = json.loads(day_answer.message.get("content") or "{}").get("day")
                    date = datetime.strptime(initial["ngay"], "%d/%m/%Y").replace(day=day)
                except (AttributeError, ValueError):
                    pass
                else:
                    contextual_day = None
                    if (type(day) is int and 1 <= day <= 31 and type(day_check) is int
                            and 1 <= day_check <= 31 and day_check != day):
                        context_crop = await read_crop(.16, .32, left=.16, right=.68)
                        context_answer = await model.complete([
                            {"role": "system", "content": (
                                'Đọc ngày trong tháng ngay sau chữ in "Ngày" từ vùng ảnh có ngữ cảnh '
                                'xung quanh. Trả {"day": số nguyên}; không đọc sang ngày/tháng khác.'
                            )},
                            {"role": "user", "content": [context_crop.message_part()]},
                        ], purpose="vision", json_response=True, retry_until_deadline=True,
                           model_name="vnptai-hackathon-2026/v-flash")
                        try:
                            contextual_day = json.loads(
                                context_answer.message.get("content") or "{}"
                            ).get("day")
                        except (AttributeError, ValueError):
                            contextual_day = None
                    resolved_day = _confirmed_crop_day(day, day_check, contextual_day)
                    if resolved_day is not None:
                        date = datetime.strptime(initial["ngay"], "%d/%m/%Y").replace(day=resolved_day)
                        checked["ngay"] = date.strftime("%d/%m/%Y")
                        confirmed.add("ngay")
            try:
                written_amount = _amount_from_words(value.get("so_tien_chu"))
            except ValueError:
                written_amount = None
            else:
                if written_amount not in (initial["so_tien"], checked["so_tien"]):
                    readback = await model.complete([
                        {"role": "system", "content": (
                            'Soát dòng số tiền viết bằng chữ. Trả {"so_tien_chu":"..."} '
                            'chép đúng nguyên văn phần viết tay và số lượng từ đứng trước triệu, '
                            'nghìn, trăm. Không chép dãy chữ số, không tự quy đổi nếu chưa đọc rõ.'
                        )},
                        {"role": "user", "content": [
                            {"type": "text", "text": "Đọc riêng dòng Viết bằng chữ trên ảnh đã cắt."},
                            amount.message_part(),
                        ]},
                    ], purpose="vision", json_response=True, retry_until_deadline=True,
                       model_name="vnptai-hackathon-2026/v-pro")
                    try:
                        repeated = json.loads(readback.message.get("content") or "{}")
                        repeated_amount = _amount_from_words(
                            repeated.get("so_tien_chu") if isinstance(repeated, dict) else None)
                    except ValueError:
                        repeated_amount = None
                    if repeated_amount == written_amount or repeated_amount in (initial["so_tien"], checked["so_tien"]):
                        checked["so_tien"] = repeated_amount
                        confirmed.add("so_tien")
                    elif repeated_amount is None:
                        checked["so_tien"] = written_amount
                        confirmed.add("so_tien")
                else:
                    checked["so_tien"] = written_amount
                    confirmed.add("so_tien")
            if written_amount is None:
                readback = await model.complete([
                    {"role": "system", "content": (
                        'Chép nguyên văn số tiền viết bằng chữ trên phiếu. '
                        'Trả {"so_tien_chu":"..."}. Kiểm từng từ chỉ hàng chục và đơn vị '
                        'đứng ngay trước triệu. Bỏ qua dòng số tiền bằng chữ số.'
                    )},
                    {"role": "user", "content": [source.message_part()]},
                ], purpose="vision", json_response=True, retry_until_deadline=True,
                   model_name="vnptai-hackathon-2026/v-pro")
                try:
                    result = json.loads(readback.message.get("content") or "{}")
                    checked["so_tien"] = _amount_from_words(result.get("so_tien_chu"))
                except (AttributeError, ValueError):
                    pass
                else:
                    confirmed.add("so_tien")
            payer = value.get("nguoi_nop")
            if check_name and isinstance(payer, str) and payer.strip():
                payer = " ".join(payer.split())
                if (payer in (initial["nguoi_nop"], checked["nguoi_nop"])
                        and not check_name):
                    checked["nguoi_nop"] = payer
                    confirmed.add("nguoi_nop")
            if "nguoi_nop" not in confirmed and read_crop is not None and check_name:
                name_crop = await read_crop(.22, .39, left=.07, right=.70)
                name_answer = await model.complete([
                    {"role": "system", "content": (
                        'Ảnh chỉ có một dòng họ tên viết tay tiếng Việt. Chép đúng cả họ và tên, '
                        'đọc từng chữ và dấu đúng theo nét mực, nhất là tên đệm. Không đổi sang '
                        'một tên quen thuộc nếu nét chữ khác. Kiểm tra cả chữ cái cuối mỗi âm tiết '
                        'và dấu đặt trên hoặc dưới nguyên âm. Trả {"nguoi_nop":"..."}. '
                        'Dấu gạch chân của biểu mẫu không thuộc họ tên.'
                    )},
                    {"role": "user", "content": [name_crop.message_part()]},
                ], purpose="vision", json_response=True, retry_until_deadline=True,
                   model_name="vnptai-hackathon-2026/v-flash")
                try:
                    name_row = json.loads(name_answer.message.get("content") or "{}")
                    name_value = name_row.get("nguoi_nop")
                except (AttributeError, ValueError):
                    name_value = None
                if isinstance(name_value, str) and len(name_value.split()) >= 2:
                    confirming_name = None
                    if _name_crop_needs_confirmation(
                        initial["nguoi_nop"], checked["nguoi_nop"], name_value,
                    ):
                        confirmation = await model.complete([
                            {"role": "system", "content": (
                                'Chép chính xác họ tên viết tay trong ảnh cắt. Đọc từng chữ và dấu; '
                                'không suy từ tên quen thuộc. Trả {"nguoi_nop":"..."}.'
                            )},
                            {"role": "user", "content": [name_crop.message_part()]},
                        ], purpose="vision", json_response=True, retry_until_deadline=True,
                           model_name="vnptai-hackathon-2026/v-pro")
                        try:
                            confirmation_data = json.loads(confirmation.message.get("content") or "{}")
                            candidate = confirmation_data.get("nguoi_nop")
                            if isinstance(candidate, str) and len(candidate.split()) >= 2:
                                confirming_name = candidate
                        except (AttributeError, ValueError):
                            pass
                    checked["nguoi_nop"] = _merge_name_crop(
                        initial["nguoi_nop"], checked["nguoi_nop"], name_value, confirming_name,
                    )
                    confirmed.add("nguoi_nop")
    different = tuple(field for field in _HANDWRITTEN if field not in confirmed and checked[field] != initial[field])
    if not different:
        return checked
    if read_crop is not None:
        regions = [_HANDWRITTEN_LINES[field] for field in different]
        detail = await read_crop(min(top for top, _ in regions), max(bottom for _, bottom in regions))
    else:
        detail = close
    # Adjudicate only contested fields. The model sees the crop, not either guess.
    response = await model.complete([
        {"role": "system", "content": (
            "Đọc chính xác các trường sau trong một phiếu thu và chỉ trả JSON: "
            + ", ".join(different)
            + ". so_phieu là chuỗi có đủ số 0 đầu. ngay dùng dd/mm/yyyy. "
            "Với ngày, phân biệt chữ số 3 hở bên trái và chữ số 9 có vòng kín. "
            "nguoi_nop chép đủ họ tên, đọc gần dòng Họ và tên người nộp. "
            "ly_do chép nguyên cụm trên dòng Lý do nộp. Kiểm tra nét chữ và nghĩa của cả cụm, "
            "chú ý các từ thường gặp trên phiếu thu như thu tiền, chi phí, hoàn lại, tạm ứng. "
            "so_tien là số nguyên VND, đọc từ dòng Viết bằng chữ; đọc cả triệu, nghìn, trăm. "
            "Không dùng số tiền viết bằng số để thay thế. Chỗ chưa đọc rõ ghi null."
        )},
        {"role": "user", "content": [
            {"type": "text", "text": "Ảnh toàn phiếu để giữ ngữ cảnh."},
            source.message_part(),
            {"type": "text", "text": "Vùng chữ cần xác minh, cùng một phiếu."},
            detail.message_part(),
            {"type": "text", "text": "Các cách đọc đang bất đồng; chọn theo nét chữ trên ảnh: "
             + json.dumps({field: [initial[field], checked[field]] for field in different}, ensure_ascii=False)},
        ]},
    ], purpose="vision", json_response=True, retry_until_deadline=True)
    decision = json.loads(response.message.get("content") or "{}")
    if not isinstance(decision, dict) or not set(different) <= decision.keys():
        raise ValueError("Missing verification of contested receipt fields")
    if read_crop is not None and "ngay" in different:
        first_day, second_day = (datetime.strptime(row["ngay"], "%d/%m/%Y") for row in (initial, checked))
        if (first_day.month, first_day.year) == (second_day.month, second_day.year):
            day_crop = await read_crop(.19, .29, left=.28, right=.47)
            day_answer = await model.complete([
                {"role": "system", "content": (
                    'Đọc đúng hai chữ số viết tay ngay sau chữ in "Ngày", trước chữ "tháng". '
                    'Chữ 9 có vòng kín phía trên và đuôi, chữ 3 có hai nét cong hở bên trái. '
                    'Trả {"day": số nguyên}; nếu không đọc được ghi null. Chỉ đọc chữ trên ảnh.'
                )},
                {"role": "user", "content": [day_crop.message_part()]},
            ], purpose="vision", json_response=True, retry_until_deadline=True)
            day_data = json.loads(day_answer.message.get("content") or "{}")
            digit = day_data.get("day") if isinstance(day_data, dict) else None
            if type(digit) is int and digit in (first_day.day, second_day.day):
                decision["ngay"] = first_day.replace(day=digit).strftime("%d/%m/%Y")
    for field in different:
        value = decision[field]
        if field == "ngay" and isinstance(value, str):
            value = datetime.strptime(value, "%d/%m/%Y").strftime("%d/%m/%Y")
        if type(value) is not type(checked[field]) or (field != "ly_do" and value not in (initial[field], checked[field])):
            raise ValueError("Receipt field remains disputed")
        if field == "ly_do" and not value.strip():
            raise ValueError("Receipt reason was unreadable in the focused crop")
        if field == "ly_do":
            value = _reconcile_reason(initial[field], checked[field], value)
        checked[field] = value.strip() if isinstance(value, str) else value
    return checked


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
        uncertainty = [set() for _ in images]
        try:
            observed, group_uncertain = await _read_group(
                model, images, fields, handwritten=handwritten, return_uncertain=True,
            )
            uncertainty = [group_uncertain.copy() for _ in images]
        except ValueError:
            observed = []
            uncertainty = []
            for image in images:
                rows, unknown = await _read_group(
                    model, [image], fields, handwritten=handwritten, return_uncertain=True,
                )
                observed.extend(rows)
                uncertainty.append(unknown)
        if not handwritten:
            for index, row in enumerate(observed):
                if _retail_total_is_uncertain(uncertainty[index], index, len(observed)):
                    row["tong_tien"] = _UNKNOWN
        if handwritten:
            for index, (path, width, height) in enumerate(crop_sources):
                async def read_crop(top, bottom, *, left=.045, right=.95):
                    crop = [int(width * left), int(height * top), int(width * right), int(height * bottom)]
                    detail = await image_reader.run_script(ctx, image_reader._LOAD, {
                        "path": image_reader.check_path(path), "max_side": image_reader.MAX_SIDE,
                        "min_side": 1550, "crop": crop,
                    }, timeout_sec=30)
                    return image_input(detail)

                close = await read_crop(.17, .70)
                observed[index] = await _verify_handwritten(
                    model, observed[index], close, images[index], read_crop=read_crop,
                    uncertain_fields=uncertainty[index],
                )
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
