import base64
import io

import pytest

from team_agent.contracts import ImageResult, ModelProtocolError
from team_agent.documents._runtime import DocumentError
from team_agent.documents._vision import differences
from team_agent.documents.image_reader import read_image

from .builders import pdf, png, text_page
from .conftest import HAS_PIL

needs_pil = pytest.mark.skipif(not HAS_PIL, reason="pillow is not installed on this machine")


async def test_marks_source_and_uncertainty_survive(task):
    text = "1. Đã nộp ✓\n2. Còn nợ ✗\nSố tiền [gạch: 500.000] 450.000\nNgày: [không rõ]"
    task.replies = [ImageResult(text, ["ngày"])]
    raw = png(60, 40)
    path = task.add("phieu.png", raw)
    result = await read_image(task, path, "Đọc phiếu thu")
    assert result["text"] == text and result["source"] == path
    assert result["uncertain_fields"] == ["ngày"]
    [(images, prompt)] = task.vision_calls
    assert base64.b64decode(images[0].data_base64) == raw
    assert (images[0].mime_type, images[0].width, images[0].height) == ("image/png", 60, 40)
    assert prompt.startswith("Đọc phiếu thu") and "Không đoán" in prompt and "✗" in prompt


@pytest.mark.parametrize("reply", [ImageResult("Tổng: [không rõ]"), ImageResult("  ")])
async def test_unreported_gap_is_still_marked_uncertain(task, reply):
    task.replies = [reply]
    result = await read_image(task, task.add("mo.png", png()), "Đọc tổng tiền")
    assert result["uncertain_fields"]


async def test_invalid_vision_reply_is_a_retryable_failure(task):
    task.replies = [ModelProtocolError("Vision response was truncated")]
    with pytest.raises(DocumentError) as error:
        await read_image(task, task.add("a.png", png()), "Đọc")
    assert error.value.code == "VISION_INVALID" and error.value.retryable


async def test_infrastructure_errors_are_not_hidden(task):
    class GatewayDown(Exception):
        pass
    task.replies = [GatewayDown()]
    with pytest.raises(GatewayDown):
        await read_image(task, task.add("a.png", png()), "Đọc")


async def test_wrong_input_is_rejected_before_vision(task):
    good = task.add("a.png", png())
    cases = [(task.add("b.png", pdf([text_page("x")])), "Đọc", None, "NOT_AN_IMAGE"),
             (good, "  ", None, "INVALID_PROMPT"), (good, "Đọc", [5, 5, 5, 9], "INVALID_CROP"),
             (good, "Đọc", [0, 0, 9], "INVALID_CROP"), ("/etc/hostname", "Đọc", None, "PATH_NOT_ALLOWED")]
    for path, prompt, crop, code in cases:
        with pytest.raises(DocumentError) as error:
            await read_image(task, path, prompt, crop=crop)
        assert error.value.code == code
    assert not task.vision_calls


async def test_png_crop_works_without_optional_pillow(task):
    task.replies = [ImageResult("Họ tên: Lê Thị Ngọc Anh")]
    result = await read_image(task, task.add("a.png", png(60, 40)), "Đọc tên", crop=[0, 0, 20, 10])
    image = task.vision_calls[0][0][0]
    assert (image.width, image.height) == (60, 30)
    assert result["image"]["crop"] == [0, 0, 20, 10]


@needs_pil
async def test_crop_uses_original_pixels_and_enlarges_small_areas(task):
    from PIL import Image
    picture = Image.new("RGB", (400, 300), "white")
    picture.paste((255, 0, 0), (100, 50, 200, 100))
    out = io.BytesIO()
    picture.save(out, "PNG")
    path = task.add("form.png", out.getvalue())
    result = await read_image(task, path, "Đọc ô đỏ", crop=[100, 50, 200, 100])
    sent = Image.open(io.BytesIO(base64.b64decode(task.vision_calls[0][0][0].data_base64)))
    assert sent.size == (300, 150) and sent.getpixel((2, 2)) == sent.getpixel((297, 147)) == (255, 0, 0)
    assert result["image"] == {"original_width": 400, "original_height": 300, "sent_width": 300,
                               "sent_height": 150, "crop": [100, 50, 200, 100]}
    with pytest.raises(DocumentError) as error:
        await read_image(task, path, "Đọc", crop=[0, 0, 401, 10])
    assert error.value.code == "CROP_OUT_OF_RANGE"


@needs_pil
async def test_rotated_photo_oversize_and_multiframe(task):
    from PIL import Image
    exif = Image.Exif()
    exif[0x0112] = 6
    out = io.BytesIO()
    Image.new("RGB", (3000, 2000), "white").save(out, "JPEG", exif=exif)
    result = await read_image(task, task.add("chup.jpg", out.getvalue()), "Đọc")
    assert result["image"]["original_width"] == 2000 and result["image"]["sent_height"] == 1900
    out = io.BytesIO()
    frame = Image.new("L", (50, 50), 255)
    frame.save(out, "TIFF", save_all=True, append_images=[frame])
    result = await read_image(task, task.add("fax.tif", out.getvalue()), "Đọc")
    assert "2 khung" in result["uncertain_fields"][0]


def test_differences_name_the_field_and_ignore_layout():
    first = "Địa chỉ: số 14 đường Thành Công\nSố tiền: 250.000 đ\nGiám đốc: [trống]"
    second = "địa chỉ | số 12 đường Thành Công | Số tiền: 2.550.000 đ | Giám đốc"
    found = differences(first, second)
    assert len(found) == 2
    assert "«14» / «12»" in found[0] and "Địa chỉ số".lower() in found[0].lower()
    assert "«250.000» / «2.550.000»" in found[1]
    assert not differences("Tổng: 1.970.000 ☑", "tổng 1970000 ✓")
    assert differences("Đã nộp ✓", "Đã nộp ✗") and differences("Kèm 02", "Kèm 2")
    assert len(differences(" ".join(f"a{i} x" for i in range(40)), "x " * 40)) == 16


@needs_pil
async def test_verify_enlarges_and_reports_silent_misreadings(task):
    task.replies = [ImageResult("Địa chỉ: số 14 phố A", ["ngày"]), ImageResult("Địa chỉ: số 12 phố A")]
    result = await read_image(task, task.add("a.png", png(1000, 680)), "Đọc", verify=True)
    assert [c[0][0].width for c in task.vision_calls] == [1000, 1900]
    assert result["verified"] and result["text"] == "Địa chỉ: số 12 phố A"
    assert result["uncertain_fields"][0] == "ngày" and "«14» / «12»" in result["uncertain_fields"][1]
    assert result["image"]["sent_width"] == 1900


@needs_pil
async def test_failed_verification_keeps_the_first_reading(task):
    small, large = task.add("a.png", png(1000, 680)), task.add("b.png", png(1900, 20))
    task.replies = [ImageResult("Số 1"), ModelProtocolError("truncated"),
                    ImageResult("Số 1"), ImageResult("  "), ImageResult("Số 1"), ImageResult("Số 1")]
    for path in (small, small, large):
        result = await read_image(task, path, "Đọc", verify=True)
        assert result["text"] == "Số 1" and not result["verified"]
        assert "Chưa kiểm tra lại được" in result["uncertain_fields"][-1]
    task.remaining = 60.0
    calls = len(task.vision_calls)
    assert not (await read_image(task, small, "Đọc", verify=True))["verified"]
    assert len(task.vision_calls) == calls + 1
