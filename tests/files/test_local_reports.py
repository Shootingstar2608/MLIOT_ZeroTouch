import json
from types import SimpleNamespace

import pytest

from team_agent.files._runtime import run_script
from team_agent.files.log_summary import _SCRIPT
from team_agent.files.purchase_list import filter_purchase_rows
from team_agent.files.receipt_reports import _read_group, _RETAIL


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
