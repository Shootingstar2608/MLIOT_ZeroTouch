"""In-container calculation for sales reports based on observed HTML tables."""

from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime
from html.parser import HTMLParser
import json
from pathlib import Path
import re
import tempfile
import time
import unicodedata
from urllib.parse import urljoin, urlsplit

_SALES_VOID_TAGS = frozenset({
    "area", "base", "br", "col", "embed", "hr", "img", "input",
    "link", "meta", "param", "source", "track", "wbr",
})
_SALES_IGNORED_TAGS = frozenset({"script", "style", "template"})
_SALES_CELL_BREAK_TAGS = frozenset({"br", "p", "div", "li", "hr"})
_SALES_DISABLED_CLASSES = frozenset({"disabled", "is-disabled"})
_SALES_NON_NAVIGABLE_SCHEMES = ("javascript:", "mailto:", "tel:", "data:", "vbscript:")
_SALES_NEXT_TEXT_RE = re.compile(
    r"^(?:(?:trang\s+sau|tiếp(?:\s+theo)?|sau|next(?:\s+page)?)(?:\s*[›»→>]+)?|[›»→>]+)$",
    re.IGNORECASE,
)


def _sales_nfc(text):
    return unicodedata.normalize("NFC", text)


def _sales_is_disabled(attrs):
    if "disabled" in attrs:
        return True
    if attrs.get("aria-disabled", "").strip().lower() == "true":
        return True
    return any(tok in _SALES_DISABLED_CLASSES for tok in attrs.get("class", "").lower().split())


def _sales_is_non_navigable(href):
    raw = (href or "").strip()
    if not raw or raw.startswith("#"):
        return True
    return raw.lower().startswith(_SALES_NON_NAVIGABLE_SCHEMES)


class SalesTables(HTMLParser):
    def __init__(self, html):
        super().__init__(convert_charrefs=True)
        self.tables = []
        self.links = []
        self.next_href = None
        self.base_href = None
        self._table_stack = []
        self._tag_stack = []
        self._disabled_depths = []
        self._ignore_depth = 0
        self.anchor = None
        self.feed(html)
        self.close()

    def _close_cell(self, tbl):
        if tbl["cur_cell"] is not None and tbl["cur_row"] is not None:
            cell_text = _sales_nfc(" ".join("".join(tbl["cur_cell"]).split()))
            tbl["cur_row"][0].append(cell_text)
            tbl["cur_cell"] = None

    def _close_row(self, tbl):
        self._close_cell(tbl)
        if tbl["cur_row"] is not None:
            cells, links = tbl["cur_row"]
            if cells or links:
                tbl["rows"].append((cells, links))
            tbl["cur_row"] = None

    def _close_table(self):
        if not self._table_stack:
            return
        tbl = self._table_stack.pop()
        self._close_row(tbl)
        if tbl["rows"]:
            self.tables.append(tbl["rows"])
            if self._table_stack:
                parent = self._table_stack[-1]
                if parent["cur_cell"] is not None:
                    for row_cells, row_links in tbl["rows"]:
                        for cell_val in row_cells:
                            if cell_val:
                                parent["cur_cell"].append(" ")
                                parent["cur_cell"].append(cell_val)
                                parent["cur_cell"].append(" ")
                        if parent["cur_row"] is not None:
                            parent["cur_row"][1].extend(row_links)

    def _close_anchor(self):
        if self.anchor is None:
            return
        href, rel, disabled, non_navigable, text_parts = self.anchor
        self.anchor = None
        label = _sales_nfc(" ".join("".join(text_parts).split()))
        self.links.append((label, href))
        if self._table_stack and self._table_stack[-1]["cur_row"] is not None:
            self._table_stack[-1]["cur_row"][1].append(href)
        if not disabled and not non_navigable and self.next_href is None:
            rel_tokens = set(rel.split())
            if "next" in rel_tokens or _SALES_NEXT_TEXT_RE.match(label):
                self.next_href = href

    def handle_data(self, data):
        if self._ignore_depth > 0 or not data:
            return
        if self._table_stack and self._table_stack[-1]["cur_cell"] is not None:
            self._table_stack[-1]["cur_cell"].append(data)
        if self.anchor is not None:
            self.anchor[4].append(data)

    def handle_starttag(self, tag, attrs_list):
        tag = tag.lower()
        if self._ignore_depth > 0:
            if tag in _SALES_IGNORED_TAGS:
                self._ignore_depth += 1
            return
        if tag in _SALES_IGNORED_TAGS:
            self._ignore_depth = 1
            return

        attrs = {k.lower(): ("" if v is None else v) for k, v in attrs_list if k}
        is_void = tag in _SALES_VOID_TAGS
        if not is_void:
            self._tag_stack.append(tag)
        depth = len(self._tag_stack)

        if not is_void and _sales_is_disabled(attrs):
            self._disabled_depths.append(depth)

        if tag == "base" and self.base_href is None and "href" in attrs:
            self.base_href = attrs["href"].strip()
            return

        if tag == "link" and "href" in attrs:
            raw_href = attrs["href"].strip()
            rel_tokens = set(attrs.get("rel", "").lower().split())
            if (
                "next" in rel_tokens
                and self.next_href is None
                and not _sales_is_disabled(attrs)
                and not _sales_is_non_navigable(raw_href)
            ):
                self.next_href = raw_href
            return

        if tag == "table":
            self._table_stack.append({"rows": [], "cur_row": None, "cur_cell": None})
            return

        if self._table_stack:
            tbl = self._table_stack[-1]
            if tag in {"thead", "tbody", "tfoot"}:
                self._close_row(tbl)
            elif tag == "tr":
                self._close_row(tbl)
                tbl["cur_row"] = ([], [])
            elif tag in {"td", "th"}:
                if tbl["cur_row"] is None:
                    tbl["cur_row"] = ([], [])
                else:
                    self._close_cell(tbl)
                tbl["cur_cell"] = []
            elif tag in _SALES_CELL_BREAK_TAGS and tbl["cur_cell"] is not None:
                tbl["cur_cell"].append(" ")

        if tag == "a" and "href" in attrs:
            raw_href = attrs["href"].strip()
            if raw_href:
                self._close_anchor()
                is_disabled = _sales_is_disabled(attrs) or bool(self._disabled_depths)
                self.anchor = (
                    raw_href,
                    attrs.get("rel", "").lower(),
                    is_disabled,
                    _sales_is_non_navigable(raw_href),
                    [],
                )

    def handle_endtag(self, tag):
        tag = tag.lower()
        if tag in _SALES_VOID_TAGS:
            return
        if self._ignore_depth > 0:
            if tag in _SALES_IGNORED_TAGS:
                self._ignore_depth -= 1
            return

        if tag in self._tag_stack:
            close_idx = len(self._tag_stack) - 1 - self._tag_stack[::-1].index(tag)
            closed_depth = close_idx + 1
        else:
            close_idx = None
            closed_depth = len(self._tag_stack) + 1

        if tag == "a":
            self._close_anchor()
        elif self._table_stack:
            tbl = self._table_stack[-1]
            if tag in {"td", "th"}:
                self._close_cell(tbl)
            elif tag == "tr":
                self._close_row(tbl)
            elif tag in {"thead", "tbody", "tfoot"}:
                self._close_row(tbl)
            elif tag == "table":
                self._close_table()
            elif tag in _SALES_CELL_BREAK_TAGS and tbl["cur_cell"] is not None:
                tbl["cur_cell"].append(" ")

        while self._disabled_depths and self._disabled_depths[-1] >= closed_depth:
            self._disabled_depths.pop()
        if close_idx is not None:
            del self._tag_stack[close_idx:]

    def handle_startendtag(self, tag, attrs):
        self.handle_starttag(tag, attrs)
        self.handle_endtag(tag)

    def close(self):
        super().close()
        self._close_anchor()
        while self._table_stack:
            self._close_table()

    def records(self, *columns):
        for table in self.tables:
            if table and all(column in table[0][0] for column in columns):
                headers = table[0][0]
                rows = []
                for cells, links in table[1:]:
                    if len(cells) != len(headers):
                        raise ValueError("Table row does not match its headers.")
                    rows.append((dict(zip(headers, cells)), links))
                return rows
        raise ValueError("Required table columns are missing: " + ", ".join(columns))


def _sales_amount(text):
    cleaned = re.sub(r"[\s\u00a0]+", " ", _sales_nfc(text)).strip()
    amount = re.fullmatch(
        r"([0-9]+|[0-9]{1,3}(?:\.[0-9]{3})+|[0-9]{1,3}(?:,[0-9]{3})+|[0-9]{1,3}(?: [0-9]{3})+)\s*(?:₫|đ|vnd)?",
        cleaned,
        re.IGNORECASE,
    )
    if not amount:
        raise ValueError("Unrecognized money or quantity format.")
    return int(re.sub(r"[., ]", "", amount[1]))


def _sales_date(text):
    raw = _sales_nfc(text).strip()
    if not raw:
        raise ValueError("Empty date value.")
    candidate = raw[:-1] + "+00:00" if raw.endswith(("Z", "z")) else raw
    return datetime.fromisoformat(candidate).date()


def _sales_origin_key(parts):
    scheme = parts.scheme.lower()
    host = (parts.hostname or "").lower()
    port = parts.port if parts.port is not None else (443 if scheme == "https" else 80)
    return (scheme, host, port)


def _sales_canonical_url(url):
    p = urlsplit(url)
    path = p.path or "/"
    return f"{p.scheme.lower()}://{p.netloc.lower()}{path}" + (f"?{p.query}" if p.query else "")


def run_sales_report(spec, fetch):
    """Resolve document-visible links, then calculate only the requested figures."""
    metrics = spec["metrics"]
    if len({metric["key"] for metric in metrics}) != len(metrics):
        raise ValueError("Report keys must be unique.")
    as_of = _sales_date(spec["as_of"])
    close_day = spec["close_day"]
    eligible_tiers = set(spec["customer_tiers"])
    start = spec["start_url"]
    origin_key = _sales_origin_key(urlsplit(start))

    def resolve(page, href):
        target = urljoin(page, href.strip())
        parts = urlsplit(target)
        if (_sales_origin_key(parts) != origin_key
                or parts.username is not None or parts.password is not None):
            raise ValueError("Report link is outside the selected origin.")
        return target

    def fetch_paginated_records(first_url, *columns, max_pages=50):
        all_rows = []
        visited = set()
        current_url = first_url
        for _ in range(max_pages):
            canon = _sales_canonical_url(current_url)
            if canon in visited:
                break
            visited.add(canon)
            page_doc = SalesTables(fetch(current_url))
            page_base = urljoin(current_url, page_doc.base_href) if page_doc.base_href else current_url
            for row, anchors in page_doc.records(*columns):
                all_rows.append((row, anchors, page_base))
            if not page_doc.next_href:
                break
            next_url = resolve(page_base, page_doc.next_href)
            if _sales_canonical_url(next_url) in visited:
                break
            current_url = next_url
        return all_rows

    index = SalesTables(fetch(start))
    index_base = urljoin(start, index.base_href) if index.base_href else start
    links = dict(index.links)
    orders_url = resolve(index_base, links["Đơn hàng"])
    order_rows = fetch_paginated_records(
        orders_url,
        "Mã đơn", "Mã khách", "Hạng khách", "Kênh", "Trạng thái", "Ngày giao",
    )
    orders = {}
    for row, anchors, page_base in order_rows:
        if row["Trạng thái"] != spec["delivered_status"]:
            continue
        delivered = _sales_date(row["Ngày giao"])
        if delivered > as_of:
            continue
        identifier = row["Mã đơn"]
        detail_links = {resolve(page_base, href) for href in anchors
                        if urlsplit(href).path.rstrip("/").rsplit("/", 1)[-1] == identifier}
        if identifier in orders or len(detail_links) != 1:
            raise ValueError("Order detail links are ambiguous.")
        orders[identifier] = (delivered, row, detail_links.pop())

    def matching(metric, month, row):
        return metric["month"] == month and (not metric.get("channel") or metric["channel"] == row["Kênh"])

    detail_metrics = [m for m in metrics if m["kind"] != "delivered_count"]
    detail_ids = [identifier for identifier, (day, row, _) in orders.items()
                  if any(matching(m, day.isoformat()[:7], row) for m in detail_metrics)]

    def read_lines(identifier):
        table = SalesTables(fetch(orders[identifier][2])).records("SKU", "Đơn giá", "SL")
        return [(row["SKU"], _sales_amount(row["Đơn giá"]), _sales_amount(row["SL"])) for row, _ in table]

    with ThreadPoolExecutor(max_workers=6) as pool:
        lines = dict(zip(detail_ids, pool.map(read_lines, detail_ids)))

    refunds = []
    if any(m["kind"] in {"net_sales", "customer_above"} for m in metrics):
        refunds_url = resolve(index_base, links["Phiếu hoàn tiền"])
        for row, _, _ in fetch_paginated_records(refunds_url, "Đơn", "Số tiền", "Tạo lúc"):
            created = _sales_date(row["Tạo lúc"])
            if created > as_of or row["Đơn"] not in orders:
                continue
            day = orders[row["Đơn"]][0]
            closing = date(day.year + (day.month == 12), day.month % 12 + 1, close_day)
            month = (day if created <= closing else created).isoformat()[:7]
            refunds.append((month, row["Đơn"], _sales_amount(row["Số tiền"])))

    answers = {}
    for m in metrics:
        ids = [i for i, (day, row, _) in orders.items() if matching(m, day.isoformat()[:7], row)]
        if m["kind"] == "delivered_count":
            value = len(ids)
        elif m["kind"] == "top_sku":
            quantities = defaultdict(int)
            sales = defaultdict(int)
            for i in ids:
                for sku, price, quantity in lines[i]:
                    if price:
                        quantities[sku] += quantity
                        sales[sku] += price * quantity
            if not quantities:
                raise ValueError("No non-gift SKU in the requested period.")
            value = min(quantities, key=lambda sku: (-quantities[sku], -sales[sku], sku))
        else:
            totals = defaultdict(int)
            for i in ids:
                totals[i] += sum(price * quantity for _, price, quantity in lines[i])
            for month, i, amount in refunds:
                if matching(m, month, orders[i][1]):
                    totals[i] -= amount
            if m["kind"] == "net_sales":
                value = sum(totals.values())
            else:
                customers = defaultdict(int)
                for i, total in totals.items():
                    row = orders[i][1]
                    if row["Hạng khách"] in eligible_tiers:
                        customers[row["Mã khách"]] += total
                value = sorted(code for code, total in customers.items() if total > m["threshold"])
        answers[m["key"]] = value
    return answers, len(detail_ids)


def save_sales_report(path, answers):
    path = Path(path)
    if path.parent != Path("/app/output") or path.suffix != ".json":
        raise ValueError("Report output must be a JSON file directly under /app/output.")
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=path.parent, mode="w", encoding="utf-8", delete=False) as stream:
        json.dump(answers, stream, ensure_ascii=False)
        temporary = Path(stream.name)
    try:
        temporary.replace(path)
    finally:
        temporary.unlink(missing_ok=True)


def run_sales_spec(spec, request, validate):
    deadline = time.monotonic() + spec["timeout_sec"]
    base, _ = validate(spec["start_url"])
    if not base or base["host"].rstrip(".") == "gui.local":
        raise ValueError("Expected a report from an authorized Web origin.")
    source = Path(spec["cookie_file"]).resolve(strict=True)
    if not source.is_relative_to("/app") or not source.is_file():
        raise ValueError("Expected the task's session cookie file under /app.")
    with source.open(encoding="utf-8") as stream:
        cookie = stream.read(8193).strip()
    if not re.fullmatch(r"[^\r\n=]+=[^\r\n]+", cookie) or len(cookie) > 8192:
        raise ValueError("Session cookie file does not contain a cookie header.")

    with tempfile.TemporaryDirectory(prefix="team-agent-sales-") as cookie_dir:
        def fetch(url):
            remaining = deadline - time.monotonic()
            if remaining < 1:
                raise ValueError("Sales report ran out of time while reading the source.")
            result = request({
                "url": url,
                "method": "GET",
                "mode": "text",
                "allowed_hosts": [base["netloc_key"]],
                "allowed_schemes": [base["scheme"]],
                "follow_redirects": True,
                "max_redirects": 5,
                "headers": {"Cookie": cookie},
                "cookie_dir": cookie_dir,
                "timeout_sec": min(remaining, 8),
                "max_bytes": 4 * 1024 * 1024,
            })
            if (not result.get("ok") or result.get("status") != 200 or result.get("body_truncated")
                    or result.get("auth_required_suspected")):
                raise ValueError("Report source returned an incomplete or unsuccessful response.")
            return result["body_text"]

        answers, details = run_sales_report(spec, fetch)
    save_sales_report(spec["output_path"], answers)
    return {"ok": True, "output_path": spec["output_path"], "answers": answers, "detail_pages": details}
