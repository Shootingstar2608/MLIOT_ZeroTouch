"""Pure-stdlib email thread reconstruction, amendment detection, and RFC 5322 reply headers."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
import email.utils
import heapq
from html.parser import HTMLParser
import re
from typing import Any

from ._runner import nfc

_SUBJ_PREFIX_RE = re.compile(
    r"^(?:(?:re|fwd|fw|aw|sv|trả lời|tra loi|chuyển tiếp|chuyen tiep)(?:\[\d+\])?\s*:\s*)+",
    re.IGNORECASE,
)
_AMENDMENT_KEYWORDS: tuple[str, ...] = (
    "đính chính",
    "cập nhật",
    "thay thế",
    "thay cho",
    "bổ sung",
    "điều chỉnh",
    "sửa lại",
    "thu hồi",
    "rút lại",
    "hủy bỏ",
    "hủy đơn",
    "hủy hiệu lực",
    "không còn hiệu lực",
    "errata",
    "correction",
    "amendment",
    "superseded",
)
_AMENDMENT_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = tuple(
    (kw, re.compile(rf"(?<!\w){re.escape(kw)}(?!\w)"))
    for kw in _AMENDMENT_KEYWORDS
)
_NEGATION_PREFIX_RE = re.compile(
    r"(?:^|[ \t,;:.!?()\[\]\"'“”‘’\-—/])"
    r"(?:"
    r"(?:không|chưa|chẳng|khỏi)"
    r"(?:[ \t]+(?:cần(?:[ \t]+(?:phải|thiết))?|phải|có(?:[ \t]+(?:nhu[ \t]+cầu|bản|sự|việc))?|thể|muốn|nên|được|bị|sẽ|tiến[ \t]+hành|thực[ \t]+hiện|áp[ \t]+dụng|yêu[ \t]+cầu|đề[ \t]+nghị))?"
    r"(?:[ \t]+(?:bản|việc|sự))?"
    r"|(?:no(?:[ \t]+need(?:[ \t]+(?:to|for))?)?|not|without|(?:do|does|did|will|would|should)[ \t]+not|(?:don't|doesn't|didn't|won't|wouldn't|shouldn't))"
    r")[ \t]+$",
    re.IGNORECASE,
)
_QUOTE_DIVIDER_RE = re.compile(
    r"^(?:"
    r"-{2,}\s*(?:original\s+message|forwarded\s+message|thư\s+gốc|tin\s+nhắn\s+gốc|thư\s+(?:được\s+)?chuyển\s+tiếp)\s*-{2,}"
    r"|begin\s+forwarded\s+message\s*:?"
    r")$",
    re.IGNORECASE,
)
_QUOTE_ATTRIBUTION_RE = re.compile(
    r"^(?:on\s+.+\bwrote|vào\s+.+đã\s+viết|ngày\s+.+đã\s+viết)\s*:$",
    re.IGNORECASE,
)
_VN_DATE_RE = re.compile(
    r"^(?P<d>\d{1,2})/(?P<m>\d{1,2})/(?P<y>\d{4})"
    r"(?:[T\s]+(?P<H>\d{1,2}):(?P<M>\d{2})(?::(?P<S>\d{2}))?)?"
    r"(?:\s*(?P<tz>Z|z|[+-]\d{2}:?\d{2}))?$"
)
_MSG_ID_TOKEN_RE = re.compile(r"<[^<>\s]+@[^<>\s]+>")
_HEADER_LINE_RE = re.compile(
    r"^(Message-ID|In-Reply-To|References|Subject|From|Sender|To|Date)\s*:\s*(.+)$",
    re.IGNORECASE,
)
_MAIL_ITEM_CLASS_TOKENS = frozenset({
    "message",
    "email",
    "mail",
    "mail-item", "mail_item",
    "mail-message", "mail_message",
    "mail-entry", "mail_entry",
    "mail-card", "mail_card",
    "message-item", "message_item",
    "message-card", "message_card",
    "message-entry", "message_entry",
    "email-item", "email_item",
    "email-message", "email_message",
    "email-card", "email_card",
    "email-entry", "email_entry",
    "thread-item", "thread_item",
    "thread-message", "thread_message",
    "thread-entry", "thread_entry",
    "msg", "msg-item", "msg_item", "msg-card", "msg_card",
    "letter",
})
_MAIL_WRAPPER_CLASS_SUFFIXES = (
    "-list", "_list",
    "-thread", "_thread",
    "-container", "_container",
    "-wrapper", "_wrapper",
    "-group", "_group",
    "-feed", "_feed",
)
_MAIL_WRAPPER_CLASS_TOKENS = frozenset({"messages", "emails", "mails", "threads"})
_BLOCK_BREAK_TAGS = frozenset({
    "p", "div", "br", "li", "tr", "dt", "dd", "pre",
    "h1", "h2", "h3", "h4", "h5", "h6", "section", "article", "header", "footer", "hr",
})
_CELL_SEP_TAGS = frozenset({"td", "th"})
_VOID_TAGS = frozenset({
    "area", "base", "br", "col", "embed", "hr", "img", "input",
    "link", "meta", "param", "source", "track", "wbr",
})
_IGNORED_TAGS = frozenset({"script", "style", "noscript", "svg", "template"})


def _is_mail_item_class(cls: str) -> bool:
    """Return True if class list identifies an individual email item rather than a thread wrapper or sub-part."""
    if not cls:
        return False
    has_item = False
    for raw_tok in cls.lower().split():
        base = raw_tok.split("--", 1)[0]
        if base in _MAIL_WRAPPER_CLASS_TOKENS or base.endswith(_MAIL_WRAPPER_CLASS_SUFFIXES):
            return False
        if base in _MAIL_ITEM_CLASS_TOKENS:
            has_item = True
    return has_item


def strip_quoted_reply_text(text: str) -> str:
    """Remove quoted reply lines ('> ...'), attribution lines, and '--- Original Message ---' blocks."""
    if not text:
        return ""
    out: list[str] = []
    for raw_line in nfc(text).splitlines():
        stripped = raw_line.strip()
        if _QUOTE_DIVIDER_RE.match(stripped):
            break
        if stripped.startswith(">"):
            continue
        if _QUOTE_ATTRIBUTION_RE.match(stripped):
            continue
        out.append(raw_line)
    return "\n".join(out).strip()


def normalize_subject(subject: str) -> str:
    """Normalize Unicode NFC and strip repeated Re:/Fwd:/Trả lời: prefixes."""
    text = nfc(re.sub(r"\s+", " ", subject or "").strip())
    while True:
        stripped = _SUBJ_PREFIX_RE.sub("", text).strip()
        if stripped == text:
            break
        text = stripped
    return text


def detect_amendment(subject: str, body: str) -> tuple[bool, list[str]]:
    """Detect non-negated amendment/revocation signals in NFC-normalized subject or unquoted body."""
    segments = [
        nfc(subject or "").lower(),
        nfc(strip_quoted_reply_text(body or "")).lower(),
    ]
    matched: list[str] = []
    for kw, pattern in _AMENDMENT_PATTERNS:
        inherently_negative = kw.startswith("không ")
        found_positive = False
        for seg in segments:
            if not seg:
                continue
            for m in pattern.finditer(seg):
                if inherently_negative:
                    found_positive = True
                    break
                line_start = seg.rfind("\n", 0, m.start()) + 1
                prefix = seg[line_start : m.start()]
                if not _NEGATION_PREFIX_RE.search(prefix):
                    found_positive = True
                    break
            if found_positive:
                break
        if found_positive:
            matched.append(kw)
    return bool(matched), matched


def format_message_id(raw: str | None) -> str:
    """Normalize a single Message-ID preserving <...> per RFC 5322."""
    text = nfc((raw or "").strip())
    if not text:
        return ""
    m = _MSG_ID_TOKEN_RE.search(text)
    if m:
        return m.group(0)
    if text.startswith("<") and text.endswith(">"):
        return text
    if "@" in text and not any(ch.isspace() for ch in text):
        return f"<{text}>"
    return text


def parse_message_id_list(raw: str | list[str] | None) -> list[str]:
    """Extract ordered, deduplicated RFC 5322 Message-ID tokens."""
    if raw is None:
        return []
    tokens: list[str] = []
    if isinstance(raw, list):
        for item in raw:
            tokens.extend(parse_message_id_list(str(item)))
        return _dedup(tokens)
    text = nfc(str(raw).strip())
    if not text:
        return []
    found = _MSG_ID_TOKEN_RE.findall(text)
    if found:
        return _dedup(found)
    for part in re.split(r"[\s,]+", text):
        mid = format_message_id(part)
        if mid:
            tokens.append(mid)
    return _dedup(tokens)


def _dedup(items: list[str]) -> list[str]:
    seen: set[str] = set()
    out: list[str] = []
    for item in items:
        if item and item not in seen:
            seen.add(item)
            out.append(item)
    return out


def _parse_mail_datetime(raw: str | int | float | None) -> tuple[datetime | None, bool]:
    """Parse RFC 2822/5322, ISO-8601, or Vietnamese dd/mm/yyyy date; return (datetime, has_explicit_tz)."""
    if raw is None or isinstance(raw, bool):
        return None, False
    if isinstance(raw, (int, float)):
        try:
            return datetime.fromtimestamp(float(raw), tz=timezone.utc), True
        except (ValueError, OverflowError, OSError):
            return None, False
    text = nfc(str(raw).strip())
    if not text:
        return None, False
    try:
        dt = email.utils.parsedate_to_datetime(text)
        return dt, dt.tzinfo is not None
    except (TypeError, ValueError, OverflowError):
        pass
    iso_candidate = text[:-1] + "+00:00" if text.endswith(("Z", "z")) else text
    try:
        dt = datetime.fromisoformat(iso_candidate)
        return dt, dt.tzinfo is not None
    except ValueError:
        pass
    vn_match = _VN_DATE_RE.match(text)
    if vn_match:
        day = int(vn_match.group("d"))
        month = int(vn_match.group("m"))
        year = int(vn_match.group("y"))
        hour = int(vn_match.group("H")) if vn_match.group("H") is not None else 0
        minute = int(vn_match.group("M")) if vn_match.group("M") is not None else 0
        second = int(vn_match.group("S")) if vn_match.group("S") is not None else 0
        tz_raw = vn_match.group("tz")
        tzinfo: timezone | None = None
        if tz_raw:
            if tz_raw in ("Z", "z"):
                tzinfo = timezone.utc
            else:
                sign = 1 if tz_raw[0] == "+" else -1
                digits = tz_raw[1:].replace(":", "")
                tz_h = int(digits[:2])
                tz_m = int(digits[2:4])
                if tz_h > 23 or tz_m > 59:
                    return None, False
                tzinfo = timezone(sign * timedelta(hours=tz_h, minutes=tz_m))
        try:
            dt = datetime(year, month, day, hour, minute, second, tzinfo=tzinfo)
            return dt, tzinfo is not None
        except ValueError:
            return None, False
    return None, False


def parse_mail_timestamp(raw: str | int | float | None) -> float | None:
    """Parse RFC 2822/5322, ISO-8601, or dd/mm/yyyy date string into UTC epoch seconds."""
    dt, has_tz = _parse_mail_datetime(raw)
    if dt is None:
        return None
    if not has_tz:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.timestamp()


def build_reply_headers(
    message: dict[str, Any],
    *,
    thread_messages: list[dict[str, Any]] | None = None,
) -> dict[str, str]:
    """Compute RFC 5322 reply headers (in_reply_to, references, subject) with full ancestor chain."""
    target_mid = format_message_id(message.get("message_id"))
    by_id: dict[str, dict[str, Any]] = {}
    for msg in thread_messages or []:
        mid = format_message_id(msg.get("message_id"))
        if mid and mid not in by_id:
            by_id[mid] = msg

    chain_msgs: list[dict[str, Any]] = [message]
    visited: set[str] = set()
    if target_mid:
        visited.add(target_mid)
    cur = message
    while True:
        parent_id = format_message_id(cur.get("in_reply_to"))
        if not parent_id:
            cur_refs = parse_message_id_list(cur.get("references"))
            if cur_refs:
                parent_id = cur_refs[-1]
        if not parent_id or parent_id in visited:
            break
        parent_msg = by_id.get(parent_id)
        if parent_msg is None:
            break
        visited.add(parent_id)
        chain_msgs.append(parent_msg)
        cur = parent_msg

    refs: list[str] = []
    for ancestor in reversed(chain_msgs):
        for ref_id in parse_message_id_list(ancestor.get("references")):
            if ref_id not in refs:
                refs.append(ref_id)
        anc_irt = format_message_id(ancestor.get("in_reply_to"))
        if anc_irt and anc_irt not in refs:
            refs.append(anc_irt)
        anc_mid = format_message_id(ancestor.get("message_id"))
        if anc_mid and anc_mid not in refs:
            refs.append(anc_mid)

    raw_subj = nfc(str(message.get("subject") or "").strip())
    if not raw_subj:
        reply_subj = "Re:"
    elif re.match(r"^re\s*:", raw_subj, re.IGNORECASE):
        reply_subj = raw_subj
    else:
        reply_subj = f"Re: {raw_subj}"

    return {
        "in_reply_to": target_mid,
        "references": " ".join(refs),
        "subject": reply_subj,
    }


def _normalize_message_dict(raw: dict[str, Any]) -> dict[str, Any] | None:
    lowered: dict[str, Any] = {}
    for k, v in raw.items():
        if isinstance(k, str):
            lk = k.strip().lower().replace("-", "_")
            lowered[lk] = v
    headers = lowered.get("headers")
    if isinstance(headers, dict):
        for hk, hv in headers.items():
            if isinstance(hk, str):
                lhk = hk.strip().lower().replace("-", "_")
                lowered.setdefault(lhk, hv)

    msg_id = format_message_id(str(lowered.get("message_id") or lowered.get("msgid") or ""))
    in_reply_to = format_message_id(str(lowered.get("in_reply_to") or ""))
    references = parse_message_id_list(lowered.get("references"))
    subject = nfc(str(lowered.get("subject") or "").strip())
    sender = nfc(str(lowered.get("from") or lowered.get("sender") or lowered.get("author") or "").strip())
    date_raw = lowered.get("date") or lowered.get("sent_at") or lowered.get("timestamp") or lowered.get("created_at")
    date_str = nfc(str(date_raw).strip()) if date_raw is not None else ""
    body = nfc(
        str(
            lowered.get("body")
            or lowered.get("body_text")
            or lowered.get("text")
            or lowered.get("content")
            or lowered.get("snippet")
            or ""
        ).strip()
    )

    has_mail_signal = bool(msg_id or in_reply_to or references or (subject and (sender or date_str)))
    if not has_mail_signal:
        return None

    ts = parse_mail_timestamp(date_raw)
    unquoted_body = strip_quoted_reply_text(body)
    is_amend, signals = detect_amendment(subject, unquoted_body)
    preview_source = unquoted_body or body
    return {
        "message_id": msg_id,
        "in_reply_to": in_reply_to,
        "references": references,
        "subject": subject,
        "normalized_subject": normalize_subject(subject),
        "sender": sender,
        "date": date_str,
        "timestamp": ts,
        "body_preview": preview_source[:600],
        "is_amendment": is_amend,
        "amendment_signals": signals,
    }


def _normalize_multiline_text(chunks: list[str]) -> str:
    raw = nfc("".join(chunks))
    lines = [re.sub(r"[ \t\r\f\v]+", " ", ln).strip() for ln in raw.splitlines()]
    return "\n".join(ln for ln in lines if ln)


class _HTMLMailExtractor(HTMLParser):
    """Generic runtime extractor for HTML email lists/threads without hardcoding a specific webmail."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self._ignore_depth = 0
        self._quote_depth = 0
        self._tag_stack: list[str] = []
        self._active_msg: dict[str, Any] | None = None
        self._active_depth = 0
        self._sub_role: str | None = None
        self._sub_depth = 0
        self._sub_buf: list[str] = []
        self.messages: list[dict[str, Any]] = []
        self._page_lines: list[str] = []

    def _emit_separator(self, sep: str, *, include_sub: bool = True) -> None:
        self._page_lines.append(sep)
        if self._active_msg is not None:
            self._active_msg["raw_lines"].append(sep)
            if include_sub and self._sub_role is not None:
                self._sub_buf.append(sep)

    def _flush_sub_role(self) -> None:
        if self._active_msg is None or self._sub_role is None:
            return
        if self._sub_role == "body":
            text = _normalize_multiline_text(self._sub_buf)
        else:
            text = nfc(re.sub(r"\s+", " ", "".join(self._sub_buf)).strip())
        if text:
            if self._sub_role == "body":
                self._active_msg["body_parts"].append(text)
            elif not self._active_msg.get(self._sub_role):
                self._active_msg[self._sub_role] = text
        self._sub_role = None
        self._sub_buf = []

    def handle_starttag(self, tag: str, attrs_list: list[tuple[str, str | None]]) -> None:
        if "@" in tag:
            self.handle_data(self.get_starttag_text() or f"<{tag}>")
            return
        tag = tag.lower()
        if self._ignore_depth > 0:
            if tag in _IGNORED_TAGS:
                self._ignore_depth += 1
            return
        if tag in _IGNORED_TAGS:
            self._ignore_depth = 1
            return
        if self._quote_depth > 0:
            if tag == "blockquote":
                self._quote_depth += 1
            return
        if tag == "blockquote":
            self._quote_depth = 1
            return

        attrs = {k.lower(): ("" if v is None else nfc(v)) for k, v in attrs_list if k}
        is_void = tag in _VOID_TAGS
        if not is_void:
            self._tag_stack.append(tag)
        depth = len(self._tag_stack)

        if tag in _BLOCK_BREAK_TAGS:
            self._emit_separator("\n")
        elif tag in _CELL_SEP_TAGS:
            self._emit_separator(" ")

        cls = attrs.get("class", "")
        has_msg_attr = any(
            k in attrs for k in ("data-message-id", "data-msgid", "data-in-reply-to", "data-references")
        )
        is_msg_container = (not is_void) and (
            has_msg_attr
            or (tag in {"article", "section", "div", "li", "tr"} and _is_mail_item_class(cls))
        )

        if self._active_msg is None and is_msg_container:
            self._active_msg = {
                "message_id": attrs.get("data-message-id") or attrs.get("data-msgid") or "",
                "in_reply_to": attrs.get("data-in-reply-to") or "",
                "references": attrs.get("data-references") or "",
                "subject": attrs.get("data-subject") or "",
                "from": attrs.get("data-from") or attrs.get("data-sender") or "",
                "date": attrs.get("data-date") or attrs.get("data-timestamp") or "",
                "body_parts": [],
                "raw_lines": [],
            }
            self._active_depth = depth
            return

        if self._active_msg is not None and not is_void and self._sub_role is None:
            if tag == "time" and attrs.get("datetime") and not self._active_msg["date"]:
                self._active_msg["date"] = attrs["datetime"]
            role = self._classify_sub_role(tag, attrs)
            if role:
                self._sub_role = role
                self._sub_depth = depth
                self._sub_buf = []

    @staticmethod
    def _classify_sub_role(tag: str, attrs: dict[str, str]) -> str | None:
        cls = attrs.get("class", "").lower()
        prop = (attrs.get("data-field") or attrs.get("itemprop") or "").lower()
        probe = f"{cls} {prop}"
        if "subject" in probe or tag in {"h1", "h2", "h3"}:
            return "subject"
        if "message-id" in probe or "message_id" in probe or "msgid" in probe:
            return "message_id"
        if "in-reply-to" in probe or "in_reply_to" in probe:
            return "in_reply_to"
        if "references" in probe:
            return "references"
        if any(tok in probe for tok in ("sender", "from", "author")):
            return "from"
        if tag == "time" or any(tok in probe for tok in ("date", "timestamp", "sent")):
            return "date"
        if any(tok in probe for tok in ("body", "content", "mail-text", "message-text")):
            return "body"
        return None

    def handle_endtag(self, tag: str) -> None:
        tag = tag.lower()
        if tag in _VOID_TAGS:
            return
        if self._ignore_depth > 0:
            if tag in _IGNORED_TAGS:
                self._ignore_depth -= 1
            return
        if self._quote_depth > 0:
            if tag == "blockquote":
                self._quote_depth -= 1
            return

        if tag in self._tag_stack:
            close_idx = len(self._tag_stack) - 1 - self._tag_stack[::-1].index(tag)
            closed_depth = close_idx + 1
        else:
            close_idx = None
            closed_depth = len(self._tag_stack) + 1

        sep = "\n" if tag in _BLOCK_BREAK_TAGS else (" " if tag in _CELL_SEP_TAGS else None)

        if self._active_msg is not None:
            closing_sub = self._sub_role is not None and closed_depth <= self._sub_depth
            if sep is not None and not closing_sub:
                self._emit_separator(sep)
            if closing_sub:
                self._flush_sub_role()
                if sep is not None:
                    self._emit_separator(sep, include_sub=False)

            if closed_depth <= self._active_depth:
                self._finalize_active_message()
                self._active_msg = None
                self._active_depth = 0
        elif sep is not None:
            self._page_lines.append(sep)

        if close_idx is not None:
            del self._tag_stack[close_idx:]

    def handle_data(self, data: str) -> None:
        if self._ignore_depth > 0 or self._quote_depth > 0 or not data:
            return
        self._page_lines.append(data)
        if self._active_msg is not None:
            self._active_msg["raw_lines"].append(data)
            if self._sub_role is not None:
                self._sub_buf.append(data)

    def close(self) -> None:
        super().close()
        if self._active_msg is not None:
            self._flush_sub_role()
            self._finalize_active_message()
            self._active_msg = None
            self._active_depth = 0

    def _finalize_active_message(self) -> None:
        assert self._active_msg is not None
        msg = self._active_msg
        raw_text = nfc("".join(msg["raw_lines"]))
        body_lines: list[str] = []
        for line in raw_text.splitlines():
            clean = line.strip()
            if not clean:
                continue
            if _QUOTE_DIVIDER_RE.match(clean):
                break
            if clean.startswith(">") or _QUOTE_ATTRIBUTION_RE.match(clean):
                continue
            m = _HEADER_LINE_RE.match(clean)
            if m:
                key = m.group(1).lower().replace("-", "_")
                val = m.group(2).strip()
                if key == "sender":
                    key = "from"
                if not msg.get(key):
                    msg[key] = val
            else:
                body_lines.append(clean)
        raw_body = "\n".join(msg["body_parts"]).strip() if msg["body_parts"] else "\n".join(body_lines).strip()
        msg["body"] = strip_quoted_reply_text(raw_body)
        self.messages.append(msg)

    def fallback_plain_header_messages(self) -> list[dict[str, Any]]:
        """Extract single/plain-text RFC 5322 header blocks if no container elements matched."""
        text = nfc("".join(self._page_lines))
        cur: dict[str, Any] = {}
        body_lines: list[str] = []
        found: list[dict[str, Any]] = []
        seen_header = False
        in_quoted_block = False

        def _flush() -> None:
            nonlocal cur, body_lines
            if cur and (
                cur.get("message_id")
                or cur.get("in_reply_to")
                or cur.get("references")
                or (cur.get("subject") and (cur.get("from") or cur.get("date")))
            ):
                cur["body"] = "\n".join(body_lines).strip()
                found.append(cur)
            cur = {}
            body_lines = []

        for raw_line in text.splitlines():
            line = raw_line.strip()
            if not line:
                continue
            if in_quoted_block:
                continue
            if seen_header and _QUOTE_DIVIDER_RE.match(line):
                in_quoted_block = True
                continue
            if line.startswith(">") or _QUOTE_ATTRIBUTION_RE.match(line):
                continue
            m = _HEADER_LINE_RE.match(line)
            if m:
                key = m.group(1).lower().replace("-", "_")
                if key == "sender":
                    key = "from"
                if cur and (body_lines or key in cur):
                    _flush()
                cur[key] = m.group(2).strip()
                seen_header = True
            elif seen_header:
                body_lines.append(line)
        _flush()
        return found


def _resolve_thread_timestamps(
    normalized: list[dict[str, Any]],
) -> tuple[list[float | None], list[bool]]:
    """Align naive timestamps to a consistent sibling timezone offset when available."""
    parsed: list[tuple[datetime | None, bool]] = [
        _parse_mail_datetime(m.get("date")) for m in normalized
    ]
    aware_offsets: set[timedelta] = set()
    for dt, has_tz in parsed:
        if dt is not None and has_tz:
            off = dt.utcoffset()
            if off is not None:
                aware_offsets.add(off)

    thread_tz = timezone(next(iter(aware_offsets))) if len(aware_offsets) == 1 else None
    effective_ts: list[float | None] = []
    explicit_tz_flags: list[bool] = []

    for m, (dt, has_tz) in zip(normalized, parsed):
        if dt is not None:
            if has_tz:
                effective_ts.append(dt.timestamp())
                explicit_tz_flags.append(True)
            elif thread_tz is not None:
                effective_ts.append(dt.replace(tzinfo=thread_tz).timestamp())
                explicit_tz_flags.append(False)
            else:
                effective_ts.append(dt.replace(tzinfo=timezone.utc).timestamp())
                explicit_tz_flags.append(False)
        elif m.get("timestamp") is not None:
            effective_ts.append(float(m["timestamp"]))
            explicit_tz_flags.append(True)
        else:
            effective_ts.append(None)
            explicit_tz_flags.append(False)
    return effective_ts, explicit_tz_flags


def _order_thread_messages(normalized: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Order thread deterministically: parent->child (In-Reply-To/References) + timestamp + appearance."""
    n = len(normalized)
    if n <= 1:
        return list(normalized)

    effective_ts, explicit_tz_flags = _resolve_thread_timestamps(normalized)

    def _sort_key(idx: int) -> tuple[int, float, int]:
        ts = effective_ts[idx]
        return (
            0 if ts is not None else 1,
            ts if ts is not None else 0.0,
            idx,
        )

    id_to_idx: dict[str, int] = {}
    for i, m in enumerate(normalized):
        mid = m.get("message_id")
        if mid and mid not in id_to_idx:
            id_to_idx[mid] = i

    adj: list[set[int]] = [set() for _ in range(n)]
    indegree = [0] * n

    def _add_edge(parent: int, child: int) -> None:
        if parent == child or child in adj[parent]:
            return
        # Respect explicit timestamps only when both endpoints have timezone-aware timestamps.
        p_ts = effective_ts[parent]
        c_ts = effective_ts[child]
        if (
            explicit_tz_flags[parent]
            and explicit_tz_flags[child]
            and p_ts is not None
            and c_ts is not None
            and p_ts > c_ts
        ):
            return
        adj[parent].add(child)
        indegree[child] += 1

    for i, m in enumerate(normalized):
        parent_id = m.get("in_reply_to")
        if parent_id and parent_id in id_to_idx:
            _add_edge(id_to_idx[parent_id], i)
        refs = [r for r in (m.get("references") or []) if r in id_to_idx]
        for prev_ref, next_ref in zip(refs, refs[1:]):
            _add_edge(id_to_idx[prev_ref], id_to_idx[next_ref])
        if refs and (not parent_id or parent_id not in id_to_idx):
            _add_edge(id_to_idx[refs[-1]], i)

    heap: list[tuple[tuple[int, float, int], int]] = [
        (_sort_key(i), i) for i in range(n) if indegree[i] == 0
    ]
    heapq.heapify(heap)
    ordered_indices: list[int] = []
    visited: set[int] = set()

    while heap:
        _, u = heapq.heappop(heap)
        if u in visited:
            continue
        visited.add(u)
        ordered_indices.append(u)
        for v in adj[u]:
            indegree[v] -= 1
            if indegree[v] == 0 and v not in visited:
                heapq.heappush(heap, (_sort_key(v), v))

    if len(ordered_indices) < n:
        remaining = [i for i in range(n) if i not in visited]
        remaining.sort(key=_sort_key)
        ordered_indices.extend(remaining)

    return [
        {**normalized[i], "timestamp": effective_ts[i]}
        for i in ordered_indices
    ]


def build_thread_summary(raw_messages: list[dict[str, Any]]) -> dict[str, Any] | None:
    """Normalize, sort deterministically, detect amendments, and compute RFC 5322 reply headers."""
    normalized: list[dict[str, Any]] = []
    for raw in raw_messages:
        if isinstance(raw, dict):
            item = _normalize_message_dict(raw)
            if item is not None:
                normalized.append(item)
    return summarize_normalized_thread(normalized)


def summarize_normalized_thread(normalized: list[dict[str, Any]]) -> dict[str, Any] | None:
    """Order normalized messages and retain amendment evidence from their original bodies."""
    if not normalized:
        return None

    messages: list[dict[str, Any]] = []
    amendment_messages: list[dict[str, Any]] = []
    for pos, item in enumerate(_order_thread_messages(normalized)):
        clean_msg = {**item, "position": pos}
        messages.append(clean_msg)
        if clean_msg["is_amendment"]:
            amendment_messages.append({
                "position": pos,
                "message_id": clean_msg["message_id"],
                "date": clean_msg["date"],
                "subject": clean_msg["subject"],
                "amendment_signals": clean_msg["amendment_signals"],
                "body_preview": clean_msg["body_preview"][:300],
            })

    latest = messages[-1]
    base_subject = ""
    for msg in messages:
        if msg["normalized_subject"]:
            base_subject = msg["normalized_subject"]
            break

    return {
        "normalized_subject": base_subject,
        "message_count": len(messages),
        "has_amendment": bool(amendment_messages),
        "amendment_messages": amendment_messages,
        "latest_message_id": latest["message_id"],
        "reply_headers": build_reply_headers(latest, thread_messages=messages),
        "messages": messages,
    }


def extract_mail_thread_from_json(payload: Any) -> dict[str, Any] | None:
    """Extract mail thread from a generic JSON response payload."""
    candidates: list[dict[str, Any]] = []
    if isinstance(payload, list):
        candidates = [item for item in payload if isinstance(item, dict)]
    elif isinstance(payload, dict):
        for key in ("messages", "thread", "emails", "mail", "items", "results"):
            val = payload.get(key)
            if isinstance(val, list) and val and all(isinstance(x, dict) for x in val):
                candidates = val
                break
        if not candidates:
            candidates = [payload]
    return build_thread_summary(candidates)


def extract_mail_thread_from_html(html_text: str) -> dict[str, Any] | None:
    """Extract mail thread from generic HTML pages (articles/divs/header blocks)."""
    parser = _HTMLMailExtractor()
    parser.feed(html_text)
    parser.close()
    raw_msgs = parser.messages if parser.messages else parser.fallback_plain_header_messages()
    return build_thread_summary(raw_msgs)
