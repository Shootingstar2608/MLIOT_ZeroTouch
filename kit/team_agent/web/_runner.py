"""Stdlib-only HTTP runner executed inside the task container via stdin/fd3.

Uses http.client directly (no http.cookiejar, no urllib redirect handler) so
RFC 6265 session cookies on localhost/single-label Docker hostnames, RFC 9110
307/308 redirects, and per-hop URL allowlist checks are strictly deterministic.
"""
from __future__ import annotations

import base64
import codecs
from datetime import timezone
import email.utils
import hashlib
import http.client
from html.parser import HTMLParser
import io
import ipaddress
import json
import os
from pathlib import Path
import posixpath
import re
import ssl
import sys
import tempfile
import threading
import time
import unicodedata
import urllib.parse
import zipfile
import zlib
from typing import Any, Callable

_BLOCKED_HOSTS = frozenset({
    "metadata.google.internal",
    "metadata.goog",
    "169.254.169.254",
    "0.0.0.0",
    "::",
    "::ffff:169.254.169.254",
    "::ffff:0:169.254.169.254",
    "fd00:ec2::254",
})
_NUMERIC_LABEL_RE = re.compile(r"^(?:0[xX][0-9a-fA-F]+|[0-9]+)$")
_LOGIN_PATH_RE = re.compile(
    r"(?:^|/)(?:login|signin|sign-in|log-in|auth|sso|dang-nhap)(?:/|$|\.)",
    re.IGNORECASE,
)
_LOGIN_QUERY_KEYS = frozenset({"next", "redirect", "return", "return_to", "returnto", "continue"})
_REDIRECT_STATUSES = frozenset({301, 302, 303, 307, 308})
_SENSITIVE_CREDENTIAL_HEADERS = frozenset({"authorization", "proxy-authorization", "cookie"})
_PASSWORD_INPUT_RE = re.compile(
    rb"""<input\b[^>]*\stype\s*=\s*(?:"password"|'password'|password(?=[\s/>]))""",
    re.IGNORECASE,
)
_DEFAULT_COOKIE_DIR = "/tmp/team_agent_web_sessions"
_DEFAULT_ATTACHMENT_DIR = "/tmp/team_agent_web_attachments"
MAX_BATCH_URLS = 128
_MAX_BATCH_LIST_BYTES = 256 * 1024
_LARGE_HTML_BYTES = 16_384


def nfc(text: str) -> str:
    return unicodedata.normalize("NFC", text)


def _is_ip(host: str) -> bool:
    try:
        ipaddress.ip_address(host)
        return True
    except ValueError:
        return False


def _extract_raw_host(netloc: str) -> str:
    if netloc.startswith("["):
        end = netloc.find("]")
        return netloc[1:end] if end != -1 else netloc
    return netloc.rsplit(":", 1)[0] if ":" in netloc else netloc


def _host_matches_allowlist(host: str, effective_port: int, allowed_hosts: list[str]) -> bool:
    bracket = f"[{host}]" if ":" in host else host
    host_port = f"{bracket}:{effective_port}"
    for raw_entry in allowed_hosts:
        entry = raw_entry.strip().lower()
        if not entry:
            continue
        if entry == host or entry == bracket or entry == host_port:
            return True
    return False


def _same_origin(a: dict[str, Any], b: dict[str, Any]) -> bool:
    return a["scheme"] == b["scheme"] and a["netloc_key"] == b["netloc_key"]


def validate_url(
    url: str,
    allowed_hosts: list[str] | None = None,
    *,
    allowed_schemes: set[str] | frozenset[str] | list[str] | tuple[str, ...] | None = None,
) -> tuple[dict[str, Any] | None, str | None]:
    """Validate URL with urllib.parse.urlsplit and return (parsed_info, error_msg)."""
    if not isinstance(url, str) or not url:
        return None, "URL must be a non-empty string."
    if url != url.strip():
        return None, "URL must not contain leading or trailing whitespace."
    if any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in url):
        return None, "URL contains forbidden control characters."
    authority_prefix = re.split(r"[?#]", url, maxsplit=1)[0]
    if "\\" in authority_prefix:
        return None, "URL contains backslash before query/fragment (parser confusion risk)."

    parts = urllib.parse.urlsplit(url)
    scheme = parts.scheme.lower()
    if scheme not in {"http", "https"}:
        return None, f"Unsupported URL scheme {scheme!r}; only http and https are allowed."
    if allowed_schemes is not None:
        norm_schemes = {str(s).strip().lower() for s in allowed_schemes if str(s).strip()}
        if scheme not in norm_schemes:
            return None, f"URL scheme {scheme!r} is outside allowed_schemes."
    if not parts.netloc:
        return None, "URL is missing a host (netloc)."
    if "@" in parts.netloc or parts.username is not None or parts.password is not None:
        return None, "URL userinfo (username/password/@) is not allowed."

    host = parts.hostname
    if not host:
        return None, "URL is missing a valid hostname."
    try:
        port = parts.port
    except ValueError:
        return None, "URL contains an invalid port."
    if port is not None and not (1 <= port <= 65535):
        return None, "URL port is out of valid range (1-65535)."

    raw_host = _extract_raw_host(parts.netloc).lower()
    host_nodot = host.rstrip(".")
    raw_nodot = raw_host.rstrip(".")
    if not host_nodot:
        return None, "URL hostname is empty."
    if host_nodot in _BLOCKED_HOSTS or raw_nodot in _BLOCKED_HOSTS:
        return None, f"Blocked host {host!r} (metadata or unspecified address)."

    if ":" not in raw_nodot:
        labels = raw_nodot.split(".")
        if labels and all(_NUMERIC_LABEL_RE.match(lbl) for lbl in labels):
            if len(labels) != 4:
                return None, f"Disguised numeric IP host {raw_host!r} is not allowed."
            for lbl in labels:
                if lbl.startswith(("0x", "0X")) or (len(lbl) > 1 and lbl.startswith("0")):
                    return None, f"Hex/octal disguised IP host {raw_host!r} is not allowed."
            try:
                ipaddress.IPv4Address(raw_nodot)
            except ValueError:
                return None, f"Invalid IPv4 host {raw_host!r}."

    try:
        ip_obj = ipaddress.ip_address(host_nodot)
    except ValueError:
        ip_obj = None
    if ip_obj is not None:
        if ip_obj.is_unspecified or str(ip_obj) in _BLOCKED_HOSTS:
            return None, f"Blocked IP address {host!r}."
        if isinstance(ip_obj, ipaddress.IPv6Address) and ip_obj.ipv4_mapped is not None:
            mapped = ip_obj.ipv4_mapped
            if mapped.is_unspecified or str(mapped) in _BLOCKED_HOSTS:
                return None, f"Blocked IPv4-mapped metadata/unspecified address {host!r}."

    effective_port = port if port is not None else (443 if scheme == "https" else 80)
    if allowed_hosts is not None:
        if not _host_matches_allowlist(host, effective_port, allowed_hosts):
            return None, f"Host {host}:{effective_port} is outside allowed_hosts."

    path = parts.path or "/"
    target = f"{path}?{parts.query}" if parts.query else path
    bracket = f"[{host}]" if ":" in host else host
    netloc_key = f"{bracket}:{effective_port}"
    canonical = urllib.parse.urlunsplit((scheme, parts.netloc, path, parts.query, ""))
    return {
        "scheme": scheme,
        "host": host,
        "port": port,
        "effective_port": effective_port,
        "path": path,
        "query": parts.query,
        "target": target,
        "netloc_key": netloc_key,
        "canonical": canonical,
    }, None


def _default_cookie_path(req_path: str) -> str:
    if not req_path or not req_path.startswith("/") or req_path.count("/") <= 1:
        return "/"
    return req_path[: req_path.rfind("/")] or "/"


def _domain_matches(req_host: str, cookie_domain: str, host_only: bool) -> bool:
    if req_host == cookie_domain:
        return True
    if host_only or _is_ip(req_host):
        return False
    return req_host.endswith("." + cookie_domain)


def _path_matches(req_path: str, cookie_path: str) -> bool:
    if req_path == cookie_path:
        return True
    if not req_path.startswith(cookie_path):
        return False
    return cookie_path.endswith("/") or req_path[len(cookie_path)] == "/"


def _cookie_file_path(cookie_dir: str, session_id: str) -> str:
    safe = re.sub(r"[^A-Za-z0-9_.-]", "_", session_id or "default")[:64] or "default"
    return os.path.join(cookie_dir, f"{safe}.json")


_COOKIE_LOCKS_GUARD = threading.Lock()
_COOKIE_PATH_LOCKS: dict[str, threading.Lock] = {}


def _get_cookie_lock(path: str) -> threading.Lock:
    norm_path = os.path.abspath(path)
    with _COOKIE_LOCKS_GUARD:
        lock = _COOKIE_PATH_LOCKS.get(norm_path)
        if lock is None:
            lock = threading.Lock()
            _COOKIE_PATH_LOCKS[norm_path] = lock
        return lock


def _load_cookies(path: str) -> list[dict[str, Any]]:
    try:
        with open(path, "r", encoding="utf-8") as fh:
            data = json.load(fh)
        return data if isinstance(data, list) else []
    except (OSError, ValueError):
        return []


def _save_cookies_atomic(path: str, cookies: list[dict[str, Any]]) -> None:
    parent = os.path.dirname(path) or "."
    os.makedirs(parent, exist_ok=True)
    tmp_path: str | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=parent,
            prefix=f"{os.path.basename(path)}.tmp.{os.getpid()}.{threading.get_ident()}.",
            delete=False,
        ) as fh:
            tmp_path = fh.name
            json.dump(cookies, fh, ensure_ascii=False)
            fh.flush()
        os.replace(tmp_path, path)
        tmp_path = None
    finally:
        if tmp_path is not None and os.path.exists(tmp_path):
            try:
                os.unlink(tmp_path)
            except OSError:
                pass


def _update_cookies_from_headers(
    cookies: list[dict[str, Any]],
    set_cookie_values: list[str],
    req_host: str,
    req_path: str,
    now: float,
) -> list[str]:
    received_names: list[str] = []
    for raw in set_cookie_values:
        segments = [seg.strip() for seg in raw.split(";")]
        if not segments or "=" not in segments[0]:
            continue
        name, value = segments[0].split("=", 1)
        name = name.strip()
        value = value.strip()
        if not name:
            continue

        attrs: dict[str, str] = {}
        flags: set[str] = set()
        for seg in segments[1:]:
            if not seg:
                continue
            if "=" in seg:
                k, v = seg.split("=", 1)
                attrs[k.strip().lower()] = v.strip()
            else:
                flags.add(seg.strip().lower())

        raw_domain = attrs.get("domain", "").strip().lstrip(".").lower()
        if not raw_domain:
            domain = req_host
            host_only = True
        else:
            if not _domain_matches(req_host, raw_domain, host_only=False):
                continue
            domain = raw_domain
            host_only = _is_ip(raw_domain)

        raw_path = attrs.get("path", "")
        c_path = raw_path if raw_path.startswith("/") else _default_cookie_path(req_path)

        delete_cookie = False
        expires: float | None = None
        max_age_applied = False
        if "max-age" in attrs:
            try:
                max_age = int(attrs["max-age"])
            except ValueError:
                max_age = None
            if max_age is not None:
                max_age_applied = True
                if max_age <= 0:
                    delete_cookie = True
                else:
                    expires = now + max_age
        if not max_age_applied and "expires" in attrs:
            try:
                dt = email.utils.parsedate_to_datetime(attrs["expires"])
                if dt.tzinfo is None:
                    dt = dt.replace(tzinfo=timezone.utc)
                ts = dt.timestamp()
                if ts <= now:
                    delete_cookie = True
                else:
                    expires = ts
            except (TypeError, ValueError, OverflowError):
                pass

        cookies[:] = [
            c for c in cookies
            if not (c.get("name") == name and c.get("domain") == domain and c.get("path") == c_path)
        ]
        if name not in received_names:
            received_names.append(name)
        if not delete_cookie:
            cookies.append({
                "name": name,
                "value": value,
                "domain": domain,
                "host_only": host_only,
                "path": c_path,
                "secure": "secure" in flags,
                "http_only": "httponly" in flags,
                "expires": expires,
            })
    return received_names


def _select_cookies(
    cookies: list[dict[str, Any]],
    scheme: str,
    req_host: str,
    req_path: str,
    now: float,
) -> list[dict[str, Any]]:
    cookies[:] = [c for c in cookies if c.get("expires") is None or float(c["expires"]) > now]
    matched = [
        c for c in cookies
        if (not c.get("secure") or scheme == "https")
        and _domain_matches(req_host, str(c.get("domain", "")), bool(c.get("host_only", True)))
        and _path_matches(req_path, str(c.get("path", "/")))
    ]
    matched.sort(key=lambda c: (-len(str(c.get("path", "/"))), str(c.get("name", ""))))
    return matched


def _strip_headers(headers: dict[str, str], names_lower: set[str] | frozenset[str]) -> dict[str, str]:
    return {k: v for k, v in headers.items() if k.lower() not in names_lower}


def _parse_cookie_header_pairs(raw_values: list[str]) -> list[tuple[str, str]]:
    pairs: list[tuple[str, str]] = []
    for raw in raw_values:
        for segment in raw.split(";"):
            seg = segment.strip()
            if not seg or "=" not in seg:
                continue
            name, value = seg.split("=", 1)
            name = name.strip()
            value = value.strip()
            if name:
                pairs.append((name, value))
    return pairs


def _merge_cookie_headers(
    headers: dict[str, str],
    matched_cookies: list[dict[str, Any]],
) -> tuple[dict[str, str], list[str]]:
    """Merge caller-supplied Cookie headers (any casing) with matched jar cookies.

    Session jar cookies take precedence for matching cookie names while distinct
    caller cookies are preserved. Emits at most one canonical 'Cookie' header.
    """
    raw_caller_cookies = [v for k, v in headers.items() if k.lower() == "cookie"]
    cleaned = _strip_headers(headers, {"cookie"})

    jar_pairs: list[tuple[str, str]] = [(str(c["name"]), str(c["value"])) for c in matched_cookies]
    jar_names = {name for name, _ in jar_pairs}

    caller_map: dict[str, str] = {}
    for name, value in _parse_cookie_header_pairs(raw_caller_cookies):
        if name not in jar_names:
            caller_map[name] = value

    merged_pairs = jar_pairs + list(caller_map.items())
    if merged_pairs:
        cleaned["Cookie"] = "; ".join(f"{name}={value}" for name, value in merged_pairs)

    sent_names: list[str] = []
    for name, _ in merged_pairs:
        if name not in sent_names:
            sent_names.append(name)
    return cleaned, sent_names


def _read_capped_body(resp: Any, max_bytes: int, deadline: float) -> tuple[bytes, bool]:
    chunks: list[bytes] = []
    total = 0
    truncated = False
    while True:
        if time.monotonic() > deadline:
            raise TimeoutError("HTTP response body read exceeded wall-clock deadline.")
        to_read = min(16384, (max_bytes - total) + 1)
        chunk = resp.read(to_read)
        if not chunk:
            break
        if total + len(chunk) > max_bytes:
            chunks.append(chunk[: max_bytes - total])
            truncated = True
            break
        chunks.append(chunk)
        total += len(chunk)
    return b"".join(chunks), truncated


def _decompress_body(raw: bytes, encoding: str, max_bytes: int) -> tuple[bytes, bool]:
    enc = encoding.strip().lower()
    if not enc or enc == "identity" or not raw:
        return raw, False
    if enc in {"gzip", "x-gzip"}:
        decomp = zlib.decompressobj(16 + zlib.MAX_WBITS)
        out = decomp.decompress(raw, max_bytes + 1)
        if len(out) > max_bytes:
            return out[:max_bytes], True
        tail = decomp.flush(max_bytes - len(out) + 1)
        combined = out + tail
        return (combined[:max_bytes], True) if len(combined) > max_bytes else (combined, False)
    if enc == "deflate":
        for wbits in (zlib.MAX_WBITS, -zlib.MAX_WBITS):
            try:
                decomp = zlib.decompressobj(wbits)
                out = decomp.decompress(raw, max_bytes + 1)
                if len(out) > max_bytes:
                    return out[:max_bytes], True
                tail = decomp.flush(max_bytes - len(out) + 1)
                combined = out + tail
                return (combined[:max_bytes], True) if len(combined) > max_bytes else (combined, False)
            except zlib.error:
                continue
    return raw, False


def _looks_like_login_url(parsed: dict[str, Any]) -> bool:
    if _LOGIN_PATH_RE.search(parsed["path"]):
        return True
    qkeys = {k.lower() for k, _ in urllib.parse.parse_qsl(parsed["query"], keep_blank_values=True)}
    return bool(qkeys & _LOGIN_QUERY_KEYS)


def _default_connection_factory(scheme: str, host: str, port: int | None, timeout: float) -> Any:
    if scheme == "https":
        ctx = ssl.create_default_context()
        return http.client.HTTPSConnection(host, port=port, timeout=timeout, context=ctx)
    return http.client.HTTPConnection(host, port=port, timeout=timeout)


_MIME_EXT_MAP = {
    "text/csv": ".csv",
    "application/json": ".json",
    "text/plain": ".txt",
    "text/html": ".html",
    "application/xhtml+xml": ".html",
    "application/xml": ".xml",
    "text/xml": ".xml",
    "application/pdf": ".pdf",
    "image/png": ".png",
    "image/jpeg": ".jpg",
    "image/gif": ".gif",
    "image/webp": ".webp",
}
_SAFE_EXT_RE = re.compile(r"^\.[a-z0-9]{1,10}$")
_OOXML_TYPES = frozenset({"xlsx", "docx", "pptx"})
_IMAGE_TYPES = frozenset({"png", "jpeg", "gif", "webp"})
_TEXT_TYPES = frozenset({"text", "csv", "json", "xml", "html"})
_DETECTED_EXT_MAP = {
    "png": ".png",
    "jpeg": ".jpg",
    "gif": ".gif",
    "webp": ".webp",
    "pdf": ".pdf",
    "gzip": ".gz",
    "xlsx": ".xlsx",
    "docx": ".docx",
    "pptx": ".pptx",
    "zip": ".zip",
    "html": ".html",
}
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


def _extract_cd_ext(content_disposition: str) -> str:
    if not content_disposition:
        return ""
    m_star = re.search(r"filename\*\s*=\s*\"?[^;\"\s']*'[^;\"\s']*'([^;\"\s]+)\"?", content_disposition, re.I)
    if m_star:
        decoded = urllib.parse.unquote(m_star.group(1))
        ext = posixpath.splitext(decoded)[1].lower()
        if _SAFE_EXT_RE.match(ext):
            return ext
    m_plain = re.search(r'filename\s*=\s*(?:"([^"]+)"|([^;\s]+))', content_disposition, re.I)
    if m_plain:
        raw = m_plain.group(1) or m_plain.group(2) or ""
        ext = posixpath.splitext(raw)[1].lower()
        if _SAFE_EXT_RE.match(ext):
            return ext
    return ""


def _utf16_bom_codec(data: bytes) -> str | None:
    if data.startswith(b"\xff\xfe") and not data.startswith(b"\xff\xfe\x00\x00"):
        return "utf-16-le"
    if data.startswith(b"\xfe\xff"):
        return "utf-16-be"
    return None


def _looks_like_html(head_text: str) -> bool:
    low = head_text.lstrip("\ufeff \t\r\n").lower()
    if low.startswith(("<!doctype html", "<html", "<head", "<body", "<title")):
        return True
    return "<html" in low[:512] or ("<form" in low[:512] and "</form>" in low[:2048])


def _is_likely_text(data: bytes) -> bool:
    if not data:
        return False
    u16_codec = _utf16_bom_codec(data)
    if u16_codec is not None:
        body = data[2:4098]
        is_complete = len(data) <= 4098
        if not is_complete and len(body) % 2 == 1:
            body = body[:-1]
        try:
            text = codecs.getincrementaldecoder(u16_codec)().decode(body, final=is_complete)
        except UnicodeDecodeError:
            return False
        if not text:
            return is_complete
        bad_ctrl = sum(1 for ch in text if ord(ch) < 0x20 and ch not in ("\t", "\n", "\r"))
        return (bad_ctrl / max(1, len(text))) < 0.02

    sample = data[:4096]
    if b"\x00" in sample:
        return False
    try:
        text = codecs.getincrementaldecoder("utf-8")().decode(sample, final=(len(data) <= 4096))
    except UnicodeDecodeError:
        return False
    bad_ctrl = sum(1 for ch in text if ord(ch) < 0x20 and ch not in ("\t", "\n", "\r"))
    return (bad_ctrl / max(1, len(text))) < 0.02


def _decode_text_content(data: bytes) -> str:
    u16_codec = _utf16_bom_codec(data)
    if u16_codec is not None:
        try:
            return nfc(data[2:].decode(u16_codec).lstrip("\ufeff"))
        except UnicodeDecodeError:
            return nfc(data[2:].decode(u16_codec, errors="replace").lstrip("\ufeff"))
    for enc in ("utf-8-sig", "utf-8", "latin-1"):
        try:
            return nfc(data.decode(enc))
        except UnicodeDecodeError:
            continue
    return nfc(data.decode("utf-8", errors="replace"))


def _decode_text_head(data: bytes, max_bytes: int = 4096) -> str:
    u16_codec = _utf16_bom_codec(data)
    if u16_codec is not None:
        chunk = data[2 : 2 + max_bytes]
        is_complete = len(data) <= 2 + max_bytes
        if not is_complete and len(chunk) % 2 == 1:
            chunk = chunk[:-1]
        try:
            text = codecs.getincrementaldecoder(u16_codec)().decode(chunk, final=is_complete)
        except UnicodeDecodeError:
            text = chunk.decode(u16_codec, errors="replace")
        return nfc(text.lstrip("\ufeff"))
    chunk = data[:max_bytes]
    try:
        text = codecs.getincrementaldecoder("utf-8")().decode(
            chunk, final=(len(data) <= max_bytes)
        )
    except UnicodeDecodeError:
        text = chunk.decode("utf-8", errors="replace")
    return nfc(text.lstrip("\ufeff"))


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
        head_text = _decode_text_head(data, 4096)
        if _looks_like_html(head_text):
            return "html"
        stripped = head_text.lstrip("\ufeff \t\r\n")
        if stripped.startswith("<?xml"):
            return "xml"
        if stripped.startswith(("{", "[")):
            try:
                json.loads(_decode_text_content(data))
                return "json"
            except (UnicodeDecodeError, ValueError):
                pass
        if expected_type == "csv":
            return "csv"
        lines = [ln for ln in head_text.splitlines()[:5] if ln.strip()]
        if len(lines) >= 2:
            for delim in (",", ";"):
                c0 = lines[0].count(delim)
                if c0 > 0 and all(ln.count(delim) == c0 for ln in lines[1 : min(len(lines), 3)]):
                    return "csv"
        return "text"

    if expected_type in (_OOXML_TYPES | {"zip"}):
        return "corrupt_zip"
    return "binary"


def _expected_type_hint(
    content_type: str,
    content_disposition: str,
    final_url: str,
    fallback_hint: str,
) -> str | None:
    mime_base = (content_type or "").split(";", 1)[0].strip().lower()
    if mime_base in _MIME_TO_EXPECTED_TYPE:
        return _MIME_TO_EXPECTED_TYPE[mime_base]
    for ext in (
        _extract_cd_ext(content_disposition),
        posixpath.splitext(urllib.parse.unquote(urllib.parse.urlsplit(final_url).path))[1].lower(),
        (fallback_hint or "").lower(),
    ):
        if ext in _EXT_TO_EXPECTED_TYPE:
            return _EXT_TO_EXPECTED_TYPE[ext]
    return None


def _infer_saved_extension(
    decoded_bytes: bytes,
    content_disposition: str,
    final_url: str,
    content_type: str,
    fallback_hint: str,
    *,
    detected_type: str | None = None,
) -> str:
    """Infer safe file extension after download using magic bytes first, then CD/URL/MIME."""
    if detected_type is not None:
        if detected_type in _DETECTED_EXT_MAP:
            return _DETECTED_EXT_MAP[detected_type]
    else:
        if decoded_bytes.startswith(b"\x89PNG\r\n\x1a\n"):
            return ".png"
        if decoded_bytes.startswith(b"\xff\xd8\xff"):
            return ".jpg"
        if decoded_bytes.startswith((b"GIF87a", b"GIF89a")):
            return ".gif"
        if len(decoded_bytes) >= 12 and decoded_bytes[:4] == b"RIFF" and decoded_bytes[8:12] == b"WEBP":
            return ".webp"
        if decoded_bytes.lstrip(b"\xef\xbb\xbf \t\r\n").startswith(b"%PDF-"):
            return ".pdf"
        if decoded_bytes.startswith(b"\x1f\x8b"):
            return ".gz"
        if decoded_bytes.startswith((b"PK\x03\x04", b"PK\x05\x06", b"PK\x07\x08")):
            try:
                with zipfile.ZipFile(io.BytesIO(decoded_bytes)) as zf:
                    names = set(zf.namelist())
                if "[Content_Types].xml" in names:
                    if any(n.startswith("xl/") for n in names):
                        return ".xlsx"
                    if any(n.startswith("word/") for n in names):
                        return ".docx"
                    if any(n.startswith("ppt/") for n in names):
                        return ".pptx"
                return ".zip"
            except (zipfile.BadZipFile, EOFError, zlib.error, ValueError):
                pass
        head = decoded_bytes[:512].lstrip(b"\xef\xbb\xbf \t\r\n").lower()
        if head.startswith((b"<!doctype html", b"<html")):
            return ".html"

    for candidate in (
        _extract_cd_ext(content_disposition),
        posixpath.splitext(urllib.parse.unquote(urllib.parse.urlsplit(final_url).path))[1].lower(),
        (fallback_hint or "").lower(),
        _MIME_EXT_MAP.get((content_type or "").split(";", 1)[0].strip().lower(), ""),
    ):
        if _SAFE_EXT_RE.match(candidate):
            return candidate
    return ""


def _error_payload(code: str, message: str, retryable: bool, **extra: Any) -> dict[str, Any]:
    out: dict[str, Any] = {
        "ok": False,
        "error": {"code": code, "message": message, "retryable": retryable},
    }
    out.update(extra)
    return out


def _save_response_bytes(body: bytes, *, directory: str, session_id: str,
                         digest: str, extension: str) -> str:
    safe_session = re.sub(r"[^A-Za-z0-9_.-]", "_", session_id or "default")[:64]
    if safe_session in {"", ".", ".."}:
        safe_session = "default"
    target_dir = os.path.join(directory, safe_session)
    os.makedirs(target_dir, exist_ok=True)
    saved_path = os.path.join(target_dir, f"{digest[:16]}{extension}")
    temporary: str | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="wb",
            dir=target_dir,
            prefix=f"{digest[:16]}{extension}.tmp.{os.getpid()}.{threading.get_ident()}.",
            delete=False,
        ) as stream:
            temporary = stream.name
            stream.write(body)
            stream.flush()
        os.replace(temporary, saved_path)
        temporary = None
    finally:
        if temporary is not None and os.path.exists(temporary):
            try:
                os.unlink(temporary)
            except OSError:
                pass
    return saved_path


def run_http_spec(
    spec: dict[str, Any],
    *,
    connection_factory: Callable[[str, str, int | None, float], Any] | None = None,
) -> dict[str, Any]:
    """Execute HTTP requests in the task container with the existing cookie policy."""
    if spec.get("mode") == "batch":
        return _run_read_batch(spec, connection_factory)
    url = nfc(str(spec.get("url", "")))
    method = str(spec.get("method", "GET")).upper()
    allowed_hosts = spec.get("allowed_hosts")
    allowed_schemes = spec.get("allowed_schemes")
    if allowed_schemes is None and spec.get("allowed_scheme") is not None:
        allowed_schemes = [spec["allowed_scheme"]]
    max_redirects = int(spec.get("max_redirects", 10))
    max_bytes = int(spec.get("max_bytes", 524_288))
    timeout_sec = max(0.5, float(spec.get("timeout_sec", 20.0)))
    connect_timeout_sec = min(5.0, float(spec.get("connect_timeout_sec", 5.0)), timeout_sec)
    follow_redirects = bool(spec.get("follow_redirects", True))
    session_id = str(spec.get("session_id", "default"))
    cookie_dir = str(spec.get("cookie_dir", _DEFAULT_COOKIE_DIR))

    parsed, err = validate_url(url, allowed_hosts, allowed_schemes=allowed_schemes)
    if err or parsed is None:
        return _error_payload("WEB_ALLOWLIST_BLOCKED", err or "URL blocked by allowlist.", False)

    initial_parsed = parsed
    headers: dict[str, str] = {
        str(k): nfc(str(v)) for k, v in (spec.get("headers") or {}).items()
    }
    if not any(k.lower() == "user-agent" for k in headers):
        headers["User-Agent"] = "TeamAgentWeb/1.0"
    if not any(k.lower() == "accept-encoding" for k in headers):
        headers["Accept-Encoding"] = "gzip, deflate"

    body_bytes: bytes | None = None
    if spec.get("body_b64") is not None:
        body_bytes = base64.b64decode(spec["body_b64"])
    if spec.get("content_type") and not any(k.lower() == "content-type" for k in headers):
        headers["Content-Type"] = str(spec["content_type"])

    cookie_path = _cookie_file_path(cookie_dir, session_id)
    cookie_lock = _get_cookie_lock(cookie_path)
    with cookie_lock:
        cookies = _load_cookies(cookie_path)
    cookies_dirty = False
    pending_set_cookies: list[tuple[list[str], str, str, float]] = []
    cookies_sent: list[str] = []
    cookies_received: list[str] = []
    redirect_chain: list[dict[str, Any]] = []
    seen_hops: set[tuple[str, str]] = {(method, parsed["canonical"])}

    conn_factory = connection_factory or _default_connection_factory
    deadline = time.monotonic() + timeout_sec
    cur_url = url
    cur_parsed = parsed
    cur_method = method
    cur_headers = dict(headers)
    cur_body = body_bytes

    try:
        for hop in range(max_redirects + 1):
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return _error_payload(
                    "WEB_TIMEOUT",
                    "HTTP request exceeded its wall-clock deadline.",
                    True,
                    redirect_chain=redirect_chain,
                )

            now = time.time()
            req_headers = dict(cur_headers)
            before_count = len(cookies)
            matched_cookies = _select_cookies(
                cookies, cur_parsed["scheme"], cur_parsed["host"], cur_parsed["path"], now
            )
            if len(cookies) != before_count:
                cookies_dirty = True
            req_headers, hop_cookies_sent = _merge_cookie_headers(req_headers, matched_cookies)
            for name in hop_cookies_sent:
                if name not in cookies_sent:
                    cookies_sent.append(name)
            if cur_body is not None:
                req_headers = _strip_headers(req_headers, {"content-length"})
                req_headers["Content-Length"] = str(len(cur_body))

            conn = conn_factory(
                cur_parsed["scheme"],
                cur_parsed["host"],
                cur_parsed["port"],
                min(connect_timeout_sec, remaining),
            )
            try:
                conn.request(cur_method, cur_parsed["target"], body=cur_body, headers=req_headers)
                if getattr(conn, "sock", None) is not None:
                    left = max(0.1, deadline - time.monotonic())
                    conn.sock.settimeout(left)
                resp = conn.getresponse()
                status = int(resp.status)
                raw_headers = resp.headers
                set_cookies = raw_headers.get_all("Set-Cookie") or []
                if set_cookies:
                    sc_now = time.time()
                    recv = _update_cookies_from_headers(
                        cookies, set_cookies, cur_parsed["host"], cur_parsed["path"], sc_now
                    )
                    pending_set_cookies.append(
                        (list(set_cookies), cur_parsed["host"], cur_parsed["path"], sc_now)
                    )
                    cookies_dirty = True
                    for name in recv:
                        if name not in cookies_received:
                            cookies_received.append(name)

                location = raw_headers.get("Location")
                if follow_redirects and status in _REDIRECT_STATUSES and location:
                    try:
                        resp.read(4096)
                    except Exception:
                        pass
                    if hop >= max_redirects:
                        return _error_payload(
                            "WEB_TOO_MANY_REDIRECTS",
                            f"Exceeded max_redirects ({max_redirects}).",
                            False,
                            redirect_chain=redirect_chain,
                            cookies_sent=cookies_sent,
                            cookies_received=cookies_received,
                        )
                    next_url = urllib.parse.urljoin(cur_parsed["canonical"], location.strip())
                    next_parsed, next_err = validate_url(
                        next_url, allowed_hosts, allowed_schemes=allowed_schemes
                    )
                    if next_err or next_parsed is None:
                        redirect_chain.append({"from": cur_url, "status": status, "to": next_url})
                        return _error_payload(
                            "WEB_ALLOWLIST_BLOCKED",
                            f"Redirect target blocked: {next_err}",
                            False,
                            redirect_chain=redirect_chain,
                            cookies_sent=cookies_sent,
                            cookies_received=cookies_received,
                        )

                    next_method = cur_method
                    next_body = cur_body
                    next_headers = dict(cur_headers)
                    if status in (301, 302, 303) and cur_method not in ("GET", "HEAD"):
                        next_method = "GET"
                        next_body = None
                        next_headers = _strip_headers(next_headers, {"content-type", "content-length"})
                    if not _same_origin(cur_parsed, next_parsed):
                        next_headers = _strip_headers(
                            next_headers, _SENSITIVE_CREDENTIAL_HEADERS
                        )

                    redirect_chain.append({"from": cur_url, "status": status, "to": next_url})
                    hop_key = (next_method, next_parsed["canonical"])
                    if hop_key in seen_hops:
                        return _error_payload(
                            "WEB_REDIRECT_LOOP",
                            f"Redirect loop detected returning to {next_url}.",
                            False,
                            redirect_chain=redirect_chain,
                            cookies_sent=cookies_sent,
                            cookies_received=cookies_received,
                        )
                    seen_hops.add(hop_key)
                    cur_url = next_url
                    cur_parsed = next_parsed
                    cur_method = next_method
                    cur_body = next_body
                    cur_headers = next_headers
                    continue

                if cur_method == "HEAD":
                    raw_body, body_truncated = b"", False
                else:
                    raw_body, body_truncated = _read_capped_body(resp, max_bytes, deadline)
                content_encoding = raw_headers.get("Content-Encoding") or ""
                decoded_bytes, decomp_truncated = _decompress_body(raw_body, content_encoding, max_bytes)
                truncated = body_truncated or decomp_truncated
                content_type = raw_headers.get("Content-Type") or "application/octet-stream"

                resp_headers = {k.lower(): v for k, v in raw_headers.items()}
                link_values = raw_headers.get_all("Link") or []
                if len(link_values) > 1:
                    resp_headers["link"] = ", ".join(link_values)

                auth_suspected = (
                    status in (401, 403)
                    or "www-authenticate" in resp_headers
                    or (
                        bool(redirect_chain)
                        and _looks_like_login_url(cur_parsed)
                        and not _looks_like_login_url(initial_parsed)
                    )
                )
                ct_base = content_type.split(";", 1)[0].strip().lower()
                if (
                    not auth_suspected
                    and bool(redirect_chain)
                    and (
                        ct_base in {"text/html", "application/xhtml+xml"}
                        or (
                            ct_base == "application/octet-stream"
                            and b"<html" in decoded_bytes[:512].lower()
                        )
                    )
                    and _PASSWORD_INPUT_RE.search(decoded_bytes[:131072])
                ):
                    auth_suspected = True

                if str(spec.get("mode") or "text") == "attachment":
                    if truncated:
                        return _error_payload(
                            "WEB_ATTACHMENT_TOO_LARGE",
                            f"Attachment exceeds max_bytes limit ({max_bytes} bytes).",
                            False,
                            url=url,
                            final_url=cur_url,
                            status=status,
                            max_bytes=max_bytes,
                            redirect_chain=redirect_chain,
                            cookies_sent=cookies_sent,
                            cookies_received=cookies_received,
                        )
                    sha256_hex = hashlib.sha256(decoded_bytes).hexdigest()
                    size_bytes = len(decoded_bytes)
                    saved_path: str | None = None
                    content_disposition = raw_headers.get("Content-Disposition") or ""
                    omit_binary_body = bool(spec.get("omit_binary_body", False))

                    detected_type: str | None = None
                    if omit_binary_body:
                        runner_expected = _expected_type_hint(
                            content_type,
                            content_disposition,
                            cur_url,
                            str(spec.get("save_ext_hint") or ""),
                        )
                        detected_type = detect_magic_type(decoded_bytes, runner_expected)

                    save = bool(spec.get("save_to_tmp", True)) and size_bytes > 0 and 200 <= status < 300
                    if spec.get("success_only") and auth_suspected:
                        save = False
                    if save:
                        safe_ext = _infer_saved_extension(
                            decoded_bytes,
                            content_disposition,
                            cur_url,
                            content_type,
                            str(spec.get("save_ext_hint") or ""),
                            detected_type=detected_type,
                        )
                        saved_path = _save_response_bytes(
                            decoded_bytes, directory=spec.get("attachment_dir") or _DEFAULT_ATTACHMENT_DIR,
                            session_id=session_id, digest=sha256_hex, extension=safe_ext,
                        )

                    body_payload: dict[str, Any] = {}
                    if omit_binary_body and detected_type is not None:
                        body_payload["detected_type"] = detected_type
                        if status < 400:
                            if detected_type in _IMAGE_TYPES:
                                body_payload["body_b64"] = base64.b64encode(decoded_bytes).decode("ascii")
                            elif detected_type in _TEXT_TYPES:
                                full_text = _decode_text_content(decoded_bytes)
                                req_chars = max(4000, int(spec.get("max_chars", 4000)))
                                cap = max(req_chars * 8, 131072) if detected_type == "html" else max(req_chars + 1, 8192)
                                body_payload["body_text"] = full_text[:cap]
                                body_payload["body_text_truncated"] = len(full_text) > cap
                            else:
                                body_payload["body_omitted"] = True
                        else:
                            body_payload["body_omitted"] = True
                    elif spec.get("include_body", True):
                        body_payload["body_b64"] = base64.b64encode(decoded_bytes).decode("ascii")

                    return {
                        "ok": True,
                        "url": url,
                        "final_url": cur_url,
                        "status": status,
                        "content_type": content_type,
                        "content_disposition": content_disposition,
                        "headers": resp_headers,
                        "size_bytes": size_bytes,
                        "sha256": sha256_hex,
                        "saved_path": saved_path,
                        **body_payload,
                        "redirect_chain": redirect_chain,
                        "cookies_sent": cookies_sent,
                        "cookies_received": cookies_received,
                        "auth_required_suspected": auth_suspected,
                    }

                charset = raw_headers.get_content_charset() or "utf-8"
                try:
                    body_text = nfc(decoded_bytes.decode(charset, errors="replace"))
                except LookupError:
                    body_text = nfc(decoded_bytes.decode("utf-8", errors="replace"))

                saved_html = {}
                if (spec.get("save_large_html") and cur_method == "GET" and 200 <= status < 300
                        and not truncated and not auth_suspected and len(decoded_bytes) >= _LARGE_HTML_BYTES
                        and content_type.split(";", 1)[0].strip().lower() in {"text/html", "application/xhtml+xml"}):
                    try:
                        saved_html["saved_path"] = _save_response_bytes(
                            decoded_bytes, directory=spec.get("attachment_dir") or _DEFAULT_ATTACHMENT_DIR,
                            session_id=session_id, digest=hashlib.sha256(decoded_bytes).hexdigest(), extension=".html",
                        )
                    except OSError:
                        pass  # An unavailable scratch file must not discard the fetched page.

                return {
                    "ok": True,
                    "url": url,
                    "final_url": cur_url,
                    "status": status,
                    "content_type": content_type,
                    "headers": resp_headers,
                    "body_text": body_text,
                    "body_truncated": truncated,
                    **saved_html,
                    "redirect_chain": redirect_chain,
                    "cookies_sent": cookies_sent,
                    "cookies_received": cookies_received,
                    "auth_required_suspected": auth_suspected,
                }
            finally:
                try:
                    conn.close()
                except Exception:
                    pass
    except TimeoutError as exc:
        return _error_payload(
            "WEB_TIMEOUT", str(exc) or "HTTP request timed out.", True, redirect_chain=redirect_chain
        )
    except (OSError, http.client.HTTPException) as exc:
        return _error_payload(
            "WEB_REQUEST_ERROR",
            f"HTTP transport error: {exc}",
            True,
            redirect_chain=redirect_chain,
            cookies_sent=cookies_sent,
            cookies_received=cookies_received,
        )
    finally:
        if pending_set_cookies or cookies_dirty:
            with cookie_lock:
                latest = _load_cookies(cookie_path)
                now_save = time.time()
                latest[:] = [
                    c for c in latest
                    if c.get("expires") is None or float(c["expires"]) > now_save
                ]
                for sc_values, sc_host, sc_path, sc_now in pending_set_cookies:
                    _update_cookies_from_headers(latest, sc_values, sc_host, sc_path, sc_now)
                _save_cookies_atomic(cookie_path, latest)

    return _error_payload("WEB_TOO_MANY_REDIRECTS", "Redirect limit reached.", False)


_LISTING_IGNORED_TAGS = frozenset({"script", "style", "template"})
_LISTING_BLOCK_TAGS = frozenset({
    "td", "th", "tr", "br", "div", "p", "li", "dt", "dd",
    "h1", "h2", "h3", "h4", "h5", "h6", "caption", "blockquote",
    "pre", "hr", "section", "article", "header", "footer",
})
_LISTING_SECTION_TAGS = frozenset({"thead", "tbody", "tfoot"})


class _ListingLinks(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self._table_depth = 0
        self._row_stack: list[dict[str, Any]] = []
        self._anchors: list[tuple[str, list[dict[str, Any]]]] = []
        self._skip_stack: list[str] = []
        self.links: list[tuple[str, str]] = []
        self.base_href: str | None = None

    def _append_space(self) -> None:
        if self._row_stack:
            self._row_stack[-1]["text"].append(" ")

    def _flush_row(self) -> None:
        if not self._row_stack:
            return
        row = self._row_stack.pop()
        row["final_text"] = nfc(" ".join("".join(row["text"]).split())).casefold()
        if self._row_stack:
            parent_text = self._row_stack[-1]["text"]
            parent_text.append(" ")
            parent_text.extend(row["text"])
            parent_text.append(" ")

    def _flush_rows_at_or_above(self, depth: int) -> None:
        while self._row_stack and self._row_stack[-1]["depth"] >= depth:
            self._flush_row()

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if self._skip_stack:
            if tag in _LISTING_IGNORED_TAGS:
                self._skip_stack.append(tag)
            return
        if tag in _LISTING_IGNORED_TAGS:
            self._skip_stack.append(tag)
            return

        if tag == "table":
            self._append_space()
            self._table_depth += 1
            return
        if tag in _LISTING_SECTION_TAGS:
            self._flush_rows_at_or_above(self._table_depth)
            return
        if tag == "tr":
            self._flush_rows_at_or_above(self._table_depth)
            self._row_stack.append({"depth": self._table_depth, "text": [], "final_text": ""})
            return

        if tag in _LISTING_BLOCK_TAGS:
            self._append_space()

        if tag in {"a", "base"}:
            raw_href = next((v for k, v in attrs if k == "href"), None)
            if raw_href is None:
                return
            href = raw_href.strip()
            if tag == "base":
                if self.base_href is None:
                    self.base_href = href
            elif href:
                self._anchors.append((href, list(self._row_stack)))

    def handle_data(self, data: str) -> None:
        if self._skip_stack or not self._row_stack:
            return
        self._row_stack[-1]["text"].append(data)

    def handle_endtag(self, tag: str) -> None:
        if self._skip_stack:
            if tag in self._skip_stack:
                while self._skip_stack:
                    popped = self._skip_stack.pop()
                    if popped == tag:
                        break
            return

        if tag == "tr":
            if self._row_stack and self._row_stack[-1]["depth"] == self._table_depth:
                self._flush_row()
            return
        if tag in _LISTING_SECTION_TAGS:
            self._flush_rows_at_or_above(self._table_depth)
            return
        if tag == "table":
            if self._table_depth > 0:
                self._flush_rows_at_or_above(self._table_depth)
                self._table_depth -= 1
                self._append_space()
            return
        if tag in _LISTING_BLOCK_TAGS:
            self._append_space()

    def close(self) -> None:
        super().close()
        while self._row_stack:
            self._flush_row()
        links: list[tuple[str, str]] = []
        for href, row_refs in self._anchors:
            if not row_refs:
                links.append(("", href))
            else:
                for row in row_refs:
                    links.append((row["final_text"], href))
        self.links = links


def _select_listing_urls(spec: dict[str, Any], base: dict[str, Any]) -> list[str]:
    selection = spec["listing"]
    root = Path(spec.get("attachment_dir", _DEFAULT_ATTACHMENT_DIR)).resolve()
    path = Path(selection["saved_path"]).resolve(strict=True)
    if not path.is_relative_to(root) or not path.is_file():
        raise ValueError("Expected an HTML file saved by the Web tools.")
    with path.open("rb") as stream:
        raw = stream.read(4 * 1024 * 1024 + 1)
    if len(raw) > 4 * 1024 * 1024:
        raise ValueError("Saved listing exceeds 4 MiB.")
    parser = _ListingLinks()
    parser.feed(raw.decode("utf-8-sig", errors="replace"))
    parser.close()
    document_base = urllib.parse.urljoin(base["canonical"], (parser.base_href or "").strip())
    terms = [nfc(" ".join(term.split())).casefold() for term in selection.get("row_contains", [])]
    prefix = selection["path_prefix"]
    urls = {}
    for row, href in parser.links:
        if not all(term in row for term in terms):
            continue
        clean_href = href.strip()
        if not clean_href:
            continue
        try:
            target, _ = validate_url(
                urllib.parse.urljoin(document_base, clean_href),
                [base["netloc_key"]],
                allowed_schemes=[base["scheme"]],
            )
        except ValueError:
            continue
        if target and target["path"].startswith(prefix):
            urls.setdefault(target["target"], target["canonical"])
    return list(urls.values())


def _run_read_batch(spec: dict[str, Any], connection_factory) -> dict[str, Any]:
    deadline = time.monotonic() + float(spec["timeout_sec"])
    base_url = spec["base_url"]
    base, error = validate_url(base_url, spec.get("allowed_hosts"))
    if base is None:
        return _error_payload("WEB_ALLOWLIST_BLOCKED", error or "Invalid base URL.", False)
    if base["host"].rstrip(".") == "gui.local":
        return _error_payload("WEB_ALLOWLIST_BLOCKED", "Use the desktop tools for the GUI service.", False)

    urls = spec.get("urls")
    selection_report = {}
    if selection := spec.get("listing"):
        try:
            matches = _select_listing_urls(spec, base)
        except (OSError, RuntimeError, ValueError) as exc:
            return _error_payload("WEB_INVALID_LISTING", str(exc), False)
        offset = selection.get("offset", 0)
        urls = matches[offset:offset + selection.get("limit", MAX_BATCH_URLS)]
        if not urls:
            return _error_payload("WEB_NO_MATCHING_LINKS", "No selected detail links at this offset.", False)
        next_offset = offset + len(urls)
        selection_report = {"matched_count": len(matches), "offset": offset,
                            "next_offset": next_offset if next_offset < len(matches) else None}
    if list_path := spec.get("urls_file"):
        try:
            path = Path(list_path).resolve(strict=True)
            if not path.is_relative_to("/tmp") or not path.is_file():
                raise ValueError("Expected a regular URL-list file under /tmp.")
            with path.open("rb") as stream:
                raw = stream.read(_MAX_BATCH_LIST_BYTES + 1)
            if len(raw) > _MAX_BATCH_LIST_BYTES:
                raise ValueError("URL-list file exceeds 256 KiB.")
            urls = json.loads(raw)
        except (OSError, RuntimeError, ValueError) as exc:
            return _error_payload("WEB_INVALID_URL_LIST", str(exc), False)
    if (not isinstance(urls, list) or not 1 <= len(urls) <= MAX_BATCH_URLS
            or any(not isinstance(url, str) or not 0 < len(url) <= 2048 for url in urls)):
        return _error_payload("WEB_INVALID_URL_LIST", f"Provide 1 to {MAX_BATCH_URLS} URLs.", False)

    # Preflight the whole list before sending any credentials. Scope requests to
    # the observed page's origin, including its scheme and effective port.
    prepared = {}
    for url in urls:
        try:
            absolute = urllib.parse.urljoin(base_url, url)
            parsed, _ = validate_url(
                absolute,
                [base["netloc_key"]],
                allowed_schemes=[base["scheme"]],
            )
        except ValueError:
            parsed = None
        if parsed is None:
            return _error_payload("WEB_ALLOWLIST_BLOCKED", "All batch URLs must share the base origin.", False)
        prepared.setdefault(parsed["target"], parsed["canonical"])

    records = []
    for url in prepared.values():
        remaining = deadline - time.monotonic()
        if remaining < 0.5:
            break
        result = run_http_spec({
            "mode": "attachment", "method": "GET", "url": url,
            "headers": spec.get("headers"), "session_id": spec.get("session_id", "default"),
            "cookie_dir": spec.get("cookie_dir", _DEFAULT_COOKIE_DIR),
            "attachment_dir": spec.get("attachment_dir", _DEFAULT_ATTACHMENT_DIR),
            "allowed_hosts": [base["netloc_key"]],
            "allowed_schemes": [base["scheme"]],
            "follow_redirects": True,
            "max_redirects": 5,
            "timeout_sec": min(remaining, 5.0), "max_bytes": 2 * 1024 * 1024,
            "include_body": False, "success_only": True,
        }, connection_factory=connection_factory)
        record = {"url": url, "status": result.get("status"), "saved_path": result.get("saved_path")}
        if record["saved_path"]:
            record.update(size_bytes=result["size_bytes"], sha256=result["sha256"],
                          content_type=result["content_type"])
        else:
            record["error_code"] = (result.get("error") or {}).get("code") or (
                "WEB_AUTH_REQUIRED" if result.get("auth_required_suspected") else "WEB_NO_SAVED_BODY")
        records.append(record)

    succeeded = sum(bool(record["saved_path"]) for record in records)
    manifest_root = spec.get("attachment_dir", _DEFAULT_ATTACHMENT_DIR)
    os.makedirs(manifest_root, exist_ok=True)
    report = {
        **selection_report,
        "requested_count": len(prepared), "saved_count": succeeded,
        "failed_count": len(records) - succeeded, "unattempted_count": len(prepared) - len(records),
    }
    with tempfile.NamedTemporaryFile(mode="w", dir=manifest_root, prefix="batch-", suffix=".json",
                                     encoding="utf-8", delete=False) as manifest:
        json.dump({**report, "items": records,
                   "unattempted_urls": list(prepared.values())[len(records):]},
                  manifest, ensure_ascii=False)
    return {"ok": True, **report, "manifest_path": manifest.name}


def _main(execute=run_http_spec) -> None:
    try:
        try:
            with os.fdopen(3, "r", encoding="utf-8") as fh:
                raw = fh.read()
        except OSError:
            raw = sys.stdin.read()
        spec = json.loads(raw)
        result = execute(spec)
    except Exception as exc:
        result = _error_payload("WEB_RUNNER_ERROR", f"Runner failure: {exc}", False)
    sys.stdout.write(json.dumps(result, ensure_ascii=False, allow_nan=False))
