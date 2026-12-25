"""Offline behavior tests for kit/team_agent/web/attachments.py."""
from __future__ import annotations

import hashlib
import io
import json
from pathlib import Path
import struct
import unicodedata
import urllib.parse
import zipfile

from team_agent.contracts import ImageInput, ImageResult, ToolError, ToolResult
from team_agent.web import build_tools
from team_agent.web.attachments import decode_attachment_filename, read_attachment


def _make_png(width: int, height: int) -> bytes:
    ihdr = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    return b"\x89PNG\r\n\x1a\n" + struct.pack(">I", len(ihdr)) + b"IHDR" + ihdr + b"\x00\x00\x00\x00"


def _make_jpeg(width: int, height: int) -> bytes:
    sof0_payload = struct.pack(">BHHB", 8, height, width, 3) + b"\x01\x11\x00" * 3
    return b"\xff\xd8\xff\xe0\x00\x04\x00\x00\xff\xc0" + struct.pack(">H", len(sof0_payload) + 2) + sof0_payload + b"\xff\xd9"


def _make_gif(width: int, height: int) -> bytes:
    return b"GIF89a" + struct.pack("<HH", width, height) + b"\x00\x00\x00\x3b"


def _make_webp_vp8l(width: int, height: int) -> bytes:
    bits = ((width - 1) & 0x3FFF) | (((height - 1) & 0x3FFF) << 14)
    payload = b"\x2f" + struct.pack("<I", bits)
    chunk = b"VP8L" + struct.pack("<I", len(payload)) + payload
    return b"RIFF" + struct.pack("<I", 4 + len(chunk)) + b"WEBP" + chunk


def _make_ooxml(kind: str) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("[Content_Types].xml", "<Types/>")
        if kind == "xlsx":
            zf.writestr("xl/workbook.xml", "<workbook/>")
        elif kind == "docx":
            zf.writestr("word/document.xml", "<document/>")
    return buf.getvalue()


def test_decode_filename_prefers_rfc8187_utf8_nfc_and_blocks_path_traversal():
    nfd_name = unicodedata.normalize("NFD", "Báo cáo quý 1.xlsx")
    nfc_name = unicodedata.normalize("NFC", nfd_name)
    encoded_nfd = urllib.parse.quote(nfd_name.encode("utf-8"))
    cd = f'attachment; filename="fallback_ascii.xlsx"; filename*=UTF-8\'\'{encoded_nfd}'
    assert decode_attachment_filename(cd, "http://mail.local/dl/1") == nfc_name

    # Path traversal in filename or filename* must be stripped cleanly
    cd_trav = 'attachment; filename="../../etc/passwd"'
    safe = decode_attachment_filename(cd_trav, "http://mail.local/dl/2")
    assert safe == "passwd"
    assert ".." not in safe and "/" not in safe and "\\" not in safe

    # RFC 2047 fallback when filename* is absent
    cd_2047 = 'attachment; filename="=?UTF-8?B?SMOzYSDEkcahbi5wZGY=?="'
    assert decode_attachment_filename(cd_2047, "http://mail.local/dl/3") == "Hóa đơn.pdf"


async def test_corrupt_xlsx_and_html_disguised_as_pdf_and_empty_and_too_large(make_ctx):
    corrupt_zip = b"PK\x03\x04corrupt_truncated_bytes_not_valid_zip"
    login_html = b"<html><head><title>Login</title></head><body><form><input type='password'></form></body></html>"

    def handler(req):
        if req["target"] == "/bad.xlsx":
            return 200, [
                ("Content-Type", "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"),
                ("Content-Disposition", 'attachment; filename="bad.xlsx"'),
            ], corrupt_zip
        if req["target"] == "/fake.pdf":
            return 200, [
                ("Content-Type", "application/pdf"),
                ("Content-Disposition", 'attachment; filename="invoice.pdf"'),
            ], login_html
        if req["target"] == "/empty.txt":
            return 200, [("Content-Type", "text/plain")], b""
        if req["target"] == "/huge.bin":
            return 200, [("Content-Type", "application/octet-stream")], b"A" * 4096
        raise AssertionError(req)

    ctx = make_ctx(handler)
    r_bad = await read_attachment(ctx, "http://mail.local/bad.xlsx", allowed_hosts=["mail.local"])
    assert r_bad["ok"] is False
    assert r_bad["error"]["code"] == "WEB_ATTACHMENT_INVALID_FORMAT"
    assert r_bad["error"]["retryable"] is False
    assert r_bad["detected_type"] == "corrupt_zip"
    assert r_bad["format_mismatch"] is True

    r_fake = await read_attachment(ctx, "http://mail.local/fake.pdf", allowed_hosts=["mail.local"])
    assert r_fake["ok"] is False
    assert r_fake["error"]["code"] == "WEB_ATTACHMENT_INVALID_FORMAT"
    assert r_fake["detected_type"] == "html"
    assert r_fake["format_mismatch"] is True
    assert r_fake["auth_required_suspected"] is True

    r_empty = await read_attachment(ctx, "http://mail.local/empty.txt", allowed_hosts=["mail.local"])
    assert r_empty["ok"] is False
    assert r_empty["error"]["code"] == "WEB_ATTACHMENT_EMPTY"

    r_big = await read_attachment(ctx, "http://mail.local/huge.bin", allowed_hosts=["mail.local"], max_bytes=1024)
    assert r_big["ok"] is False
    assert r_big["error"]["code"] == "WEB_ATTACHMENT_TOO_LARGE"


async def test_images_return_tool_result_images_without_base64_in_data_and_invoke_vision(make_ctx):
    png_bytes = _make_png(320, 240)
    jpeg_bytes = _make_jpeg(640, 480)
    gif_bytes = _make_gif(120, 90)
    webp_bytes = _make_webp_vp8l(200, 150)

    def handler(req):
        if req["target"] == "/img.png":
            return 200, [("Content-Type", "image/png")], png_bytes
        if req["target"] == "/receipt.jpg":
            return 200, [("Content-Type", "image/jpeg")], jpeg_bytes
        if req["target"] == "/anim.gif":
            return 200, [("Content-Type", "image/gif")], gif_bytes
        if req["target"] == "/pic.webp":
            return 200, [("Content-Type", "image/webp")], webp_bytes
        raise AssertionError(req)

    def fake_vision(images, prompt):
        assert len(images) == 1 and images[0].mime_type == "image/jpeg"
        assert images[0].width == 640 and images[0].height == 480
        return ImageResult(text="Total: 1,250,000 VND", uncertain_fields=["tax_code"])

    ctx = make_ctx(handler, vision_handler=fake_vision)
    tools = {t.name: t for t in build_tools(ctx)}
    att_tool = tools["web_read_attachment"]

    # PNG via tool handler -> ToolResult.images has ImageInput, data has zero base64
    res_png = await att_tool.handler({"url": "http://mail.local/img.png", "allowed_hosts": ["mail.local"]})
    assert isinstance(res_png, ToolResult) and res_png.ok is True
    assert len(res_png.images) == 1
    assert isinstance(res_png.images[0], ImageInput)
    assert res_png.images[0].mime_type == "image/png"
    assert (res_png.images[0].width, res_png.images[0].height) == (320, 240)
    serialized = json.dumps(res_png.data, allow_nan=False)
    assert res_png.images[0].data_base64 not in serialized
    assert res_png.data["sha256"] == hashlib.sha256(png_bytes).hexdigest()

    # JPEG with vision_prompt -> calls ctx.vision and returns vision_text + uncertain_fields
    res_jpg = await att_tool.handler({
        "url": "http://mail.local/receipt.jpg",
        "allowed_hosts": ["mail.local"],
        "vision_prompt": "Extract total and tax code",
    })
    assert res_jpg.ok is True
    assert res_jpg.data["vision_text"] == "Total: 1,250,000 VND"
    assert res_jpg.data["uncertain_fields"] == ["tax_code"]
    assert len(ctx.vision_calls) == 1

    # GIF -> dimensions parsed via struct without raising ImageInput unsupported MIME error
    res_gif = await att_tool.handler({"url": "http://mail.local/anim.gif", "allowed_hosts": ["mail.local"]})
    assert res_gif.ok is True
    assert res_gif.data["detected_type"] == "gif"
    assert (res_gif.data["width"], res_gif.data["height"]) == (120, 90)
    assert res_gif.images == []

    # WebP VP8L -> dimensions parsed and returned in ToolResult.images
    res_webp = await att_tool.handler({"url": "http://mail.local/pic.webp", "allowed_hosts": ["mail.local"]})
    assert res_webp.ok is True
    assert len(res_webp.images) == 1 and res_webp.images[0].mime_type == "image/webp"
    assert (res_webp.images[0].width, res_webp.images[0].height) == (200, 150)


async def test_relative_url_ooxml_saved_path_and_allowlist_blocking(make_ctx):
    xlsx_bytes = _make_ooxml("xlsx")
    csv_bytes = "mã,số_lượng\nSP01,10\n".encode("utf-8-sig")

    def handler(req):
        if req["target"] == "/inbox/42/files/bang-gia.xlsx":
            return 200, [("Content-Type", "application/octet-stream")], xlsx_bytes
        if req["target"] == "/inbox/42/files/data.csv":
            return 200, [("Content-Type", "text/csv")], csv_bytes
        raise AssertionError(req)

    ctx = make_ctx(handler)
    r_xlsx = await read_attachment(
        ctx,
        "files/bang-gia.xlsx",
        source_page_url="http://mail.local/inbox/42/view",
        allowed_hosts=["mail.local"],
    )
    assert r_xlsx["ok"] is True
    assert r_xlsx["source_url"] == "http://mail.local/inbox/42/files/bang-gia.xlsx"
    assert r_xlsx["detected_type"] == "xlsx"
    assert r_xlsx["saved_path"] is not None
    assert Path(r_xlsx["saved_path"]).read_bytes() == xlsx_bytes

    r_csv = await read_attachment(
        ctx,
        "files/data.csv",
        source_page_url="http://mail.local/inbox/42/view",
        allowed_hosts=["mail.local"],
    )
    assert r_csv["ok"] is True
    assert r_csv["detected_type"] == "csv"
    assert "SP01,10" in r_csv["text_preview"]

    # Outside allowlist must be blocked without exec
    tools = {t.name: t for t in build_tools(ctx)}
    r_blk = await tools["web_read_attachment"].handler({
        "url": "http://evil.com/secret.pdf",
        "allowed_hosts": ["mail.local"],
    })
    assert r_blk.ok is False
    assert isinstance(r_blk.error, ToolError)
    assert r_blk.error.code == "WEB_ALLOWLIST_BLOCKED"


async def test_attachment_saved_path_preserves_extension_when_url_has_no_extension(make_ctx):
    xlsx_bytes = _make_ooxml("xlsx")
    png_bytes = _make_png(64, 64)
    csv_bytes = "col1,col2\n1,2\n".encode("utf-8")

    def handler(req):
        if req["target"] == "/attachments/download?id=42":
            return 200, [
                ("Content-Type", "application/octet-stream"),
                ("Content-Disposition", "attachment; filename*=UTF-8''b%C3%A1o-c%C3%A1o.xlsx"),
            ], xlsx_bytes
        if req["target"] == "/attachments/download?id=43":
            return 200, [("Content-Type", "application/octet-stream")], png_bytes
        if req["target"] == "/attachments/download?id=44":
            return 200, [
                ("Content-Type", "text/plain"),
                ("Content-Disposition", 'attachment; filename="bang-gia.csv"'),
            ], csv_bytes
        raise AssertionError(req)

    ctx = make_ctx(handler)
    r_xlsx = await read_attachment(ctx, "http://mail.local/attachments/download?id=42", allowed_hosts=["mail.local"])
    assert r_xlsx["ok"] is True
    assert r_xlsx["saved_path"].endswith(".xlsx")
    assert Path(r_xlsx["saved_path"]).read_bytes() == xlsx_bytes

    r_png = await read_attachment(ctx, "http://mail.local/attachments/download?id=43", allowed_hosts=["mail.local"])
    assert r_png["ok"] is True
    assert r_png["saved_path"].endswith(".png")

    r_csv = await read_attachment(ctx, "http://mail.local/attachments/download?id=44", allowed_hosts=["mail.local"])
    assert r_csv["ok"] is True
    assert r_csv["saved_path"].endswith(".csv")

