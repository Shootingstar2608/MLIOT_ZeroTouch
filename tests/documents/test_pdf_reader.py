import json

import pytest

from team_agent.contracts import ExecResult, ImageResult, ModelProtocolError
from team_agent.documents import pdf_reader
from team_agent.documents._runtime import DocumentError
from team_agent.documents.pdf_reader import _is_garbled, _tidy, _vision_reason, read_pdf, render_pdf_page

from .builders import pdf, png, scan_page, text_page
from .conftest import HAS_POPPLER

LONG = "Hợp đồng số 00123 ký tại Hà Nội, giá trị 1.250.000 đồng."


# --- Real helper scripts, both backends -----------------------------------

async def test_text_pdf_keeps_vietnamese_leading_zeros_and_page_source(pdf_task):
    path = pdf_task.add("hd.pdf", pdf([text_page(LONG), text_page("Phụ lục: mã 007 ✓ đạt, 008 ✗ loại")]))
    result = await read_pdf(pdf_task, path)
    first, second = result["text"].split("\n\n")
    assert first.startswith("[Trang 1 | text_layer]") and LONG in first
    assert second.startswith("[Trang 2 | text_layer]") and "007 ✓" in second and "008 ✗" in second
    assert "Phụ lục" not in first
    assert result["source"] == path and result["total_pages"] == 2
    assert result["backend"] == pdf_task.backend
    assert result["uncertain_fields"] == [] and result["next_pages"] == []
    assert not pdf_task.vision_calls, "a good text layer must not cost vision tokens"


async def test_scanned_page_is_rendered_and_read_by_vision(pdf_task):
    pdf_task.replies = [ImageResult("Số tiền: [không rõ]", ["số tiền"])]
    path = pdf_task.add("mix.pdf", pdf([text_page(LONG), scan_page()]))
    result = await read_pdf(pdf_task, path)
    [(images, prompt)] = pdf_task.vision_calls
    assert images[0].mime_type == "image/jpeg" and max(images[0].width, images[0].height) == 1900
    assert "trang 2" in prompt
    assert "[Trang 2 | vision]\nSố tiền: [không rõ]" in result["text"]
    assert result["uncertain_fields"] == ["Trang 2: số tiền"]
    assert [p["methods"] for p in result["pages"]] == [["text_layer"], ["vision"]]


async def test_scan_with_thin_text_layer_keeps_both_sources(pdf_task):
    path = pdf_task.add("cam.pdf", pdf([scan_page("Scanned 01")]))
    result = await read_pdf(pdf_task, path)
    assert result["pages"][0]["methods"] == ["text_layer", "vision"]
    assert "Scanned 01" in result["text"] and "nội dung ảnh" in result["text"]


async def test_crossed_out_text_needs_visual_mode(pdf_task):
    """The text layer reports a struck value as normal, so visual must be available."""
    path = pdf_task.add("gach.pdf", pdf([text_page(LONG, strike=True)]))
    plain = await read_pdf(pdf_task, path)
    assert LONG in plain["text"] and not pdf_task.vision_calls
    pdf_task.replies = [ImageResult("[gạch: 1.250.000] 1.200.000")]
    seen = await read_pdf(pdf_task, path, visual=True)
    assert "[gạch: 1.250.000] 1.200.000" in seen["text"] and "text_layer" in seen["text"]


@pytest.mark.skipif(not HAS_POPPLER, reason="Poppler is required for margin trimming")
async def test_render_pdf_trims_blank_margins_without_rescaling_content(task):
    path = task.add("form.pdf", pdf([text_page("Short entry", strike=True)]))
    full = await render_pdf_page(task, path, 1, max_side=1000)
    cropped = await render_pdf_page(task, path, 1, max_side=1000, trim_margins=True)
    assert full.height == 1000
    assert 402 < cropped.width < full.width  # The line crosses 360 PDF points.
    assert cropped.height < full.height / 4
    assert not task.vision_calls


async def test_visual_mode_keeps_text_when_vision_is_deferred(pdf_task):
    path = pdf_task.add("partial.pdf", pdf([text_page(LONG, strike=True), scan_page()]))
    pdf_task.remaining = pdf_reader.MIN_REMAINING_SEC - 1

    result = await read_pdf(pdf_task, path, visual=True)

    assert result["backend"] == pdf_task.backend
    assert result["text"].startswith("[Trang 1 | text_layer]\n") and LONG in result["text"]
    assert [(page["page"], page["methods"]) for page in result["pages"]] == [(1, ["text_layer"])]
    assert result["next_pages"] == [1, 2] and result["unread_count"] == 2
    assert any("Trang 1: chưa kiểm tra bằng ảnh" in note for note in result["visual_notes"])
    assert len(pdf_task.commands) == 1 and not pdf_task.vision_calls


async def test_text_page_with_picture_is_flagged_not_silently_complete(pdf_task):
    path = pdf_task.add("dau.pdf", pdf([text_page("\n".join([LONG] * 3), image=True)]))
    result = await read_pdf(pdf_task, path)
    assert not pdf_task.vision_calls
    assert "Trang 1" in result["visual_notes"][0] and "visual=true" in result["visual_notes"][0]


async def test_long_document_is_paged_and_out_of_range_is_explicit(pdf_task):
    path = pdf_task.add("dai.pdf", pdf([text_page(f"{LONG} Trang so {n}") for n in range(1, 14)]))
    result = await read_pdf(pdf_task, path)
    assert [p["page"] for p in result["pages"]] == list(range(1, 11))
    assert result["next_pages"] == [11, 12, 13] and result["unread_count"] == 3
    rest = await read_pdf(pdf_task, path, [13, 11])
    assert [p["page"] for p in rest["pages"]] == [11, 13] and rest["next_pages"] == []
    with pytest.raises(DocumentError, match="has 13 pages") as error:
        await read_pdf(pdf_task, path, [14])
    assert error.value.code == "PAGE_OUT_OF_RANGE"


async def test_corrupt_pdf_has_a_stable_error(pdf_task):
    with pytest.raises(DocumentError) as error:
        await read_pdf(pdf_task, pdf_task.add("hong.pdf", b"%PDF-1.4\nbroken"))
    assert error.value.code == "INVALID_PDF"


# --- Path and input checks, no PDF library needed --------------------------

async def test_wrong_content_missing_file_and_symlink_escape(task, tmp_path):
    secret = tmp_path / "outside.pdf"
    secret.write_bytes(pdf([text_page("ngoài phạm vi")]))
    (task.root / "link.pdf").symlink_to(secret)
    cases = {task.add("anh.pdf", png()): "NOT_A_PDF", str(task.root / "none.pdf"): "FILE_NOT_FOUND",
             str(task.root / "link.pdf"): "PATH_NOT_ALLOWED"}
    for path, code in cases.items():
        with pytest.raises(DocumentError) as error:
            await read_pdf(task, path)
        assert error.value.code == code


async def test_bad_arguments_never_reach_the_container(task):
    inside = str(task.root / "a.pdf")
    cases = [(inside, list(range(1, 12)), "PAGE_LIMIT"), (inside, [0], "INVALID_PAGES"),
             (inside, [], "INVALID_PAGES"), (inside, [True], "INVALID_PAGES"),
             ("a.pdf", None, "INVALID_PATH"), (f"{task.root}/../x.pdf", None, "INVALID_PATH"),
             ("/etc/passwd", None, "PATH_NOT_ALLOWED")]
    for path, pages, code in cases:
        with pytest.raises(DocumentError) as error:
            await read_pdf(task, path, pages)
        assert error.value.code == code
    assert not task.commands


# --- Orchestration with canned task output ---------------------------------

def canned(task, monkeypatch, pages, total=None):
    async def run_script(ctx, source, args, *, timeout_sec):
        if "page" in args:
            return {"mime_type": "image/jpeg", "data_base64": "eA==", "width": 10, "height": 10}
        return {"backend": "fake", "total_pages": total or len(pages), "pages": [
            {"page": n, "text": text, "images": images} for n, (text, images) in enumerate(pages, 1)]}
    monkeypatch.setattr(pdf_reader, "run_script", run_script)
    return f"{task.root}/x.pdf"


async def test_focused_scan_reads_multiple_pages_in_one_vision_request(task, monkeypatch):
    path = canned(task, monkeypatch, [("", 1), ("", 1)])
    task.replies = [ImageResult("[Trang 1 | vision]\nDA-123\n[Trang 2 | vision]\n✓")]
    result = await read_pdf(task, path, focus="Mã dự án và dấu lưu hành")
    [(images, prompt)] = task.vision_calls
    assert len(images) == 2 and "Mã dự án" in prompt
    assert result["unread_count"] == 0
    assert [p["methods"] for p in result["pages"]] == [["vision"], ["vision"]]


async def test_vision_pages_are_capped_and_the_rest_is_reported(task, monkeypatch):
    path = canned(task, monkeypatch, [("", 1)] * 8 + [("Scanned 09", 1), (LONG, 0)])
    result = await read_pdf(task, path)
    assert len(task.vision_calls) == 8
    assert result["next_pages"] == [9]
    assert "[Trang 9 | text_layer]\nScanned 09" in result["text"]
    assert "[Trang 10 | text_layer]" in result["text"], "text pages are still read"


async def test_one_failed_vision_page_keeps_the_others(task, monkeypatch):
    path = canned(task, monkeypatch, [("", 1), ("", 1)])
    task.replies = [ModelProtocolError("Vision response was truncated"), ImageResult("trang hai")]
    result = await read_pdf(task, path)
    assert "[Trang 2 | vision]\ntrang hai" in result["text"]
    assert result["pages"][0]["methods"] == []
    assert any("Trang 1: không đọc được" in f for f in result["uncertain_fields"])


async def test_vision_does_not_start_without_enough_time(task, monkeypatch):
    path = canned(task, monkeypatch, [(LONG, 0), ("", 1)])
    task.remaining = 10
    result = await read_pdf(task, path)
    assert not task.vision_calls and result["next_pages"] == [2] and LONG in result["text"]


async def test_output_stays_below_core_limit_and_reports_what_is_missing(task, monkeypatch):
    dense = '"ô\\\n' * 3000
    path = canned(task, monkeypatch, [(dense, 0), (LONG, 0)])
    result = await read_pdf(task, path)
    assert len(json.dumps(result, ensure_ascii=False)) < 15_000
    assert result["pages"][0]["truncated"] and "bị cắt" in result["uncertain_fields"][0]
    assert result["next_pages"] == [2]


async def test_helper_crash_and_invalid_json_become_document_errors(task, monkeypatch):
    for outcome, code in [(ExecResult(127, "", "python3: not found"), "TASK_COMMAND_FAILED"),
                          (ExecResult(0, "oops", ""), "INVALID_HELPER_OUTPUT")]:
        async def broken(command, timeout_sec=30.0, outcome=outcome):
            return outcome
        monkeypatch.setattr(task, "exec", broken)
        with pytest.raises(DocumentError) as error:
            await read_pdf(task, f"{task.root}/x.pdf")
        assert error.value.code == code


def test_page_classification():
    assert _vision_reason("", 0) and _vision_reason("Trang 1", 1)
    assert _vision_reason("Trang bìa", 0) is None and _vision_reason(LONG * 3, 1) is None
    assert _is_garbled("\ue001\ue002\ufffd abc") and not _is_garbled(LONG)
    assert _tidy("Mã    SL  \n\n\n001     5\f") == "Mã    SL\n\n001     5"
