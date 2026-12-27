"""Organize approved versions of structured plaintext project documents."""
from ..contracts import ToolContext
from ..documents.pdf_reader import read_pdf
from ._runtime import run_script


def supports_document_cleanup(instruction: str) -> bool:
    return all(value in instruction for value in (
        "/app/chia_se/", "quy_che_don_dep.pdf", "/app/output/da_sap_xep/",
        "/app/output/answer.json", '"trung_lap"', '"giu_lai"',
    ))


_SCRIPT = r'''
from collections import defaultdict
from datetime import date
import re
import shutil

TYPES = {"ke_hoach": "Kế hoạch triển khai", "bao_cao": "Báo cáo tiến độ",
         "bien_ban": "Biên bản rà soát", "thiet_ke": "Tài liệu thiết kế"}


def document_day(value):
    match = re.fullmatch(r"(?:ngày )?(\d{1,2})(?:/| tháng )(\d{1,2})(?:/| năm )(\d{4})", value, re.I)
    if not match:
        raise ValueError("Unsupported document date")
    day, month, year = map(int, match.groups())
    return date(year, month, day)


def main(args):
    if set(path.name for path in task_path("/app/files").iterdir()) != {"quy_che_don_dep.pdf"}:
        raise ValueError("Additional cleanup policies require inspection")
    if not args.get("policy_checked"):
        return {"policy": "/app/files/quy_che_don_dep.pdf"}
    directory = task_path("/app/chia_se")
    groups = defaultdict(list)
    winners = {}
    withheld = []
    for file in sorted(directory.rglob("*")):
        if file.is_symlink():
            raise ValueError("Unsupported document link")
        if file.is_dir():
            continue
        name = file.relative_to(directory).as_posix()
        if file.suffix != ".txt" or file.stat().st_size > 50000:
            raise ValueError("Document layout requires assisted reading")
        content = file.read_bytes()
        fields = {}
        for line in content.decode("utf-8-sig").splitlines():
            field, separator, value = line.partition(":")
            if separator:
                fields.setdefault(field.strip(), []).append(value.strip())
        project, = fields["Mã dự án"]
        kind, = fields["Loại tài liệu"]
        state, = fields["Trạng thái"]
        if not re.fullmatch(r"DA-[A-Za-z0-9_-]+", project):
            raise ValueError("Unsupported project code")
        kind, _, title = kind.partition(" (")
        if kind not in TYPES or title != TYPES[kind] + ")":
            raise ValueError("Unsupported document type")
        groups[content].append(name)
        if state in ("GIU_LAI", "Đang niêm phong kiểm toán"):
            withheld.append(name)
            continue
        if state != "BINH_THUONG":
            raise ValueError("Unrecognized release status")
        dates = fields.get("Ngày phê duyệt cuối", fields.get("Ngày tài liệu", []))
        if len(dates) != 1:
            raise ValueError("Unknown final approval date")
        key, when = (project, kind), document_day(dates[0])
        if key in winners and when == winners[key][0] and content != winners[key][2]:
            raise ValueError("Ambiguous version ordering")
        if key not in winners or when > winners[key][0]:
            winners[key] = when, file, content
    if not groups:
        raise ValueError("No structured documents")
    # Validate all records before writing any copies.
    for (project, kind), (_, source, _) in winners.items():
        target = task_path(f"/app/output/da_sap_xep/{project}/{kind}.txt", write=True)
        with atomic_target(target) as temporary:
            shutil.copyfile(source, temporary)
    answer = {"trung_lap": sorted(names for names in groups.values() if len(names) > 1), "giu_lai": withheld}
    with atomic_target(task_path("/app/output/answer.json", write=True)) as temporary:
        temporary.write_text(json.dumps(answer, ensure_ascii=False), encoding="utf-8")
    return {"copied": len(winners), "withheld": len(withheld), "duplicate_groups": len(answer["trung_lap"])}
'''


async def run_document_cleanup(ctx: ToolContext) -> dict:
    await run_script(ctx, _SCRIPT, {})
    policy = await read_pdf(ctx, "/app/files/quy_che_don_dep.pdf")
    text = " ".join(policy["text"].split())
    if policy["unread_count"] or policy["uncertain_fields"] or any(
        key not in text for key in (
            "Ngày phê duyệt cuối", "bản hợp lệ mới nhất", "giống nhau từng byte",
            "Đang niêm phong kiểm toán", "Kế hoạch triển khai", "ke_hoach",
            "Báo cáo tiến độ", "bao_cao", "Biên bản rà soát", "bien_ban", "thiet_ke",
        )
    ):
        raise ValueError("Cleanup policy requires assisted reading")
    return await run_script(ctx, _SCRIPT, {"policy_checked": True})
