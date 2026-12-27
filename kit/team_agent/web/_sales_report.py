"""In-container calculation for sales reports based on observed HTML tables."""

from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from datetime import date
from html.parser import HTMLParser
import json
from pathlib import Path
import re
import tempfile
import time
from urllib.parse import urljoin, urlsplit


class SalesTables(HTMLParser):
    def __init__(self, html):
        super().__init__(convert_charrefs=True)
        self.tables = []
        self.links = []
        self.table = self.row = self.cell = self.anchor = None
        self.feed(html)
        self.close()

    def handle_data(self, data):
        if self.cell is not None:
            self.cell.append(data)
        if self.anchor is not None:
            self.anchor[1].append(data)

    def handle_endtag(self, tag):
        if tag == "a" and self.anchor is not None:
            href, text = self.anchor
            self.links.append((" ".join("".join(text).split()), href))
            if self.row is not None:
                self.row[1].append(href)
            self.anchor = None
        elif tag in {"td", "th"} and self.cell is not None:
            self.row[0].append(" ".join("".join(self.cell).split()))
            self.cell = None
        elif tag == "tr" and self.row is not None:
            self.table.append(self.row)
            self.row = None
        elif tag == "table" and self.table is not None:
            self.tables.append(self.table)
            self.table = None

    def handle_startendtag(self, tag, attrs):
        self.handle_starttag(tag, attrs)
        self.handle_endtag(tag)

    def handle_starttag(self, tag, attrs):
        if tag == "table":
            self.table = []
        elif tag == "tr" and self.table is not None:
            self.row = ([], [])
        elif tag in {"td", "th"} and self.row is not None:
            self.cell = []
        elif tag == "a" and (href := dict(attrs).get("href")):
            self.anchor = (href, [])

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
    amount = re.fullmatch(r"([0-9]+|[0-9]{1,3}(?:\.[0-9]{3})+)\s*(?:₫|đ|VND)?", text)
    if not amount:
        raise ValueError("Unrecognized money or quantity format.")
    return int(amount[1].replace(".", ""))


def run_sales_report(spec, fetch):
    """Resolve document-visible links, then calculate only the requested figures."""
    metrics = spec["metrics"]
    if len({metric["key"] for metric in metrics}) != len(metrics):
        raise ValueError("Report keys must be unique.")
    as_of = date.fromisoformat(spec["as_of"])
    close_day = spec["close_day"]
    eligible_tiers = set(spec["customer_tiers"])
    start = spec["start_url"]
    origin = urlsplit(start)

    def resolve(page, href):
        target = urljoin(page, href)
        parts = urlsplit(target)
        if ((parts.scheme, parts.hostname, parts.port) != (origin.scheme, origin.hostname, origin.port)
                or parts.username is not None or parts.password is not None):
            raise ValueError("Report link is outside the selected origin.")
        return target

    index = SalesTables(fetch(start))
    links = dict(index.links)
    orders_url = resolve(start, links["Đơn hàng"])
    order_rows = SalesTables(fetch(orders_url)).records(
        "Mã đơn", "Mã khách", "Hạng khách", "Kênh", "Trạng thái", "Ngày giao",
    )
    orders = {}
    for row, anchors in order_rows:
        if row["Trạng thái"] != spec["delivered_status"]:
            continue
        delivered = date.fromisoformat(row["Ngày giao"])
        if delivered > as_of:
            continue
        identifier = row["Mã đơn"]
        detail_links = {resolve(orders_url, href) for href in anchors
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
        refunds_url = resolve(start, links["Phiếu hoàn tiền"])
        for row, _ in SalesTables(fetch(refunds_url)).records("Đơn", "Số tiền", "Tạo lúc"):
            created = date.fromisoformat(row["Tạo lúc"][:10])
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
            result = request({"url": url, "method": "GET", "mode": "text",
                              "allowed_hosts": [base["netloc_key"]], "follow_redirects": False,
                              "headers": {"Cookie": cookie}, "cookie_dir": cookie_dir,
                              "timeout_sec": min(remaining, 8), "max_bytes": 4 * 1024 * 1024})
            if (not result.get("ok") or result.get("status") != 200 or result.get("body_truncated")
                    or result.get("auth_required_suspected")):
                raise ValueError("Report source returned an incomplete or unsuccessful response.")
            return result["body_text"]

        answers, details = run_sales_report(spec, fetch)
    save_sales_report(spec["output_path"], answers)
    return {"ok": True, "output_path": spec["output_path"], "answers": answers, "detail_pages": details}
