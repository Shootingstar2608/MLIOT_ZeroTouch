"""Owner B: Read text with page provenance; render scan/visual pages via task tools."""
from __future__ import annotations

from time import monotonic
import re
import unicodedata

from ..contracts import ModelProtocolError, ToolContext
from ._runtime import DocumentError, check_path, run_script
from ._vision import MAX_TEXT_CHARS, RULES, UNREADABLE, fit, image_input, json_size, transcribe
from .image_reader import MAX_SIDE

MAX_PAGES = 10
MAX_VISION_PAGES = 8
# A page with an image and less text than this is probably a scan whose text
# layer only holds a stamp, header or page number.
SPARSE_CHARS = 100
TOOL_TIMEOUT_SEC = 150.0
# Do not start a render+vision pair (up to 30s + 45s) that the timeout would kill.
VISION_START_LIMIT_SEC = 70.0
MIN_REMAINING_SEC = 30.0

_BACKEND = r'''
def run(argv, timeout=20):
    done = subprocess.run(argv, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=timeout)
    if done.returncode != 0:
        message = done.stderr.decode("utf-8", "replace").strip()
        if "password" in message.lower():
            raise Fail("PDF_ENCRYPTED", "The PDF needs a password")
        raise Fail("INVALID_PDF", message[:300] or "PDF tool failed")
    return done.stdout

def has_poppler():
    return all(shutil.which(t) for t in ("pdfinfo", "pdftotext", "pdftoppm", "pdfimages"))

def open_pdfium(path):
    pdfium = need("pypdfium2", "pypdfium2>=4.30,<6")
    try:
        return pdfium.PdfDocument(path)
    except Exception as exc:
        code = "PDF_ENCRYPTED" if "password" in str(exc).lower() else "INVALID_PDF"
        raise Fail(code, str(exc))

def checked_pdf(args):
    path = task_file(args["path"], args["roots"], 100000000)
    with open(path, "rb") as f:
        if b"%PDF-" not in f.read(1024):
            raise Fail("NOT_A_PDF", "File content is not a PDF")
    return path
'''

_READ = _BACKEND + r'''
def choose(total, wanted, limit):
    if wanted is None:
        return list(range(1, min(total, limit) + 1))
    bad = [p for p in wanted if p > total]
    if bad:
        raise Fail("PAGE_OUT_OF_RANGE", "Pages %s do not exist; the PDF has %d pages" % (bad, total))
    return wanted

def main(args):
    path = checked_pdf(args)
    pages = []
    if has_poppler():
        total = 0
        for line in run(["pdfinfo", path]).decode("utf-8", "replace").splitlines():
            if line.startswith("Pages:"):
                total = int(line.split()[1])
        for n in choose(total, args["pages"], args["max_pages"]):
            span = ["-f", str(n), "-l", str(n)]
            text = run(["pdftotext", "-enc", "UTF-8", "-layout"] + span + [path, "-"])
            listing = run(["pdfimages", "-list"] + span + [path]).decode("utf-8", "replace")
            images = 0
            for row in listing.splitlines()[2:]:
                cells = row.split()
                if len(cells) > 4 and cells[2] in ("image", "stencil") and (
                        int(cells[3]) * int(cells[4]) >= 2500):
                    images += 1
            pages.append({"page": n, "text": text.decode("utf-8", "replace")[:200000],
                          "images": images})
        return {"backend": "poppler", "total_pages": total, "pages": pages}
    pdf = open_pdfium(path)
    total = len(pdf)
    for n in choose(total, args["pages"], args["max_pages"]):
        page = pdf[n - 1]
        images = sum(1 for obj in page.get_objects() if obj.type == 3)  # FPDF_PAGEOBJ_IMAGE
        pages.append({"page": n, "text": page.get_textpage().get_text_bounded()[:200000],
                      "images": images})
    return {"backend": "pypdfium2", "total_pages": total, "pages": pages}
'''

_RENDER = _BACKEND + r'''
from collections import Counter
import re

def page_content_bounds(raw):
    # Poppler writes an uncompressed P6 header followed by RGB pixel rows.
    header = re.match(rb"P6\s+(\d+)\s+(\d+)\s+255\n", raw)
    if not header:
        return None
    width, height = map(int, header.groups())
    pixels = raw[header.end():]
    if len(pixels) != width * height * 3:
        return None
    stride = width * 3
    sample = Counter(pixels[y * stride + x * 3:y * stride + x * 3 + 3]
                     for y in range(0, height, max(1, height // 24))
                     for x in range(0, width, max(1, width // 24)))
    # A scan can fill the page with an off-white paper color. Trim only a
    # dominant, light neutral background and retain the full marked region.
    flat = [color for color, count in sample.items() if count >= sum(sample.values()) * .12
            and 220 <= min(color) < 250 and max(color) - min(color) <= 30]
    def background(colors):
        alternatives = [rb"[\xfa-\xff]{3}", *(re.escape(color) for color in colors)]
        return re.compile(rb"(?:" + b"|".join(alternatives) + rb")*")

    from_left = background(flat)
    from_right = background([color[::-1] for color in flat])
    left, top, right, bottom = width, height, 0, 0
    for y in range(height):
        row = pixels[y * stride:(y + 1) * stride]
        leading = from_left.match(row).end()
        if leading < stride:
            trailing = from_right.match(row[::-1]).end()
            left = min(left, leading // 3)
            right = max(right, width - trailing // 3)
            top, bottom = min(top, y), y + 1
    if left >= right or top >= bottom:
        return None
    padding = max(8, max(width, height) // 80)
    x, y = max(0, left - padding), max(0, top - padding)
    w, h = min(width, right + padding) - x, min(height, bottom + padding) - y
    if w * h >= width * height * .9:
        return None
    return ["-x", str(x), "-y", str(y), "-W", str(w), "-H", str(h)]

def main(args):
    path, n, side = checked_pdf(args), args["page"], args["max_side"]
    if has_poppler():
        options = ["-f", str(n), "-l", str(n), "-singlefile", "-scale-to", str(side)]
        crop = page_content_bounds(run(["pdftoppm", *options, path])) if args.get("trim_margins") else None
        return packed(run(["pdftoppm", "-jpeg", "-jpegopt", "quality=90", *options,
                           *(crop or []), path], timeout=25))
    pdf = open_pdfium(path)
    need("PIL", "pillow>=9,<14")
    page = pdf[n - 1]
    out = io.BytesIO()
    page.render(scale=float(side) / max(page.get_size())).to_pil().convert("RGB").save(
        out, "JPEG", quality=90)
    return packed(out.getvalue())
'''


_TABLE_RENDER = _BACKEND + r'''
def runs(values):
    result = []
    for value in values:
        if result and value == result[-1][1] + 1:
            result[-1][1] = value
        else:
            result.append([value, value])
    return result

def checkbox_marks(grey, rules, body_rows):
    # Only accept the supported ruled layouts. Other layouts go to vision.
    if len(rules) != 4:
        return None
    _, *edges = [first for first, _ in rules[:body_rows + 2]]
    header_end, bottom = edges[0], edges[-1]
    width, _ = grey.size
    row_span = range(header_end + 3, bottom - 2)
    grid = runs(x for x in range(width)
                if grey.getpixel((x, bottom)) < 150)
    left, right = max(grid, key=lambda pair: pair[1] - pair[0])
    walls = runs(x for x in range(left, right + 1)
                 if sum(grey.getpixel((x, y)) < 175 for y in row_span) >= len(row_span) * .8)
    if len(walls) < 3 or right - walls[-1][1] > 4:
        return None
    column = walls[-2][1] + 4, walls[-1][0] - 3
    marks = []
    for top, end in zip(edges, edges[1:]):
        tile = grey.crop((column[0], top + 4, column[1], end - 3))
        ink = tile.point(lambda grey: 255 if grey < 140 else 0)
        bounds = ink.getbbox()
        if not bounds:
            return None
        x1, y1, x2, y2 = bounds
        w, h = x2 - x1, y2 - y1
        if not (16 <= w <= 27 and 16 <= h <= 27 and abs(w - h) <= 4):
            return None
        mark = ink.crop(bounds)
        if any(sum(bool(mark.getpixel((x, y))) for x in range(w)) < w * .6 for y in (1, h - 2)):
            return None
        edge = round(w * .22)
        center = mark.crop((edge, edge, w - edge, h - edge)).resize((16, 16))
        top_left = sum(center.getpixel((x, y)) > 140 for x in range(7) for y in range(7))
        bottom_right = sum(center.getpixel((x, y)) > 140 for x in range(10, 16) for y in range(9, 16))
        top_right = sum(center.getpixel((x, y)) > 140 for x in range(9, 16) for y in range(7))
        if min(top_left, bottom_right, top_right) >= 7:
            marks.append("cross")
        elif top_left <= 3 and bottom_right <= 3 and top_right >= 7:
            marks.append("tick")
        else:
            return None
    return marks

def main(args):
    path = checked_pdf(args)
    if not has_poppler():
        raise Fail("PDF_BACKEND", "Selecting scanned approval tables requires Poppler")
    need("PIL", "pillow>=9,<14")
    from PIL import Image
    count = next(int(line.split()[1]) for line in run(["pdfinfo", path]).decode().splitlines()
                 if line.startswith("Pages:"))
    if not 1 <= count <= 6:
        raise Fail("PAGE_LIMIT", "Too many pages to identify the scanned table")
    candidates = []
    for page in range(1, count + 1):
        image = run(["pdftoppm", "-png", "-f", str(page), "-l", str(page), "-singlefile",
                     "-scale-to", "1000", path])
        grey = Image.open(io.BytesIO(image)).convert("L")
        width, height = grey.size
        samples = range(round(width * .06), round(width * .95), 3)
        lines = [y for y in range(58, min(height, 225))
                 if sum(grey.getpixel((x, y)) < 150 for x in samples) >= len(samples) * .72]
        candidates.append((len(lines), page, image, runs(lines), grey))
    candidates.sort(reverse=True)
    score, page, image, lines, grey = candidates[0]
    if score < 3 or (count > 1 and score <= candidates[1][0] + 1):
        raise Fail("AMBIGUOUS_PAGE", "Could not identify a unique table page")
    mark_rows = args.get("mark_rows")
    marks = checkbox_marks(grey, lines, mark_rows) if mark_rows else None
    return packed(image, page=page, marks=marks)
'''


async def read_pdf_table_image(ctx: ToolContext, path: str):
    """Render the unique ruled table page after checking the layout of every page."""
    rendered = await run_script(ctx, _TABLE_RENDER, {"path": check_path(path)}, timeout_sec=35)
    return image_input(rendered)


async def read_pdf_table_marks(ctx: ToolContext, path: str, *, body_rows: int = 2):
    """Check the mark column of a ruled table and keep the image for ambiguous cases."""
    if body_rows not in (1, 2):
        raise ValueError("Expected a one- or two-row checkbox table")
    rendered = await run_script(ctx, _TABLE_RENDER, {
        "path": check_path(path), "mark_rows": body_rows,
    }, timeout_sec=35)
    return image_input(rendered), rendered["marks"]


async def render_pdf_page(ctx: ToolContext, path: str, page: int, *, max_side: int = MAX_SIDE,
                          trim_margins: bool = False):
    """Render one known PDF page without asking the model to transcribe it."""
    data = await run_script(ctx, _RENDER, {
        "path": check_path(path), "page": page, "max_side": max_side, "trim_margins": trim_margins,
    }, timeout_sec=30)
    return image_input(data)


def _tidy(text: str) -> str:
    """Drop trailing/blank padding but keep column alignment, which carries meaning."""
    lines: list[str] = []
    for line in text.replace("\r\n", "\n").replace("\f", "").split("\n"):
        line = line.rstrip()
        if line or (lines and lines[-1]):
            lines.append(line)
    return "\n".join(lines).strip("\n")


def _is_garbled(text: str) -> bool:
    """Broken font maps yield replacement, private-use or control characters."""
    chars = [c for c in text if not c.isspace()]
    bad = sum(c == "\ufffd" or unicodedata.category(c) in {"Co", "Cc", "Cn"} for c in chars)
    return bool(chars) and bad / len(chars) > 0.1


def _vision_reason(text: str, images: int) -> str | None:
    count = sum(not c.isspace() for c in text)
    if count == 0:
        return "không có lớp text"
    if _is_garbled(text):
        return "lớp text bị lỗi mã"
    if images and count < SPARSE_CHARS:
        return "lớp text quá ít so với ảnh trên trang"
    return None


def _check_pages(pages: list[int] | None) -> list[int] | None:
    if pages is None:
        return None
    if not pages or any(type(p) is not int or p < 1 for p in pages):
        raise DocumentError("INVALID_PAGES", "Pages are 1-based integers")
    unique = sorted(set(pages))
    if len(unique) > MAX_PAGES:
        raise DocumentError("PAGE_LIMIT", f"Read at most {MAX_PAGES} pages per call")
    return unique


async def read_pdf(ctx: ToolContext, path: str, pages: list[int] | None = None, *,
                   visual: bool = False, focus: str | None = None) -> dict:
    """Read text with page provenance; render scan/visual pages via task tools.

    ``visual=True`` also looks at pages whose text layer is fine, because ticks,
    strikethrough, stamps and handwriting never appear in that layer.
    Pages with deferred vision keep any usable text and appear in ``next_pages``.
    """
    started = monotonic()
    path = check_path(path)
    wanted = _check_pages(pages)
    data = await run_script(ctx, _READ, {"path": path, "pages": wanted, "max_pages": MAX_PAGES},
                            timeout_sec=60)
    total = data["total_pages"]
    if focus and ctx.remaining_seconds() >= MIN_REMAINING_SEC and 1 < len(data["pages"]) <= 5 and all(
        _vision_reason(_tidy(item["text"]), item["images"]) for item in data["pages"]
    ):
        numbers = [item["page"] for item in data["pages"]]
        images = []
        for number in numbers:
            rendered = await run_script(ctx, _RENDER, {"path": path, "page": number, "max_side": MAX_SIDE},
                                        timeout_sec=30)
            images.append(image_input(rendered))
        try:
            reading = await ctx.vision(images, (
                f"Các ảnh là các trang PDF theo thứ tự {numbers}. Chỉ chép nội dung liên quan: {focus}. "
                "Mỗi trang phải mở đầu bằng [Trang N | vision] trên một dòng. Ghi [không có trường liên quan] "
                "nếu trang không có trường cần đọc.\n\n" + RULES
            ))
        except ModelProtocolError as exc:
            raise DocumentError("VISION_INVALID", str(exc), retryable=True) from exc
        reported = [int(match) for match in re.findall(r"(?m)^\[Trang (\d+) \| vision\]", reading.text)]
        body, cut = fit(reading.text, MAX_TEXT_CHARS)
        uncertain = list(reading.uncertain_fields)
        if UNREADABLE in reading.text and not uncertain:
            uncertain.append("Có trường không đọc được. Kiểm tra lại trang tương ứng.")
        if reported != numbers or cut:
            uncertain.append("Thiếu nhãn trang hoặc bản chép bị cắt. Đọc riêng các trang liên quan.")
        unread = (numbers if uncertain else []) + (
            [n for n in range(1, total + 1) if n not in numbers] if wanted is None else [])
        return {
            "source": path, "total_pages": total, "backend": data["backend"],
            "pages": [{"page": item["page"], "methods": ["vision"] if item["page"] in reported else [],
                       "embedded_images": item["images"], "truncated": cut} for item in data["pages"]],
            "text": body, "visual_notes": ["Đọc các trường được yêu cầu trên ảnh các trang."],
            "uncertain_fields": uncertain, "next_pages": unread[:MAX_PAGES], "unread_count": len(unread),
        }
    sections: list[str] = []
    meta: list[dict] = []
    notes: list[str] = []
    uncertain: list[str] = []
    unread: list[int] = []
    budget, vision_used = MAX_TEXT_CHARS, 0

    for item in data["pages"]:
        number, images = item["page"], item["images"]
        text = _tidy(item["text"])
        if budget < 200:
            unread.append(number)
            continue
        reason = _vision_reason(text, images)
        parts: list[tuple[str, str]] = []
        if text and not _is_garbled(text):
            parts.append(("text_layer", text))
        if reason or visual:
            if (vision_used >= MAX_VISION_PAGES
                    or monotonic() - started > VISION_START_LIMIT_SEC
                    or ctx.remaining_seconds() < MIN_REMAINING_SEC):
                unread.append(number)
                notes.append(f"Trang {number}: chưa kiểm tra bằng ảnh do giới hạn thời gian "
                             "hoặc số trang")
                if not parts:
                    continue
            else:
                vision_used += 1
                if reason:
                    notes.append(f"Trang {number}: đọc bằng ảnh vì {reason}")
                try:
                    rendered = await run_script(ctx, _RENDER, {
                        "path": path, "page": number, "max_side": MAX_SIDE}, timeout_sec=30)
                    seen = await transcribe(ctx, image_input(rendered),
                                            f"Chép toàn bộ nội dung trang {number} của tài liệu.")
                except DocumentError as exc:
                    # One bad page must not discard the pages already read.
                    uncertain.append(f"Trang {number}: không đọc được bằng ảnh ({exc})")
                else:
                    if seen.text.strip():
                        parts.append(("vision", seen.text))
                    uncertain.extend(f"Trang {number}: {field}" for field in seen.uncertain_fields)
        elif images:
            notes.append(f"Trang {number}: có {images} ảnh chưa xem; dấu, chữ ký hoặc nội dung "
                         "trong ảnh không nằm trong text. Dùng visual=true nếu cần")
        cut = False
        for method, content in parts:
            header = f"[Trang {number} | {method}]\n"
            body, trimmed = fit(content, max(0, budget - json_size(header)))
            cut = cut or trimmed
            sections.append(header + body)
            budget -= json_size(sections[-1])
        if cut:
            uncertain.append(f"Trang {number}: nội dung bị cắt vì quá dài; đọc riêng trang này")
        meta.append({"page": number, "methods": [method for method, _ in parts],
                     "embedded_images": images, "truncated": cut})

    if wanted is None:
        unread.extend(range(len(data["pages"]) + 1, total + 1))
    return {"source": path, "total_pages": total, "backend": data["backend"], "pages": meta,
            "text": "\n\n".join(sections), "visual_notes": notes, "uncertain_fields": uncertain,
            "next_pages": unread[:MAX_PAGES], "unread_count": len(unread)}
