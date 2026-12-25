"""Owner D: Container-side attachment retrieval with RFC 6266/8187 decoding, magic-byte checks, and provenance."""
from __future__ import annotations

import base64
import email.header
import io
import json
import posixpath
import re
import struct
from typing import Any
import urllib.parse
import zipfile
import zlib

from ..contracts import ImageInput, ToolContext
from ._html import distill_html
from ._runner import nfc, validate_url
from .http_client import _error_dict, _exec_runner

_IMAGE_MIME_BY_TYPE = {
    "png": "image/png",
    "jpeg": "image/jpeg",
    "webp": "image/webp",
    "gif": "image/gif",
}
_IMAGE_INPUT_MIMES = frozenset({"image/png", "image/jpeg", "image/webp"})
_TEXT_TYPES = frozenset({"text", "csv", "json", "xml", "html"})
_OOXML_TYPES = frozenset({"xlsx", "docx", "pptx"})
_EXT_TO_EXPECTED_TYPE = {
    ".png": "png",
    ".jpg": "jpeg",
    ".jpeg": "jpeg",
    ".gif": "gif",
    ".webp": "webp",
    ".pdf": "pdf",
    ".xlsx": "xlsx",
    ".docx": "docx",
    ".pptx": "pptx",
    ".zip": "zip",
    ".gz": "gzip",
    ".gzip": "gzip",
    ".json": "json",
    ".csv": "csv",
    ".xml": "xml",
    ".html": "html",
    ".htm": "html",
    ".txt": "text",
}
_MIME_TO_EXPECTED_TYPE = {
    "image/png": "png",
    "image/jpeg": "jpeg",
    "image/jpg": "jpeg",
    "image/gif": "gif",
    "image/webp": "webp",
    "application/pdf": "pdf",
    "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet": "xlsx",
    "application/vnd.openxmlformats-officedocument.wordprocessingml.document": "docx",
    "application/vnd.openxmlformats-officedocument.presentationml.presentation": "pptx",
    "application/zip": "zip",
    "application/x-zip-compressed": "zip",
    "application/gzip": "gzip",
    "application/x-gzip": "gzip",
    "application/json": "json",
    "text/csv": "csv",
    "application/xml": "xml",
    "text/xml": "xml",
    "text/html": "html",
    "application/xhtml+xml": "html",
    "text/plain": "text",
}
_JPEG_SOF_MARKERS = frozenset({
    0xC0, 0xC1, 0xC2, 0xC3, 0xC5, 0xC6, 0xC7, 0xC9, 0xCA, 0xCB, 0xCD, 0xCE, 0xCF,
})


def _parse_cd_params(header_value: str) -> dict[str, str]:
    """Parse Content-Disposition parameters without cgi or EmailMessage.get_filename()."""
    params: dict[str, str] = {}
    if not header_value:
        return params
    # Split on semicolons outside double-quoted strings.
    parts: list[str] = []
    cur: list[str] = []
    in_quotes = False
    escaped = False
    for ch in header_value:
        if escaped:
            cur.append(ch)
            escaped = False
            continue
        if ch == "\\" and in_quotes:
            cur.append(ch)
            escaped = True
            continue
        if ch == '"':
            in_quotes = not in_quotes
            cur.append(ch)
            continue
        if ch == ";" and not in_quotes:
            parts.append("".join(cur))
            cur = []
            continue
        cur.append(ch)
    parts.append("".join(cur))

    for seg in parts[1:]:
        if "=" not in seg:
            continue
        key, val = seg.split("=", 1)
        k = key.strip().lower()
        v = val.strip()
        if k and k not in params:
            params[k] = v
    return params


def _decode_rfc8187(value: str) -> str:
    val = value.strip()
    if len(val) >= 2 and val[0] == '"' and val[-1] == '"':
        val = val[1:-1]
    parts = val.split("'", 2)
    if len(parts) == 3:
        charset = parts[0].strip() or "utf-8"
        encoded = parts[2].strip()
    else:
        charset = "utf-8"
        encoded = val
    raw_bytes = urllib.parse.unquote_to_bytes(encoded)
    try:
        return nfc(raw_bytes.decode(charset, errors="replace"))
    except LookupError:
        return nfc(raw_bytes.decode("utf-8", errors="replace"))


def _decode_rfc2047_or_quoted(value: str) -> str:
    val = value.strip()
    if len(val) >= 2 and val[0] == '"' and val[-1] == '"':
        val = val[1:-1]
        val = re.sub(r"\\(.)", r"\1", val)
    if "=?" in val and "?=" in val:
        decoded_chunks: list[str] = []
        for chunk, enc in email.header.decode_header(val):
            if isinstance(chunk, bytes):
                try:
                    decoded_chunks.append(chunk.decode(enc or "utf-8", errors="replace"))
                except LookupError:
                    decoded_chunks.append(chunk.decode("utf-8", errors="replace"))
            else:
                decoded_chunks.append(str(chunk))
        return nfc("".join(decoded_chunks))
    return nfc(val)


def sanitize_filename(raw_name: str) -> str:
    """Normalize NFC and strip path traversal segments, slashes, and control characters."""
    name = nfc(raw_name or "")
    name = "".join(ch for ch in name if ord(ch) >= 0x20 and ord(ch) != 0x7F)
    # Take only the final path segment after splitting on both POSIX and Windows separators.
    segments = [seg for seg in re.split(r"[/\\]+", name) if seg and seg not in {".", ".."}]
    cleaned = segments[-1] if segments else ""
    cleaned = cleaned.replace("..", "_").strip(" .")
    if not cleaned:
        return "attachment"
    return cleaned[:180]


def decode_attachment_filename(content_disposition: str, final_url: str) -> str:
    """Decode attachment filename per RFC 6266 + RFC 8187 (filename* strictly preferred)."""
    params = _parse_cd_params(content_disposition)
    raw_name = ""
    if "filename*" in params and params["filename*"]:
        raw_name = _decode_rfc8187(params["filename*"])
    elif "filename" in params and params["filename"]:
        raw_name = _decode_rfc2047_or_quoted(params["filename"])
    if not raw_name:
        path = urllib.parse.urlsplit(final_url).path
        raw_name = urllib.parse.unquote(posixpath.basename(path))
    return sanitize_filename(raw_name)


def parse_image_dimensions(data: bytes, detected_type: str) -> tuple[int, int] | None:
    """Read (width, height) using stdlib struct only (PNG, GIF, JPEG, WebP)."""
    if detected_type == "png":
        if len(data) >= 24 and data[:8] == b"\x89PNG\r\n\x1a\n" and data[12:16] == b"IHDR":
            w, h = struct.unpack(">II", data[16:24])
            return (int(w), int(h)) if w > 0 and h > 0 else None
        return None

    if detected_type == "gif":
        if len(data) >= 10 and data[:6] in (b"GIF87a", b"GIF89a"):
            w, h = struct.unpack("<HH", data[6:10])
            return (int(w), int(h)) if w > 0 and h > 0 else None
        return None

    if detected_type == "jpeg":
        if len(data) < 4 or data[:2] != b"\xff\xd8":
            return None
        pos = 2
        length = len(data)
        while pos < length:
            while pos < length and data[pos] == 0xFF:
                pos += 1
            if pos >= length:
                break
            marker = data[pos]
            pos += 1
            if marker in (0xD8, 0xD9, 0x01) or (0xD0 <= marker <= 0xD7):
                continue
            if pos + 2 > length:
                break
            seg_len = struct.unpack(">H", data[pos : pos + 2])[0]
            if seg_len < 2 or pos + seg_len > length:
                break
            if marker in _JPEG_SOF_MARKERS and seg_len >= 7:
                h, w = struct.unpack(">HH", data[pos + 3 : pos + 7])
                return (int(w), int(h)) if w > 0 and h > 0 else None
            pos += seg_len
        return None

    if detected_type == "webp":
        if len(data) < 16 or data[:4] != b"RIFF" or data[8:12] != b"WEBP":
            return None
        fourcc = data[12:16]
        if fourcc == b"VP8 " and len(data) >= 30 and data[23:26] == b"\x9d\x01\x2a":
            w_raw, h_raw = struct.unpack("<HH", data[26:30])
            w, h = w_raw & 0x3FFF, h_raw & 0x3FFF
            return (int(w), int(h)) if w > 0 and h > 0 else None
        if fourcc == b"VP8L" and len(data) >= 25 and data[20] == 0x2F:
            bits = struct.unpack("<I", data[21:25])[0]
            w = (bits & 0x3FFF) + 1
            h = ((bits >> 14) & 0x3FFF) + 1
            return (int(w), int(h)) if w > 0 and h > 0 else None
        if fourcc == b"VP8X" and len(data) >= 30:
            w = int.from_bytes(data[24:27], "little") + 1
            h = int.from_bytes(data[27:30], "little") + 1
            return (int(w), int(h)) if w > 0 and h > 0 else None
        return None

    return None


def _expected_type_from_metadata(declared_mime: str, filename: str) -> str | None:
    mime_base = (declared_mime or "").split(";", 1)[0].strip().lower()
    if mime_base in _MIME_TO_EXPECTED_TYPE:
        return _MIME_TO_EXPECTED_TYPE[mime_base]
    ext = posixpath.splitext(filename.lower())[1]
    return _EXT_TO_EXPECTED_TYPE.get(ext)


def _looks_like_html(head_text: str) -> bool:
    low = head_text.lstrip("\ufeff \t\r\n").lower()
    if low.startswith(("<!doctype html", "<html", "<head", "<body", "<title")):
        return True
    return "<html" in low[:512] or ("<form" in low[:512] and "</form>" in low[:2048])


def _is_likely_text(data: bytes) -> bool:
    sample = data[:4096]
    if b"\x00" in sample:
        return False
    try:
        sample.decode("utf-8")
    except UnicodeDecodeError:
        return False
    bad_ctrl = sum(1 for b in sample if b < 0x20 and b not in (9, 10, 13))
    return (bad_ctrl / max(1, len(sample))) < 0.02


def detect_magic_type(data: bytes, expected_type: str | None) -> str:
    """Detect real attachment format from magic bytes & ZIP contents (never trusting headers/extensions)."""
    if not data:
        return "empty"
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "png"
    if data.startswith(b"\xff\xd8\xff"):
        return "jpeg"
    if data.startswith((b"GIF87a", b"GIF89a")):
        return "gif"
    if len(data) >= 12 and data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "webp"
    if data.lstrip(b"\xef\xbb\xbf \t\r\n").startswith(b"%PDF-"):
        return "pdf"
    if data.startswith(b"\x1f\x8b"):
        return "gzip"

    is_zip_sig = data.startswith((b"PK\x03\x04", b"PK\x05\x06", b"PK\x07\x08"))
    if is_zip_sig:
        try:
            with zipfile.ZipFile(io.BytesIO(data)) as zf:
                names = set(zf.namelist())
                if zf.testzip() is not None:
                    return "corrupt_zip"
            if "[Content_Types].xml" in names:
                if any(n.startswith("xl/") for n in names):
                    return "xlsx"
                if any(n.startswith("word/") for n in names):
                    return "docx"
                if any(n.startswith("ppt/") for n in names):
                    return "pptx"
            return "zip"
        except (zipfile.BadZipFile, EOFError, zlib.error, ValueError):
            return "corrupt_zip"

    if _is_likely_text(data):
        head_text = data[:2048].decode("utf-8", errors="replace")
        if _looks_like_html(head_text):
            return "html"
        stripped = head_text.lstrip("\ufeff \t\r\n")
        if stripped.startswith("<?xml"):
            return "xml"
        if stripped.startswith(("{", "[")):
            try:
                json.loads(data.decode("utf-8-sig"))
                return "json"
            except (UnicodeDecodeError, ValueError):
                pass
        if expected_type == "csv":
            return "csv"
        lines = [ln for ln in head_text.splitlines()[:5] if ln.strip()]
        if len(lines) >= 2 and "," in lines[0] and lines[0].count(",") == lines[1].count(","):
            return "csv"
        return "text"

    if expected_type in (_OOXML_TYPES | {"zip"}):
        return "corrupt_zip"
    return "binary"


def _is_format_mismatch(expected_type: str | None, detected_type: str) -> bool:
    if detected_type in {"empty", "corrupt_zip"}:
        return True
    if not expected_type or expected_type == detected_type:
        return False
    if expected_type == "text" and detected_type in {"csv", "json", "xml"}:
        return False
    if expected_type == "csv" and detected_type == "text":
        return False
    if expected_type == "zip" and detected_type in _OOXML_TYPES:
        return False
    return True


def _decode_text_content(data: bytes) -> str:
    for enc in ("utf-8-sig", "utf-8", "latin-1"):
        try:
            return nfc(data.decode(enc))
        except UnicodeDecodeError:
            continue
    return nfc(data.decode("utf-8", errors="replace"))


async def read_attachment(
    ctx: ToolContext,
    url: str,
    *,
    source_page_url: str | None = None,
    base_url: str | None = None,
    session_id: str = "default",
    allowed_hosts: list[str] | None = None,
    max_bytes: int = 5 * 1024 * 1024,
    max_chars: int = 4000,
    save_to_tmp: bool = True,
    vision_prompt: str | None = None,
    headers: dict[str, str] | None = None,
    timeout_sec: float = 25.0,
) -> dict[str, Any]:
    """Retrieve an allowed attachment inside the container, verify magic bytes, and preserve provenance."""
    raw_url = nfc(url) if isinstance(url, str) else ""
    anchor = base_url or source_page_url
    if anchor and raw_url and not re.match(r"^[a-zA-Z][a-zA-Z0-9+.-]*:", raw_url) and not raw_url.startswith("//"):
        resolved_url = urllib.parse.urljoin(nfc(anchor), raw_url)
    else:
        resolved_url = raw_url

    _, url_err = validate_url(resolved_url, allowed_hosts)
    if url_err:
        return _error_dict("WEB_ALLOWLIST_BLOCKED", url_err, retryable=False, source_url=resolved_url)

    capped_max_bytes = max(1024, min(int(max_bytes), 20 * 1024 * 1024))
    ext_hint = posixpath.splitext(urllib.parse.urlsplit(resolved_url).path)[1]
    spec: dict[str, Any] = {
        "mode": "attachment",
        "url": resolved_url,
        "method": "GET",
        "headers": {str(k): nfc(str(v)) for k, v in (headers or {}).items()},
        "session_id": session_id or "default",
        "allowed_hosts": list(allowed_hosts) if allowed_hosts is not None else None,
        "max_redirects": 10,
        "max_bytes": capped_max_bytes,
        "follow_redirects": True,
        "save_to_tmp": bool(save_to_tmp),
        "save_ext_hint": ext_hint,
    }

    raw = await _exec_runner(ctx, spec, requested_timeout=timeout_sec)
    if not raw.get("ok"):
        return raw

    final_url = str(raw.get("final_url", resolved_url))
    status = int(raw.get("status", 0))
    declared_mime = str(raw.get("content_type", "application/octet-stream"))
    content_disposition = str(raw.get("content_disposition", ""))
    size_bytes = int(raw.get("size_bytes", 0))
    sha256_hex = str(raw.get("sha256", ""))
    saved_path = raw.get("saved_path")
    auth_suspected = bool(raw.get("auth_required_suspected", False))
    body_bytes = base64.b64decode(raw.get("body_b64") or "")

    filename = decode_attachment_filename(content_disposition, final_url)
    expected_type = _expected_type_from_metadata(declared_mime, filename)
    detected_type = detect_magic_type(body_bytes, expected_type)
    format_mismatch = _is_format_mismatch(expected_type, detected_type)

    provenance: dict[str, Any] = {
        "source_url": resolved_url,
        "final_url": final_url,
        "status": status,
        "filename": filename,
        "declared_mime": declared_mime,
        "detected_type": detected_type,
        "size_bytes": size_bytes,
        "sha256": sha256_hex,
        "format_mismatch": format_mismatch,
        "saved_path": saved_path,
        "redirect_chain": list(raw.get("redirect_chain") or []),
        "cookies_sent": list(raw.get("cookies_sent") or []),
        "cookies_received": list(raw.get("cookies_received") or []),
        "auth_required_suspected": auth_suspected,
    }

    if status >= 400:
        return _error_dict(
            "WEB_ATTACHMENT_HTTP_ERROR",
            f"Attachment download returned HTTP {status} (auth_required_suspected={auth_suspected}).",
            retryable=status >= 500,
            **provenance,
        )

    if detected_type == "empty":
        return _error_dict(
            "WEB_ATTACHMENT_EMPTY",
            f"Attachment {filename!r} is empty (0 bytes).",
            retryable=False,
            **provenance,
        )

    if detected_type == "corrupt_zip":
        return _error_dict(
            "WEB_ATTACHMENT_INVALID_FORMAT",
            f"Attachment {filename!r} is a corrupt ZIP/OOXML archive (expected {expected_type or 'zip'}).",
            retryable=False,
            **provenance,
        )

    if format_mismatch and detected_type == "html" and expected_type and expected_type != "html":
        html_info = distill_html(_decode_text_content(body_bytes), final_url, max_chars=400)
        if html_info["has_password_input"]:
            provenance["auth_required_suspected"] = True
        return _error_dict(
            "WEB_ATTACHMENT_INVALID_FORMAT",
            f"Expected {expected_type} for {filename!r}, but server returned an HTML page "
            f"(title={html_info['title']!r}, auth_required_suspected={provenance['auth_required_suspected']}).",
            retryable=False,
            html_title=html_info["title"],
            html_preview=html_info["text_preview"][:300],
            **provenance,
        )

    result: dict[str, Any] = {"ok": True, **provenance}

    if detected_type in _IMAGE_MIME_BY_TYPE:
        dims = parse_image_dimensions(body_bytes, detected_type)
        if dims is None:
            return _error_dict(
                "WEB_ATTACHMENT_INVALID_FORMAT",
                f"Attachment {filename!r} has {detected_type} magic bytes but invalid/unreadable dimensions.",
                retryable=False,
                **provenance,
            )
        width, height = dims
        result["width"] = width
        result["height"] = height
        img_mime = _IMAGE_MIME_BY_TYPE[detected_type]
        if img_mime in _IMAGE_INPUT_MIMES:
            img = ImageInput(
                mime_type=img_mime,
                data_base64=base64.b64encode(body_bytes).decode("ascii"),
                width=width,
                height=height,
            )
            result["_images"] = [img]
            if vision_prompt:
                vision_res = await ctx.vision([img], nfc(vision_prompt))
                result["vision_text"] = nfc(vision_res.text)
                result["uncertain_fields"] = list(vision_res.uncertain_fields)
        return result

    if detected_type in _TEXT_TYPES:
        decoded_text = _decode_text_content(body_bytes)
        if detected_type == "html":
            distilled = distill_html(decoded_text, final_url, max_chars=max_chars)
            result["title"] = distilled["title"]
            result["text_preview"] = distilled["text_preview"]
            result["truncated"] = distilled["text_truncated"]
        else:
            result["truncated"] = len(decoded_text) > max_chars
            result["text_preview"] = decoded_text[:max_chars]
        return result

    # Other binary files (pdf, xlsx, docx, pptx, zip, gzip, binary): return provenance + saved_path
    result["truncated"] = False
    return result
