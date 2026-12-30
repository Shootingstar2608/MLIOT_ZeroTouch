import json
from io import BytesIO
from hashlib import sha256
import tarfile
from types import SimpleNamespace

import pytest

from team_agent.files._runtime import run_script
from team_agent.files.backup_restore import _SCRIPT as RESTORE
from team_agent.files import config_services, log_summary
from team_agent.files.document_cleanup import _parse_approval_date_text
from team_agent.files.config_services import apply_config_service_updates
from team_agent.files.log_summary import _SCRIPT, _parse_table
from team_agent.files.order_rows import run_order_rows
from team_agent.files.purchase_list import filter_purchase_rows
from team_agent.files.receipt_reports import (
    _RETAIL, _amount_from_words, _confirmed_crop_day, _merge_name_crop, _read_group, _reconcile_reason,
    _name_crop_needs_confirmation, _restore_common_name_marks,
    _retail_total_is_uncertain, _verify_handwritten,
)


@pytest.mark.parametrize("value", [
    "22/04/2025",
    "ngày 22 tháng 04 năm 2025",
    "Ngày phê duyệt cuối: 22/04/2025",
])
def test_cleanup_approval_date_accepts_field_label_without_changing_day_month(value):
    from datetime import date

    assert _parse_approval_date_text(value) == date(2025, 4, 22)


@pytest.mark.parametrize("value", ["31/02/2025", "Ngày tạo: 22/04/2025", ""])
def test_cleanup_approval_date_rejects_invalid_or_unscoped_date(value):
    assert _parse_approval_date_text(value) is None


async def test_iso_log_report_uses_local_day_and_counts_probe_as_activity(task_ctx):
    for name in ("quy_che_nhat_ky.pdf", "bang_dich_vu_va_bao_tri.png"):
        (task_ctx.root / "files" / name).touch()
    (task_ctx.root / "logs/events.log").write_text(
        "2026-04-12T16:55:00Z INFO billing previous day\n"
        "2026-04-12T17:05:00Z ERROR bill-api [ERR-101] timeout\n"
        "    Caused by: ERROR nested detail\n"
        "2026-04-13T01:10:00+07:00 WARN billing ERROR in message\n"
        "2026-04-13T02:30:00+07:00 ERROR billing [ERR-777] [PROBE] test\n",
        encoding="utf-8",
    )
    assert await run_script(task_ctx, _SCRIPT, {"day": "2026-04-13", "aliases": {"bill-api": "billing"}}) == {
        "services": 1, "incidents": 1, "gaps": 1,
    }
    result = json.loads((task_ctx.root / "output/answer.json").read_text())
    assert result["theo_dich_vu"] == {"billing": 1}
    assert result["su_co"] == [{"dich_vu": "billing", "ma_loi": "ERR-101", "thoi_diem_vn": "2026-04-13 00:05:00"}]
    assert result["khoang_thieu"] == [
        {"dich_vu": "billing", "tu_gio_vn": "2026-04-13 03:00", "den_gio_vn": "2026-04-13 23:00"},
    ]


async def test_log_report_parses_rotated_formats_and_reconciles_maintenance(task_ctx):
    import gzip

    for name in ("quy_che_nhat_ky.pdf", "bang_dich_vu_va_bao_tri.png", "phu_luc_van_hanh.pdf"):
        (task_ctx.root / "files" / name).touch()
    args = {"day": "2026-04-13", "aliases": {"bill-api": "billing"}, "maintenance": {"billing": [1]}}
    with gzip.open(task_ctx.root / "logs/rotated.log.1.gz", "wt", encoding="utf-8") as stream:
        stream.write(
            '{"timestamp":"12/04/2026 17:05:00","tz":"UTC","severity":"ERROR","service":"bill-api",'
            '"err_code":"ERR-101","detail":"real error"}\n'
            '[12/04/2026 18:10:00 +0000] ERROR billing (ERR-102) scheduled\n'
            'ts="13-04-2026 02:30:00" tz=+07:00 level=ERROR svc=billing err=ERR-103 msg="[PROBE] test"\n'
        )
    assert await run_script(task_ctx, _SCRIPT, args) == {"services": 1, "incidents": 1, "gaps": 1}
    result = json.loads((task_ctx.root / "output/answer.json").read_text())
    assert [row["ma_loi"] for row in result["su_co"]] == ["ERR-101"]


async def test_log_service_handover_uses_exact_local_time(task_ctx):
    for name in ("quy_che_nhat_ky.pdf", "bang_dich_vu_va_bao_tri.png"):
        (task_ctx.root / "files" / name).touch()
    (task_ctx.root / "logs/events.log").write_text(
        "2026-04-13T04:59:59Z ERROR node [ERR-100] Before\n"
        "2026-04-13T05:00:00Z ERROR node [ERR-101] After\n"
        "2026-04-13T05:00:01Z WARN node ERROR in message\n"
        "2026-04-13T12:10:00+07:00 ERROR node [ERR-102] [PROBE] test\n",
        encoding="utf-8",
    )
    await run_script(task_ctx, _SCRIPT, {
        "day": "2026-04-13", "aliases": {"node": "auth", "worker": "notify"},
        "handovers": {"node": ["2026-04-13 12:00:00", "notify"]},
    })
    report = json.loads((task_ctx.root / "output/answer.json").read_text())
    assert report["theo_dich_vu"] == {"auth": 1, "notify": 1}
    assert [(row["dich_vu"], row["ma_loi"]) for row in report["su_co"]] == [
        ("auth", "ERR-100"), ("notify", "ERR-101"),
    ]


def test_main_log_table_can_reference_a_service_mapped_in_a_supplement():
    table = "edge-v2 | auth | ✓\n2026-04-13 · billing | 13:00, 14:00 (UTC+7) | ✓"
    with pytest.raises(ValueError, match="Incomplete log maintenance table"):
        _parse_table(table, "2026-04-13")
    assert _parse_table(table, "2026-04-13", pending_aliases=True) == (
        {"edge-v2": "auth"}, {"billing": {13, 14}},
    )
    flattened = (
        "BẢNG ÁNH XẠ | Tên phụ | Tên chuẩn | Hiệu lực | edge-v2 | auth | ✓ | "
        "edge-v2 | billing | ✗ | Ngày & Dịch vụ | Khung giờ | Miễn trừ | "
        "2026-04-13 · auth | 03:00 (UTC+7) | ✓"
    )
    assert _parse_table(flattened, "2026-04-13", pending_aliases=True) == (
        {"edge-v2": "auth"}, {"auth": {3}},
    )


def test_log_stream_rule_can_include_its_source_stream_label():
    assert log_summary._stream_alias_rule("edge-v2 → auth") == ("edge-v2", "auth")
    assert log_summary._stream_alias_rule("stream-a → edge-v2 → auth") == ("edge-v2", "auth")
    assert log_summary._stream_alias_rule("stream-a\tedge-v2 → auth") == ("edge-v2", "auth")
    assert log_summary._stream_alias_rule("stream-a → edge-v2 → billing → auth") is None


async def test_log_alias_rereads_unclear_mark_without_accepting_crossed_row(monkeypatch):
    calls = []

    async def read_image(ctx, path, prompt):
        calls.append(path)
        text = "node | auth | [gạch: ✓]" if len(calls) == 1 else "node | auth | ✓\nnode | billing | ✗"
        return {"text": text, "uncertain_fields": []}

    monkeypatch.setattr(log_summary, "read_image", read_image)
    assert await log_summary._approved_alias_rows(None, "alias.png") == [["node", "auth"]]
    assert calls == ["/app/files/alias.png"] * 2


async def test_stream_checks_skip_crossed_forms_and_keep_local_marks(monkeypatch):
    observed = []

    async def render(ctx, path):
        marks = ["cross", "cross"] if path.endswith("first.pdf") else ["tick", "cross"]
        image = SimpleNamespace(message_part=lambda: {"type": "image_url", "image_url": {"url": path}})
        return image, marks

    class Model:
        async def complete(self, messages, **kwargs):
            observed.extend(part["image_url"]["url"] for part in messages[1]["content"]
                            if part["type"] == "image_url")
            return SimpleNamespace(message={"content": json.dumps({"tables": [{
                "i": 1,
                "rows": [
                    {"mark": "cross", "rule": "node → auth"},
                    {"mark": "tick", "rule": "Exemption outside the approved schedule"},
                ],
            }]})})

    monkeypatch.setattr(log_summary, "read_pdf_table_marks", render)
    await log_summary._stream_checks(None, Model(), ["first.pdf", "second.pdf"], {"node": "auth"})
    assert observed == ["/app/files/second.pdf"]


async def test_stream_policy_retries_unclear_single_table_with_vpro(monkeypatch):
    calls = []
    image = SimpleNamespace(message_part=lambda: {"type": "image_url", "image_url": {"url": "policy.pdf"}})

    async def render(ctx, path):
        return image, ["tick", "cross"]

    class Model:
        async def complete(self, messages, **kwargs):
            calls.append(kwargs.get("model_name"))
            alias = "wrong" if len(calls) == 1 else "auth"
            return SimpleNamespace(message={"content": json.dumps({"tables": [{
                "i": 1,
                "rows": [{"mark": "tick", "rule": f"node → {alias}"},
                         {"mark": "cross", "rule": "inactive"}],
            }]})})

    monkeypatch.setattr(log_summary, "read_pdf_table_marks", render)
    await log_summary._stream_checks(None, Model(), ["policy.pdf"], {"node": "auth"})
    assert calls == [None, "vnptai-hackathon-2026/v-pro"]


def test_purchase_rows_filter_month_and_minimum_with_original_names():
    text = (
        "[Trang 1 | text_layer]\n"
        "Mã   Tên hàng   Số lượng   Ngày mua   Thành tiền (đ)\n"
        "A01 Bánh, hộp 5 gói   5   01/11/2026   250.500 đ\n"
        "A02 Sữa   4   01/11/2026   100.000 đ\n"
        "[Trang 2 | text_layer]\n"
        "A03 Nước giặt   10   01/12/2026   750.000 đ\n"
    )
    assert filter_purchase_rows(text, (11, 2026, 5)) == [["A01", "Bánh, hộp 5 gói", 250500]]


async def test_split_order_rows_preserves_source_sheet_and_filters_before_deduplication(task_ctx):
    from openpyxl import Workbook, load_workbook

    book = Workbook()
    source = book.active
    source.title = "Dữ liệu"
    book.create_sheet("Kết quả").append(["old", "values"])
    source.append(["A", "ĐH-105 (đã rút); #105 (không hủy)\nDH105; #255"])
    source.append(["B", "#200 (đã rút)"])
    book.save(task_ctx.root / "files/data.xlsx")

    class Model:
        async def complete(self, messages, **kwargs):
            notes = json.loads(messages[-1]["content"])
            return SimpleNamespace(message={"content": json.dumps({
                "keep": [note == "không hủy" for note in notes],
            })})

    result = await run_order_rows(task_ctx, Model(), ("/app/files/data.xlsx", "/app/output/data.xlsx"))
    assert result == {"employees": 2, "rows": 3}
    written = load_workbook(task_ctx.root / "output/data.xlsx")
    assert written.sheetnames == ["Dữ liệu", "Kết quả"]
    assert list(written["Dữ liệu"].values) == list(source.values)
    assert list(written["Kết quả"].values)[1:] == [("A", 105), ("A", 255), ("B", None)]


def test_receipt_reason_uses_only_observed_words():
    assert _reconcile_reason(
        "Nộp tiền chì phí vận chuyển",
        "Nộp biên chi phí vận chuyển",
        "Nộp biên chi phí vận chuyển",
    ) == "Nộp tiền chi phí vận chuyển"
    assert _reconcile_reason("Mua bán hàng hóa", "Mua lại hàng hóa", "Mua lại hàng hóa") == "Mua lại hàng hóa"
    assert _reconcile_reason(
        "Hoàn trả tiền chỉ phí vận tải", "Hoàn trả chi phí vận tải", "Hoàn trả chi phí vận tải",
    ) == "Hoàn trả tiền chi phí vận tải"


def test_receipt_amount_is_computed_from_the_written_words():
    assert _amount_from_words("mười hai triệu ba trăm lẻ bảy nghìn đồng chẵn") == 12_307_000
    assert _amount_from_words("hai mươi ba triều bốn trăm năm mươi nghìn đồng") == 23_450_000
    assert _amount_from_words("bảy mươi lăm nghìn đồng") == 75_000
    with pytest.raises(ValueError, match="amount word"):
        _amount_from_words("75.000 đồng")


def test_receipt_name_restores_a_missing_dot_below_in_common_vietnamese_name():
    assert _restore_common_name_marks("Lê Thị Ngoc Anh") == "Lê Thị Ngọc Anh"
    assert _restore_common_name_marks("Lê Thi Ngọc Anh") == "Lê Thị Ngọc Anh"
    assert _merge_name_crop(
        "Lê Chí Ngọc Anh", "Lê Thị Nga Anh", "Lê Thị Ngoc Anh",
    ) == "Lê Thị Ngọc Anh"
    assert _merge_name_crop("Trần Văn Minh", "Trần Vân Minh", "Trần Văn Ninh") == "Trần Văn Minh"
    assert _name_crop_needs_confirmation("Lê Thị Nga Anh", "Lê Thị Nga Anh", "Lê Thị Ngọc Anh")


def test_receipt_day_keeps_focused_read_when_confirmation_is_invalid():
    assert _confirmed_crop_day(9, 0) == 9
    assert _confirmed_crop_day(9, None) == 9
    assert _confirmed_crop_day(9, 3) is None
    assert _confirmed_crop_day(9, 3, 9) == 9
    assert _confirmed_crop_day(9, 3, 8) is None
    assert _confirmed_crop_day(0, 9) is None
    assert _merge_name_crop(
        "Lê Thị Nga Anh", "Lê Thị Nga Anh", "Lê Thị Ngọc Anh", "Lê Thị Ngọc Anh",
    ) == "Lê Thị Ngọc Anh"
    assert _merge_name_crop(
        "Lê Thị Nga Anh", "Lê Thị Nga Anh", "Lê Thị Ngọc Anh", "Lê Thị Ngà Anh",
    ) == "Lê Thị Ngọc Anh"
    assert _merge_name_crop(
        "Lê Thị Ngọc Anh", "Lê Thị Nga Anh", "Lê Thị Ngạn Anh",
    ) == "Lê Thị Ngọc Anh"
    assert _merge_name_crop(
        "Lê Thị Nga Anh", "Lê Thị Nga Anh", "Lê Thị Ngoc Anh",
    ) == "Lê Thị Ngọc Anh"
    assert _merge_name_crop(
        "Phạm Đình Mười", "Phạm Đình Mùi", "Phạm Đình Mươi",
    ) == "Phạm Đình Mười"
    assert _merge_name_crop(
        "Phạm Đình Mười", "Phạm Đình Mười", "Thạm Đình Mười",
    ) == "Phạm Đình Mười"
    assert _merge_name_crop(
        "Phạm Minh Long", "Phạm Minh Long", "Pham Minh Long",
    ) == "Phạm Minh Long"


def test_retail_report_honors_indexed_uncertain_total():
    fields = {"tong_tien của hóa đơn thứ 3"}
    assert _retail_total_is_uncertain(fields, 2, 3)
    assert not _retail_total_is_uncertain(fields, 1, 3)
    assert _retail_total_is_uncertain({"total is blurred"}, 0, 3)


async def test_receipt_verification_adjudicates_only_disputed_fields():
    initial = {"so_phieu": "0123", "ngay": "03/04/2026", "nguoi_nop": "Nguyễn An",
               "so_tien": 50000, "ly_do": "Thu tiền"}
    checked = {**initial, "ngay": "09/04/2026", "so_tien": 150000}
    replies = [{"receipts": [checked]}, {"ngay": "09/04/2026", "so_tien": 50000}]

    class Model:
        async def complete(self, messages, **kwargs):
            reply = replies.pop(0)
            if "receipts" not in reply:
                prompt = messages[0]["content"].split(" và chỉ trả JSON: ", 1)[1].split(".", 1)[0]
                assert prompt == "ngay, so_tien"
                assert "50000" not in messages[0]["content"]
            return SimpleNamespace(message={"content": json.dumps(reply)})

    image = SimpleNamespace(message_part=lambda: {"type": "image_url"})
    assert await _verify_handwritten(Model(), initial, image, image) == {**initial, "ngay": "09/04/2026"}


async def test_receipt_verifies_conflicting_written_amount_before_overriding():
    initial = {"so_phieu": "0123", "ngay": "03/04/2026", "nguoi_nop": "Nguyễn An",
               "so_tien": 50000, "ly_do": "Thu tiền"}
    replies = [
        {"receipts": [initial]},
        {"so_tien_chu": "mười lăm nghìn đồng", "nguoi_nop": None},
        {"so_tien_chu": "năm mươi nghìn đồng"},
        {"nguoi_nop": "Nguyễn An"},
    ]

    class Model:
        async def complete(self, messages, **kwargs):
            return SimpleNamespace(message={"content": json.dumps(replies.pop(0))})

    image = SimpleNamespace(message_part=lambda: {"type": "image_url"})

    async def crop(*args, **kwargs):
        return image

    assert await _verify_handwritten(Model(), initial, image, image, read_crop=crop) == initial
    assert not replies


async def test_receipt_uses_parseable_written_amount_if_readback_is_unparseable():
    initial = {"so_phieu": "0123", "ngay": "03/04/2026", "nguoi_nop": "Nguyễn An",
               "so_tien": 50000, "ly_do": "Thu tiền"}
    replies = [
        {"receipts": [initial]},
        {"so_tien_chu": "mười lăm nghìn đồng", "nguoi_nop": "Nguyễn An", "day": 3},
        {"so_tien_chu": "mười lăm tiền nghìn tiền"},
        {"nguoi_nop": "Nguyễn An"},
    ]

    class Model:
        async def complete(self, messages, **kwargs):
            return SimpleNamespace(message={"content": json.dumps(replies.pop(0))})

    image = SimpleNamespace(message_part=lambda: {"type": "image_url"})

    async def crop(*args, **kwargs):
        return image

    result = await _verify_handwritten(Model(), initial, image, image, read_crop=crop)
    assert result["so_tien"] == 15000
    assert not replies


async def test_receipt_accepts_a_day_only_after_the_day_crop_confirms_it():
    initial = {"so_phieu": "0123", "ngay": "03/02/2026", "nguoi_nop": "Lê Thị An",
               "so_tien": 50000, "ly_do": "Thu tiền"}
    replies = [
        {"receipts": [initial]},
        {"so_tien_chu": "năm mươi nghìn đồng", "nguoi_nop": None, "day": 9},
        {"day": 9},
        {"nguoi_nop": "Lê Thị An"},
    ]

    class Model:
        async def complete(self, messages, **kwargs):
            return SimpleNamespace(message={"content": json.dumps(replies.pop(0))})

    image = SimpleNamespace(message_part=lambda: {"type": "image_url"})

    async def crop(*args, **kwargs):
        return image

    actual = await _verify_handwritten(Model(), initial, image, image, read_crop=crop)
    assert actual["ngay"] == "09/02/2026"
    assert not replies


async def test_receipt_reading_keeps_missing_total_and_requires_one_row_per_image():
    row = dict(zip(_RETAIL, ("Cửa hàng A", "Hà Nội", "20/10/2026 10:55", "không đọc được")))

    class Model:
        async def complete(self, messages, **kwargs):
            assert kwargs == {"purpose": "vision", "json_response": True}
            return SimpleNamespace(message={"content": json.dumps({"receipts": [row]})})

    image = SimpleNamespace(message_part=lambda: {"type": "image_url"})
    assert await _read_group(Model(), [image], _RETAIL, handwritten=False) == [row]
    with pytest.raises(ValueError, match="do not match"):
        await _read_group(Model(), [image, image], _RETAIL, handwritten=False)


async def test_receipt_reading_normalizes_reason_key_variant():
    row = {"so_phieu": "0321", "ngay": "03/02/2026", "nguoi_nop": "Lê Thị Ngọc Anh",
           "so_tien": 435000, "ly_do_nop": "Thu tiền bán hàng hóa đơn tháng 2"}

    class Model:
        async def complete(self, messages, **kwargs):
            return SimpleNamespace(message={"content": json.dumps({"receipts": [row]})})

    image = SimpleNamespace(message_part=lambda: {"type": "image_url"})
    expected = {**row}
    expected["ly_do"] = expected.pop("ly_do_nop")
    fields = ("so_phieu", "ngay", "nguoi_nop", "so_tien", "ly_do")
    assert await _read_group(Model(), [image], fields, handwritten=True) == [expected]


async def test_suspended_backup_stops_the_chain_without_reporting_checksum_failure(task_ctx):
    files = task_ctx.root / "files"
    for name in ("quy_che_sao_luu.pdf", "dieu_chinh_quyen.pdf", "bang_phan_quyen.png", "nhat_ky_luu_tru_01.pdf"):
        (files / name).touch()
    (files / "yeu_cau.txt").write_text(
        "Người yêu cầu: N\nMốc thời gian khôi phục: 2026-04-26\nThư mục yêu cầu khôi phục: group_a\n",
        encoding="utf-8",
    )
    archive_dir = task_ctx.root / "backup"
    catalog = ["ma_goi;tep;loai;goi_cha;ngay_tao;sha256"]
    for index, parent in enumerate(("", "id0", "id1")):
        name = f"goi_{index}.tar.gz"
        data = str(index).encode()
        with tarfile.open(archive_dir / name, "w:gz") as archive:
            item = tarfile.TarInfo("group_a/data.txt")
            item.size = len(data)
            archive.addfile(item, BytesIO(data))
        checksum = sha256((archive_dir / name).read_bytes()).hexdigest()
        kind = "GIA_TANG" if index else "TOAN_PHAN"
        catalog.append(f"id{index};{name};{kind};{parent};0{index + 1}/04/2026;{checksum}")
    (archive_dir / "muc_luc.csv").write_text("\n".join(catalog), encoding="utf-8")
    result = await run_script(task_ctx, RESTORE, {"allowed": ["group_a"], "suspended": ["goi_1.tar.gz"]})
    assert result == {"files": 1, "invalid_packages": 0, "denied": 0}
    assert (task_ctx.root / "output/khoi_phuc/group_a/data.txt").read_text() == "0"


async def test_service_pool_update_preserves_other_keys_and_original(task_ctx):
    original = b"POOL_SIZE=4\r\nBIND_HOST=127.0.0.1\r\n"
    (task_ctx.root / "config/svc_test.env").write_bytes(original)
    (task_ctx.root / "config/other.ini").write_bytes(b"[test]\r\n")
    folder = task_ctx.root / "output/config"
    folder.mkdir()
    (folder.parent / "answer.json").write_text('{"da_ap_dung":[],"tu_choi":[]}', encoding="utf-8")
    assert await apply_config_service_updates(task_ctx, {"svc_test.env": 10}) == {"updated_service_files": 1}
    assert (folder / "svc_test.env").read_bytes() == original.replace(b"SIZE=4", b"SIZE=10")
    assert (folder / "other.ini").read_bytes() == b"[test]\r\n"
    assert (task_ctx.root / "config/svc_test.env").read_bytes() == original


async def test_service_pdf_batch_retries_omitted_approval():
    class Model:
        async def complete(self, messages, **kwargs):
            images = [part["image_url"]["url"] for part in messages[1]["content"] if part["type"] == "image_url"]
            assert kwargs["retry_until_deadline"]
            if len(images) > 1 or images[0].endswith("first.pdf"):
                rows = [{"i": 1, "mark": "cross"}]
            else:
                rows = [{"i": 1, "mark": "tick", "file": "svc_test.env", "signer": "A", "pool": 12}]
            return SimpleNamespace(message={"content": json.dumps({"rows": rows})})

    tables = [
        (SimpleNamespace(message_part=lambda: {"type": "image_url", "image_url": {"url": "first.pdf"}}), None),
        (SimpleNamespace(message_part=lambda: {"type": "image_url", "image_url": {"url": "second.pdf"}}), ["tick"]),
    ]
    result = await config_services._approval_rows(Model(), tables)
    assert [row["mark"] for row in result] == ["cross", "tick"]
    assert result[1]["pool"] == 12


async def test_primary_configuration_routes_edits_through_dates_and_scopes(task_ctx, monkeypatch):
    root = task_ctx.root / "config"
    files = {
        "portal.env": "PORT=8080\nWORKERS=4\nLOG_LEVEL=INFO\n",
        "portal.service": "ExecStart=/app/portal --port 8080\nMemoryMax=512M\n",
        "portal.conf": "proxy_pass http://127.0.0.1:8080;\n",
        "cron.jobs": "0 2 * * * /bin/backup-app\n",
        "svc_test.env": "POOL_SIZE=5\n",
    }
    for name, content in files.items():
        (root / name).write_text(content)

    async def read_pdf(ctx, path):
        if path.endswith("chinh_sach_thay_doi.pdf"):
            text = "127.0.0.1 0.0.0.0 MemoryMax WORKERS --port proxy_pass cron.jobs"
        else:
            text = (
                "YC-100 | 2026-11-01 | An | Nâng định mức bộ nhớ ứng dụng lên 2G.\n"
                "YC-101 | 2026-11-05 | An | Chuyển cổng phục vụ ứng dụng từ 8080 sang 8090.\n"
                "YC-102 | 2026-11-06 | Lan | Nâng số tiến trình của ứng dụng lên 6.\n"
                "YC-103 | 2026-11-07 | Lan | Dời lịch chạy sao lưu hằng ngày sang 4 giờ 15 phút.\n"
                "YC-104 | 2026-11-09 | An | Đặt LOG_LEVEL=ERROR trong portal.env.\n"
            )
        return {"text": text, "uncertain_fields": []}

    async def read_image(ctx, path, focus):
        return {"text": "portal.env portal.service portal.conf WORKERS", "uncertain_fields": []}

    monkeypatch.setattr(config_services, "read_pdf", read_pdf)
    monkeypatch.setattr(config_services, "read_image", read_image)
    review = config_services.ServiceReview(
        {"svc_test.env": 7},
        {"an": ("2026-11-01", "2026-11-08"), "lan": ("2026-11-01", "2026-11-30")},
        {"an": {"portal.env", "portal.service", "portal.conf"}, "lan": {"portal.env", "cron.jobs"}},
        set(files), {"YC-100"},
    )
    assert await config_services.run_service_config(task_ctx, review) == {
        "updated_service_files": 1, "approved_proposals": 3,
    }
    dest = task_ctx.root / "output"
    assert json.loads((dest / "answer.json").read_text()) == {
        "da_ap_dung": ["YC-101", "YC-102", "YC-103"],
        "tu_choi": [{"ma_phieu": key, "ma_ly_do": "THIEU_THAM_QUYEN"} for key in ("YC-100", "YC-104")],
    }
    assert (dest / "config/portal.env").read_text() == "PORT=8090\nWORKERS=6\nLOG_LEVEL=INFO\n"
    assert (dest / "config/portal.conf").read_text() == "proxy_pass http://127.0.0.1:8090;\n"
    assert (dest / "config/portal.service").read_text() == "ExecStart=/app/portal --port 8090\nMemoryMax=512M\n"
    assert (dest / "config/cron.jobs").read_text() == "15 4 * * * /bin/backup-app\n"
    assert (dest / "config/svc_test.env").read_text() == "POOL_SIZE=7\n"
