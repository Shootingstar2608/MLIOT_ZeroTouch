import json
from types import SimpleNamespace

import pytest

from team_agent.files import privacy_review
from team_agent.files._runtime import run_script
from team_agent.files.privacy_review import _SCRIPT, _observe


async def test_privacy_review_reconciles_dates_exceptions_and_visual_evidence(task_ctx):
    root = task_ctx.root
    source = root / "chia_se"
    files = {
        "people.txt": "Số CCCD: 012345 – 678901\nLiên hệ: 091.234.5678\n",
        "tax.csv": "mst_don_vi,hotline\n0912345678,18001111\n",
        "excluded.txt": "Mã hợp đồng: A1234567\n",
        "notes.txt": "Lịch họp nhóm\n",
        "active.pdf": "bytes from original scan",
        "cancelled.png": "bytes from original image",
        "exports.csv": (
            "he,ngay_chup,ma_truong,gia_tri\n"
            "A,2026-05-01,F,R-example\n"
            "A,2026-05-02,F,\n"
        ),
    }
    for name, content in files.items():
        (source / name).write_text(content)
    (root / "files/tu_dien_truong.csv").write_text(
        "he,ma_truong,tu_ngay,den_ngay,loai,trang_thai\n"
        "A,F,2026-04-01,2026-06-30,CCCD,AP_DUNG\n"
        "A,F,2026-05-01,2026-05-15,SDT,AP_DUNG\n"
        "A,F,2026-05-01,2026-05-01,HO_CHIEU,AP_DUNG\n"
        "A,F,2026-05-01,2026-05-01,NOI_BO,DA_HUY_BO\n"
        "B,F,2026-05-01,2026-05-01,CCCD,AP_DUNG\n"
    )
    args = {
        "exceptions": ["A1234567"],
        "visual": {
            "active.pdf": {"active": [["SĐT", "+84 912 345 678"]], "excluded": True},
            "cancelled.png": {"active": [], "excluded": True},
        },
    }
    expected = {"files_reviewed": 7, "restricted": 3, "excluded": 3}
    assert await run_script(task_ctx, _SCRIPT, args) == expected
    assert await run_script(task_ctx, _SCRIPT, args) == expected
    report = json.loads((root / "output/answer.json").read_text())
    assert report == {
        "tep_du_lieu_ca_nhan": [
            {"tep": "active.pdf", "loai": ["SDT"]},
            {"tep": "exports.csv", "loai": ["HO_CHIEU"]},
            {"tep": "people.txt", "loai": ["CCCD", "SDT"]},
        ],
        "khong_chuyen": ["cancelled.png", "excluded.txt", "tax.csv"],
    }
    for row in report["tep_du_lieu_ca_nhan"]:
        assert (root / "output/han_che" / row["tep"]).read_bytes() == (source / row["tep"]).read_bytes()
    assert not (root / "output/han_che/notes.txt").exists()


async def test_sample_heading_triggers_verification_of_claimed_active_value(monkeypatch):
    async def task_script(ctx, source, args):
        if not args:
            return {"visual": {"sample.pdf": 2}, "exception_pages": 1}
        assert args["visual"] == {"sample.pdf": {"active": [], "excluded": True}}
        return {"excluded": 1}

    async def render(ctx, path, page, size):
        return (path, page, size)

    async def observe(model, images, *, exceptions, check_sample=False):
        if exceptions:
            return [{"values": [], "uncertain": False}]
        if check_sample:
            assert images == [("/app/chia_se/sample.pdf", 2, 1750)]
            return [{"active": [], "excluded": True, "sample": True, "uncertain": False}]
        return [
            {"active": [], "excluded": False, "sample": True, "uncertain": False},
            {"active": [["Số hồ sơ", "012345678901"]], "excluded": False,
             "sample": False, "uncertain": False},
        ]

    monkeypatch.setattr(privacy_review, "run_script", task_script)
    monkeypatch.setattr(privacy_review, "_render", render)
    monkeypatch.setattr(privacy_review, "_observe", observe)
    assert await privacy_review.run_privacy_review(None, None) == {"excluded": 1}


async def test_privacy_review_requires_evidence_for_every_visual_file(task_ctx):
    (task_ctx.root / "chia_se/unread.pdf").touch()
    with pytest.raises(ValueError, match="Incomplete privacy document inventory"):
        await run_script(task_ctx, _SCRIPT, {"exceptions": [], "visual": {}})
    assert not (task_ctx.root / "output/answer.json").exists()


async def test_privacy_review_rejects_missing_page_observation():
    class Model:
        async def complete(self, messages, **kwargs):
            return SimpleNamespace(message={"content": '{"pages": []}'})

    image = SimpleNamespace(message_part=lambda: {"type": "image_url"})
    with pytest.raises(ValueError, match="page count"):
        await _observe(Model(), [image], exceptions=False)


async def test_privacy_review_accepts_rows_without_a_sample_indicator():
    row = {"i": 1, "excluded": True, "uncertain": False, "active": []}

    class Model:
        async def complete(self, messages, **kwargs):
            assert kwargs["record_content"] is False
            return SimpleNamespace(message={"content": json.dumps({"pages": [row]})})

    image = SimpleNamespace(message_part=lambda: {"type": "image_url"})
    assert await _observe(Model(), [image], exceptions=False) == [row]


async def test_privacy_review_retries_malformed_single_page_evidence(monkeypatch):
    calls=[]

    async def task_script(ctx, source, args):
        if not args:
            return {"visual":{"scan.pdf":1},"exception_pages":0}
        return {"files_reviewed":1,"restricted":0,"excluded":0}

    async def render(ctx, path, page, size):
        return (path,page,size)

    async def observe(model, images, *, exceptions, check_sample=False, check_image=False):
        calls.append(images[0][2])
        if len(calls)==1:
            raise ValueError("Malformed vision JSON")
        return [{"active":[],"excluded":False,"uncertain":False}]

    monkeypatch.setattr(privacy_review,"run_script",task_script)
    monkeypatch.setattr(privacy_review,"_render",render)
    monkeypatch.setattr(privacy_review,"_observe",observe)
    assert await privacy_review.run_privacy_review(None,None)=={"files_reviewed":1,"restricted":0,"excluded":0}
    assert calls==[1150,1750,1750]


async def test_exception_table_uses_agreement_on_codes_not_spacing(monkeypatch):
    async def task_script(ctx, source, args):
        if not args:
            return {"visual": {}, "exception_pages": 1}
        assert args == {"visual": {}, "exceptions": ["012345678901"]}
        return {"excluded": 1}

    async def render(ctx, path, page, size):
        return size

    async def observe(model, images, *, exceptions):
        assert exceptions
        values = {1500: "012345 – 678901", 1900: "012345 678902", 2150: "012345678901"}
        return [{"values": [values[images[0]]], "uncertain": False}]

    monkeypatch.setattr(privacy_review, "run_script", task_script)
    monkeypatch.setattr(privacy_review, "_render", render)
    monkeypatch.setattr(privacy_review, "_observe", observe)
    assert await privacy_review.run_privacy_review(None, None) == {"excluded": 1}
