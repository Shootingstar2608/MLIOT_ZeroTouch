"""Owner D: Discover/submit real HTML forms per WHATWG standard and report observed state."""
from __future__ import annotations

import base64
import re
from typing import Any
import urllib.parse

from ..contracts import ToolContext
from ._mail import format_message_id, parse_message_id_list
from ._runner import nfc
from .http_client import request_page

_ERROR_ALERT_RE = re.compile(
    r"(?<!\w)(?:"
    r"errors?|invalid|failed|failure|required|forbidden|denied|already\s+exists|not\s+found|exceeded|unauthorized|rejected"
    r"|lỗi|không\s+hợp\s+lệ|bắt\s+buộc|thất\s+bại|sai\s+định\s+dạng|không\s+đúng\s+định\s+dạng"
    r"|đã\s+tồn\s+tại|trùng\s+lặp|không\s+tìm\s+thấy|vượt\s+quá|thiếu\s+thông\s+tin"
    r"|không\s+được\s+phép|không\s+có\s+quyền|từ\s+chối"
    r")(?!\w)",
    re.IGNORECASE,
)
_BENIGN_ERROR_PREFIX_RE = re.compile(
    r"(?:^|[ \t,;:.!?()\[\]\"'“”‘’\-—/])"
    r"(?:(?:không|chưa)(?:[ \t]+(?:có|phát[ \t]+hiện|gặp|xảy[ \t]+ra|bị|thấy))?|0|zero|no|without)"
    r"[ \t]+$",
    re.IGNORECASE,
)
_BENIGN_ERROR_SUFFIX_RE = re.compile(r"^[ \t-]*free(?!\w)", re.IGNORECASE)


def _alert_indicates_error(alert_text: str) -> bool:
    """Return True if an NFC-normalized alert message signals a genuine validation/server error."""
    text = nfc(alert_text or "")
    for m in _ERROR_ALERT_RE.finditer(text):
        token = m.group(0).lower()
        if token in {"error", "errors", "lỗi"}:
            line_start = text.rfind("\n", 0, m.start()) + 1
            prefix = text[line_start : m.start()]
            suffix = text[m.end() :]
            if _BENIGN_ERROR_PREFIX_RE.search(prefix) or _BENIGN_ERROR_SUFFIX_RE.search(suffix):
                continue
        return True
    return False


def _error_dict(code: str, message: str, *, retryable: bool = False, **extra: Any) -> dict[str, Any]:
    out: dict[str, Any] = {
        "ok": False,
        "error": {"code": code, "message": message, "retryable": retryable},
    }
    out.update(extra)
    return out


def _matching_forms(
    forms: list[dict[str, Any]],
    fields: dict[str, Any],
    *,
    form_index: int | None,
    form_id: str | None,
    action_contains: str | None,
) -> list[dict[str, Any]]:
    if any(selector is not None for selector in (form_index, form_id, action_contains)):
        if form_index is not None:
            forms = [forms[form_index]] if 0 <= form_index < len(forms) else []
        if form_id is not None:
            target = nfc(form_id)
            forms = [form for form in forms if target in (form["id"], form["name"])]
        if action_contains is not None:
            needle = nfc(action_contains)
            forms = [form for form in forms if needle in form["action"]]
        return forms

    if len(forms) <= 1 or not fields:
        return forms

    wanted = {nfc(str(k)) for k in fields}
    scores = [
        len(wanted.intersection(field["name"] for field in form["fields"] if not field.get("disabled")))
        for form in forms
    ]
    best_score = max(scores)
    return [form for form, score in zip(forms, scores) if score == best_score]


def _submitter_signature(sub: dict[str, Any], form: dict[str, Any]) -> tuple[str, str, str, str, str]:
    name = sub.get("name", "")
    value = sub.get("value", "") if name else ""
    action = sub.get("formaction") or form["action"]
    method = (sub.get("formmethod") or form["method"]).upper()
    enctype = (sub.get("formenctype") or form["enctype"]).lower()
    return (name, value, action, method, enctype)


def _describe_submitters(submitters: list[dict[str, Any]]) -> list[dict[str, str]]:
    out: list[dict[str, str]] = []
    for s in submitters:
        item: dict[str, str] = {}
        for k in ("name", "value", "text", "formaction", "formmethod"):
            if s.get(k):
                item[k] = str(s[k])
        out.append(item)
    return out


def _select_submitter(
    form: dict[str, Any],
    submitter: str | None,
) -> tuple[dict[str, Any] | None, str | None, str | None, list[dict[str, str]]]:
    enabled = [s for s in form.get("submitters", []) if not s.get("disabled")]
    if submitter is None:
        if not enabled:
            return None, None, None, []
        if len({_submitter_signature(s, form) for s in enabled}) > 1:
            described = _describe_submitters(enabled)
            labels = ", ".join(
                s.get("text") or s.get("value") or s.get("name") or s.get("formaction") or "submit"
                for s in described
            )
            return (
                None,
                "WEB_AMBIGUOUS_SUBMITTER",
                f"Form has multiple distinct submit buttons ({labels}); specify 'submitter' explicitly to avoid triggering the wrong action.",
                described,
            )
        return enabled[0], None, None, []

    needle = nfc(submitter)
    exact = [s for s in enabled if needle in {s.get("name", ""), s.get("value", ""), s.get("text", "")}]
    matches = exact
    if not matches:
        needle_low = needle.lower()
        matches = [
            s for s in enabled
            if needle_low in {
                s.get("name", "").lower(),
                s.get("value", "").lower(),
                s.get("text", "").lower(),
            }
        ]
    if not matches:
        return (
            None,
            "WEB_SUBMITTER_NOT_FOUND",
            f"Enabled submitter matching {submitter!r} was not found in the form.",
            _describe_submitters(enabled),
        )
    if len({_submitter_signature(s, form) for s in matches}) > 1:
        described = _describe_submitters(matches)
        labels = ", ".join(
            s.get("value") or s.get("text") or s.get("formaction") or s.get("name") or "submit"
            for s in described
        )
        return (
            None,
            "WEB_AMBIGUOUS_SUBMITTER",
            f"Submitter {submitter!r} matches multiple distinct buttons ({labels}); specify a unique value or label.",
            described,
        )
    return matches[0], None, None, []


def _escape_multipart_param(value: str) -> str:
    """Escape CR, LF, and double-quote per WHATWG multipart/form-data rules."""
    norm = nfc(value)
    return norm.replace("\r", "%0D").replace("\n", "%0A").replace('"', "%22")


def _encode_multipart(entries: list[tuple[str, Any]]) -> tuple[bytes, str]:
    boundary = "----TeamAgentWebFormBoundary7MA4YWxkTrZu0gW"
    prepared: list[tuple[str, bytes | None, str | None, str | None, bytes]] = []
    for name, val in entries:
        esc_name = _escape_multipart_param(name)
        if isinstance(val, dict) and "filename" in val:
            esc_file = _escape_multipart_param(str(val["filename"]))
            ct = str(val.get("content_type") or "application/octet-stream")
            if "content_b64" in val and val["content_b64"] is not None:
                raw_bytes = base64.b64decode(val["content_b64"])
            else:
                content = val.get("content", "")
                raw_bytes = content if isinstance(content, bytes) else nfc(str(content)).encode("utf-8")
            prepared.append((esc_name, raw_bytes, esc_file, ct, raw_bytes))
        else:
            raw_val = nfc(str(val)).encode("utf-8")
            prepared.append((esc_name, None, None, None, raw_val))

    while any(boundary.encode("ascii") in item[4] for item in prepared):
        boundary += "9X"

    parts: list[bytes] = []
    for esc_name, _, esc_file, ct, raw_bytes in prepared:
        if esc_file is not None:
            header = (
                f"--{boundary}\r\n"
                f'Content-Disposition: form-data; name="{esc_name}"; filename="{esc_file}"\r\n'
                f"Content-Type: {ct}\r\n\r\n"
            ).encode("utf-8")
        else:
            header = (
                f"--{boundary}\r\n"
                f'Content-Disposition: form-data; name="{esc_name}"\r\n\r\n'
            ).encode("utf-8")
        parts.append(header + raw_bytes + b"\r\n")
    parts.append(f"--{boundary}--\r\n".encode("utf-8"))
    return b"".join(parts), f"multipart/form-data; boundary={boundary}"


def _build_form_entries(
    form: dict[str, Any],
    overrides: dict[str, Any],
    chosen_submitter: dict[str, Any] | None,
) -> tuple[list[tuple[str, Any]], list[str], list[str], list[str]]:
    """Build WHATWG-compliant form entries, missing required names, skipped disabled, and unknown fields."""
    norm_overrides = {nfc(str(k)): v for k, v in (overrides or {}).items()}
    enabled_fields = [f for f in form.get("fields", []) if not f.get("disabled") and f.get("name")]
    enabled_names = {f["name"] for f in enabled_fields}
    disabled_only_names = {
        f["name"] for f in form.get("fields", []) if f.get("disabled") and f.get("name")
    } - enabled_names

    types_by_name: dict[str, set[str]] = {}
    for fld in enabled_fields:
        types_by_name.setdefault(fld["name"], set()).add(fld.get("type", "text"))
    hidden_checkbox_names = {
        name for name, ftypes in types_by_name.items()
        if "hidden" in ftypes and "checkbox" in ftypes
    }

    entries: list[tuple[str, Any]] = []
    handled_override_names: set[str] = set()
    emitted_radio_groups: set[str] = set()
    emitted_checkbox_groups: set[str] = set()

    for fld in enabled_fields:
        name = fld["name"]
        ftype = fld.get("type", "text")

        if name in norm_overrides:
            ov = norm_overrides[name]
            if ftype == "hidden" and name in hidden_checkbox_names:
                handled_override_names.add(name)
                if ov is False or ov is None:
                    entries.append((name, nfc(str(fld.get("value", "")))))
                elif ov is True and name not in emitted_checkbox_groups:
                    entries.append((name, nfc(str(fld.get("value", "")))))
                continue
            if ftype == "radio":
                if name in emitted_radio_groups:
                    continue
                emitted_radio_groups.add(name)
                handled_override_names.add(name)
                if ov is not None and ov is not False:
                    entries.append((name, nfc(str(ov))))
                continue
            if ftype == "checkbox":
                if name in emitted_checkbox_groups:
                    continue
                emitted_checkbox_groups.add(name)
                handled_override_names.add(name)
                if ov is True:
                    entries.append((name, nfc(str(fld.get("value") or "on"))))
                elif ov is False or ov is None:
                    pass
                elif isinstance(ov, list):
                    for item in ov:
                        entries.append((name, nfc(str(item))))
                else:
                    entries.append((name, nfc(str(ov))))
                continue
            if ftype == "select":
                handled_override_names.add(name)
                if isinstance(ov, list):
                    for item in ov:
                        entries.append((name, nfc(str(item))))
                elif ov is not None:
                    entries.append((name, nfc(str(ov))))
                continue
            handled_override_names.add(name)
            if isinstance(ov, dict) and "filename" in ov:
                entries.append((name, ov))
            elif isinstance(ov, list):
                for item in ov:
                    entries.append((name, nfc(str(item))))
            elif ov is not None:
                entries.append((name, nfc(str(ov))))
            continue

        # No caller override: construct WHATWG default value
        if ftype in {"checkbox", "radio"}:
            if fld.get("checked"):
                entries.append((name, nfc(str(fld.get("value") or "on"))))
        elif ftype == "select":
            options = [o for o in fld.get("options", []) if not o.get("disabled")]
            selected = [o for o in options if o.get("selected")]
            if fld.get("multiple"):
                for o in selected:
                    entries.append((name, nfc(str(o["value"]))))
            elif selected:
                entries.append((name, nfc(str(selected[-1]["value"]))))
            elif options:
                entries.append((name, nfc(str(options[0]["value"]))))
        else:
            entries.append((name, nfc(str(fld.get("value", "")))))

    skipped_disabled: list[str] = []
    unknown_fields: list[str] = []
    for name, ov in norm_overrides.items():
        if name in handled_override_names:
            continue
        if name in disabled_only_names:
            skipped_disabled.append(name)
            continue
        unknown_fields.append(name)
        if isinstance(ov, dict) and "filename" in ov:
            entries.append((name, ov))
        elif isinstance(ov, list):
            for item in ov:
                entries.append((name, nfc(str(item))))
        elif ov is not None and ov is not False:
            entries.append((name, nfc(str(ov))))

    if chosen_submitter and chosen_submitter.get("name"):
        entries.append((nfc(chosen_submitter["name"]), nfc(str(chosen_submitter.get("value", "")))))

    non_empty_by_name: set[str] = set()
    for name, val in entries:
        if isinstance(val, dict):
            if val.get("filename"):
                non_empty_by_name.add(name)
        elif str(val) != "":
            non_empty_by_name.add(name)

    missing_required: list[str] = []
    for fld in enabled_fields:
        if fld.get("required") and fld.get("type") != "hidden":
            name = fld["name"]
            if name not in non_empty_by_name and name not in missing_required:
                missing_required.append(name)

    return entries, missing_required, skipped_disabled, unknown_fields


def _classify_observed_outcome(resp: dict[str, Any]) -> str:
    if resp.get("auth_required_suspected"):
        return "auth_required"
    status = int(resp.get("status", 0))
    if status >= 400:
        return "http_error"
    alerts = resp.get("alerts") or []
    if resp.get("invalid_fields") or any(_alert_indicates_error(a) for a in alerts):
        return "validation_errors_detected"
    if resp.get("redirect_chain") and 200 <= status < 300:
        return "redirected_response"
    return "response_received_unverified"


def _canonical_reply_field_kind(name: str) -> str | None:
    norm = re.sub(r"[\s_-]+", "", (name or "").strip().lower())
    if norm == "inreplyto":
        return "in_reply_to"
    if norm == "references":
        return "references"
    return None


def _prepare_reply_fields(
    form: dict[str, Any],
    fields: dict[str, Any],
    explicit_in_reply_to: str | None,
) -> tuple[dict[str, Any], dict[str, str], dict[str, Any] | None]:
    """Preserve valid hidden/visible in_reply_to & references and validate explicit in_reply_to."""
    merged = dict(fields or {})
    real_fields: dict[str, dict[str, Any]] = {}
    for fld in form.get("fields", []):
        if fld.get("disabled") or not fld.get("name"):
            continue
        kind = _canonical_reply_field_kind(fld["name"])
        if kind and kind not in real_fields:
            real_fields[kind] = fld

    # Map canonical caller alias keys (e.g. 'in_reply_to', 'references') onto the form's real field names.
    for kind, fld in real_fields.items():
        fname = fld["name"]
        alias_keys = [
            k for k in list(merged)
            if _canonical_reply_field_kind(str(k)) == kind and k != fname
        ]
        if not alias_keys:
            continue
        exact_present = fname in merged and merged[fname] is not None and (
            not isinstance(merged[fname], str) or bool(merged[fname].strip())
        )
        for ak in alias_keys:
            alias_val = merged.pop(ak)
            if not exact_present and alias_val is not None and (
                not isinstance(alias_val, str) or bool(alias_val.strip())
            ):
                merged[fname] = alias_val
                exact_present = True

    if explicit_in_reply_to is not None:
        raw_irt = nfc(str(explicit_in_reply_to).strip())
        if not raw_irt or "\r" in raw_irt or "\n" in raw_irt:
            return (
                merged,
                {},
                _error_dict(
                    "WEB_INVALID_IN_REPLY_TO",
                    "Parameter 'in_reply_to' must be a non-empty single-line RFC 5322 Message-ID.",
                    retryable=False,
                ),
            )
        if "in_reply_to" not in real_fields:
            return (
                merged,
                {},
                _error_dict(
                    "WEB_REPLY_FIELD_NOT_FOUND",
                    "Form does not expose an enabled 'in_reply_to' field; inspect form hints before replying.",
                    retryable=False,
                ),
            )
        formatted_irt = format_message_id(raw_irt)
        irt_name = real_fields["in_reply_to"]["name"]
        for existing_key in list(merged):
            if _canonical_reply_field_kind(str(existing_key)) == "in_reply_to" and existing_key != irt_name:
                del merged[existing_key]
        merged[irt_name] = formatted_irt

    # Prevent accidental empty overwrite of valid form in_reply_to / references values.
    resolved_reply: dict[str, str] = {}
    for kind in ("in_reply_to", "references"):
        fld = real_fields.get(kind)
        if fld is None:
            continue
        fname = fld["name"]
        form_default = nfc(str(fld.get("value") or "").strip())
        caller_val = merged.get(fname)
        if caller_val is None or (isinstance(caller_val, str) and not caller_val.strip()):
            if form_default:
                merged[fname] = form_default
                resolved_reply[kind] = form_default
        else:
            val_str = nfc(str(caller_val).strip())
            if kind == "in_reply_to":
                val_str = format_message_id(val_str)
                merged[fname] = val_str
            resolved_reply[kind] = val_str

    # Keep references consistent with in_reply_to per RFC 5322 when form has a references field.
    if "references" in real_fields and resolved_reply.get("in_reply_to"):
        ref_fname = real_fields["references"]["name"]
        ref_tokens = parse_message_id_list(resolved_reply.get("references") or real_fields["references"].get("value"))
        irt_tok = format_message_id(resolved_reply["in_reply_to"])
        if irt_tok and irt_tok not in ref_tokens:
            ref_tokens.append(irt_tok)
        if ref_tokens:
            ref_joined = " ".join(ref_tokens)
            merged[ref_fname] = ref_joined
            resolved_reply["references"] = ref_joined

    return merged, resolved_reply, None


async def submit_form(
    ctx: ToolContext,
    url: str,
    fields: dict,
    *,
    form_index: int | None = None,
    form_id: str | None = None,
    action_contains: str | None = None,
    submitter: str | None = None,
    in_reply_to: str | None = None,
    session_id: str = "default",
    allowed_hosts: list[str] | None = None,
    max_chars: int = 4000,
    timeout_sec: float = 20.0,
    headers: dict[str, str] | None = None,
    _observed_page: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Discover the real HTML form on `url`, merge `fields`, submit, and return observed state."""
    source_page = _observed_page if _observed_page is not None else await request_page(
        ctx,
        url,
        method="GET",
        headers=headers,
        session_id=session_id,
        allowed_hosts=allowed_hosts,
        max_chars=max_chars,
        timeout_sec=timeout_sec,
        include_raw_forms=True,
    )
    if _observed_page is not None and source_page.get('final_url') != url:
        return _error_dict('WEB_FORM_SOURCE_MISMATCH', 'Observed response belongs to a different URL.')
    if not source_page.get("ok"):
        return source_page

    parsed_forms = source_page.get("_parsed_forms") or []
    matches = _matching_forms(
        parsed_forms,
        fields or {},
        form_index=form_index,
        form_id=form_id,
        action_contains=action_contains,
    )
    if not matches:
        return _error_dict(
            "WEB_FORM_NOT_FOUND",
            "No matching HTML form was found on the source page; inspect forms via web_request_page first.",
            retryable=False,
            final_url=source_page.get("final_url"),
            available_forms=len(parsed_forms),
        )
    if len(matches) > 1:
        return _error_dict(
            "WEB_AMBIGUOUS_FORM",
            "Multiple HTML forms match. Inspect forms via web_request_page and select one "
            "with 'form_index', 'form_id', or 'action_contains'.",
            final_url=source_page.get("final_url"),
            matching_form_indexes=[form["index"] for form in matches],
        )

    form = matches[0]
    chosen_submitter, sub_code, sub_err, available_submitters = _select_submitter(form, submitter)
    if sub_code and sub_err:
        return _error_dict(
            sub_code,
            sub_err,
            retryable=False,
            available_submitters=available_submitters,
        )

    safe_fields, preserved_reply_headers, reply_err = _prepare_reply_fields(
        form, fields or {}, in_reply_to
    )
    if reply_err is not None:
        return reply_err

    entries, missing_required, skipped_disabled, unknown_fields = _build_form_entries(
        form, safe_fields, chosen_submitter
    )
    if missing_required:
        return _error_dict(
            "WEB_MISSING_REQUIRED_FIELDS",
            f"Missing required form field(s): {', '.join(missing_required)}. Supply them before submitting.",
            retryable=False,
            missing_fields=missing_required,
        )

    action = (chosen_submitter.get("formaction") if chosen_submitter else None) or form["action"]
    method = ((chosen_submitter.get("formmethod") if chosen_submitter else None) or form["method"]).upper()
    enctype = ((chosen_submitter.get("formenctype") if chosen_submitter else None) or form["enctype"]).lower()
    if any(isinstance(v, dict) and "filename" in v for _, v in entries):
        enctype = "multipart/form-data"

    submit_headers = dict(headers or {})
    if not any(k.lower() == "referer" for k in submit_headers):
        submit_headers["Referer"] = str(source_page.get("final_url", url))

    if method == "GET":
        str_pairs = [(k, "" if isinstance(v, dict) else nfc(str(v))) for k, v in entries]
        parts = urllib.parse.urlsplit(action)
        query = urllib.parse.urlencode(str_pairs, encoding="utf-8")
        submitted_url = urllib.parse.urlunsplit((parts.scheme, parts.netloc, parts.path or "/", query, ""))
        resp = await request_page(
            ctx,
            submitted_url,
            method="GET",
            headers=submit_headers,
            session_id=session_id,
            allowed_hosts=allowed_hosts,
            max_chars=max_chars,
            timeout_sec=timeout_sec,
            include_raw_forms=True,
        )
    else:
        submitted_url = action
        if enctype.startswith("multipart/form-data"):
            body_bytes, ct_header = _encode_multipart(entries)
        else:
            str_pairs = [(k, "" if isinstance(v, dict) else nfc(str(v))) for k, v in entries]
            body_bytes = urllib.parse.urlencode(str_pairs, encoding="utf-8").encode("ascii")
            ct_header = "application/x-www-form-urlencoded; charset=utf-8"
        resp = await request_page(
            ctx,
            submitted_url,
            method=method,
            body=body_bytes,
            content_type=ct_header,
            headers=submit_headers,
            session_id=session_id,
            allowed_hosts=allowed_hosts,
            max_chars=max_chars,
            timeout_sec=timeout_sec,
            include_raw_forms=True,
        )

    if not resp.get("ok"):
        return resp

    submitted_field_names: list[str] = []
    for k, _ in entries:
        if k not in submitted_field_names:
            submitted_field_names.append(k)

    return {
        "ok": True,
        "submitted_url": submitted_url,
        "method": method,
        "enctype": enctype,
        "submitted_fields": submitted_field_names,
        **({"skipped_disabled_fields": skipped_disabled} if skipped_disabled else {}),
        **({"unknown_fields": unknown_fields} if unknown_fields else {}),
        **({"preserved_reply_headers": preserved_reply_headers} if preserved_reply_headers else {}),
        "final_url": resp["final_url"],
        "status": resp["status"],
        "title": resp["title"],
        "alerts": resp["alerts"],
        "invalid_fields": resp["invalid_fields"],
        "observed_summary": resp["text_preview"],
        "truncated": resp["truncated"],
        "redirect_chain": resp["redirect_chain"],
        "cookies_sent": resp["cookies_sent"],
        "cookies_received": resp["cookies_received"],
        "auth_required_suspected": resp["auth_required_suspected"],
        "outcome_observed": _classify_observed_outcome(resp),
        **({"response_page": {key: resp[key] for key in (
            'ok', 'final_url', 'status', 'forms', '_parsed_forms', 'text_preview',
        ) if key in resp}} if resp.get('_parsed_forms') else {}),
    }
