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

import pytest

from team_agent.contracts import BudgetExceeded, ImageInput, ImageResult, ModelProtocolError, ToolError, ToolResult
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


# ---------------------------------------------------------------------------
# Round 4: Binary stdout efficiency, encoding/CSV detection, auth HTML, vision resilience, disk hygiene
# ---------------------------------------------------------------------------

def _make_large_stored_xlsx(payload_size: int = 512 * 1024, *, corrupt_crc: bool = False) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_STORED) as zf:
        zf.writestr("[Content_Types].xml", "<Types/>")
        zf.writestr("xl/workbook.xml", "A" * payload_size)
    raw = bytearray(buf.getvalue())
    if corrupt_crc:
        idx = raw.index(b"AAAA" * 16)
        raw[idx] ^= 0xFF
    return bytes(raw)


async def test_large_binary_attachments_avoid_full_body_b64_stdout_bloat_and_verify_zip_crc(make_ctx):
    pdf_bytes = b"%PDF-1.4\n" + (b"0" * (1024 * 1024))
    xlsx_bytes = _make_large_stored_xlsx(512 * 1024, corrupt_crc=False)
    corrupt_crc_xlsx = _make_large_stored_xlsx(512 * 1024, corrupt_crc=True)

    def handler(req):
        if req["target"] == "/report.pdf":
            return 200, [("Content-Type", "application/pdf")], pdf_bytes
        if req["target"] == "/sales.xlsx":
            return 200, [
                ("Content-Type", "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"),
            ], xlsx_bytes
        if req["target"] == "/corrupt-crc.xlsx":
            return 200, [
                ("Content-Type", "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"),
            ], corrupt_crc_xlsx
        raise AssertionError(req)

    ctx = make_ctx(handler)
    stdout_sizes: list[int] = []
    orig_exec = ctx.exec

    async def spy_exec(command: str, timeout_sec: float = 30.0):
        res = await orig_exec(command, timeout_sec=timeout_sec)
        stdout_sizes.append(len(res.stdout))
        return res

    ctx.exec = spy_exec  # type: ignore[method-assign]

    # 1. 1 MiB PDF saved to disk must NOT base64-dump the full 1+ MiB file over exec stdout
    r_pdf = await read_attachment(ctx, "http://mail.local/report.pdf", allowed_hosts=["mail.local"], save_to_tmp=True)
    assert r_pdf["ok"] is True
    assert r_pdf["detected_type"] == "pdf"
    assert r_pdf["format_mismatch"] is False
    assert r_pdf["size_bytes"] == len(pdf_bytes)
    assert r_pdf["sha256"] == hashlib.sha256(pdf_bytes).hexdigest()
    assert r_pdf["saved_path"] and r_pdf["saved_path"].endswith(".pdf")
    assert Path(r_pdf["saved_path"]).read_bytes() == pdf_bytes
    assert stdout_sizes[-1] < 32_768

    # 2. Large valid XLSX saved to disk stays bounded on stdout while accurately identifying OOXML xlsx
    r_xlsx = await read_attachment(ctx, "http://mail.local/sales.xlsx", allowed_hosts=["mail.local"], save_to_tmp=True)
    assert r_xlsx["ok"] is True
    assert r_xlsx["detected_type"] == "xlsx"
    assert r_xlsx["format_mismatch"] is False
    assert r_xlsx["size_bytes"] == len(xlsx_bytes)
    assert r_xlsx["sha256"] == hashlib.sha256(xlsx_bytes).hexdigest()
    assert r_xlsx["saved_path"] and r_xlsx["saved_path"].endswith(".xlsx")
    assert Path(r_xlsx["saved_path"]).read_bytes() == xlsx_bytes
    assert stdout_sizes[-1] < 32_768

    # 3. Large XLSX with corrupted entry CRC-32 must still be caught as corrupt_zip without full stdout bloat
    r_bad = await read_attachment(
        ctx, "http://mail.local/corrupt-crc.xlsx", allowed_hosts=["mail.local"], save_to_tmp=True
    )
    assert r_bad["ok"] is False
    assert r_bad["error"]["code"] == "WEB_ATTACHMENT_INVALID_FORMAT"
    assert r_bad["detected_type"] == "corrupt_zip"
    assert r_bad["format_mismatch"] is True
    assert r_bad["size_bytes"] == len(corrupt_crc_xlsx)
    assert r_bad["sha256"] == hashlib.sha256(corrupt_crc_xlsx).hexdigest()
    assert stdout_sizes[-1] < 32_768

    # 4. save_to_tmp=False still accurately detects PDF metadata without saving
    r_nosave = await read_attachment(
        ctx, "http://mail.local/report.pdf", allowed_hosts=["mail.local"], save_to_tmp=False
    )
    assert r_nosave["ok"] is True
    assert r_nosave["detected_type"] == "pdf"
    assert r_nosave["saved_path"] is None
    assert r_nosave["size_bytes"] == len(pdf_bytes)
    assert r_nosave["sha256"] == hashlib.sha256(pdf_bytes).hexdigest()


async def test_semicolon_csv_and_utf16_bom_and_utf8_4096_boundary_detection(make_ctx):
    semi_csv = "ma;ten;so_tien\n001;Bút bi;5000\n002;Sổ tay;15000\n".encode("utf-8")
    utf16_le_txt = unicodedata.normalize("NFD", "Báo cáo tháng 09\nTổng tiền: 500.000đ\n").encode("utf-16")
    utf16_be_csv = b"\xfe\xff" + "ma;ten;gia\n001;Bút;5000\n002;Sổ;12000\n".encode("utf-16-be")
    utf8_boundary_txt = ("a" * 4095 + "ế" + " — dòng cuối").encode("utf-8")

    def handler(req):
        mapping = {
            "/dl?id=1": semi_csv,
            "/dl?id=2": utf16_le_txt,
            "/dl?id=3": utf16_be_csv,
            "/dl?id=4": utf8_boundary_txt,
        }
        return 200, [("Content-Type", "application/octet-stream")], mapping[req["target"]]

    ctx = make_ctx(handler)

    r_semi = await read_attachment(ctx, "http://mail.local/dl?id=1", allowed_hosts=["mail.local"])
    assert r_semi["ok"] is True
    assert r_semi["detected_type"] == "csv"
    assert "001;Bút bi;5000" in r_semi["text_preview"]

    r_u16le = await read_attachment(ctx, "http://mail.local/dl?id=2", allowed_hosts=["mail.local"])
    assert r_u16le["ok"] is True
    assert r_u16le["detected_type"] == "text"
    assert "\x00" not in r_u16le["text_preview"]
    assert not r_u16le["text_preview"].startswith("\ufeff")
    assert "Báo cáo tháng 09" in r_u16le["text_preview"]
    assert "Tổng tiền: 500.000đ" in r_u16le["text_preview"]

    r_u16be = await read_attachment(ctx, "http://mail.local/dl?id=3", allowed_hosts=["mail.local"])
    assert r_u16be["ok"] is True
    assert r_u16be["detected_type"] == "csv"
    assert "001;Bút;5000" in r_u16be["text_preview"]

    r_split = await read_attachment(ctx, "http://mail.local/dl?id=4", allowed_hosts=["mail.local"], max_chars=5000)
    assert r_split["ok"] is True
    assert r_split["detected_type"] == "text"
    assert "ế — dòng cuối" in r_split["text_preview"]


@pytest.mark.parametrize(
    "content_type",
    ["text/html; charset=utf-8", "application/octet-stream"],
    ids=["declared-text-html", "declared-octet-stream"],
)
async def test_html_password_login_page_flags_auth_required_even_without_format_mismatch(make_ctx, content_type):
    login_html = (
        "<html><head><title>Đăng nhập</title></head><body>"
        '<form action="/signin" method="post">'
        '<input name="username"><input type="password" name="password">'
        '<button type="submit">Login</button></form></body></html>'
    ).encode("utf-8")

    ctx = make_ctx(lambda req: (200, [("Content-Type", content_type)], login_html))
    res = await read_attachment(ctx, "http://mail.local/export?id=9", allowed_hosts=["mail.local"])
    assert res["ok"] is True
    assert res["detected_type"] == "html"
    assert res["format_mismatch"] is False
    assert res["auth_required_suspected"] is True


async def test_vision_model_protocol_error_returns_retryable_error_with_provenance_and_propagates_fatal(make_ctx):
    png_bytes = _make_png(320, 240)
    expected_sha = hashlib.sha256(png_bytes).hexdigest()

    def handler(req):
        return 200, [
            ("Content-Type", "image/png"),
            ("Content-Disposition", 'attachment; filename="receipt.png"'),
        ], png_bytes

    # 1. ModelProtocolError -> retryable WEB_VISION_ERROR preserving provenance (both direct & tool)
    def raise_protocol_error(images, prompt):
        raise ModelProtocolError("malformed vision response")

    ctx_proto = make_ctx(handler, vision_handler=raise_protocol_error)
    res_direct = await read_attachment(
        ctx_proto,
        "http://mail.local/img/1",
        allowed_hosts=["mail.local"],
        vision_prompt="Extract invoice total",
    )
    assert res_direct["ok"] is False
    assert res_direct["error"]["code"] == "WEB_VISION_ERROR"
    assert res_direct["error"]["retryable"] is True
    assert res_direct["filename"] == "receipt.png"
    assert res_direct["sha256"] == expected_sha
    assert res_direct["width"] == 320 and res_direct["height"] == 240
    assert res_direct["saved_path"] and Path(res_direct["saved_path"]).read_bytes() == png_bytes

    att_tool = next(t for t in build_tools(ctx_proto) if t.name == "web_read_attachment")
    res_tool = await att_tool.handler({
        "url": "http://mail.local/img/1",
        "allowed_hosts": ["mail.local"],
        "vision_prompt": "Extract invoice total",
    })
    assert isinstance(res_tool, ToolResult) and res_tool.ok is False
    assert res_tool.error is not None
    assert res_tool.error.code == "WEB_VISION_ERROR"
    assert res_tool.error.retryable is True
    assert res_tool.data.get("saved_path") == res_direct["saved_path"]
    assert res_tool.data.get("sha256") == expected_sha

    # 2. BudgetExceeded must propagate unhandled
    ctx_budget = make_ctx(handler, vision_handler=lambda imgs, p: (_ for _ in ()).throw(BudgetExceeded("out of budget")))
    with pytest.raises(BudgetExceeded):
        await read_attachment(
            ctx_budget,
            "http://mail.local/img/1",
            allowed_hosts=["mail.local"],
            vision_prompt="Extract total",
        )

    # 3. Unexpected gateway APIError must propagate unhandled
    class _FakeAPIError(Exception):
        pass

    ctx_api = make_ctx(handler, vision_handler=lambda imgs, p: (_ for _ in ()).throw(_FakeAPIError("503 gateway")))
    with pytest.raises(_FakeAPIError):
        await read_attachment(
            ctx_api,
            "http://mail.local/img/1",
            allowed_hosts=["mail.local"],
            vision_prompt="Extract total",
        )


async def test_relative_attachment_url_strips_whitespace_and_http_errors_do_not_write_files(make_ctx):
    pdf_bytes = b"%PDF-1.7\nhello pdf\n"

    def handler(req):
        if req["target"] == "/mail/files/bao_cao.pdf":
            return 200, [("Content-Type", "application/pdf")], pdf_bytes
        if req["target"] == "/mail/missing.pdf":
            return 404, [("Content-Type", "text/html")], b"<html><body>404 Not Found</body></html>"
        if req["target"] == "/mail/crash.pdf":
            return 500, [("Content-Type", "text/html")], b"<html><body>500 Server Error</body></html>"
        raise AssertionError(req)

    # 1. HTTP 404 & 500 must NOT persist error HTML pages into attachment_dir
    ctx_err = make_ctx(handler)
    r404 = await read_attachment(
        ctx_err, "http://shop.local/mail/missing.pdf", allowed_hosts=["shop.local"], save_to_tmp=True
    )
    assert r404["ok"] is False
    assert r404["error"]["code"] == "WEB_ATTACHMENT_HTTP_ERROR"
    assert r404["error"]["retryable"] is False
    assert r404["saved_path"] is None

    r500 = await read_attachment(
        ctx_err, "http://shop.local/mail/crash.pdf", allowed_hosts=["shop.local"], save_to_tmp=True
    )
    assert r500["ok"] is False
    assert r500["error"]["code"] == "WEB_ATTACHMENT_HTTP_ERROR"
    assert r500["error"]["retryable"] is True
    assert r500["saved_path"] is None

    att_dir = Path(ctx_err.attachment_dir)
    written_files = [p for p in att_dir.rglob("*") if p.is_file()] if att_dir.exists() else []
    assert written_files == []

    # 2. Relative URL with surrounding whitespace resolves cleanly against source_page_url
    ctx_ok = make_ctx(handler)
    r_rel = await read_attachment(
        ctx_ok,
        "  files/bao_cao.pdf  ",
        source_page_url="  http://shop.local/mail/1  ",
        allowed_hosts=["shop.local"],
    )
    assert r_rel["ok"] is True
    assert r_rel["source_url"] == "http://shop.local/mail/files/bao_cao.pdf"
    assert r_rel["detected_type"] == "pdf"
    assert r_rel["saved_path"] and Path(r_rel["saved_path"]).read_bytes() == pdf_bytes

