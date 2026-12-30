"""Pure-stdlib HTML distillation and WHATWG form discovery (html.parser)."""
from __future__ import annotations

from collections import Counter
from html.parser import HTMLParser
import re
from typing import Any
import urllib.parse

from ._runner import nfc

_IGNORED_TAGS = frozenset({"script", "style", "noscript", "svg", "template"})
_VOID_TAGS = frozenset({
    "area", "base", "br", "col", "embed", "hr", "img", "input",
    "link", "meta", "param", "source", "track", "wbr",
})
_BLOCK_TAGS = frozenset({
    "p", "div", "section", "article", "header", "footer", "main", "aside", "nav",
    "h1", "h2", "h3", "h4", "h5", "h6", "li", "tr", "br", "hr", "pre", "blockquote",
    "dt", "dd", "form", "fieldset", "legend", "table",
})
_ALERT_CLASS_RE = re.compile(
    r"(?:^|[\s_-])(error|danger|alert|flash|warning|invalid|notice|success)(?:$|[\s_-])",
    re.IGNORECASE,
)
_INVALID_CLASS_RE = re.compile(r"(?:^|\s)(?:is-invalid|invalid|field-error|input-error)(?:\s|$)", re.I)
_NEXT_TEXT_RE = re.compile(
    r"^(?:(?:trang\s+sau|tiếp(?:\s+theo)?|sau|next(?:\s+page)?)(?:\s*[›»→>]+)?|[›»→>]+)$",
    re.I,
)
_PREV_TEXT_RE = re.compile(
    r"^(?:(?:[‹«←<]+\s*)?(?:trang\s+trước|trước|prev(?:ious)?(?:\s+page)?)|[‹«←<]+)$",
    re.I,
)
_FIRST_TEXT_RE = re.compile(r"^(?:trang\s+đầu|đầu|first)$", re.I)
_LAST_TEXT_RE = re.compile(r"^(?:trang\s+cuối|cuối|last)$", re.I)
_PAGINATION_QUERY_KEYS = ("page", "p", "trang", "offset", "cursor", "after")
_WS_RE = re.compile(r"[ \t\r\f\v]+")
_ANY_WS_RE = re.compile(r"\s+")
_DISABLED_CLASS_TOKENS = frozenset({"disabled", "is-disabled"})
_NON_NAVIGABLE_SCHEMES = ("javascript:", "mailto:", "tel:", "data:", "vbscript:")


def _is_disabled_element(attrs: dict[str, str]) -> bool:
    if "disabled" in attrs:
        return True
    if attrs.get("aria-disabled", "").strip().lower() == "true":
        return True
    cls_tokens = attrs.get("class", "").lower().split()
    return any(tok in _DISABLED_CLASS_TOKENS for tok in cls_tokens)


def _is_non_navigable_href(raw_href: str, resolved_href: str) -> bool:
    raw = (raw_href or "").strip()
    if not raw or raw.startswith("#"):
        return True
    if raw.lower().startswith(_NON_NAVIGABLE_SCHEMES):
        return True
    scheme = urllib.parse.urlsplit(resolved_href).scheme.lower()
    return scheme not in {"http", "https"}


def _infer_pagination_from_query(page_url: str, href: str) -> str | None:
    cur = urllib.parse.urlsplit(page_url)
    nxt = urllib.parse.urlsplit(href)
    if (
        cur.scheme.lower() != nxt.scheme.lower()
        or cur.netloc.lower() != nxt.netloc.lower()
        or (cur.path or "/") != (nxt.path or "/")
    ):
        return None
    if not nxt.query:
        return None
    cur_pairs = urllib.parse.parse_qsl(cur.query, keep_blank_values=True)
    nxt_pairs = urllib.parse.parse_qsl(nxt.query, keep_blank_values=True)
    cur_q = dict(cur_pairs)
    nxt_q = dict(nxt_pairs)

    def _other_params_match(active_key: str) -> bool:
        return (
            Counter((k, v) for k, v in cur_pairs if k != active_key)
            == Counter((k, v) for k, v in nxt_pairs if k != active_key)
        )

    for key in ("page", "p", "trang"):
        if key in nxt_q and nxt_q[key].isdigit() and _other_params_match(key):
            nxt_num = int(nxt_q[key])
            cur_num = int(cur_q[key]) if cur_q.get(key, "").isdigit() else 1
            if nxt_num == cur_num + 1:
                return "next"
            if nxt_num == cur_num - 1 and cur_num > 1:
                return "prev"
    if "offset" in nxt_q and nxt_q["offset"].isdigit() and _other_params_match("offset"):
        nxt_off = int(nxt_q["offset"])
        cur_off = int(cur_q["offset"]) if cur_q.get("offset", "").isdigit() else 0
        if nxt_off > cur_off:
            return "next"
        if nxt_off < cur_off:
            return "prev"
    for key in ("cursor", "after"):
        if nxt_q.get(key) and nxt_q.get(key) != cur_q.get(key) and _other_params_match(key):
            return "next"
    return None


def _clean(text: str) -> str:
    return nfc(_ANY_WS_RE.sub(" ", text).strip())


def _attrs_dict(attrs: list[tuple[str, str | None]]) -> dict[str, str]:
    out: dict[str, str] = {}
    for k, v in attrs:
        if not k:
            continue
        lk = k.lower()
        out[lk] = "" if v is None else nfc(v)
    return out


class _PageParser(HTMLParser):
    def __init__(self, page_url: str) -> None:
        super().__init__(convert_charrefs=True)
        self.page_url = page_url
        self.base_url = page_url
        self._base_seen = False

        self._ignore_depth = 0
        self._tag_stack: list[str] = []
        self._disabled_depths: list[int] = []

        self._in_title = False
        self._title_parts: list[str] = []
        self._text_chunks: list[str] = []

        self._alert_stack: list[tuple[int, list[str]]] = []
        self.alerts: list[str] = []
        self.invalid_fields: list[str] = []
        self.has_password_input = False

        self._in_link: dict[str, Any] | None = None
        self.links: list[dict[str, str]] = []
        self.pagination: list[dict[str, str]] = []

        self._table_stack: list[dict[str, Any]] = []
        self.tables: list[dict[str, Any]] = []

        self._fieldset_stack: list[dict[str, Any]] = []
        self._current_form: dict[str, Any] | None = None
        self.forms: list[dict[str, Any]] = []
        self._detached_controls: list[tuple[str, str, dict[str, Any]]] = []

        self._current_select: dict[str, Any] | None = None
        self._optgroup_disabled = False
        self._current_option: dict[str, Any] | None = None
        self._current_textarea: dict[str, Any] | None = None
        self._current_button: dict[str, Any] | None = None

        self._label_for: dict[str, str] = {}
        self._current_label: dict[str, Any] | None = None

    def _is_fieldset_disabled(self) -> bool:
        for fs in self._fieldset_stack:
            if fs["disabled"] and fs["first_legend_depth"] is None:
                return True
        return False

    def _emit_inline_boundary(self) -> None:
        for _, buf in self._alert_stack:
            buf.append(" ")
        if self._in_link is not None:
            self._in_link["parts"].append(" ")
        if self._table_stack and self._table_stack[-1]["cur_cell"] is not None:
            self._table_stack[-1]["cur_cell"].append(" ")
        if self._current_label is not None and self._current_select is None and self._current_option is None:
            self._current_label["parts"].append(" ")
        if self._current_button is not None:
            self._current_button["parts"].append(" ")
        if self._current_option is not None:
            self._current_option["parts"].append(" ")

    def _resolve_url(self, rel: str | None) -> str:
        if not rel:
            return self.base_url
        return urllib.parse.urljoin(self.base_url, rel.strip())

    def _record_invalid(self, attrs: dict[str, str]) -> bool:
        cls = attrs.get("class", "")
        is_inv = attrs.get("aria-invalid", "").lower() == "true" or bool(_INVALID_CLASS_RE.search(cls))
        if is_inv:
            ident = attrs.get("name") or attrs.get("id")
            if ident and ident not in self.invalid_fields:
                self.invalid_fields.append(ident)
        return is_inv

    def _attach_control(self, kind: str, item: dict[str, Any], form_attr: str | None) -> None:
        if form_attr:
            self._detached_controls.append((form_attr, kind, item))
        elif self._current_form is not None:
            self._current_form[kind].append(item)

    def _close_option(self) -> None:
        if self._current_option is not None and self._current_select is not None:
            text = _clean("".join(self._current_option["parts"]))
            val = self._current_option["value"] if self._current_option["has_value_attr"] else text
            self._current_select["options"].append({
                "value": val,
                "text": text[:120],
                "selected": self._current_option["selected"],
                "disabled": self._current_option["disabled"],
            })
            self._current_option = None

    def _close_cell(self, tbl: dict[str, Any]) -> None:
        if tbl["cur_cell"] is not None and tbl["cur_row"] is not None:
            tbl["cur_row"]["cells"].append(_clean("".join(tbl["cur_cell"])))
            tbl["cur_cell"] = None

    def _close_row(self, tbl: dict[str, Any]) -> None:
        self._close_cell(tbl)
        if tbl["cur_row"] is not None:
            cells = tbl["cur_row"]["cells"]
            if cells:
                if tbl["cur_row"]["is_header"] and not tbl["headers"]:
                    tbl["headers"] = cells
                else:
                    tbl["rows"].append(cells)
            tbl["cur_row"] = None

    def _close_label(self) -> None:
        if self._current_label is None:
            return
        lbl_text = _clean("".join(self._current_label["parts"]))
        if lbl_text:
            if self._current_label["for"]:
                self._label_for[self._current_label["for"]] = lbl_text[:120]
            elif self._current_label["controls"]:
                ctrl = self._current_label["controls"][0]
                if not ctrl.get("label"):
                    ctrl["label"] = lbl_text[:120]
        self._current_label = None

    def handle_starttag(self, tag: str, attrs_list: list[tuple[str, str | None]]) -> None:
        tag = tag.lower()
        attrs = _attrs_dict(attrs_list)
        parent_tag = self._tag_stack[-1] if self._tag_stack else ""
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

        if tag == "base" and not self._base_seen and "href" in attrs and attrs["href"].strip():
            self.base_url = urllib.parse.urljoin(self.page_url, attrs["href"].strip())
            self._base_seen = True
            return

        if tag == "link" and "href" in attrs and attrs["href"].strip():
            raw_href = attrs["href"]
            href = self._resolve_url(raw_href)
            if not _is_disabled_element(attrs) and not _is_non_navigable_href(raw_href, href):
                rel_tokens = set(attrs.get("rel", "").lower().split())
                for rel_key, kind in (("next", "next"), ("prev", "prev"), ("previous", "prev"), ("first", "first"), ("last", "last")):
                    if rel_key in rel_tokens:
                        if not any(p["kind"] == kind and p["href"] == href for p in self.pagination):
                            self.pagination.append({"kind": kind, "text": rel_key, "href": href})
            return

        if tag == "title":
            self._in_title = True
            return

        if not is_void and tag != "fieldset" and _is_disabled_element(attrs):
            self._disabled_depths.append(depth)

        if tag in _BLOCK_TAGS:
            self._text_chunks.append("\n")
            self._emit_inline_boundary()
        elif tag in {"th", "td"}:
            self._text_chunks.append(" ")
            self._emit_inline_boundary()

        role = attrs.get("role", "").lower()
        aria_live = attrs.get("aria-live", "").lower()
        cls = attrs.get("class", "")
        if not is_void and (
            role in {"alert", "status"}
            or aria_live in {"polite", "assertive"}
            or _ALERT_CLASS_RE.search(cls)
        ):
            self._alert_stack.append((depth, []))

        if tag == "a" and "href" in attrs:
            raw_href = attrs["href"]
            href = self._resolve_url(raw_href)
            is_disabled = (
                _is_disabled_element(attrs)
                or bool(self._disabled_depths)
                or self._is_fieldset_disabled()
            )
            self._in_link = {
                "href": href,
                "rel": attrs.get("rel", "").lower(),
                "parts": [],
                "disabled": is_disabled,
                "non_navigable": _is_non_navigable_href(raw_href, href),
            }

        if tag == "table":
            self._table_stack.append({
                "headers": [],
                "rows": [],
                "cur_row": None,
                "cur_cell": None,
                "in_thead": False,
            })
        elif self._table_stack:
            tbl = self._table_stack[-1]
            if tag == "thead":
                self._close_row(tbl)
                tbl["in_thead"] = True
            elif tag in {"tbody", "tfoot"}:
                self._close_row(tbl)
                tbl["in_thead"] = False
            elif tag == "tr":
                self._close_row(tbl)
                tbl["cur_row"] = {"is_header": tbl["in_thead"], "cells": []}
            elif tag in {"th", "td"}:
                if tbl["cur_row"] is None:
                    tbl["cur_row"] = {"is_header": tbl["in_thead"], "cells": []}
                else:
                    self._close_cell(tbl)
                if tag == "th":
                    tbl["cur_row"]["is_header"] = True
                tbl["cur_cell"] = []

        if tag == "label":
            self._close_label()
            self._current_label = {"for": attrs.get("for", ""), "parts": [], "controls": []}

        if tag == "form":
            raw_action = attrs.get("action")
            action = self._resolve_url(raw_action) if raw_action is not None and raw_action.strip() else self.page_url
            method = (attrs.get("method") or "GET").strip().upper() or "GET"
            enctype = (attrs.get("enctype") or "application/x-www-form-urlencoded").strip().lower()
            form_obj: dict[str, Any] = {
                "index": len(self.forms),
                "id": attrs.get("id", ""),
                "name": attrs.get("name", ""),
                "action": action,
                "method": method,
                "enctype": enctype,
                "fields": [],
                "submitters": [],
            }
            self.forms.append(form_obj)
            self._current_form = form_obj
            return

        if tag == "fieldset":
            self._fieldset_stack.append({
                "depth": depth,
                "disabled": "disabled" in attrs,
                "seen_legend": False,
                "first_legend_depth": None,
            })
            return

        if tag == "legend" and self._fieldset_stack:
            fs = self._fieldset_stack[-1]
            if parent_tag == "fieldset" and not fs["seen_legend"]:
                fs["seen_legend"] = True
                fs["first_legend_depth"] = depth
            return

        if tag == "input":
            itype = (attrs.get("type") or "text").strip().lower()
            if itype == "password":
                self.has_password_input = True
            disabled = ("disabled" in attrs) or self._is_fieldset_disabled()
            is_inv = self._record_invalid(attrs)
            form_attr = attrs.get("form") or None
            if itype in {"submit", "image"}:
                sub = {
                    "tag": "input",
                    "type": itype,
                    "name": attrs.get("name", ""),
                    "value": attrs.get("value", ""),
                    "text": attrs.get("value", "") or attrs.get("alt", ""),
                    "disabled": disabled,
                    "formaction": self._resolve_url(attrs["formaction"]) if attrs.get("formaction") else None,
                    "formmethod": attrs["formmethod"].strip().upper() if attrs.get("formmethod") else None,
                    "formenctype": attrs["formenctype"].strip().lower() if attrs.get("formenctype") else None,
                }
                self._attach_control("submitters", sub, form_attr)
                return
            if itype in {"button", "reset"}:
                return
            field_obj: dict[str, Any] = {
                "tag": "input",
                "type": itype,
                "name": attrs.get("name", ""),
                "id": attrs.get("id", ""),
                "value": attrs["value"] if "value" in attrs else ("on" if itype in {"checkbox", "radio"} else ""),
                "has_value_attr": "value" in attrs,
                "checked": "checked" in attrs,
                "disabled": disabled,
                "readonly": "readonly" in attrs,
                "required": "required" in attrs,
                "placeholder": attrs.get("placeholder", ""),
                "aria_invalid": is_inv,
            }
            if itype != "hidden" and self._current_label is not None and not self._current_label["for"]:
                self._current_label["controls"].append(field_obj)
            self._attach_control("fields", field_obj, form_attr)
            return

        if tag == "textarea":
            disabled = ("disabled" in attrs) or self._is_fieldset_disabled()
            is_inv = self._record_invalid(attrs)
            self._current_textarea = {
                "tag": "textarea",
                "type": "textarea",
                "name": attrs.get("name", ""),
                "id": attrs.get("id", ""),
                "parts": [],
                "disabled": disabled,
                "readonly": "readonly" in attrs,
                "required": "required" in attrs,
                "placeholder": attrs.get("placeholder", ""),
                "aria_invalid": is_inv,
                "_form_attr": attrs.get("form") or None,
            }
            if self._current_label is not None and not self._current_label["for"]:
                self._current_label["controls"].append(self._current_textarea)
            return

        if tag == "select":
            disabled = ("disabled" in attrs) or self._is_fieldset_disabled()
            is_inv = self._record_invalid(attrs)
            self._current_select = {
                "tag": "select",
                "type": "select",
                "name": attrs.get("name", ""),
                "id": attrs.get("id", ""),
                "multiple": "multiple" in attrs,
                "disabled": disabled,
                "readonly": False,
                "required": "required" in attrs,
                "options": [],
                "aria_invalid": is_inv,
                "_form_attr": attrs.get("form") or None,
            }
            if self._current_label is not None and not self._current_label["for"]:
                self._current_label["controls"].append(self._current_select)
            self._optgroup_disabled = False
            return

        if tag == "optgroup" and self._current_select is not None:
            self._close_option()
            self._optgroup_disabled = "disabled" in attrs
            return

        if tag == "option" and self._current_select is not None:
            self._close_option()
            self._current_option = {
                "has_value_attr": "value" in attrs,
                "value": attrs.get("value", ""),
                "selected": "selected" in attrs,
                "disabled": ("disabled" in attrs) or self._optgroup_disabled,
                "parts": [],
            }
            return

        if tag == "button":
            btype = (attrs.get("type") or "submit").strip().lower()
            disabled = ("disabled" in attrs) or self._is_fieldset_disabled()
            self._current_button = {
                "tag": "button",
                "type": btype,
                "name": attrs.get("name", ""),
                "value": attrs.get("value", ""),
                "parts": [],
                "disabled": disabled,
                "formaction": self._resolve_url(attrs["formaction"]) if attrs.get("formaction") else None,
                "formmethod": attrs["formmethod"].strip().upper() if attrs.get("formmethod") else None,
                "formenctype": attrs["formenctype"].strip().lower() if attrs.get("formenctype") else None,
                "_form_attr": attrs.get("form") or None,
            }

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

        if tag == "title":
            self._in_title = False
        elif tag in _BLOCK_TAGS:
            self._text_chunks.append("\n")
            self._emit_inline_boundary()
        elif tag in {"th", "td"}:
            self._text_chunks.append(" ")
            self._emit_inline_boundary()

        while self._alert_stack and self._alert_stack[-1][0] >= closed_depth:
            _, parts = self._alert_stack.pop()
            msg = _clean("".join(parts))
            if msg and msg not in self.alerts:
                self.alerts.append(msg[:300])

        if tag == "a" and self._in_link is not None:
            text = _clean("".join(self._in_link["parts"]))
            href = self._in_link["href"]
            rel = self._in_link["rel"]
            entry = {"text": text[:120], "href": href}
            if rel:
                entry["rel"] = rel
            self.links.append(entry)
            if not self._in_link["disabled"] and not self._in_link["non_navigable"]:
                rel_tokens = set(rel.split())
                kind: str | None = None
                if "next" in rel_tokens or _NEXT_TEXT_RE.match(text):
                    kind = "next"
                elif "prev" in rel_tokens or "previous" in rel_tokens or _PREV_TEXT_RE.match(text):
                    kind = "prev"
                elif "first" in rel_tokens or _FIRST_TEXT_RE.match(text):
                    kind = "first"
                elif "last" in rel_tokens or _LAST_TEXT_RE.match(text):
                    kind = "last"
                else:
                    kind = _infer_pagination_from_query(self.page_url, href)
                if kind and not any(p["kind"] == kind and p["href"] == href for p in self.pagination):
                    self.pagination.append({"kind": kind, "text": text[:40], "href": href})
            self._in_link = None

        if self._table_stack:
            tbl = self._table_stack[-1]
            if tag in {"th", "td"}:
                self._close_cell(tbl)
            elif tag == "tr":
                self._close_row(tbl)
            elif tag == "thead":
                self._close_row(tbl)
                tbl["in_thead"] = False
            elif tag in {"tbody", "tfoot"}:
                self._close_row(tbl)
            elif tag == "table":
                self._close_row(tbl)
                finished = self._table_stack.pop()
                if finished["headers"] or finished["rows"]:
                    self.tables.append({"headers": finished["headers"], "rows": finished["rows"]})

        if tag == "label":
            self._close_label()

        if tag == "option":
            self._close_option()
        elif tag == "optgroup":
            self._close_option()
            self._optgroup_disabled = False
        elif tag == "select" and self._current_select is not None:
            self._close_option()
            form_attr = self._current_select.pop("_form_attr")
            self._attach_control("fields", self._current_select, form_attr)
            self._current_select = None
        elif tag == "textarea" and self._current_textarea is not None:
            form_attr = self._current_textarea.pop("_form_attr")
            self._current_textarea["value"] = nfc("".join(self._current_textarea.pop("parts")))
            self._attach_control("fields", self._current_textarea, form_attr)
            self._current_textarea = None
        elif tag == "button" and self._current_button is not None:
            form_attr = self._current_button.pop("_form_attr")
            self._current_button["text"] = _clean("".join(self._current_button.pop("parts")))
            if self._current_button["type"] == "submit":
                self._attach_control("submitters", self._current_button, form_attr)
            self._current_button = None
        elif tag == "form":
            self._current_form = None

        for fs in self._fieldset_stack:
            if fs["first_legend_depth"] is not None and fs["first_legend_depth"] >= closed_depth:
                fs["first_legend_depth"] = None
        while self._fieldset_stack and self._fieldset_stack[-1]["depth"] >= closed_depth:
            self._fieldset_stack.pop()
        while self._disabled_depths and self._disabled_depths[-1] >= closed_depth:
            self._disabled_depths.pop()

        if close_idx is not None:
            del self._tag_stack[close_idx:]

    def handle_data(self, data: str) -> None:
        if self._ignore_depth > 0 or not data:
            return
        if self._in_title:
            self._title_parts.append(data)
            return
        if self._current_textarea is not None:
            self._current_textarea["parts"].append(data)
            return
        if self._current_option is not None:
            self._current_option["parts"].append(data)
        if self._current_button is not None:
            self._current_button["parts"].append(data)
        if self._in_link is not None:
            self._in_link["parts"].append(data)
        if self._current_label is not None and self._current_select is None and self._current_option is None:
            self._current_label["parts"].append(data)
        if self._table_stack and self._table_stack[-1]["cur_cell"] is not None:
            self._table_stack[-1]["cur_cell"].append(data)
        for _, buf in self._alert_stack:
            buf.append(data)
        self._text_chunks.append(data)

    def finalize(self) -> None:
        self._close_label()
        while self._table_stack:
            tbl = self._table_stack.pop()
            self._close_row(tbl)
            if tbl["headers"] or tbl["rows"]:
                self.tables.append({"headers": tbl["headers"], "rows": tbl["rows"]})
        by_id = {f["id"]: f for f in self.forms if f.get("id")}
        for form_id, kind, item in self._detached_controls:
            target = by_id.get(form_id)
            if target is not None:
                target[kind].append(item)
        for form in self.forms:
            for field in form["fields"]:
                fid = field.get("id")
                if fid and fid in self._label_for:
                    field["label"] = self._label_for[fid]


def _compact_form_hints(forms: list[dict[str, Any]], detail: str) -> list[dict[str, Any]]:
    max_fields = 80 if detail == "full" else 30
    max_options = 40 if detail == "full" else 12
    hints: list[dict[str, Any]] = []
    for f in forms:
        compact_fields = []
        for fld in f["fields"][:max_fields]:
            item: dict[str, Any] = {"name": fld.get("name", ""), "type": fld.get("type", "text")}
            if fld.get("label"):
                item["label"] = fld["label"]
            if fld.get("required"):
                item["required"] = True
            if fld.get("readonly"):
                item["readonly"] = True
            if fld.get("disabled"):
                item["disabled"] = True
            if fld.get("type") in {"checkbox", "radio"}:
                item["checked"] = bool(fld.get("checked"))
                item["value"] = fld.get("value", "on")
            elif fld.get("type") == "select":
                opts = fld.get("options", [])
                item["multiple"] = bool(fld.get("multiple"))
                item["options"] = [
                    {
                        "value": o["value"],
                        "text": o["text"],
                        **({"selected": True} if o.get("selected") else {}),
                        **({"disabled": True} if o.get("disabled") else {}),
                    }
                    for o in opts[:max_options]
                ]
                if len(opts) > max_options:
                    item["options_truncated"] = True
            elif fld.get("value"):
                item["value"] = str(fld["value"])[:120]
            compact_fields.append(item)
        submitters = [
            {
                "name": s.get("name", ""),
                "value": s.get("value", ""),
                "text": s.get("text", ""),
                **({"disabled": True} if s.get("disabled") else {}),
                **({"formaction": s["formaction"]} if s.get("formaction") else {}),
                **({"formmethod": s["formmethod"]} if s.get("formmethod") else {}),
            }
            for s in f["submitters"][:10]
        ]
        hints.append({
            "index": f["index"],
            "id": f["id"],
            "action": f["action"],
            "method": f["method"],
            "enctype": f["enctype"],
            "fields": compact_fields,
            "submitters": submitters,
            **({"fields_truncated": True} if len(f["fields"]) > max_fields else {}),
        })
    return hints


def distill_html(
    html_text: str,
    page_url: str,
    *,
    max_chars: int = 4000,
    detail: str = "compact",
) -> dict[str, Any]:
    """Distill HTML into compact NFC-normalized text, alerts, tables, links, and forms."""
    parser = _PageParser(page_url)
    parser.feed(html_text)
    parser.close()
    parser.finalize()

    title = _clean("".join(parser._title_parts))
    raw_lines = [line.strip() for line in "".join(parser._text_chunks).splitlines()]
    normalized_text = nfc("\n".join(_WS_RE.sub(" ", ln) for ln in raw_lines if ln))
    text_truncated = len(normalized_text) > max_chars
    text_preview = normalized_text[:max_chars]

    max_links = 60 if detail == "full" else 25
    max_tables = 10 if detail == "full" else 5
    max_rows = 40 if detail == "full" else 15

    dedup_links: list[dict[str, str]] = []
    seen_links: set[tuple[str, str]] = set()
    for lnk in parser.links:
        key = (lnk["href"], lnk["text"])
        if key not in seen_links:
            seen_links.add(key)
            dedup_links.append(lnk)
            if len(dedup_links) >= max_links:
                break

    compact_tables = []
    for tbl in parser.tables[:max_tables]:
        rows = tbl["rows"][:max_rows]
        compact_tables.append({
            "headers": tbl["headers"][:20],
            "rows": [r[:20] for r in rows],
            "truncated": len(tbl["rows"]) > max_rows,
        })

    return {
        "base_url": parser.base_url,
        "title": title,
        "text_preview": text_preview,
        "text_truncated": text_truncated,
        "alerts": parser.alerts[:15],
        "invalid_fields": parser.invalid_fields[:30],
        "tables": compact_tables,
        "links": dedup_links,
        "pagination": parser.pagination[:10],
        "forms": _compact_form_hints(parser.forms, detail),
        "has_password_input": parser.has_password_input,
        "_parsed_forms": parser.forms,
    }
