"""Restore authorized paths from the standard catalog and incremental chain."""
import re
from datetime import date

from ..contracts import ToolContext
from ..documents.image_reader import read_image
from ..documents.pdf_reader import read_pdf
from ._runtime import run_script


def supports_backup_restore(instruction: str) -> bool:
    return all(marker in instruction for marker in (
        "bang_phan_quyen.png", "quy_che_sao_luu.pdf", "/app/backup/muc_luc.csv", "/app/output/khoi_phuc/",
    ))


_SCRIPT = r'''
import csv
import hashlib
import re
import tarfile
from datetime import date, datetime


def main(args):
    folder = task_path("/app/files")
    if {file.name for file in folder.iterdir()} != {
        "quy_che_sao_luu.pdf", "dieu_chinh_quyen.pdf", "bang_phan_quyen.png", "yeu_cau.txt",
    }:
        raise ValueError("Additional archive policies require assisted interpretation")
    fields = dict(line.split(": ", 1) for line in task_path("/app/files/yeu_cau.txt").read_text(
        encoding="utf-8-sig").splitlines() if ": " in line)
    when = date.fromisoformat(fields["Mốc thời gian khôi phục"])
    folders = [value.strip() for value in re.split(r"[,;]", fields["Thư mục yêu cầu khôi phục"])]
    if not folders or not all(re.fullmatch(r"[a-z_0-9]+", folder) for folder in folders):
        raise ValueError("Invalid restore folder")
    if "allowed" not in args:
        return {"requester": fields["Người yêu cầu"], "cutoff": when.isoformat(), "folders": folders}
    with task_path("/app/backup/muc_luc.csv").open(encoding="utf-8-sig", newline="") as handle:
        catalog = sorted([(datetime.strptime(item["ngay_tao"], "%d/%m/%Y").date(), item)
                          for item in csv.DictReader(handle, delimiter=";")], key=lambda entry: entry[0])
    catalog = [item for created, item in catalog if created <= when]
    ids = [item["ma_goi"] for item in catalog]
    if len(set(ids)) != len(ids):
        raise ValueError("Ambiguous backup IDs")
    for item in catalog:
        if not re.fullmatch(r"[\w.-]+\.tar\.gz", item["tep"]):
            raise ValueError("Invalid archive file name")
    resolved = {}

    def valid(item):
        ident = item["ma_goi"]
        if ident not in resolved:
            file = task_path("/app/backup/" + item["tep"])
            with file.open("rb") as stream:
                resolved[ident] = hashlib.file_digest(stream, "sha256").hexdigest() == item["sha256"].lower()
        return resolved[ident]

    corrupted = []
    base = None
    for item in reversed(catalog):
        if item["loai"] == "TOAN_PHAN":
            if valid(item):
                base = item
                break
            corrupted.append(item["tep"])
    if base is None:
        raise ValueError("No valid full snapshot")
    chain = [base]
    while True:
        children = [p for p in catalog if p["loai"] == "GIA_TANG" and
                    p["goi_cha"] == chain[-1]["ma_goi"]]
        if not children:
            break
        if len(children) != 1 or children[0] in chain:
            raise ValueError("Ambiguous incremental chain")
        child = children[0]
        if not valid(child):
            corrupted.append(child["tep"])
            break
        chain.append(child)
    restored = {}
    size = 0
    for item in chain:
        with tarfile.open(task_path("/app/backup/" + item["tep"]), "r:gz") as archive:
            for member in archive:
                path = PurePosixPath(member.name)
                if path.is_absolute() or ".." in path.parts:
                    raise ValueError("Unsafe archive entry")
                if not path.parts or path.parts[0] not in args["allowed"] or member.isdir():
                    continue
                if not member.isfile():
                    raise ValueError("Link or special member in requested folder")
                if path.name.startswith(".wh."):
                    name = path.name[4:]
                    if name:
                        deleted = path.with_name(name)
                        for previous in list(restored):
                            if previous == deleted or previous.is_relative_to(deleted):
                                restored.pop(previous)
                elif path.suffix not in (".tmp", ".bak"):
                    size += member.size
                    if size > 64 * 1024 * 1024:
                        raise ValueError("Restore data exceeds the supported size")
                    with archive.extractfile(member) as stream:
                        restored[path] = stream.read()
    for path, content in restored.items():
        destination = task_path("/app/output/khoi_phuc/" + path.as_posix(), write=True)
        with atomic_target(destination) as temporary:
            temporary.write_bytes(content)
    answer = {"ban_hong": sorted(corrupted),
              "tu_choi": [{"thu_muc": name, "ly_do": "NGOAI_QUYEN"} for name in folders
                          if name not in args["allowed"]]}
    with atomic_target(task_path("/app/output/answer.json", write=True)) as temporary:
        temporary.write_text(json.dumps(answer, ensure_ascii=False), encoding="utf-8")
    return {"files": len(restored), "invalid_packages": len(corrupted), "denied": len(answer["tu_choi"])}
'''


async def run_backup_restore(ctx: ToolContext) -> dict:
    request = await run_script(ctx, _SCRIPT, {})
    policy = await read_pdf(ctx, "/app/files/quy_che_sao_luu.pdf")
    addendum = await read_pdf(ctx, "/app/files/dieu_chinh_quyen.pdf")
    if any(doc["unread_count"] or doc["uncertain_fields"] for doc in (policy, addendum)) or any(
        marker not in policy["text"] for marker in ("SHA-256", "TOAN_PHAN", "goi_cha", ".wh.", ".tmp", ".bak")
    ):
        raise ValueError("Cannot apply the standard backup chain policy")
    image = await read_image(
        ctx, "/app/files/bang_phan_quyen.png",
        f"Chép tiêu đề các cột và duy nhất dòng mang tên {request['requester']}. "
        "Dùng dấu | giữa các cột, giữ dấu tích, dấu chéo và tình trạng thu hồi.",
    )
    rows = [[cell.strip() for cell in line.strip().strip("|").split("|")] for line in image["text"].splitlines()]
    header = next((row[row.index("Họ và tên"):] for row in rows
                   if "Họ và tên" in row and all(name in row for name in request["folders"])), None)
    person = next((row for row in rows if row and row[0] == request["requester"]), None)
    if image["uncertain_fields"] or header is None or person is None or len(header) != len(person):
        raise ValueError("Unclear authorization table")
    allowed = set()
    revoked = any("thu hồi" in cell.casefold() for cell in person)
    for name in request["folders"]:
        mark = person[header.index(name)]
        if mark not in ("✓", "✔", "✗", "✘", "×"):
            raise ValueError("Unknown authorization mark")
        if not revoked and mark in ("✓", "✔"):
            allowed.add(name)
    text = " ".join(addendum["text"].split())
    cutoff = date.fromisoformat(request["cutoff"])
    # Only handle amendments that do not affect the requested folders. The assisted
    # route handles interpretation of changes, overlaps and extra approval documents.
    for name in request["folders"]:
        if any(name in clause and request["requester"] in clause for clause in text.split(".")):
            raise ValueError("An amendment affects the requested folder")
    if cutoff.isoformat() not in text:
        raise ValueError("Different cutoff in the authorization addendum")
    return await run_script(ctx, _SCRIPT, {"allowed": sorted(allowed)})
