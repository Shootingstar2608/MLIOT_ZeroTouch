from team_agent.web._sales_report import run_sales_report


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
