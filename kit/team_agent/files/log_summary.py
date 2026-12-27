"""Summarize ISO service logs under the basic incident-counting policy."""
import re

from ..contracts import ToolContext
from ..documents.image_reader import read_image
from ..documents.pdf_reader import read_pdf
from ._runtime import run_script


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


def main(args):
    names = {path.name for path in task_path("/app/files").iterdir()}
    if names != {"quy_che_nhat_ky.pdf", "bang_dich_vu_va_bao_tri.png"}:
        raise ValueError("Log addenda require assisted interpretation")
    if "aliases" not in args:
        return {"supported_inputs": True}
    aliases = args["aliases"]
    day = args["day"]
    pattern = re.compile(
        r"^(\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(?:Z|[+-]\d\d:\d\d)) "
        r"([A-Z]+) (\S+)(?: \((ERR-[\w-]+)\))?(?: (.*))?$")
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
                match = pattern.fullmatch(line)
                if not match:
                    raise ValueError("Mixed or unsupported log format")
                previous = True
                stamp, level, service, code, detail = match.groups()
                stamp = datetime.fromisoformat(stamp).astimezone(timezone(timedelta(hours=7)))
                if stamp.date().isoformat() != day:
                    continue
                service = aliases.get(service, service)
                if service not in seen:
                    raise ValueError("Service was not identified in the policy table")
                seen[service].add(stamp.hour)
                if level == "ERROR" and "[PROBE]" not in (detail or ""):
                    if not code:
                        match = re.match(r"\[?(ERR-[\w-]+)\b", detail or "")
                        if not match:
                            raise ValueError("Missing incident code")
                        code = match[1]
                    errors.append({"dich_vu": service, "ma_loi": code, "thoi_diem_vn": stamp.strftime("%Y-%m-%d %H:%M:%S")})
    counts = dict.fromkeys(sorted(seen), 0)
    for error in errors:
        counts[error["dich_vu"]] += 1
    gaps = []
    for service, hours in sorted(seen.items()):
        for missing, group in groupby(range(24), key=lambda hour: hour not in hours):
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


async def run_log_summary(ctx: ToolContext, day: str) -> dict:
    await run_script(ctx, _SCRIPT, {})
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
    aliases = {}
    no_maintenance = False
    for line in image["text"].splitlines():
        cells = [cell.strip() for cell in line.strip().strip("|").split("|")]
        if len(cells) != 3:
            continue
        left, middle, mark = cells
        if left == day and "không có lịch bảo trì miễn trừ" in middle.casefold() and mark in ("✗", "✘", "×"):
            no_maintenance = True
        elif (mark in ("✓", "✔") and re.fullmatch(r"[\w.-]+", left)
              and re.fullmatch(r"[\w.-]+", middle)):
            if left in aliases and aliases[left] != middle:
                raise ValueError("Conflicting alias rows")
            aliases[left] = middle
        elif mark in ("✓", "✔") and left.startswith(day):
            raise ValueError("Maintenance window requires assisted interpretation")
    if not no_maintenance or not aliases:
        raise ValueError("Unsupported or incomplete log maintenance table")
    return await run_script(ctx, _SCRIPT, {"day": day, "aliases": aliases})
