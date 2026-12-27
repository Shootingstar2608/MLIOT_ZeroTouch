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
def main(args):
    path, n, side = checked_pdf(args), args["page"], args["max_side"]
    if has_poppler():
        return packed(run(["pdftoppm", "-jpeg", "-jpegopt", "quality=90", "-f", str(n), "-l", str(n),
                           "-singlefile", "-scale-to", str(side), path], timeout=25))
    pdf = open_pdfium(path)
    need("PIL", "pillow>=9,<14")
    page = pdf[n - 1]
    out = io.BytesIO()
    page.render(scale=float(side) / max(page.get_size())).to_pil().convert("RGB").save(
        out, "JPEG", quality=90)
    return packed(out.getvalue())
'''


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
