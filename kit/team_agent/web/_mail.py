"""Pure-stdlib email thread reconstruction, amendment detection, and RFC 5322 reply headers."""
from __future__ import annotations

from datetime import datetime, timezone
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
    "bổ sung",
    "điều chỉnh",
    "sửa lại",
    "hủy bỏ",
    "hủy đơn",
    "errata",
    "correction",
    "amendment",
    "superseded",
)
_MSG_ID_TOKEN_RE = re.compile(r"<[^<>\s]+@[^<>\s]+>")
_HEADER_LINE_RE = re.compile(
    r"^(Message-ID|In-Reply-To|References|Subject|From|Sender|To|Date)\s*:\s*(.+)$",
    re.IGNORECASE,
)
_MAIL_CONTAINER_CLASS_RE = re.compile(
    r"(?:^|[\s_-])(message|email|mail-item|mail-message|thread-item|thread-message|msg-item|letter)(?:$|[\s_-])",
    re.IGNORECASE,
)
_VOID_TAGS = frozenset({
    "area", "base", "br", "col", "embed", "hr", "img", "input",
    "link", "meta", "param", "source", "track", "wbr",
})
_IGNORED_TAGS = frozenset({"script", "style", "noscript", "svg", "template"})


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
    """Detect amendment/correction/superseding signals in NFC-normalized subject or body."""
    combined = nfc(f"{subject or ''}\n{body or ''}").lower()
    matched = [kw for kw in _AMENDMENT_KEYWORDS if kw in combined]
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


def parse_mail_timestamp(raw: str | int | float | None) -> float | None:
    """Parse RFC 2822/5322 or ISO-8601 date string into UTC epoch seconds."""
    if raw is None:
        return None
    if isinstance(raw, (int, float)):
        return float(raw)
    text = nfc(str(raw).strip())
    if not text:
        return None
    try:
        dt = email.utils.parsedate_to_datetime(text)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.timestamp()
    except (TypeError, ValueError, OverflowError):
        pass
    iso_candidate = text[:-1] + "+00:00" if text.endswith(("Z", "z")) else text
    try:
        dt = datetime.fromisoformat(iso_candidate)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.timestamp()
    except ValueError:
        return None


def build_reply_headers(message: dict[str, Any]) -> dict[str, str]:
    """Compute RFC 5322 reply headers (in_reply_to, references, subject) for a target message."""
    target_mid = format_message_id(message.get("message_id"))
    refs = parse_message_id_list(message.get("references"))
    parent_irt = format_message_id(message.get("in_reply_to"))
    if parent_irt and parent_irt not in refs:
        refs.append(parent_irt)
    if target_mid and target_mid not in refs:
        refs.append(target_mid)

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
    is_amend, signals = detect_amendment(subject, body)
    return {
        "message_id": msg_id,
        "in_reply_to": in_reply_to,
        "references": references,
        "subject": subject,
        "normalized_subject": normalize_subject(subject),
        "sender": sender,
        "date": date_str,
        "timestamp": ts,
        "body_preview": body[:600],
        "is_amendment": is_amend,
        "amendment_signals": signals,
    }


class _HTMLMailExtractor(HTMLParser):
    """Generic runtime extractor for HTML email lists/threads without hardcoding a specific webmail."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self._ignore_depth = 0
        self._tag_stack: list[str] = []
        self._active_msg: dict[str, Any] | None = None
        self._active_depth = 0
        self._sub_role: str | None = None
        self._sub_depth = 0
        self._sub_buf: list[str] = []
        self.messages: list[dict[str, Any]] = []
        self._page_lines: list[str] = []

    def handle_starttag(self, tag: str, attrs_list: list[tuple[str, str | None]]) -> None:
        if "@" in tag:
            self.handle_data(self.get_starttag_text() or f"<{tag}>")
            return
        tag = tag.lower()
        attrs = {k.lower(): ("" if v is None else nfc(v)) for k, v in attrs_list if k}
        is_void = tag in _VOID_TAGS
        if not is_void:
            self._tag_stack.append(tag)
        depth = len(self._tag_stack)

        if self._ignore_depth > 0:
            if tag in _IGNORED_TAGS:
                self._ignore_depth += 1
            return
        if tag in _IGNORED_TAGS:
            self._ignore_depth = 1
            return

        if tag in {"p", "div", "br", "li", "tr", "dt", "dd", "pre", "h1", "h2", "h3", "h4"}:
            self._page_lines.append("\n")

        cls = attrs.get("class", "")
        has_msg_attr = any(
            k in attrs for k in ("data-message-id", "data-msgid", "data-in-reply-to", "data-references")
        )
        is_msg_container = (not is_void) and (
            has_msg_attr
            or (tag in {"article", "section", "div", "li", "tr"} and bool(_MAIL_CONTAINER_CLASS_RE.search(cls)))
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
            if self._tag_stack and self._tag_stack[-1] == tag:
                self._tag_stack.pop()
            return

        if tag in self._tag_stack:
            close_idx = len(self._tag_stack) - 1 - self._tag_stack[::-1].index(tag)
            closed_depth = close_idx + 1
        else:
            close_idx = None
            closed_depth = len(self._tag_stack) + 1

        if self._active_msg is not None:
            if self._sub_role is not None and closed_depth <= self._sub_depth:
                text = nfc(re.sub(r"\s+", " ", "".join(self._sub_buf)).strip())
                if text:
                    if self._sub_role == "body":
                        self._active_msg["body_parts"].append(text)
                    elif not self._active_msg.get(self._sub_role):
                        self._active_msg[self._sub_role] = text
                self._sub_role = None
                self._sub_buf = []

            if closed_depth <= self._active_depth:
                self._finalize_active_message()
                self._active_msg = None
                self._active_depth = 0

        if close_idx is not None:
            del self._tag_stack[close_idx:]

    def handle_data(self, data: str) -> None:
        if self._ignore_depth > 0 or not data:
            return
        self._page_lines.append(data)
        if self._active_msg is not None:
            self._active_msg["raw_lines"].append(data)
            if self._sub_role is not None:
                self._sub_buf.append(data)

    def _finalize_active_message(self) -> None:
        assert self._active_msg is not None
        msg = self._active_msg
        raw_text = nfc("".join(msg["raw_lines"]))
        body_lines: list[str] = []
        for line in raw_text.splitlines():
            clean = line.strip()
            if not clean:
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
        body = "\n".join(msg["body_parts"]).strip() if msg["body_parts"] else "\n".join(body_lines).strip()
        msg["body"] = body
        self.messages.append(msg)

    def fallback_plain_header_messages(self) -> list[dict[str, Any]]:
        """Extract single/plain-text RFC 5322 header blocks if no container elements matched."""
        text = nfc("".join(self._page_lines))
        cur: dict[str, Any] = {}
        body_lines: list[str] = []
        found: list[dict[str, Any]] = []
        seen_header = False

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


def _order_thread_messages(normalized: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Order thread deterministically: parent->child (In-Reply-To/References) + timestamp + appearance."""
    n = len(normalized)
    if n <= 1:
        return list(normalized)

    def _sort_key(idx: int) -> tuple[int, float, int]:
        m = normalized[idx]
        return (
            0 if m["timestamp"] is not None else 1,
            m["timestamp"] if m["timestamp"] is not None else 0.0,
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
        # Respect explicit timestamps if both messages have valid timestamps contradicting the link.
        p_ts = normalized[parent]["timestamp"]
        c_ts = normalized[child]["timestamp"]
        if p_ts is not None and c_ts is not None and p_ts > c_ts:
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

    return [normalized[i] for i in ordered_indices]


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
        "reply_headers": build_reply_headers(latest),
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
