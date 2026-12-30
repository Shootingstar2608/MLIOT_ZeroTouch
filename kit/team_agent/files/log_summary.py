"""Apply the log policy to mixed-format service logs in the task container."""
import json
import re

from ..contracts import ToolContext
from ..documents._runtime import DocumentError
from ..documents.image_reader import read_image
from ..documents.pdf_reader import read_pdf, read_pdf_table_marks
from ..model_client import VNPTModelClient
from ._runtime import run_script


class UnverifiedServiceAlias(ValueError):
    """The marked service mapping could not be confirmed after a second read."""


def log_summary_date(instruction: str) -> str | None:
    if not all(word in instruction for word in ("/app/logs/", "khoang_thieu", "quy_che_nhat_ky.pdf")):
        return None
    match = re.search(r"(\d{4}-\d{2}-\d{2}) theo giờ Việt Nam", instruction)
    return match[1] if match else None


_SCRIPT = r'''
from datetime import datetime, timedelta, timezone
import gzip
from itertools import groupby
import re
import shlex


TABLE = "bang_dich_vu_va_bao_tri.png"
POLICY = "quy_che_nhat_ky.pdf"
OPTIONAL = {"phu_luc_van_hanh.pdf", "danh_sach_probe_giam_sat.png"}
ADVANCED = {"bang_gop_dong_loi.png", "bang_loai_canh_bao_warn.png",
            "lich_bao_tri_chi_tiet.png", "phieu_anh_xa_cum_a.png",
            "phieu_anh_xa_cum_b.png", "phieu_anh_xa_cum_c.png",
            "phieu_ban_giao_ca.png", "phieu_bao_tri_bo_sung.png",
            "phieu_kiem_tra_mui_gio.png", "xac_nhan_giam_sat_ca_chieu.png"}


def parse_record(line):
    if line.startswith("{"):
        row = json.loads(line)
        stamp = datetime.strptime(row["timestamp"], "%d/%m/%Y %H:%M:%S")
        stamp = localize(stamp, row["tz"])
        return stamp, row["severity"], row["service"], row.get("err_code"), row.get("detail", "")
    if line.startswith('ts="'):
        row = dict(pair.split("=", 1) for pair in shlex.split(line))
        stamp = datetime.strptime(row["ts"], "%d-%m-%Y %H:%M:%S")
        return localize(stamp, row["tz"]), row["level"], row["svc"], row.get("err"), row.get("msg", "")
    if line.startswith("["):
        stamp, suffix = line[1:].split("]", 1)
        stamp = datetime.strptime(stamp, "%d/%m/%Y %H:%M:%S %z")
        level, service, *rest = suffix.strip().split(maxsplit=2)
    else:
        stamp, level, service, *rest = line.split(maxsplit=3)
        stamp = datetime.fromisoformat(stamp)
        if stamp.tzinfo is None:
            raise ValueError("ISO timestamp is missing its offset")
    detail = rest[0] if rest else ""
    code = re.match(r"[\[(]?(ERR-[\w-]+)\b", detail)
    return stamp, level, service, code[1] if code else None, detail


def localize(stamp, zone):
    zone = "+0000" if zone in ("UTC", "Z") else zone.replace(":", "")
    return stamp.replace(tzinfo=datetime.strptime(zone, "%z").tzinfo)


def main(args):
    names = {path.name for path in task_path("/app/files").iterdir()}
    checks = {name for name in names if re.fullmatch(r"phieu_kiem_tra_luong_\d+\.pdf", name)}
    additional = names - {POLICY, TABLE} - OPTIONAL - checks
    if (not {POLICY, TABLE} <= names
            or (additional or checks) and (additional != ADVANCED or not checks or not OPTIONAL <= names)):
        raise ValueError("Log addenda require assisted interpretation")
    if "aliases" not in args:
        return {"optional_inputs": sorted(names & OPTIONAL), "stream_checks": sorted(checks)}
    aliases = args["aliases"]
    day = args["day"]
    maintenance = {code: set(hours) for code, hours in args.get("maintenance", {}).items()}
    handovers = args.get("handovers", {})
    excluded = args.get("probes", ["[PROBE]"])
    seen = {value: set() for value in aliases.values()}
    errors = []
    log_dir = task_path("/app/logs")
    for path in sorted(log_dir.rglob("*")):
        if path.is_symlink():
            raise ValueError("Unsupported log link")
        if not path.is_file():
            continue
        read = gzip.open if path.suffix == ".gz" else open
        with read(path, "rt", encoding="utf-8") as stream:
            previous = False
            for line in stream:
                line = line.rstrip("\r\n")
                if not line or (previous and (line[:1].isspace() or line.startswith("Caused by:"))):
                    continue
                stamp, level, service, code, detail = parse_record(line)
                previous = True
                stamp = stamp.astimezone(timezone(timedelta(hours=7)))
                if stamp.date().isoformat() != day:
                    continue
                alias = service
                service = aliases.get(alias, alias)
                if alias in handovers and stamp.strftime("%Y-%m-%d %H:%M:%S") >= handovers[alias][0]:
                    service = handovers[alias][1]
                if service not in seen:
                    raise ValueError("Service was not identified in the policy table")
                seen[service].add(stamp.hour)
                if level == "ERROR" and stamp.hour not in maintenance.get(service, ()) and not any(
                    marker in (detail or "") for marker in excluded
                ):
                    if not code:
                        raise ValueError("Missing incident code")
                    errors.append({"dich_vu": service, "ma_loi": code, "thoi_diem_vn": stamp.strftime("%Y-%m-%d %H:%M:%S")})
    counts = dict.fromkeys(sorted(seen), 0)
    for error in errors:
        counts[error["dich_vu"]] += 1
    gaps = []
    for service, hours in sorted(seen.items()):
        exempt = maintenance.get(service, ())
        for missing, group in groupby(range(24), key=lambda hour: hour not in hours and hour not in exempt):
            hours_in_run = list(group)
            if missing and len(hours_in_run) >= 2:
                first, last = hours_in_run[0], hours_in_run[-1]
                gaps.append({"dich_vu": service, "tu_gio_vn": f"{day} {first:02}:00",
                             "den_gio_vn": f"{day} {last:02}:00"})
    result = {"ngay_bao_cao": day, "tong_loi": len(errors), "theo_dich_vu": counts,
              "su_co": sorted(errors, key=lambda row: (row["dich_vu"], row["thoi_diem_vn"], row["ma_loi"])),
              "khoang_thieu": gaps}
    with atomic_target(task_path("/app/output/answer.json", write=True)) as temporary:
        temporary.write_text(json.dumps(result, ensure_ascii=False), encoding="utf-8")
    return {"services": len(counts), "incidents": len(errors), "gaps": len(gaps)}
'''


def _parse_table(text: str, day: str, *, pending_aliases: bool = False) -> tuple[dict[str, str], dict[str, set[int]]]:
    aliases = {}
    maintenance = {}
    schedule_seen = False
    cells = [line.strip() for cell in text.split("|") for line in cell.splitlines() if line.strip()]
    for index in range(2, len(cells)):
        mark = cells[index]
        if mark not in ("✓", "✔", "✗", "✘", "×"):
            continue
        left, middle = cells[index - 2:index]
        if left == day and "không có lịch bảo trì miễn trừ" in middle.casefold() and mark in ("✗", "✘", "×"):
            schedule_seen = True
        elif mark in ("✓", "✔") and re.fullmatch(r"[\w.-]+", left) and re.fullmatch(r"[\w.-]+", middle):
            if left in aliases and aliases[left] != middle:
                raise ValueError("Conflicting alias rows")
            aliases[left] = middle
        elif mark in ("✓", "✔") and left.startswith(day):
            service = left[len(day):].strip(" ·:-")
            if not re.fullmatch(r"[\w.-]+", service) or not re.fullmatch(
                r"\d{2}:00(?:\s*,\s*\d{2}:00)*(?:\s*\(UTC\+7\))?", middle
            ):
                raise ValueError("Unsupported maintenance window")
            hours = {int(hour) for hour in re.findall(r"(\d{2}):00", middle)}
            if any(hour > 23 for hour in hours):
                raise ValueError("Invalid maintenance hour")
            maintenance.setdefault(service, set()).update(hours)
            schedule_seen = True
    if not schedule_seen or not aliases or (not pending_aliases and maintenance.keys() - set(aliases.values())):
        raise ValueError("Incomplete log maintenance table")
    return aliases, maintenance


def _apply_addendum(text: str, maintenance: dict[str, set[int]], services: set[str], day: str) -> None:
    if day not in text:
        raise ValueError("Log addendum has a different date")
    changes = re.findall(r"(?m)^(Hủy|Gia hạn) bảo trì dịch vụ ([\w.-]+):\s*(.+(?:\n(?!\s*(?:Hủy|Gia hạn) bảo trì)[^\n]+)*)", text)
    if not changes:
        raise ValueError("Unsupported log addendum")
    for action, service, description in changes:
        if service not in services:
            raise ValueError("Maintenance change refers to an unknown service")
        if action == "Hủy" and "Toàn bộ khung giờ" in description:
            maintenance.pop(service, None)
        elif action == "Gia hạn" and (hour := re.search(r"thêm khung giờ (\d{2}):00\b", description)):
            value = int(hour[1])
            if value > 23:
                raise ValueError("Invalid extended maintenance hour")
            maintenance.setdefault(service, set()).add(value)
        else:
            raise ValueError("Unsupported maintenance change")


_TICK = {"✓", "✔", "☑"}
_CODE = r"[\w.-]+"


def _stream_alias_rule(value):
    if not isinstance(value, str):
        return None
    parts = [part.strip() for part in re.split(r"\s*(?:→|->)\s*", value)]
    if len(parts) == 2:
        alias, service = parts
        if match := re.fullmatch(r"stream-[a-z0-9_-]+\s+([\w.-]+)", alias, re.I):
            alias = match[1]
    elif len(parts) == 3 and re.fullmatch(r"stream-[a-z0-9_-]+", parts[0], re.I):
        _, alias, service = parts
    else:
        return None
    if not re.fullmatch(_CODE, alias) or not re.fullmatch(_CODE, service):
        return None
    return alias, service


def _table_rows(text: str):
    for line in text.splitlines():
        cells = [part.strip() for part in line.strip().strip("|").split("|")]
        if len(cells) > 1 and cells[-1] in _TICK:
            yield cells[:-1]


async def _log_image(ctx: ToolContext, name: str) -> str:
    evidence = await read_image(ctx, "/app/files/" + name, (
        "Chép mọi hàng trong bảng. Các cột cách nhau bằng |. Giữ nguyên mã dịch vụ, "
        "ngày, giờ, mũi tên và dấu ✓ hoặc ✗ ở đúng hàng. Không diễn giải."
    ))
    if evidence["uncertain_fields"]:
        raise ValueError("Unclear log policy table: " + name)
    return evidence["text"]


async def _stream_checks(ctx, model, names, aliases):
    async def verify(observations, *, model_name=None):
        content = [
            part for index, (photo, _) in enumerate(observations, 1)
            for part in ({"type": "text", "text": f"Ảnh {index}"}, photo.message_part())
        ]
        response = await model.complete([
            {"role": "system", "content": (
                f'Có {len(observations)} ảnh, mỗi ảnh có bảng kết luận. Chép từng dòng dữ liệu, '
                'kể cả dòng dấu chéo. Mỗi ảnh có đúng hai dòng dữ liệu dưới hàng tiêu đề. '
                'Nhìn ô Áp dụng ở cột cuối từng dòng: dấu X trong ô là "cross", dấu ✓ là "tick", '
                'không rõ là "unknown". Trả {"tables":[{"i":1,"rows":[{"rule":"mã phụ → tên chuẩn",'
                '"mark":"cross"},{"rule":"quy ước dòng hai","mark":"cross"}]}]}. '
                'Dùng chính dấu nhìn thấy, không suy từ nội dung quy ước.'
            )},
            {"role": "user", "content": content},
        ], purpose="vision", json_response=True, retry_until_deadline=True,
           **({"model_name": model_name} if model_name else {}))
        data = json.loads(response.message.get("content") or "{}")
        tables = data.get("tables") if isinstance(data, dict) else None
        if not isinstance(tables, list) or len(tables) != len(observations):
            if len(observations) == 1:
                if model_name != "vnptai-hackathon-2026/v-pro":
                    await verify(observations, model_name="vnptai-hackathon-2026/v-pro")
                    return
                raise ValueError("Incomplete log-stream policy tables")
            for observation in observations:
                await verify([observation], model_name="vnptai-hackathon-2026/v-pro")
            return
        for index, (observation, table) in enumerate(zip(observations, tables, strict=True), 1):
            _, marks = observation
            rows = table.get("rows") if isinstance(table, dict) else None
            valid = isinstance(rows, list) and len(rows) == 2 and table.get("i") == index
            if valid:
                for row_number, row in enumerate(rows):
                    if not isinstance(row, dict):
                        valid = False
                        break
                    mark = marks[row_number] if marks else row.get("mark")
                    if mark not in {"tick", "cross"}:
                        valid = False
                        break
                    if mark == "tick":
                        rule = _stream_alias_rule(row.get("rule"))
                        if not rule or aliases.get(rule[0]) != rule[1]:
                            valid = False
                            break
            if not valid and len(observations) > 1:
                await verify([observation], model_name="vnptai-hackathon-2026/v-pro")
            elif not valid:
                if model_name != "vnptai-hackathon-2026/v-pro":
                    await verify(observations, model_name="vnptai-hackathon-2026/v-pro")
                else:
                    raise ValueError("Unclear log-stream policy")

    for start in range(0, len(names), 4):
        observations = []
        for name in names[start:start + 4]:
            photo, marks = await read_pdf_table_marks(ctx, "/app/files/" + name)
            if marks != ["cross", "cross"]:
                observations.append((photo, marks))
        if not observations:
            continue
        try:
            await verify(observations)
        except json.JSONDecodeError:
            for observation in observations:
                await verify([observation])


async def _approved_alias_rows(ctx, name):
    try:
        text = await _log_image(ctx, name)
        rows = list(_table_rows(text))
    except (DocumentError, ValueError):
        rows = []
    if rows and all(len(row) == 2 and all(re.fullmatch(_CODE, part) for part in row) for row in rows):
        return rows
    try:
        checked = await read_image(ctx, "/app/files/" + name, (
            "Kiểm tra riêng cột Hiệu lực. Dấu tích hoặc dấu chéo in trong ô là dấu chọn. "
            "Chỉ chép các dòng còn hiệu lực dưới dạng Tên phụ | Tên chuẩn | ✓. "
            "Nếu hàng thật sự bị gạch ngang thì bỏ qua."
        ))
    except (DocumentError, ValueError) as exc:
        raise UnverifiedServiceAlias("Unreadable approved service alias: " + name) from exc
    rows = list(_table_rows(checked["text"]))
    if checked["uncertain_fields"] or not rows or any(
        len(row) != 2 or not all(re.fullmatch(_CODE, part) for part in row) for row in rows
    ):
        raise UnverifiedServiceAlias("Missing approved service alias: " + name)
    return rows


async def _advanced_log_policy(ctx, model, names, day, aliases, maintenance):
    for cluster in ("a", "b", "c"):
        rows = await _approved_alias_rows(ctx, f"phieu_anh_xa_cum_{cluster}.png")
        for alias, service in rows:
            if aliases.get(alias, service) != service:
                raise UnverifiedServiceAlias("Conflicting service alias rule")
            aliases[alias] = service
    if maintenance.keys() - set(aliases.values()):
        raise ValueError("Maintenance references a service missing from the alias tables")

    adjustments = list(_table_rows(await _log_image(ctx, "lich_bao_tri_chi_tiet.png")))
    if not adjustments:
        raise ValueError("Missing approved maintenance adjustments")
    for service, change in adjustments:
        if service not in aliases.values():
            raise ValueError("Unknown service in maintenance adjustment")
        if "Hủy toàn bộ lịch bảo trì gốc" in change:
            maintenance.pop(service, None)
        elif (hour := re.search(r"Gia hạn thêm khung (\d{2}):00", change)) and int(hour[1]) < 24:
            maintenance.setdefault(service, set()).add(int(hour[1]))
        else:
            raise ValueError("Unsupported maintenance adjustment")
    confirmed = await _log_image(ctx, "phieu_bao_tri_bo_sung.png")
    for service, schedule in _table_rows(confirmed):
        hours = {int(hour) for hour in re.findall(r"\b(\d{2}):00", schedule)}
        if not hours or maintenance.get(service) != hours:
            raise ValueError("Final maintenance confirmation differs from amendments")

    handovers = {}
    for alias, scope, effective in _table_rows(await _log_image(ctx, "phieu_ban_giao_ca.png")):
        match = re.fullmatch(rf"({_CODE})\s*(?:→|->)\s*({_CODE})", scope)
        if (not match or aliases.get(alias) != match[1] or match[2] not in aliases.values()
                or not re.fullmatch(rf"{day} (?:[01]\d|2[0-3]):[0-5]\d:[0-5]\d", effective)):
            raise ValueError("Unsupported service handover")
        handovers[alias] = [effective, match[2]]
    if not handovers:
        raise ValueError("No approved service handovers")
    shifts = list(_table_rows(await _log_image(ctx, "xac_nhan_giam_sat_ca_chieu.png")))
    for alias, (effective, current) in handovers.items():
        hour = effective.split()[1][:5]
        if not all(any(hour in period and operator in period.replace("≥", ">").replace("≤", "<")
                       and alias in rule and service in rule
                       for period, rule in shifts)
                   for operator, service in (("<", aliases[alias]), (">", current))):
            raise ValueError("Shift confirmation does not match service handover")
    for name, required in (
        ("bang_loai_canh_bao_warn.png", ("WARN", "Không tính")),
        ("bang_gop_dong_loi.png", ("Caused by:", "Gộp chung")),
        ("phieu_kiem_tra_mui_gio.png", ("UTC", "UTC+7")),
    ):
        checked = " ".join(" ".join(row) for row in _table_rows(await _log_image(ctx, name)))
        if not all(marker.casefold() in checked.casefold() for marker in required):
            raise ValueError("Unrecognized confirmed log rule")
    await _stream_checks(ctx, model, names, aliases)
    return handovers


async def run_log_summary(ctx: ToolContext, day: str, model: VNPTModelClient | None = None) -> dict:
    inventory = await run_script(ctx, _SCRIPT, {})
    optional = inventory["optional_inputs"]
    policy = await read_pdf(ctx, "/app/files/quy_che_nhat_ky.pdf")
    text = " ".join(policy["text"].split())
    if policy["unread_count"] or policy["uncertain_fields"] or any(marker not in text for marker in (
        day, "Chỉ tính bản ghi có mức độ chính là ERROR", "lỗi kiểm thử có nhãn [PROBE]",
        "mọi đoạn liên tiếp từ 2 giờ trở lên", "đổi sang giờ Việt Nam",
    )):
        raise ValueError("Unrecognized incident policy")
    image = await read_image(
        ctx, "/app/files/bang_dich_vu_va_bao_tri.png",
        f"Chép bảng vận hành ngày {day} theo các cột phân cách bằng dấu |. "
        "Giữ nguyên mã, ngày, dấu tích và dấu chéo để xác định dòng còn hiệu lực.",
    )
    if image["uncertain_fields"]:
        raise ValueError("Uncertain alias or maintenance information")
    aliases, maintenance = _parse_table(image["text"], day, pending_aliases=bool(inventory["stream_checks"]))
    handovers = {}
    if "phu_luc_van_hanh.pdf" in optional:
        addendum = await read_pdf(ctx, "/app/files/phu_luc_van_hanh.pdf")
        if addendum["unread_count"] or addendum["uncertain_fields"]:
            raise ValueError("Unreadable log addendum")
        if inventory["stream_checks"]:
            if model is None or not all(marker in addendum["text"] for marker in (
                day, "phieu_ban_giao_ca.png", "phieu_kiem_tra_luong_01.pdf",
            )):
                raise ValueError("Unrecognized log-stream addendum")
            handovers = await _advanced_log_policy(ctx, model, inventory["stream_checks"], day, aliases, maintenance)
        else:
            _apply_addendum(addendum["text"], maintenance, set(aliases.values()), day)
    probes = ["[PROBE]"]
    if "danh_sach_probe_giam_sat.png" in optional:
        labels = await read_image(ctx, "/app/files/danh_sach_probe_giam_sat.png", (
            "Chép bảng nhãn kiểm thử dưới dạng Nhãn | Mô tả | Dấu, giữ đúng ✓ và ✗. "
            "Chỉ chép nội dung có ngay trong bảng."
        ))
        if labels["uncertain_fields"]:
            raise ValueError("Unclear test-message labels")
        probes = []
        for line in labels["text"].splitlines():
            cells = [part.strip() for part in line.strip().strip("|").split("|")]
            if len(cells) == 3 and cells[-1] in ("✓", "✔") and re.fullmatch(r"\[[\w-]+\]", cells[0]):
                probes.append(cells[0])
        if "[PROBE]" not in probes:
            raise ValueError("Missing probe exclusion in the test-message table")
    return await run_script(ctx, _SCRIPT, {
        "day": day, "aliases": aliases, "probes": probes, "handovers": handovers,
        "maintenance": {code: sorted(hours) for code, hours in maintenance.items()},
    })
