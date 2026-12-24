"""Owner D: Container-side HTTP client with session cookies, allowlist, and HTML distillation."""
from __future__ import annotations

import base64
from functools import lru_cache
import json
from pathlib import Path
from typing import Any
import urllib.parse

from ..contracts import ToolContext
from ._html import distill_html
from ._runner import nfc, validate_url

_ALLOWED_METHODS = frozenset({"GET", "POST", "PUT", "PATCH", "DELETE", "HEAD"})


@lru_cache(maxsize=1)
def _runner_source() -> str:
    return Path(__file__).with_name("_runner.py").read_text(encoding="utf-8")


def _safe_delimiter(base: str, content: str) -> str:
    delim = base
    while delim in content:
        delim += "_X"
    return delim


def _build_exec_command(spec: dict[str, Any]) -> str:
    """Build a POSIX sh command passing runner on stdin and UTF-8 JSON spec on fd 3."""
    script = _runner_source().rstrip("\n")
    payload = json.dumps(spec, ensure_ascii=False, allow_nan=False)
    script_eof = _safe_delimiter("__WEB_RUNNER_EOF__", script)
    payload_eof = _safe_delimiter("__WEB_PAYLOAD_EOF__", payload)
    return (
        f"python3 - <<'{script_eof}' 3<<'{payload_eof}'\n"
        f"{script}\n"
        f"{script_eof}\n"
        f"{payload}\n"
        f"{payload_eof}"
    )


def _error_dict(code: str, message: str, *, retryable: bool = False, **extra: Any) -> dict[str, Any]:
    result: dict[str, Any] = {
        "ok": False,
        "error": {"code": code, "message": message, "retryable": retryable},
    }
    result.update(extra)
    return result


def _encode_request_body(
    form: dict[str, Any] | list[tuple[str, str]] | None,
    json_body: Any,
    body: str | bytes | None,
    content_type: str | None,
) -> tuple[bytes | None, str | None]:
    if body is not None:
        raw = body if isinstance(body, bytes) else nfc(body).encode("utf-8")
        return raw, content_type or "text/plain; charset=utf-8"
    if json_body is not None:
        raw = nfc(
            json.dumps(json_body, ensure_ascii=False, allow_nan=False, separators=(",", ":"))
        ).encode("utf-8")
        return raw, content_type or "application/json; charset=utf-8"
    if form is not None:
        pairs: list[tuple[str, str]] = []
        if isinstance(form, dict):
            for k, v in form.items():
                nk = nfc(str(k))
                if isinstance(v, list):
                    for item in v:
                        pairs.append((nk, nfc(str(item))))
                elif v is not None:
                    pairs.append((nk, nfc(str(v))))
        else:
            for k, v in form:
                pairs.append((nfc(str(k)), nfc(str(v))))
        encoded = urllib.parse.urlencode(pairs, encoding="utf-8").encode("ascii")
        return encoded, content_type or "application/x-www-form-urlencoded; charset=utf-8"
    return None, content_type


async def request_page(
    ctx: ToolContext,
    url: str,
    method: str = "GET",
    form: dict | None = None,
    *,
    headers: dict[str, str] | None = None,
    json_body: Any = None,
    body: str | bytes | None = None,
    content_type: str | None = None,
    session_id: str = "default",
    allowed_hosts: list[str] | None = None,
    max_redirects: int = 10,
    max_bytes: int = 524_288,
    max_chars: int = 4000,
    detail: str = "compact",
    timeout_sec: float = 20.0,
    follow_redirects: bool = True,
    include_raw_forms: bool = False,
) -> dict[str, Any]:
    """Fetch a web page inside the task container with persistent session cookies and allowlist."""
    norm_url = nfc(url) if isinstance(url, str) else ""
    norm_method = (method or "GET").strip().upper()
    if norm_method not in _ALLOWED_METHODS:
        return _error_dict(
            "WEB_INVALID_METHOD",
            f"Unsupported HTTP method {norm_method!r}; use one of {sorted(_ALLOWED_METHODS)}.",
        )

    _, url_err = validate_url(norm_url, allowed_hosts)
    if url_err:
        return _error_dict("WEB_ALLOWLIST_BLOCKED", url_err, retryable=False)

    remaining = ctx.remaining_seconds()
    if remaining <= 0:
        return _error_dict(
            "WEB_BUDGET_EXCEEDED",
            "No remaining task time budget to execute HTTP request.",
            retryable=False,
        )
    effective_timeout = min(float(timeout_sec), max(1.0, remaining - 2.0))
    connect_timeout = min(5.0, effective_timeout)
    exec_timeout = min(remaining, effective_timeout + 2.0)

    body_bytes, resolved_ct = _encode_request_body(form, json_body, body, content_type)
    spec: dict[str, Any] = {
        "url": norm_url,
        "method": norm_method,
        "headers": {str(k): nfc(str(v)) for k, v in (headers or {}).items()},
        "body_b64": base64.b64encode(body_bytes).decode("ascii") if body_bytes is not None else None,
        "content_type": resolved_ct,
        "session_id": session_id or "default",
        "allowed_hosts": list(allowed_hosts) if allowed_hosts is not None else None,
        "max_redirects": max(0, min(int(max_redirects), 20)),
        "max_bytes": max(1024, min(int(max_bytes), 4 * 1024 * 1024)),
        "timeout_sec": effective_timeout,
        "connect_timeout_sec": connect_timeout,
        "follow_redirects": bool(follow_redirects),
    }

    command = _build_exec_command(spec)
    exec_res = await ctx.exec(command, timeout_sec=exec_timeout)
    if exec_res.exit_code != 0:
        stderr_preview = nfc((exec_res.stderr or "").strip())[:400]
        return _error_dict(
            "WEB_EXEC_FAILED",
            f"Container HTTP runner exited with code {exec_res.exit_code}: {stderr_preview or 'no stderr'}.",
            retryable=True,
        )

    try:
        raw = json.loads(exec_res.stdout)
    except ValueError as exc:
        return _error_dict(
            "WEB_RUNNER_PROTOCOL_ERROR",
            f"Container HTTP runner returned invalid JSON: {exc}",
            retryable=False,
        )
    if not isinstance(raw, dict):
        return _error_dict("WEB_RUNNER_PROTOCOL_ERROR", "Runner output must be a JSON object.")
    if not raw.get("ok"):
        return raw

    final_url = str(raw.get("final_url", norm_url))
    status = int(raw.get("status", 0))
    resp_ct = str(raw.get("content_type", "application/octet-stream"))
    ct_base = resp_ct.split(";", 1)[0].strip().lower()
    body_text = str(raw.get("body_text", ""))
    body_truncated = bool(raw.get("body_truncated", False))
    redirect_chain = list(raw.get("redirect_chain") or [])
    cookies_sent = list(raw.get("cookies_sent") or [])
    cookies_received = list(raw.get("cookies_received") or [])
    auth_suspected = bool(raw.get("auth_required_suspected", False))

    title = ""
    alerts: list[str] = []
    invalid_fields: list[str] = []
    tables: list[dict[str, Any]] = []
    links: list[dict[str, str]] = []
    pagination: list[dict[str, str]] = []
    forms: list[dict[str, Any]] = []
    parsed_forms: list[dict[str, Any]] = []
    text_truncated = False

    if ct_base in {"text/html", "application/xhtml+xml"} or (
        ct_base == "application/octet-stream" and "<html" in body_text[:512].lower()
    ):
        distilled = distill_html(body_text, final_url, max_chars=max_chars, detail=detail)
        title = distilled["title"]
        text_preview = distilled["text_preview"]
        text_truncated = distilled["text_truncated"]
        alerts = distilled["alerts"]
        invalid_fields = distilled["invalid_fields"]
        tables = distilled["tables"]
        links = distilled["links"]
        pagination = distilled["pagination"]
        forms = distilled["forms"]
        parsed_forms = distilled["_parsed_forms"]
        if redirect_chain and distilled["has_password_input"]:
            auth_suspected = True
    elif ct_base == "application/json" or ct_base.endswith("+json"):
        try:
            pretty = json.dumps(json.loads(body_text), ensure_ascii=False, separators=(",", ":"))
        except ValueError:
            pretty = body_text
        text_truncated = len(pretty) > max_chars
        text_preview = pretty[:max_chars]
    else:
        text_truncated = len(body_text) > max_chars
        text_preview = body_text[:max_chars]

    result: dict[str, Any] = {
        "ok": True,
        "url": norm_url,
        "final_url": final_url,
        "status": status,
        "content_type": resp_ct,
        "title": title,
        "text_preview": text_preview,
        "truncated": body_truncated or text_truncated,
        "alerts": alerts,
        "invalid_fields": invalid_fields,
        "tables": tables,
        "links": links,
        "pagination": pagination,
        "forms": forms,
        "redirect_chain": redirect_chain,
        "cookies_sent": cookies_sent,
        "cookies_received": cookies_received,
        "auth_required_suspected": auth_suspected,
    }
    if include_raw_forms:
        result["_parsed_forms"] = parsed_forms
    return result
