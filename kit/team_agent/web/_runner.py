"""Stdlib-only HTTP runner executed inside the task container via stdin/fd3.

Uses http.client directly (no http.cookiejar, no urllib redirect handler) so
RFC 6265 session cookies on localhost/single-label Docker hostnames, RFC 9110
307/308 redirects, and per-hop URL allowlist checks are strictly deterministic.
"""
from __future__ import annotations

import base64
from datetime import timezone
import email.utils
import hashlib
import http.client
import io
import ipaddress
import json
import os
import posixpath
import re
import ssl
import sys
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
_DEFAULT_COOKIE_DIR = "/tmp/team_agent_web_sessions"
_DEFAULT_ATTACHMENT_DIR = "/tmp/team_agent_web_attachments"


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


def validate_url(
    url: str,
    allowed_hosts: list[str] | None = None,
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


def _load_cookies(path: str) -> list[dict[str, Any]]:
    try:
        with open(path, "r", encoding="utf-8") as fh:
            data = json.load(fh)
        return data if isinstance(data, list) else []
    except (OSError, ValueError):
        return []


def _save_cookies_atomic(path: str, cookies: list[dict[str, Any]]) -> None:
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    tmp_path = f"{path}.tmp.{os.getpid()}.{time.monotonic_ns()}"
    try:
        with open(tmp_path, "w", encoding="utf-8") as fh:
            json.dump(cookies, fh, ensure_ascii=False)
            fh.flush()
        os.replace(tmp_path, path)
    finally:
        if os.path.exists(tmp_path):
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


def _strip_headers(headers: dict[str, str], names_lower: set[str]) -> dict[str, str]:
    return {k: v for k, v in headers.items() if k.lower() not in names_lower}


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


def _infer_saved_extension(
    decoded_bytes: bytes,
    content_disposition: str,
    final_url: str,
    content_type: str,
    fallback_hint: str,
) -> str:
    """Infer safe file extension after download using magic bytes first, then CD/URL/MIME."""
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


def run_http_spec(
    spec: dict[str, Any],
    *,
    connection_factory: Callable[[str, str, int | None, float], Any] | None = None,
) -> dict[str, Any]:
    """Execute one HTTP request spec with RFC 6265 cookies and RFC 9110 redirects."""
    url = nfc(str(spec.get("url", "")))
    method = str(spec.get("method", "GET")).upper()
    allowed_hosts = spec.get("allowed_hosts")
    max_redirects = int(spec.get("max_redirects", 10))
    max_bytes = int(spec.get("max_bytes", 524_288))
    timeout_sec = max(0.5, float(spec.get("timeout_sec", 20.0)))
    connect_timeout_sec = min(5.0, float(spec.get("connect_timeout_sec", 5.0)), timeout_sec)
    follow_redirects = bool(spec.get("follow_redirects", True))
    session_id = str(spec.get("session_id", "default"))
    cookie_dir = str(spec.get("cookie_dir", _DEFAULT_COOKIE_DIR))

    parsed, err = validate_url(url, allowed_hosts)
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
    cookies = _load_cookies(cookie_path)
    cookies_dirty = False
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
            if matched_cookies:
                cookie_header = "; ".join(f"{c['name']}={c['value']}" for c in matched_cookies)
                req_headers["Cookie"] = cookie_header
                for c in matched_cookies:
                    if c["name"] not in cookies_sent:
                        cookies_sent.append(c["name"])
            if cur_body is not None:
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
                    recv = _update_cookies_from_headers(
                        cookies, set_cookies, cur_parsed["host"], cur_parsed["path"], time.time()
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
                    next_parsed, next_err = validate_url(next_url, allowed_hosts)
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
                    if (
                        next_parsed["netloc_key"] != cur_parsed["netloc_key"]
                        or (cur_parsed["scheme"] == "https" and next_parsed["scheme"] == "http")
                    ):
                        next_headers = _strip_headers(
                            next_headers, {"authorization", "proxy-authorization"}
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
                    if bool(spec.get("save_to_tmp", True)) and size_bytes > 0:
                        att_dir = str(spec.get("attachment_dir") or _DEFAULT_ATTACHMENT_DIR)
                        safe_sess = re.sub(r"[^A-Za-z0-9_.-]", "_", session_id or "default")[:64] or "default"
                        safe_ext = _infer_saved_extension(
                            decoded_bytes,
                            content_disposition,
                            cur_url,
                            content_type,
                            str(spec.get("save_ext_hint") or ""),
                        )
                        target_dir = os.path.join(att_dir, safe_sess)
                        os.makedirs(target_dir, exist_ok=True)
                        saved_path = os.path.join(target_dir, f"{sha256_hex[:16]}{safe_ext}")
                        tmp_att = f"{saved_path}.tmp.{os.getpid()}.{time.monotonic_ns()}"
                        try:
                            with open(tmp_att, "wb") as afh:
                                afh.write(decoded_bytes)
                                afh.flush()
                            os.replace(tmp_att, saved_path)
                        finally:
                            if os.path.exists(tmp_att):
                                try:
                                    os.unlink(tmp_att)
                                except OSError:
                                    pass
                    return {
                        "ok": True,
                        "url": url,
                        "final_url": cur_url,
                        "status": status,
                        "content_type": content_type,
                        "content_disposition": raw_headers.get("Content-Disposition") or "",
                        "headers": resp_headers,
                        "size_bytes": size_bytes,
                        "sha256": sha256_hex,
                        "saved_path": saved_path,
                        "body_b64": base64.b64encode(decoded_bytes).decode("ascii"),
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

                return {
                    "ok": True,
                    "url": url,
                    "final_url": cur_url,
                    "status": status,
                    "content_type": content_type,
                    "headers": resp_headers,
                    "body_text": body_text,
                    "body_truncated": truncated,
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
        if cookies_dirty:
            _save_cookies_atomic(cookie_path, cookies)

    return _error_payload("WEB_TOO_MANY_REDIRECTS", "Redirect limit reached.", False)


def _main() -> None:
    try:
        try:
            with os.fdopen(3, "r", encoding="utf-8") as fh:
                raw = fh.read()
        except OSError:
            raw = sys.stdin.read()
        spec = json.loads(raw)
        result = run_http_spec(spec)
    except Exception as exc:
        result = _error_payload("WEB_RUNNER_ERROR", f"Runner failure: {exc}", False)
    sys.stdout.write(json.dumps(result, ensure_ascii=False, allow_nan=False))


if __name__ == "__main__":
    _main()
