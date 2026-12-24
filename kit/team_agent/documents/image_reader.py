"""Owner B: Read a runtime image via ctx.vision and preserve uncertain fields."""
from __future__ import annotations

from ..contracts import ImageResult, ToolContext
from ._runtime import DocumentError, check_path, run_script
from ._vision import MAX_TEXT_CHARS, differences, fit, image_input, transcribe

# About 1 token per 1,024 pixels: a full A4 page at this size is ~2,500 tokens.
MAX_SIDE = 1900
MIN_CROP_SIDE = 1000
# The second reading needs one model call (45 s) plus image preparation.
VERIFY_MIN_REMAINING_SEC = 75

_LOAD = r'''
def main(args):
    path = task_file(args["path"], args["roots"], 40000000)
    with open(path, "rb") as f:
        raw = f.read()
    if raw[:5] == b"%PDF-":
        raise Fail("NOT_AN_IMAGE", "This is a PDF; use doc_read_pdf")
    mime, width, height = sniff(raw)
    crop, limit = args.get("crop"), args["max_side"]
    # Plain PNG/JPEG of a reasonable size needs no extra library. EXIF may
    # carry a rotation, which must be applied before coordinates make sense.
    if (mime and not crop and max(width, height) <= limit and len(raw) <= 4000000
            and max(width, height) >= args["min_side"]
            and b"Exif\x00\x00" not in raw[:65536]):
        return packed(raw, original_width=width, original_height=height, frames=1)
    need("PIL", "pillow>=9,<14")
    from PIL import Image, ImageOps
    try:
        image = Image.open(io.BytesIO(raw))
        frames = getattr(image, "n_frames", 1)
        source_format = image.format
        image = ImageOps.exif_transpose(image)
        image.load()
    except Exception as exc:
        raise Fail("NOT_AN_IMAGE", "Cannot decode image: %s" % exc)
    original = image.size
    if crop:
        x0, y0, x1, y1 = crop
        if x1 > original[0] or y1 > original[1]:
            raise Fail("CROP_OUT_OF_RANGE", "Crop exceeds image size %dx%d" % original)
        image = image.crop((x0, y0, x1, y1))
    if image.mode in ("RGBA", "LA", "PA") or "transparency" in image.info:
        rgba = image.convert("RGBA")
        image = Image.new("RGB", rgba.size, "white")
        image.paste(rgba, mask=rgba.getchannel("A"))
    else:
        image = image.convert("RGB")
    side = max(image.size)
    scale = 1.0
    if side > limit:
        scale = float(limit) / side
    elif side < args["min_side"]:
        scale = min(3.0, float(args["min_side"]) / side)
    if scale != 1.0:
        image = image.resize((max(1, round(image.size[0] * scale)),
                              max(1, round(image.size[1] * scale))), Image.LANCZOS)
    out = io.BytesIO()
    if source_format != "JPEG":
        image.save(out, "PNG")
    if source_format == "JPEG" or out.tell() > 3000000:
        out = io.BytesIO()
        image.save(out, "JPEG", quality=90)
    return packed(out.getvalue(), original_width=original[0], original_height=original[1],
                  frames=frames)
'''


async def read_image(ctx: ToolContext, path: str, prompt: str, *,
                     crop: list[int] | None = None, verify: bool = False) -> dict:
    """Read a runtime image via ctx.vision and preserve uncertain fields.

    ``crop`` is ``[left, top, right, bottom]`` in original (upright) pixels.
    ``verify`` reads an enlarged copy as well and reports every disagreement;
    the returned text is then the enlarged reading.
    """
    path = check_path(path)
    if not isinstance(prompt, str) or not prompt.strip():
        raise DocumentError("INVALID_PROMPT", "Say what to read from the image")
    if crop is not None and (
            len(crop) != 4 or any(type(v) is not int or v < 0 for v in crop)
            or crop[0] >= crop[2] or crop[1] >= crop[3]):
        raise DocumentError("INVALID_CROP", "Use [left, top, right, bottom] in pixels")
    prompt = prompt.strip()

    async def load(min_side: int) -> dict:
        return await run_script(ctx, _LOAD, {
            "path": path, "crop": crop, "max_side": MAX_SIDE, "min_side": min_side},
            timeout_sec=45)

    data = await load(MIN_CROP_SIDE if crop else 0)
    image = image_input(data)
    result = await transcribe(ctx, image, prompt)
    verified = False
    if verify:
        first = result
        try:
            if ctx.remaining_seconds() < VERIFY_MIN_REMAINING_SEC:
                raise DocumentError("NO_TIME", "không đủ thời gian")
            larger = image_input(await load(MAX_SIDE))
            if larger.width <= image.width:
                raise DocumentError("NOT_ENLARGED", "ảnh đã ở cỡ tối đa, hãy dùng crop")
            second = await transcribe(ctx, larger, prompt)
            if not second.text.strip():
                raise DocumentError("VISION_INVALID", "lần đọc thứ hai trống")
        except DocumentError as exc:
            # Keep the first reading: failing to verify must not lose it.
            result = ImageResult(first.text, [
                *first.uncertain_fields, f"Chưa kiểm tra lại được: {exc}"])
        else:
            image, verified = larger, True
            result = ImageResult(second.text, list(dict.fromkeys([
                *first.uncertain_fields, *second.uncertain_fields,
                *differences(first.text, second.text)])))
    text, truncated = fit(result.text, MAX_TEXT_CHARS)
    uncertain = list(result.uncertain_fields)
    if truncated:
        uncertain.append("Nội dung dài bị cắt; đọc lại từng vùng bằng crop")
    if data.get("frames", 1) > 1:
        uncertain.append(f"Tệp có {data['frames']} khung/trang; chỉ khung đầu được đọc")
    return {"source": path, "text": text, "uncertain_fields": uncertain,
            "verified": verified,
            "image": {"original_width": data["original_width"],
                      "original_height": data["original_height"],
                      "sent_width": image.width, "sent_height": image.height, "crop": crop}}
