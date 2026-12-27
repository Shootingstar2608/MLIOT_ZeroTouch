import json
from pathlib import Path
import time

import pytest

from team_agent.web import _runner, _sales_report
from team_agent.web._sales_report import SalesTables, _sales_amount, run_sales_report, run_sales_spec


def test_sales_report_uses_delivery_period_and_assigns_late_refunds():
    base = "http://shop.local:8080"
    pages = {
        "/admin": '<a href="/orders">Đơn hàng</a><a href="/refunds">Phiếu hoàn tiền</a>',
        "/orders": ("<table><tr><th>Mã đơn</th><th>Mã khách</th><th>Hạng khách</th>"
                    "<th>Kênh</th><th>Trạng thái</th><th>Ngày giao</th></tr>"
                    '<tr><td><a href="/orders/O1">O1</a></td><td>C1</td><td>Lẻ</td><td>Web</td>'
                    '<td>Đã giao</td><td>2026-08-31</td></tr>'
                    '<tr><td><a href="/orders/O2">O2</a></td><td>C1</td><td>Lẻ</td><td>Web</td>'
                    '<td>Đã giao</td><td>2026-09-01</td></tr></table>'),
        "/orders/O1": ("<table><tr><th>SKU</th><th>Đơn giá</th><th>SL</th></tr>"
                       "<tr><td>A</td><td>4.000 ₫</td><td>2</td></tr>"
                       "<tr><td>B</td><td>5.000 ₫</td><td>2</td></tr>"
                       "<tr><td>GIFT</td><td>0 ₫</td><td>99</td></tr></table>"),
        "/orders/O2": ("<table><tr><th>SKU</th><th>Đơn giá</th><th>SL</th></tr>"
                       "<tr><td>A</td><td>20.000 ₫</td><td>1</td></tr></table>"),
        "/refunds": ("<table><tr><th>Đơn</th><th>Số tiền</th><th>Tạo lúc</th></tr>"
                     "<tr><td>O1</td><td>2.000 ₫</td><td>2026-09-05T12:00</td></tr>"
                     "<tr><td>O1</td><td>3.000 ₫</td><td>2026-09-06T12:00</td></tr></table>"),
    }
    answers, pages_read = run_sales_report({
        "start_url": base + "/admin", "as_of": "2026-10-11", "close_day": 5,
        "customer_tiers": ["Lẻ", "Sỉ"], "delivered_status": "Đã giao",
        "metrics": [
            {"key": "sku", "kind": "top_sku", "month": "2026-08", "channel": "Web"},
            {"key": "count", "kind": "delivered_count", "month": "2026-08"},
            {"key": "customers", "kind": "customer_above", "month": "2026-09", "threshold": 17000},
            {"key": "august", "kind": "net_sales", "month": "2026-08"},
            {"key": "september", "kind": "net_sales", "month": "2026-09"},
        ],
    }, lambda url: pages[url.removeprefix(base)])
    assert answers == {"sku": "B", "count": 1, "customers": [], "august": 16000, "september": 17000}
    assert pages_read == 2


# ---------------------------------------------------------------------------
# Round 5: _sales_report.py hardening
# ---------------------------------------------------------------------------

def _patch_sales_app_root(monkeypatch, fake_app: Path) -> None:
    resolved_app = fake_app.resolve()

    class _FakeAppPath(type(Path())):
        def is_relative_to(self, *other):
            if other == ("/app",):
                return super().is_relative_to(resolved_app)
            return super().is_relative_to(*other)

    def _path_factory(p):
        if str(p) == "/app/output":
            return resolved_app / "output"
        return _FakeAppPath(p)

    monkeypatch.setattr(_sales_report, "Path", _path_factory)


def test_sales_tables_nested_table_inline_markup_and_unclosed_html5_tags():
    nested_html = (
        "<table>"
        "<tr><th>Mã đơn</th><th>Trạng thái</th><th>Tổng</th></tr>"
        '<tr><td><a href="/orders/O1"><span>O1</span></a></td>'
        '<td><table class="badge"><tr><td>Đã giao</td></tr></table></td>'
        "<td><b>5.000</b> ₫</td></tr>"
        '<tr><td><a href="/orders/O2"><span>O2</span></a></td>'
        "<td>Đã giao</td>"
        "<td><b>12.000</b> ₫</td></tr>"
        "</table>"
    )
    rows_nested = SalesTables(nested_html).records("Mã đơn", "Trạng thái", "Tổng")
    assert rows_nested == [
        ({"Mã đơn": "O1", "Trạng thái": "Đã giao", "Tổng": "5.000 ₫"}, ["/orders/O1"]),
        ({"Mã đơn": "O2", "Trạng thái": "Đã giao", "Tổng": "12.000 ₫"}, ["/orders/O2"]),
    ]

    unclosed_html = (
        "<table>"
        "<tr><th>SKU<th>Đơn giá<th>SL"
        "<tr><td><span>A</span><td><b>5.000</b> ₫<td>2"
        "<tr><td><span>B</span><td><b>10.000</b> ₫<td>1"
        "</table>"
    )
    rows_unclosed = SalesTables(unclosed_html).records("SKU", "Đơn giá", "SL")
    assert rows_unclosed == [
        ({"SKU": "A", "Đơn giá": "5.000 ₫", "SL": "2"}, []),
        ({"SKU": "B", "Đơn giá": "10.000 ₫", "SL": "1"}, []),
    ]


def test_sales_report_paginates_orders_and_refunds_with_cycle_and_origin_guards():
    base = "http://shop.local:8080"
    order_hdr = (
        "<table><tr><th>Mã đơn</th><th>Mã khách</th><th>Hạng khách</th>"
        "<th>Kênh</th><th>Trạng thái</th><th>Ngày giao</th></tr>"
    )
    refund_hdr = "<table><tr><th>Đơn</th><th>Số tiền</th><th>Tạo lúc</th></tr>"
    pages = {
        "/admin": '<a href="/orders">Đơn hàng</a><a href="/refunds">Phiếu hoàn tiền</a>',
        "/orders": (
            order_hdr
            + '<tr><td><a href="/orders/O1">O1</a></td><td>C1</td><td>Lẻ</td><td>Web</td>'
              "<td>Đã giao</td><td>2026-08-31</td></tr></table>"
            + '<a href="/orders?page=2" rel="next">2</a>'
        ),
        "/orders?page=2": (
            order_hdr
            + '<tr><td><a href="/orders/O2">O2</a></td><td>C1</td><td>Lẻ</td><td>Web</td>'
              "<td>Đã giao</td><td>2026-09-01</td></tr></table>"
            + '<a href="/orders?page=3">Trang sau »</a>'
        ),
        "/orders?page=3": (
            order_hdr
            + '<tr><td><a href="/orders/O3">O3</a></td><td>C2</td><td>Sỉ</td><td>Web</td>'
              "<td>Đã giao</td><td>2026-08-15</td></tr></table>"
            + '<a href="/orders?page=4" class="page-link disabled" aria-disabled="true" rel="next">Trang sau</a>'
        ),
        "/orders/O1": (
            "<table><tr><th>SKU</th><th>Đơn giá</th><th>SL</th></tr>"
            "<tr><td>A</td><td>4.000 ₫</td><td>2</td></tr>"
            "<tr><td>B</td><td>5.000 ₫</td><td>2</td></tr></table>"
        ),
        "/orders/O2": (
            "<table><tr><th>SKU</th><th>Đơn giá</th><th>SL</th></tr>"
            "<tr><td>A</td><td>20.000 ₫</td><td>1</td></tr></table>"
        ),
        "/orders/O3": (
            "<table><tr><th>SKU</th><th>Đơn giá</th><th>SL</th></tr>"
            "<tr><td>B</td><td>5.000 ₫</td><td>2</td></tr></table>"
        ),
        "/refunds": (
            refund_hdr
            + "<tr><td>O1</td><td>2.000 ₫</td><td>2026-09-05T12:00</td></tr></table>"
            + '<a href="/refunds?page=2">Trang sau</a>'
        ),
        "/refunds?page=2": (
            refund_hdr
            + "<tr><td>O1</td><td>3.000 ₫</td><td>2026-09-06T12:00</td></tr></table>"
        ),
    }
    fetched_paths: list[str] = []

    def fetch(url: str) -> str:
        assert url.startswith(base), f"Must not fetch cross-origin URL: {url}"
        path = url.removeprefix(base)
        fetched_paths.append(path)
        return pages[path]

    spec = {
        "start_url": base + "/admin",
        "as_of": "2026-10-11",
        "close_day": 5,
        "customer_tiers": ["Lẻ", "Sỉ"],
        "delivered_status": "Đã giao",
        "metrics": [
            {"key": "sku", "kind": "top_sku", "month": "2026-08", "channel": "Web"},
            {"key": "count", "kind": "delivered_count", "month": "2026-08"},
            {"key": "august", "kind": "net_sales", "month": "2026-08"},
            {"key": "september", "kind": "net_sales", "month": "2026-09"},
        ],
    }
    answers, pages_read = run_sales_report(spec, fetch)
    assert answers == {"sku": "B", "count": 2, "august": 26000, "september": 17000}
    assert pages_read == 3
    assert "/orders?page=4" not in fetched_paths

    # Cycle guard: /orders -> /orders?page=2 -> /orders must terminate cleanly
    cycle_pages = {
        "/admin": '<a href="/orders">Đơn hàng</a>',
        "/orders": (
            order_hdr
            + '<tr><td><a href="/orders/O1">O1</a></td><td>C1</td><td>Lẻ</td><td>Web</td>'
              "<td>Đã giao</td><td>2026-08-31</td></tr></table>"
            + '<a href="/orders?page=2" rel="next">Next</a>'
        ),
        "/orders?page=2": (
            order_hdr
            + '<tr><td><a href="/orders/O3">O3</a></td><td>C2</td><td>Sỉ</td><td>Web</td>'
              "<td>Đã giao</td><td>2026-08-15</td></tr></table>"
            + '<a href="/orders" rel="next">Next</a>'
        ),
    }
    cycle_calls: list[str] = []

    def fetch_cycle(url: str) -> str:
        path = url.removeprefix(base)
        cycle_calls.append(path)
        assert len(cycle_calls) <= 10, "Pagination cycle did not terminate"
        return cycle_pages[path]

    cyc_ans, _ = run_sales_report({
        **spec,
        "metrics": [{"key": "count", "kind": "delivered_count", "month": "2026-08"}],
    }, fetch_cycle)
    assert cyc_ans == {"count": 2}
    assert cycle_calls.count("/orders") == 1

    # Cross-origin pagination next link must NEVER be followed (rejected or ignored safely)
    evil_pages = {
        "/admin": '<a href="/orders">Đơn hàng</a>',
        "/orders": (
            order_hdr
            + '<tr><td><a href="/orders/O1">O1</a></td><td>C1</td><td>Lẻ</td><td>Web</td>'
              "<td>Đã giao</td><td>2026-08-31</td></tr></table>"
            + '<a href="http://evil.local/orders?page=2" rel="next">Trang sau</a>'
        ),
    }

    def fetch_no_evil(url: str) -> str:
        assert url.startswith(base), f"Cross-origin pagination link must never be fetched: {url}"
        return evil_pages[url.removeprefix(base)]

    try:
        evil_ans, _ = run_sales_report({
            **spec,
            "metrics": [{"key": "count", "kind": "delivered_count", "month": "2026-08"}],
        }, fetch_no_evil)
        assert evil_ans == {"count": 1}
    except ValueError:
        pass


def test_sales_report_parses_iso_timestamp_delivery_dates_and_money_variants():
    assert _sales_amount("5.000\u00a0₫") == 5000
    assert _sales_amount("5,000 VND") == 5000
    assert _sales_amount("1,250,000 ₫") == 1250000
    assert _sales_amount("5.000 vnd") == 5000
    assert _sales_amount("5\u00a0000 ₫") == 5000

    base = "http://shop.local:8080"
    pages = {
        "/admin": '<a href="/orders">Đơn hàng</a><a href="/refunds">Phiếu hoàn tiền</a>',
        "/orders": (
            "<table><tr><th>Mã đơn</th><th>Mã khách</th><th>Hạng khách</th>"
            "<th>Kênh</th><th>Trạng thái</th><th>Ngày giao</th></tr>"
            '<tr><td><a href="/orders/O1">O1</a></td><td>C1</td><td>Lẻ</td><td>Web</td>'
            "<td>Đã giao</td><td>2026-08-31 14:20:00</td></tr>"
            '<tr><td><a href="/orders/O2">O2</a></td><td>C1</td><td>Lẻ</td><td>Web</td>'
            "<td>Đã giao</td><td>2026-09-01T08:15:00+07:00</td></tr></table>"
        ),
        "/orders/O1": (
            "<table><tr><th>SKU</th><th>Đơn giá</th><th>SL</th></tr>"
            "<tr><td>A</td><td>4,000 VND</td><td>2</td></tr>"
            "<tr><td>B</td><td>5.000\u00a0₫</td><td>2</td></tr></table>"
        ),
        "/orders/O2": (
            "<table><tr><th>SKU</th><th>Đơn giá</th><th>SL</th></tr>"
            "<tr><td>A</td><td>20,000 ₫</td><td>1</td></tr></table>"
        ),
        "/refunds": (
            "<table><tr><th>Đơn</th><th>Số tiền</th><th>Tạo lúc</th></tr>"
            "<tr><td>O1</td><td>2,000 VND</td><td>2026-09-05 12:00:00</td></tr></table>"
        ),
    }
    answers, pages_read = run_sales_report({
        "start_url": base + "/admin",
        "as_of": "2026-10-11",
        "close_day": 5,
        "customer_tiers": ["Lẻ"],
        "delivered_status": "Đã giao",
        "metrics": [
            {"key": "august", "kind": "net_sales", "month": "2026-08"},
            {"key": "september", "kind": "net_sales", "month": "2026-09"},
        ],
    }, lambda url: pages[url.removeprefix(base)])
    assert answers == {"august": 16000, "september": 20000}
    assert pages_read == 2


def test_run_sales_spec_follows_safe_same_origin_redirects_and_blocks_cross_origin_and_login(
    tmp_path, monkeypatch, make_ctx
):
    fake_app = tmp_path / "app"
    fake_app.mkdir()
    cookie_file = fake_app / "session.cookie"
    cookie_file.write_text("sid=valid_tok\n", encoding="utf-8")
    output_file = fake_app / "output" / "report.json"
    _patch_sales_app_root(monkeypatch, fake_app)

    base_spec = {
        "start_url": "http://shop.local:8080/admin",
        "cookie_file": str(cookie_file),
        "output_path": str(output_file),
        "as_of": "2026-10-11",
        "close_day": 5,
        "delivered_status": "Đã giao",
        "customer_tiers": ["Lẻ"],
        "metrics": [{"key": "aug", "kind": "net_sales", "month": "2026-08"}],
        "timeout_sec": 15.0,
    }

    # 1. Safe same-origin redirects (301/302) succeed and write JSON output
    def ok_handler(req):
        assert req["host"] == "shop.local" and req["scheme"] == "http"
        assert "sid=valid_tok" in req["headers"].get("Cookie", "")
        t = req["target"]
        if t == "/admin":
            return 301, [("Location", "/admin/")], b""
        if t == "/admin/":
            return 200, [("Content-Type", "text/html; charset=utf-8")], (
                '<a href="/orders">Đơn hàng</a><a href="/refunds">Phiếu hoàn tiền</a>'
            ).encode("utf-8")
        if t == "/orders":
            return 302, [("Location", "/orders/")], b""
        if t == "/orders/":
            return 200, [("Content-Type", "text/html; charset=utf-8")], (
                "<table><tr><th>Mã đơn</th><th>Mã khách</th><th>Hạng khách</th>"
                "<th>Kênh</th><th>Trạng thái</th><th>Ngày giao</th></tr>"
                '<tr><td><a href="/orders/O1">O1</a></td><td>C1</td><td>Lẻ</td><td>Web</td>'
                "<td>Đã giao</td><td>2026-08-31</td></tr></table>"
            ).encode("utf-8")
        if t == "/orders/O1":
            return 301, [("Location", "/orders/O1/")], b""
        if t == "/orders/O1/":
            return 200, [("Content-Type", "text/html; charset=utf-8")], (
                "<table><tr><th>SKU</th><th>Đơn giá</th><th>SL</th></tr>"
                "<tr><td>A</td><td>5.000 ₫</td><td>2</td></tr></table>"
            ).encode("utf-8")
        if t == "/refunds":
            return 200, [("Content-Type", "text/html; charset=utf-8")], (
                "<table><tr><th>Đơn</th><th>Số tiền</th><th>Tạo lúc</th></tr></table>"
            ).encode("utf-8")
        raise AssertionError(req)

    t_ok = make_ctx(ok_handler).transport
    res = run_sales_spec(
        base_spec,
        lambda s: _runner.run_http_spec(s, connection_factory=t_ok.connect),
        _runner.validate_url,
    )
    assert res["ok"] is True
    assert res["answers"] == {"aug": 10000}
    assert json.loads(output_file.read_text(encoding="utf-8")) == {"aug": 10000}

    # 2. Cross-host, cross-scheme, and login redirects MUST be rejected
    for bad_location, login_page in [
        ("http://evil.local/orders", False),
        ("https://shop.local:8080/orders", False),
        ("/login?next=%2Forders", True),
    ]:
        def bad_handler(req, loc=bad_location, is_login=login_page):
            if req["host"] != "shop.local" or req["scheme"] != "http":
                raise AssertionError(f"Cross-origin redirect must never be contacted: {req}")
            if req["target"] == "/admin":
                return 200, [("Content-Type", "text/html; charset=utf-8")], '<a href="/orders">Đơn hàng</a>'.encode()
            if req["target"] == "/orders":
                return 302, [("Location", loc)], b""
            if is_login and req["target"].startswith("/login"):
                return 200, [("Content-Type", "text/html; charset=utf-8")], (
                    b'<form method="post"><input type="password" name="pw"></form>'
                )
            raise AssertionError(req)

        t_bad = make_ctx(bad_handler).transport
        with pytest.raises(ValueError):
            run_sales_spec(
                base_spec,
                lambda s, tr=t_bad: _runner.run_http_spec(s, connection_factory=tr.connect),
                _runner.validate_url,
            )


def test_run_sales_spec_concurrent_detail_fetches_do_not_race_cookie_file(tmp_path, monkeypatch, make_ctx):
    fake_app = tmp_path / "app"
    fake_app.mkdir()
    cookie_file = fake_app / "session.cookie"
    cookie_file.write_text("sid=auth_ok\n", encoding="utf-8")
    output_file = fake_app / "output" / "report.json"
    _patch_sales_app_root(monkeypatch, fake_app)

    # Simulate coarse monotonic_ns tick so concurrent threads collide if tempfiles lack thread isolation/locking
    real_ns = time.monotonic_ns
    monkeypatch.setattr(_runner.time, "monotonic_ns", lambda: (real_ns() // 50_000_000) * 50_000_000)

    order_rows = "".join(
        f'<tr><td><a href="/orders/O{i}">O{i}</a></td><td>C1</td><td>Lẻ</td><td>Web</td>'
        "<td>Đã giao</td><td>2026-08-10</td></tr>"
        for i in range(1, 13)
    )

    def handler(req):
        t = req["target"]
        if t == "/admin":
            return 200, [
                ("Content-Type", "text/html; charset=utf-8"),
                ("Set-Cookie", "extra=from_admin; Path=/"),
            ], '<a href="/orders">Đơn hàng</a>'.encode("utf-8")
        if t == "/orders":
            return 200, [("Content-Type", "text/html; charset=utf-8")], (
                "<table><tr><th>Mã đơn</th><th>Mã khách</th><th>Hạng khách</th>"
                f"<th>Kênh</th><th>Trạng thái</th><th>Ngày giao</th></tr>{order_rows}</table>"
            ).encode("utf-8")
        if t.startswith("/orders/O"):
            cookie_hdr = req["headers"].get("Cookie", "")
            assert "sid=auth_ok" in cookie_hdr, f"Lost session cookie: {cookie_hdr!r}"
            assert "extra=from_admin" in cookie_hdr, f"Lost admin jar cookie: {cookie_hdr!r}"
            oid = t.rsplit("/", 1)[-1]
            return 200, [
                ("Content-Type", "text/html; charset=utf-8"),
                ("Set-Cookie", f"trace_{oid}=1; Path=/"),
            ], (
                "<table><tr><th>SKU</th><th>Đơn giá</th><th>SL</th></tr>"
                "<tr><td>A</td><td>1.000 ₫</td><td>1</td></tr></table>"
            ).encode("utf-8")
        raise AssertionError(req)

    transport = make_ctx(handler).transport
    res = run_sales_spec(
        {
            "start_url": "http://shop.local/admin",
            "cookie_file": str(cookie_file),
            "output_path": str(output_file),
            "as_of": "2026-10-01",
            "close_day": 5,
            "delivered_status": "Đã giao",
            "customer_tiers": ["Lẻ"],
            "metrics": [{"key": "sku", "kind": "top_sku", "month": "2026-08"}],
            "timeout_sec": 15.0,
        },
        lambda s: _runner.run_http_spec(s, connection_factory=transport.connect),
        _runner.validate_url,
    )
    assert res["ok"] is True
    assert res["answers"] == {"sku": "A"}
    assert res["detail_pages"] == 12
    assert json.loads(output_file.read_text(encoding="utf-8")) == {"sku": "A"}

