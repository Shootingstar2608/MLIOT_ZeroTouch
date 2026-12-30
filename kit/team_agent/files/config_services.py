"""Resolve supplementary service pool approvals from their stamped PDF tables."""
import json
import re
from calendar import monthrange
from dataclasses import dataclass
from datetime import date, datetime

from ..contracts import ToolContext
from ..documents.image_reader import read_image
from ..documents.pdf_reader import read_pdf, read_pdf_table_marks
from ..model_client import VNPTModelClient
from ._runtime import run_script


_SCRIPT = r'''
import re


def main(args):
    if "updates" not in args:
        files = task_path("/app/files")
        return {"notices": sorted(p.name for p in files.iterdir()
                                  if re.fullmatch(r"phieu_kiem_tra_dich_vu_\d+\.pdf", p.name)),
                "configuration": sorted(p.name for p in task_path("/app/config").iterdir() if p.is_file())}
    answer = task_path("/app/output/answer.json", write=True)
    primary = "primary" in args
    report = args["report"] if primary else json.loads(answer.read_text(encoding="utf-8"))
    if not isinstance(report, dict) or set(report) != {"da_ap_dung", "tu_choi"}:
        raise ValueError("Expected a completed main configuration report")
    root = task_path("/app/config")
    output = task_path("/app/output/config")
    sources = {path.name: task_path("/app/config/" + path.name)
               for path in root.iterdir() if path.is_file()}
    if output.exists() and any(path.name not in sources or not path.is_file()
                               for path in output.iterdir()):
        raise ValueError("Unexpected configuration output")
    targets = {}
    for name, source in sources.items():
        destination = task_path("/app/output/config/" + name, write=True)
        if primary or not destination.exists():
            targets[destination] = source.read_bytes()
    for name, pattern, replacement in args.get("primary", []):
        destination = task_path("/app/output/config/" + name, write=True)
        if destination not in targets:
            raise ValueError("Required synchronized setting file is missing")
        content, matches = re.subn(pattern.encode(), replacement.encode(), targets[destination])
        if matches != 1:
            raise ValueError("Expected one matching setting in configuration")
        targets[destination] = content
    for name, value in args["updates"].items():
        if not re.fullmatch(r"svc_[A-Za-z0-9_-]+\.env", name) or type(value) is not int or value < 1:
            raise ValueError("Invalid approved pool setting")
        destination = task_path("/app/output/config/" + name, write=True)
        if name not in sources:
            raise ValueError("Approved pool file is missing in source configuration")
        text = targets[destination] if destination in targets else destination.read_bytes()
        updated, matches = re.subn(rb"(?m)^POOL_SIZE=[0-9]+(?=\r?$)", f"POOL_SIZE={value}".encode(), text)
        if matches != 1:
            raise ValueError("Expected one pool key in approved configuration")
        targets[destination] = updated
    for target, content in targets.items():
        with atomic_target(target) as temporary:
            temporary.write_bytes(content)
    if primary:
        with atomic_target(answer) as temporary:
            temporary.write_text(json.dumps(report, ensure_ascii=False), encoding="utf-8")
        return {"updated_service_files": len(args["updates"]), "approved_proposals": len(report["da_ap_dung"])}
    return {"updated_service_files": len(args["updates"])}
'''


def _object(content: str | None) -> dict:
    result = json.loads(content or "{}")
    if not isinstance(result, dict):
        raise ValueError("Invalid approval response object")
    return result


@dataclass
class ServiceReview:
    updates: dict[str, int]
    authority_dates: dict[str, tuple[str, str]]
    authority_scopes: dict[str, set[str]]
    configuration: set[str]
    revoked: set[str]


async def _approval_rows(model: VNPTModelClient, tables: list[tuple]) -> list[dict]:
    response = await model.complete([
        {"role": "system", "content": (
            f'Có {len(tables)} ảnh đánh số riêng. Chép các cột Tệp mục tiêu, Người xác nhận, Nội dung kỹ thuật, '
            'Hiệu lực. Trả {"rows":[...]} với mỗi ảnh đúng một hàng và số ảnh "i" (bắt đầu từ 1). '
            'Hàng dấu chéo trả {"i":1,"mark":"cross"}. Hàng dấu tích trả '
            '{"i":1,"mark":"tick","signer":"họ tên","file":"tên tệp","pool":12}. '
            'Thiếu nét đánh dấu ghi "unknown". Chỉ chép nội dung trong ảnh.'
        )},
        {"role": "user", "content": [
            part for index, (image, _) in enumerate(tables, 1)
            for part in ({"type": "text", "text": f"Ảnh {index}"}, image.message_part())
        ]},
    ], purpose="vision", json_response=True, retry_until_deadline=True)
    try:
        rows = _object(response.message.get("content")).get("rows")
        if not isinstance(rows, list) or not all(isinstance(row, dict) for row in rows):
            raise ValueError("Invalid service approval response")
        if [row.get("i") for row in rows] != list(range(1, len(tables) + 1)):
            raise ValueError("Incomplete service approval tables")
        if any(row.get("mark") not in {"tick", "cross"} or marks and marks != [row["mark"]]
               for row, (_, marks) in zip(rows, tables, strict=True)):
            raise ValueError("Unclear stamped service approval")
    except ValueError:
        if len(tables) == 1:
            raise
        midpoint = len(tables) // 2
        return await _approval_rows(model, tables[:midpoint]) + await _approval_rows(model, tables[midpoint:])
    return rows


async def read_config_service_updates(ctx: ToolContext, model: VNPTModelClient) -> ServiceReview | None:
    inventory = await run_script(ctx, _SCRIPT, {})
    notices = inventory["notices"]
    if not notices:
        return None
    if len(notices) > 40:
        raise ValueError("Too many service approval documents")
    supplement = await read_pdf(ctx, "/app/files/phieu_bo_sung.pdf")
    if supplement["unread_count"] or supplement["uncertain_fields"] or not all(
        marker in supplement["text"] for marker in ("POOL_SIZE", "phieu_kiem_tra_dich_vu_")
    ):
        raise ValueError("Unclear supplementary service approval policy")
    rights = []
    for name in ("bang_tham_quyen.png", "phieu_xac_nhan_quyen_han.png"):
        table = await read_image(ctx, "/app/files/" + name, (
            "Giữ tiêu đề tháng/năm nếu có. Chép các cột trong bảng: họ tên, tất cả cột quyền "
            "đến svc_*.env hoặc khoảng hiệu lực, cùng mọi dấu tích và dấu chéo. "
            "Dùng | giữa các cột và giữ nguyên hàng tiêu đề của bảng."
        ))
        if table["uncertain_fields"] or not table["text"].strip():
            raise ValueError("Unclear service-approval authority table")
        rights.append(table["text"])
    period = re.search(r"THÁNG\s+(\d{1,2})/(\d{4})", rights[1], re.I)
    if not period:
        raise ValueError("Service authority review month is missing")
    month, year = map(int, period.groups())
    start_day = date(year, month, 1)
    end_day = date(year, month, monthrange(year, month)[1])
    scoped = set()
    authorized = set()
    partial_authority = set()
    authority_dates = {}
    authority_scopes = {}
    headers = []
    for line in rights[0].splitlines():
        cells = [cell.strip() for cell in line.strip().strip("|").split("|")]
        if len(cells) >= 2 and cells[-1] == "svc_*.env":
            headers = cells[1:]
            continue
        if len(cells) >= 2:
            name = cells[0].split(" (", 1)[0].casefold()
            if cells[-1] in {"✓", "✔"}:
                scoped.add(name)
            if len(cells[1:]) == len(headers) and headers:
                authority_scopes[name] = {file for file, mark in zip(headers, cells[1:], strict=True)
                                          if mark in {"✓", "✔"}}
    for line in rights[1].splitlines():
        cells = [cell.strip() for cell in line.strip().strip("|").split("|")]
        days = re.findall(r"\d{2}/\d{2}/\d{4}", line)
        if len(cells) >= 3 and cells[-1] in {"✓", "✔"} and len(days) == 2:
            name = cells[0].split(" (", 1)[0].casefold()
            first, last = (datetime.strptime(value, "%d/%m/%Y").date() for value in days)
            authority_dates[name] = (first.isoformat(), last.isoformat())
            if name in scoped and first <= start_day and last >= end_day:
                authorized.add(name)
            elif name in scoped and first <= end_day and last >= start_day:
                partial_authority.add(name)
    if not authorized:
        raise ValueError("No complete service-approval authority could be read")
    updates = {}
    tables = []
    for name in notices:
        image, marks = await read_pdf_table_marks(ctx, "/app/files/" + name, body_rows=1)
        if marks != ["cross"]:
            tables.append((image, marks))
    for start in range(0, len(tables), 4):
        rows = await _approval_rows(model, tables[start:start + 4])
        for row in rows:
            if row["mark"] == "cross":
                continue
            signer = row.get("signer")
            if not isinstance(signer, str) or not signer.strip():
                raise ValueError("Missing signer of a stamped service approval")
            signer = signer.split(" (", 1)[0].strip().casefold()
            if signer in partial_authority:
                raise ValueError("Partial-month authority requires the approval date")
            if signer not in authorized:
                continue
            name, value = row.get("file"), row.get("pool")
            if (not isinstance(name, str) or not re.fullmatch(r"svc_[A-Za-z0-9_-]+\.env", name)
                    or type(value) is not int or value < 1 or (name in updates and updates[name] != value)):
                raise ValueError("Invalid or conflicting service pool approval")
            updates[name] = value
    revoked = set(re.findall(r"Hủy hiệu lực phiếu (YC-\d+)", supplement["text"], re.I))
    if set(re.findall(r"\bYC-\d+\b", supplement["text"])) != revoked:
        revoked.clear()
    return ServiceReview(updates, authority_dates, authority_scopes, set(inventory["configuration"]), revoked)


async def apply_config_service_updates(ctx: ToolContext, updates: dict[str, int]) -> dict:
    return await run_script(ctx, _SCRIPT, {"updates": updates})


def _proposal_edits(text: str, files: set[str]) -> list[tuple[str, str, str]]:
    if match := re.search(r"cổng phục vụ .*?từ (\d+) sang (\d+)", text, re.I):
        old, new = match.groups()
        if any(not 1 <= int(port) <= 65535 for port in (old, new)):
            raise ValueError("Invalid application port")
        edits = [
            ("portal.env", rf"(?m)^PORT={old}(?=\r?$)", f"PORT={new}"),
            ("portal.service", rf"(?m)^(ExecStart=[^\n]*--port ){old}(?=\s|$)", rf"\g<1>{new}"),
        ]
        if "portal.conf" in files:
            edits.append(("portal.conf", rf"(proxy_pass http://127\.0\.0\.1:){old}(?=;)", rf"\g<1>{new}"))
        return edits
    if match := re.search(r"số tiến trình .*?lên (\d+)", text, re.I):
        if int(match[1]) >= 1:
            return [("portal.env", r"(?m)^WORKERS=\d+(?=\r?$)", f"WORKERS={match[1]}")]
    if match := re.search(r"định mức bộ nhớ .*?lên (\d+[KMG])\b", text, re.I):
        return [("portal.service", r"(?m)^MemoryMax=\d+[KMG](?=\r?$)", f"MemoryMax={match[1]}")]
    if match := re.search(r"lịch chạy sao lưu .*?sang (\d{1,2}) giờ (\d{1,2}) phút", text, re.I):
        hour, minute = map(int, match.groups())
        if hour < 24 and minute < 60:
            return [("cron.jobs", r"(?m)^\d+[ \t]+\d+(?= \* \* \* [^\r\n]*\bbackup-)",
                     f"{minute} {hour}")]
    if match := re.search(r"\bLOG_LEVEL=(DEBUG|INFO|WARN|ERROR)\b.*?\bportal\.env\b", text):
        return [("portal.env", r"(?m)^LOG_LEVEL=[A-Z]+(?=\r?$)", f"LOG_LEVEL={match[1]}")]
    raise ValueError("Unsupported main configuration proposal")


def _approved_cron_changes(text: str, applied: set[str]) -> list[tuple[str, int, int]]:
    """Read approved daily-backup times from the proposal table as minute/hour."""
    headers = list(re.finditer(r"(?m)^\s*(YC-\d+)\s+", text))
    changes = []
    for index, match in enumerate(headers):
        code = match.group(1)
        if code not in applied:
            continue
        end = headers[index + 1].start() if index + 1 < len(headers) else len(text)
        body = text[match.end():end]
        value = re.search(r"lịch chạy sao lưu\b[\s\S]*?\bsang\s*(\d{1,2})\s*giờ\s*(\d{1,2})\s*phút", body, re.I)
        if value:
            hour, minute = map(int, value.groups())
            if hour >= 24 or minute >= 60:
                raise ValueError("Invalid approved backup time")
            changes.append((code, minute, hour))
    return changes


_CRON_FIX_SCRIPT = r'''
import json

def main(args):
    answer = task_path("/app/output/answer.json")
    report = json.loads(answer.read_text(encoding="utf-8"))
    applied = set(report.get("da_ap_dung", []))
    if args.get("check_only"):
        return {"applied": sorted(applied)}
    eligible = [(code, minute, hour) for code, minute, hour in args["changes"] if code in applied]
    if not eligible:
        return {"updated": False}
    if len(eligible) != 1:
        raise ValueError("Conflicting approved backup schedules")
    _, minute, hour = eligible[0]
    source = task_path("/app/config/cron.jobs").read_text(encoding="utf-8")
    target_path = task_path("/app/output/config/cron.jobs", write=True)
    target = target_path.read_text(encoding="utf-8")
    source_lines = [line for line in source.splitlines() if "backup-portal.sh" in line]
    target_lines = [line for line in target.splitlines() if "backup-portal.sh" in line]
    if len(source_lines) != 1 or len(target_lines) != 1:
        raise ValueError("Backup cron line is missing or ambiguous")
    fields = source_lines[0].split()
    if len(fields) < 6 or not fields[2:5] == ["*", "*", "*"]:
        raise ValueError("Unsupported backup cron expression")
    fields[0:2] = [str(minute), str(hour)]
    replacement = " ".join(fields)
    result = target.replace(target_lines[0], replacement, 1)
    if result == target:
        return {"updated": False, "minute": minute, "hour": hour}
    with atomic_target(target_path) as temporary:
        temporary.write_text(result, encoding="utf-8")
    return {"updated": True, "minute": minute, "hour": hour}
'''


async def normalize_approved_cron(ctx: ToolContext, registry) -> dict:
    """Repair cron minute/hour only when the answer reports an approved schedule change."""
    status = await run_script(ctx, _CRON_FIX_SCRIPT, {"check_only": True})
    applied = set(status.get("applied", []))
    if not applied:
        return {"updated": False}
    proposal = await registry.invoke("doc_read_pdf", json.dumps({"path": "/app/files/phieu_thay_doi.pdf"}), ctx)
    if not proposal.ok or proposal.data.get("unread_count") or proposal.data.get("uncertain_fields"):
        raise ValueError("Cannot verify approved cron proposal")
    changes = _approved_cron_changes(proposal.data["text"], applied)
    if not changes:
        return {"updated": False}
    return await run_script(ctx, _CRON_FIX_SCRIPT, {"changes": changes})


async def run_service_config(ctx: ToolContext, review: ServiceReview) -> dict:
    if "app.json" in review.configuration or not review.authority_scopes or not review.revoked:
        raise ValueError("Main configuration rules require assisted interpretation")
    policy = await read_pdf(ctx, "/app/files/chinh_sach_thay_doi.pdf")
    proposals = await read_pdf(ctx, "/app/files/phieu_thay_doi.pdf")
    sync = await read_image(ctx, "/app/files/bang_khoa_dong_bo.png", (
        "Chép bảng các khóa bắt buộc đồng bộ, giữ tên tệp, tên khóa và dấu ✓/✗. "
        "Dùng | ngăn cách cột."
    ))
    if any(item["uncertain_fields"] or item.get("unread_count") for item in (policy, proposals, sync)):
        raise ValueError("Incomplete configuration policy evidence")
    if not all(key in policy["text"] for key in (
        "127.0.0.1", "0.0.0.0", "MemoryMax", "WORKERS", "--port", "proxy_pass", "cron.jobs",
    )) or not all(key in sync["text"] for key in ("portal.env", "portal.service", "portal.conf", "WORKERS")):
        raise ValueError("Unsupported configuration synchronization policy")

    proposed = []
    for line in proposals["text"].splitlines():
        cells = [cell.strip() for cell in line.strip().strip("|").split("|")]
        if not cells or not re.fullmatch(r"YC-\d+", cells[0]):
            continue
        if len(cells) != 4:
            raise ValueError("Incomplete main configuration proposal")
        key, when, approver, description = cells
        name = approver.split(" (", 1)[0].casefold()
        date.fromisoformat(when)
        proposed.append((key, when, name, description))
    identifiers = {key for key, *_ in proposed}
    if (not proposed or len(identifiers) != len(proposed) or review.revoked - identifiers
            or identifiers != set(re.findall(r"\bYC-\d+\b", proposals["text"]))):
        raise ValueError("Incomplete main configuration proposal inventory")
    report = {"da_ap_dung": [], "tu_choi": []}
    primary = []
    edited = set()
    for key, when, name, description in sorted(proposed, key=lambda row: (row[1], row[0])):
        if key in review.revoked:
            reason = "THIEU_THAM_QUYEN"
        elif re.search(r"(?:mở|lắng nghe|bind)\b[^.\n]*\b0\.0\.0\.0\b", description, re.I):
            reason = "VI_PHAM_AN_TOAN"
        else:
            edits = _proposal_edits(description, review.configuration)
            targets = {file for file, _, _ in edits}
            first, last = review.authority_dates.get(name, ("", ""))
            if name not in review.authority_scopes or not first <= when <= last:
                reason = "THIEU_THAM_QUYEN"
            elif targets - review.configuration or targets - review.authority_scopes[name]:
                reason = "THIEU_THAM_QUYEN"
            else:
                keys = {(file, pattern) for file, pattern, _ in edits}
                if keys & edited:
                    raise ValueError("Overlapping configuration proposals require review")
                edited.update(keys)
                primary.extend(edits)
                report["da_ap_dung"].append(key)
                continue
        report["tu_choi"].append({"ma_phieu": key, "ma_ly_do": reason})
    return await run_script(ctx, _SCRIPT, {"primary": primary, "updates": review.updates, "report": report})
