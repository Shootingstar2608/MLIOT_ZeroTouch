"""Owner D: Container-side HTTP client with session cookies, allowlist, pagination, and mail threads."""
from __future__ import annotations

import base64
from functools import lru_cache
import hashlib
import json
from pathlib import Path
import re
from typing import Any
import urllib.parse

from ..contracts import ToolContext
from ._html import distill_html
from ._mail import (
    extract_mail_thread_from_html,
    extract_mail_thread_from_json,
    summarize_normalized_thread,
)
from ._runner import (
    _SENSITIVE_CREDENTIAL_HEADERS,
    _same_origin,
    _strip_headers,
    nfc,
    validate_url,
)

_ALLOWED_METHODS = frozenset({"GET", "POST", "PUT", "PATCH", "DELETE", "HEAD"})
_LINK_ENTRY_RE = re.compile(r"<([^>]+)>([^<]*)")
_REL_PARAM_RE = re.compile(r';\s*rel\s*=\s*(?:"([^"]+)"|([^;\s,]+))', re.IGNORECASE)
_SUPPORTED_RELS = {"next": "next", "prev": "prev", "previous": "prev", "first": "first", "last": "last"}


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
    if spec.get("mode") == "sales_report":
        sales_source = Path(__file__).with_name("_sales_report.py").read_text(encoding="utf-8")
        script += "\n" + sales_source + "\n_main(lambda spec: run_sales_spec(spec, run_http_spec, validate_url))"
    else:
        script += "\n_main()"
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


def parse_link_header(header_value: str | None, base_url: str) -> dict[str, str]:
    """Parse RFC 8288 HTTP Link header into {next|prev|first|last: resolved_url}."""
    if not header_value:
        return {}
    links: dict[str, str] = {}
    for target_raw, params in _LINK_ENTRY_RE.findall(header_value):
        target = target_raw.strip()
        if not target:
            continue
        rel_match = _REL_PARAM_RE.search(params)
        if not rel_match:
            continue
        rel_val = (rel_match.group(1) or rel_match.group(2) or "").lower()
        for token in rel_val.split():
            norm_rel = _SUPPORTED_RELS.get(token)
            if norm_rel and norm_rel not in links:
                links[norm_rel] = urllib.parse.urljoin(base_url, target)
    return links


def _merge_pagination_links(
    link_header_map: dict[str, str],
    html_pagination: list[dict[str, str]],
) -> dict[str, str]:
    merged: dict[str, str] = {}
    for key in ("next", "prev", "first", "last"):
        if key in link_header_map:
            merged[key] = link_header_map[key]
    for item in html_pagination:
        kind = str(item.get("kind", "")).lower()
        href = str(item.get("href", "")).strip()
        if kind in {"next", "prev", "first", "last"} and href and kind not in merged:
            merged[kind] = href
    return merged


def _canonical_url(url: str) -> str:
    parsed, err = validate_url(url)
    if not err and parsed is not None:
        return str(parsed["canonical"])
    return nfc(url.strip())


def _content_fingerprint(page: dict[str, Any]) -> str:
    payload = json.dumps(
        {
            "text": page.get("text_preview", ""),
            "tables": page.get("tables", []),
            "mail": page.get("mail_thread"),
        },
        ensure_ascii=False,
        sort_keys=True,
    ).encode("utf-8")
    return hashlib.sha256(payload).hexdigest()


async def _exec_runner(
    ctx: ToolContext,
    spec: dict[str, Any],
    *,
    requested_timeout: float,
) -> dict[str, Any]:
    remaining = ctx.remaining_seconds()
    if remaining <= 0:
        return _error_dict(
            "WEB_BUDGET_EXCEEDED",
            "No remaining task time budget to execute HTTP request.",
            retryable=False,
        )
    effective_timeout = min(float(requested_timeout), max(1.0, remaining - 2.0))
    connect_timeout = min(5.0, effective_timeout)
    exec_timeout = min(remaining, effective_timeout + 2.0)

    run_spec = dict(spec)
    run_spec["timeout_sec"] = effective_timeout
    run_spec["connect_timeout_sec"] = connect_timeout

    command = _build_exec_command(run_spec)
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
    return raw


async def _request_single_page(
    ctx: ToolContext,
    norm_url: str,
    norm_method: str,
    *,
    form: dict | None,
    headers: dict[str, str] | None,
    json_body: Any,
    body: str | bytes | None,
    content_type: str | None,
    session_id: str,
    allowed_hosts: list[str] | None,
    max_redirects: int,
    max_bytes: int,
    max_chars: int,
    detail: str,
    timeout_sec: float,
    follow_redirects: bool,
    include_raw_forms: bool,
    save_large_html: bool = False,
) -> dict[str, Any]:
    _, url_err = validate_url(norm_url, allowed_hosts)
    if url_err:
        return _error_dict("WEB_ALLOWLIST_BLOCKED", url_err, retryable=False)

    body_bytes, resolved_ct = _encode_request_body(form, json_body, body, content_type)
    spec: dict[str, Any] = {
        "mode": "text",
        "url": norm_url,
        "method": norm_method,
        "headers": {str(k): nfc(str(v)) for k, v in (headers or {}).items()},
        "body_b64": base64.b64encode(body_bytes).decode("ascii") if body_bytes is not None else None,
        "content_type": resolved_ct,
        "session_id": session_id or "default",
        "allowed_hosts": list(allowed_hosts) if allowed_hosts is not None else None,
        "max_redirects": max(0, min(int(max_redirects), 20)),
        "max_bytes": max(1024, min(int(max_bytes), 4 * 1024 * 1024)),
        "follow_redirects": bool(follow_redirects),
        "save_large_html": save_large_html,
    }

    raw = await _exec_runner(ctx, spec, requested_timeout=timeout_sec)
    if not raw.get("ok"):
        return raw

    final_url = str(raw.get("final_url", norm_url))
    status = int(raw.get("status", 0))
    resp_ct = str(raw.get("content_type", "application/octet-stream"))
    ct_base = resp_ct.split(";", 1)[0].strip().lower()
    resp_headers = raw.get("headers") if isinstance(raw.get("headers"), dict) else {}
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
    mail_thread: dict[str, Any] | None = None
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
        mail_thread = extract_mail_thread_from_html(body_text)
        if redirect_chain and distilled["has_password_input"]:
            auth_suspected = True
    elif ct_base == "application/json" or ct_base.endswith("+json"):
        try:
            parsed_json = json.loads(body_text)
            mail_thread = extract_mail_thread_from_json(parsed_json)
            pretty = json.dumps(parsed_json, ensure_ascii=False, separators=(",", ":"))
        except ValueError:
            pretty = body_text
        text_truncated = len(pretty) > max_chars
        text_preview = pretty[:max_chars]
    else:
        text_truncated = len(body_text) > max_chars
        text_preview = body_text[:max_chars]

    link_header_map = parse_link_header(resp_headers.get("link"), final_url)
    pagination_links = _merge_pagination_links(link_header_map, pagination)
    next_url = pagination_links.get("next")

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
        "pagination_links": pagination_links,
        "next_url": next_url,
        "has_more": bool(next_url),
        "pages_fetched": 1,
        "forms": forms,
        "redirect_chain": redirect_chain,
        "cookies_sent": cookies_sent,
        "cookies_received": cookies_received,
        "auth_required_suspected": auth_suspected,
    }
    if mail_thread is not None:
        result["mail_thread"] = mail_thread
    if raw.get("saved_path"):
        result["saved_path"] = raw["saved_path"]
    if include_raw_forms:
        result["_parsed_forms"] = parsed_forms
    return result


_PAGINATION_MAX_CHARS_CEILING = 32_000
_PAGINATION_MAX_ROWS_CEILING = 200


def _water_fill_allocations(lengths: list[int], budget: int) -> list[int]:
    """Allocate `budget` characters across pages via water-filling so short pages keep 100%."""
    n = len(lengths)
    alloc = [0] * n
    remaining_indices = list(range(n))
    remaining_budget = max(0, budget)
    while remaining_indices and remaining_budget > 0:
        share = remaining_budget // len(remaining_indices)
        short = [i for i in remaining_indices if lengths[i] <= share]
        if not short:
            rem = remaining_budget % len(remaining_indices)
            for pos, i in enumerate(remaining_indices):
                alloc[i] = min(lengths[i], share + (1 if pos < rem else 0))
            remaining_budget = 0
            break
        short_set = set(short)
        for i in short:
            alloc[i] = lengths[i]
            remaining_budget -= lengths[i]
        remaining_indices = [i for i in remaining_indices if i not in short_set]
    return alloc


def _merge_paginated_text(
    pages: list[dict[str, Any]],
    *,
    effective_max_chars: int,
) -> tuple[str, bool]:
    """Merge page text previews using water-filling when exceeding effective_max_chars."""
    if len(pages) == 1:
        raw_text = str(pages[0].get("text_preview") or "")
        was_cut = len(raw_text) > effective_max_chars or bool(pages[0].get("truncated"))
        return raw_text[:effective_max_chars], was_cut

    active = [(i, str(p.get("text_preview") or "")) for i, p in enumerate(pages) if p.get("text_preview")]
    if not active:
        return "", any(bool(p.get("truncated")) for p in pages)

    full_parts = [f"[Page {idx + 1}] {txt}" for idx, txt in active]
    full_joined = "\n\n".join(full_parts)
    source_truncated = any(bool(p.get("truncated")) for p in pages)
    if len(full_joined) <= effective_max_chars:
        return full_joined, source_truncated

    prefixes = [f"[Page {idx + 1}] " for idx, _ in active]
    framing_len = sum(len(pfx) for pfx in prefixes) + 2 * max(0, len(active) - 1)
    content_budget = max(0, effective_max_chars - framing_len)
    lengths = [len(txt) for _, txt in active]
    allocations = _water_fill_allocations(lengths, content_budget)

    out_parts: list[str] = []
    any_cut = source_truncated
    for (idx, txt), pfx, limit in zip(active, prefixes, allocations):
        if limit < len(txt):
            any_cut = True
        out_parts.append(f"{pfx}{txt[:limit]}")
    joined = "\n\n".join(out_parts)
    if len(joined) > effective_max_chars:
        joined = joined[:effective_max_chars]
        any_cut = True
    return joined, any_cut


def _merge_paginated_tables(
    pages: list[dict[str, Any]],
    *,
    detail: str,
) -> tuple[list[dict[str, Any]], int, int, bool]:
    """Merge tables across fetched pages with effective_max_rows scaled by pages_fetched."""
    max_tables = 10 if detail == "full" else 5
    base_max_rows = 40 if detail == "full" else 15
    effective_max_rows = min(base_max_rows * len(pages), _PAGINATION_MAX_ROWS_CEILING)

    merged_tables: list[dict[str, Any]] = []
    total_rows_fetched = 0
    any_truncated = False

    for p in pages:
        for tbl in p.get("tables") or []:
            src_rows = list(tbl.get("rows") or [])
            total_rows_fetched += len(src_rows)
            if tbl.get("truncated"):
                any_truncated = True
            if merged_tables and merged_tables[-1]["headers"] == tbl["headers"]:
                combined_rows = merged_tables[-1]["rows"] + src_rows
                if len(combined_rows) > effective_max_rows:
                    merged_tables[-1]["rows"] = combined_rows[:effective_max_rows]
                    merged_tables[-1]["truncated"] = True
                    any_truncated = True
                else:
                    merged_tables[-1]["rows"] = combined_rows
                    if tbl.get("truncated"):
                        merged_tables[-1]["truncated"] = True
            elif len(merged_tables) < max_tables:
                kept = src_rows[:effective_max_rows]
                tbl_trunc = bool(tbl.get("truncated")) or len(src_rows) > effective_max_rows
                if tbl_trunc:
                    any_truncated = True
                merged_tables.append({
                    "headers": list(tbl["headers"]),
                    "rows": kept,
                    "truncated": tbl_trunc,
                })
            else:
                any_truncated = True

    returned_rows = sum(len(t["rows"]) for t in merged_tables)
    tables_truncated = any_truncated or (returned_rows < total_rows_fetched)
    return merged_tables, total_rows_fetched, returned_rows, tables_truncated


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
    follow_pagination: bool = False,
    max_pages: int = 3,
    include_raw_forms: bool = False,
    save_large_html: bool = False,
) -> dict[str, Any]:
    """Fetch a web page inside the task container with persistent cookies, allowlist, and optional pagination."""
    norm_url = nfc(url) if isinstance(url, str) else ""
    norm_method = (method or "GET").strip().upper()
    if norm_method not in _ALLOWED_METHODS:
        return _error_dict(
            "WEB_INVALID_METHOD",
            f"Unsupported HTTP method {norm_method!r}; use one of {sorted(_ALLOWED_METHODS)}.",
        )

    paginating = bool(follow_pagination) and norm_method == "GET"
    page_fetch_max_chars = _PAGINATION_MAX_CHARS_CEILING if paginating else max_chars

    first = await _request_single_page(
        ctx,
        norm_url,
        norm_method,
        form=form,
        headers=headers,
        json_body=json_body,
        body=body,
        content_type=content_type,
        session_id=session_id,
        allowed_hosts=allowed_hosts,
        max_redirects=max_redirects,
        max_bytes=max_bytes,
        max_chars=page_fetch_max_chars,
        detail=detail,
        timeout_sec=timeout_sec,
        follow_redirects=follow_redirects,
        include_raw_forms=include_raw_forms,
        save_large_html=save_large_html and not paginating,
    )
    if not first.get("ok") or not paginating:
        return first

    capped_max_pages = max(1, min(int(max_pages), 10))
    initial_parsed, _ = validate_url(first["url"])
    page_headers = dict(headers) if headers is not None else None
    first_final_parsed, _ = validate_url(first["final_url"])
    if (
        page_headers
        and initial_parsed is not None
        and first_final_parsed is not None
        and not _same_origin(initial_parsed, first_final_parsed)
    ):
        page_headers = _strip_headers(page_headers, _SENSITIVE_CREDENTIAL_HEADERS)

    visited_urls: set[str] = {_canonical_url(first["url"]), _canonical_url(first["final_url"])}
    seen_fingerprints: set[str] = {_content_fingerprint(first)}
    pages: list[dict[str, Any]] = [first]
    stopped_reason: str | None = None

    while len(pages) < capped_max_pages:
        candidate_next = pages[-1].get("next_url")
        if not candidate_next:
            break
        canon_next = _canonical_url(candidate_next)
        if canon_next in visited_urls:
            stopped_reason = "cycle_detected"
            break
        next_parsed, next_err = validate_url(candidate_next, allowed_hosts)
        if next_err or next_parsed is None:
            stopped_reason = "allowlist_blocked"
            break

        if (
            page_headers
            and initial_parsed is not None
            and not _same_origin(initial_parsed, next_parsed)
        ):
            page_headers = _strip_headers(page_headers, _SENSITIVE_CREDENTIAL_HEADERS)

        nxt = await _request_single_page(
            ctx,
            candidate_next,
            "GET",
            form=None,
            headers=page_headers,
            json_body=None,
            body=None,
            content_type=None,
            session_id=session_id,
            allowed_hosts=allowed_hosts,
            max_redirects=max_redirects,
            max_bytes=max_bytes,
            max_chars=page_fetch_max_chars,
            detail=detail,
            timeout_sec=timeout_sec,
            follow_redirects=follow_redirects,
            include_raw_forms=False,
        )
        if not nxt.get("ok"):
            stopped_reason = str((nxt.get("error") or {}).get("code") or "fetch_error")
            break
        nxt_final_parsed, _ = validate_url(nxt["final_url"])
        if (
            page_headers
            and initial_parsed is not None
            and nxt_final_parsed is not None
            and not _same_origin(initial_parsed, nxt_final_parsed)
        ):
            page_headers = _strip_headers(page_headers, _SENSITIVE_CREDENTIAL_HEADERS)
        canon_final = _canonical_url(nxt["final_url"])
        if canon_final in visited_urls:
            stopped_reason = "unchanged_final_url"
            break
        fp = _content_fingerprint(nxt)
        if fp in seen_fingerprints:
            stopped_reason = "no_new_content"
            break

        visited_urls.add(canon_next)
        visited_urls.add(canon_final)
        seen_fingerprints.add(fp)
        pages.append(nxt)
        if nxt.get("auth_required_suspected"):
            stopped_reason = "auth_required"
            break

    # Step 3: Accuracy-first aggregation with water-filling text budget and scaled table rows
    pages_fetched = len(pages)
    effective_max_chars = min(max(max_chars, max_chars * pages_fetched), _PAGINATION_MAX_CHARS_CEILING)
    combined_text, text_truncated = _merge_paginated_text(
        pages, effective_max_chars=effective_max_chars
    )

    merged_alerts: list[str] = []
    for p in pages:
        for a in p.get("alerts") or []:
            if a not in merged_alerts:
                merged_alerts.append(a)

    merged_tables, total_rows_fetched, returned_rows, tables_truncated = _merge_paginated_tables(
        pages, detail=detail
    )

    merged_links: list[dict[str, str]] = []
    seen_link_keys: set[tuple[str, str]] = set()
    max_links = 60 if detail == "full" else 25
    for p in pages:
        for lnk in p.get("links") or []:
            key = (lnk["href"], lnk["text"])
            if key not in seen_link_keys:
                seen_link_keys.add(key)
                merged_links.append(lnk)
                if len(merged_links) >= max_links:
                    break
        if len(merged_links) >= max_links:
            break

    merged_mail_msgs: list[dict[str, Any]] = []
    seen_msg_ids: set[str] = set()
    seen_fallback_keys: set[tuple[str, str, str, str]] = set()
    for p in pages:
        mt = p.get("mail_thread")
        if isinstance(mt, dict):
            for msg in mt.get("messages") or []:
                mid = str(msg.get("message_id") or "").strip()
                if mid:
                    if mid in seen_msg_ids:
                        continue
                    seen_msg_ids.add(mid)
                else:
                    fb_key = (
                        nfc(str(msg.get("sender") or "").strip()).casefold(),
                        nfc(str(msg.get("date") or "").strip()),
                        nfc(re.sub(r"\s+", " ", str(msg.get("subject") or "")).strip()).casefold(),
                        nfc(re.sub(r"\s+", " ", str(msg.get("body_preview") or "")).strip()),
                    )
                    if fb_key in seen_fallback_keys:
                        continue
                    seen_fallback_keys.add(fb_key)
                merged_mail_msgs.append(msg)

    last = pages[-1]
    remaining_next: str | None = None
    if stopped_reason is not None:
        stop_reason = stopped_reason
    else:
        last_next = last.get("next_url")
        if not last_next:
            stop_reason = "no_next_link"
        elif _canonical_url(last_next) in visited_urls:
            stop_reason = "cycle_detected"
        elif validate_url(last_next, allowed_hosts)[1] is not None:
            stop_reason = "allowlist_blocked"
        else:
            stop_reason = "max_pages_reached"
            remaining_next = last_next

    agg = dict(first)
    agg.update({
        "final_url": last["final_url"],
        "status": last["status"],
        "text_preview": combined_text,
        "text_truncated": text_truncated,
        "tables_truncated": tables_truncated,
        "total_rows_fetched": total_rows_fetched,
        "returned_rows": returned_rows,
        "truncated": text_truncated or tables_truncated,
        "alerts": merged_alerts[:15],
        "tables": merged_tables,
        "links": merged_links,
        "pagination": last["pagination"],
        "pagination_links": last["pagination_links"],
        "next_url": remaining_next,
        "has_more": bool(remaining_next),
        "pages_fetched": pages_fetched,
        "stop_reason": stop_reason,
        "cookies_sent": list(dict.fromkeys(c for p in pages for c in (p.get("cookies_sent") or []))),
        "cookies_received": list(dict.fromkeys(c for p in pages for c in (p.get("cookies_received") or []))),
        "auth_required_suspected": any(p.get("auth_required_suspected") for p in pages),
    })
    if stopped_reason:
        agg["pagination_stopped_reason"] = stopped_reason
    if merged_mail_msgs:
        agg["mail_thread"] = summarize_normalized_thread(merged_mail_msgs)
    return agg
