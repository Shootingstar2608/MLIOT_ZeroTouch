"""Offline behavior tests for kit/team_agent/web/_html.py distillation & pagination."""
from __future__ import annotations

from team_agent.web._html import distill_html


def test_vietnamese_trang_parameter_is_pagination_without_losing_warehouse_filter():
    page=distill_html('<div class="trang">Trang <b>1</b>'
        '<a href="?m=ton-kho&amp;kho=KHO-TS&amp;trang=2">2</a>'
        '<a href="?m=ton-kho&amp;kho=KHO-HM&amp;trang=2">Kho khác</a></div>',
        'http://shop.local/erp?m=ton-kho&kho=KHO-TS',detail='full')
    assert page['pagination']==[{'kind':'next','text':'2',
        'href':'http://shop.local/erp?m=ton-kho&kho=KHO-TS&trang=2'}]


def test_distill_html_inline_markup_preserves_vietnamese_words_and_block_boundaries():
    html = (
        "<html><body>"
        '<div class="alert"><p>L<span>ỗ</span>i dữ liệu.</p><p>Vui lòng thử lại.</p></div>'
        "<table>"
        "<tr><th>M<span>ã</span> đơn</th><th>Trạng thái</th></tr>"
        "<tr><td><b>Đ</b>H01</td><td><b>Đ</b>ã giao</td></tr>"
        "<tr><td><p>ĐH02</p><p>Gấp</p></td><td>Chờ<br>xử lý</td></tr>"
        "</table>"
        '<a href="/o/1">X<span>e</span>m chi tiết</a>'
        '<form action="/save" method="post">'
        '<label for="city">K<span>h</span>u vực</label>'
        '<select id="city" name="city"><option value="hn">H<span>à</span> Nội</option></select>'
        '<button type="submit">G<span>ử</span>i đơn</button>'
        "</form>"
        "</body></html>"
    )
    res = distill_html(html, "http://shop.local/orders")

    assert res["alerts"] == ["Lỗi dữ liệu. Vui lòng thử lại."]
    assert res["tables"] == [{
        "headers": ["Mã đơn", "Trạng thái"],
        "rows": [
            ["ĐH01", "Đã giao"],
            ["ĐH02 Gấp", "Chờ xử lý"],
        ],
        "truncated": False,
    }]
    assert res["links"] == [{"text": "Xem chi tiết", "href": "http://shop.local/o/1"}]
    form = res["forms"][0]
    city_field = form["fields"][0]
    assert city_field["label"] == "Khu vực"
    assert city_field["options"] == [{"value": "hn", "text": "Hà Nội"}]
    assert form["submitters"][0]["text"] == "Gửi đơn"


def test_distill_html_table_optional_unclosed_tags_and_thead_td_headers():
    html = (
        "<html><body>"
        "<table>"
        "<tr><th>Mã<th>Trạng thái"
        "<tr><td>DH01<td>Đã giao"
        "<tr><td>DH02<td>Đang xử lý"
        "</table>"
        "<table>"
        "<thead><tr><td>SKU</td><td>Số lượng</td></tr></thead>"
        "<tbody><tr><td>SP-01</td><td>5</td></tr></tbody>"
        "</table>"
        "</body></html>"
    )
    res = distill_html(html, "http://shop.local/tables")

    assert res["tables"] == [
        {
            "headers": ["Mã", "Trạng thái"],
            "rows": [["DH01", "Đã giao"], ["DH02", "Đang xử lý"]],
            "truncated": False,
        },
        {
            "headers": ["SKU", "Số lượng"],
            "rows": [["SP-01", "5"]],
            "truncated": False,
        },
    ]


def test_distill_html_implicit_wrapping_label_associates_controls_without_option_leak():
    html = (
        '<html><body><form action="/profile" method="post">'
        '<label>Họ và tên <input name="full_name" type="text"></label>'
        '<label><input type="checkbox" name="agree"> Tôi đồng ý điều khoản</label>'
        '<label>Ghi chú <textarea name="note">Nội dung mặc định</textarea></label>'
        '<label>Khu vực <select name="region">'
        '<option value="hn">Hà Nội</option><option value="hcm">TP.HCM</option>'
        "</select></label>"
        '<button type="submit">Lưu</button>'
        "</form></body></html>"
    )
    res = distill_html(html, "http://shop.local/profile")
    by_name = {f["name"]: f for f in res["forms"][0]["fields"]}

    assert by_name["full_name"].get("label") == "Họ và tên"
    assert by_name["agree"].get("label") == "Tôi đồng ý điều khoản"
    assert by_name["note"].get("label") == "Ghi chú"
    assert by_name["region"].get("label") == "Khu vực"


def test_distill_html_pagination_ignores_disabled_and_non_navigable_links():
    html_disabled = (
        "<html><body><nav><ul>"
        '<li><a href="/orders?page=4" aria-disabled="true" rel="next">Next</a></li>'
        '<li><a href="/orders?page=4" class="page-link disabled">Trang sau</a></li>'
        '<li><a href="/orders?page=2" aria-disabled="true" rel="prev">Trang trước</a></li>'
        '<li class="page-item disabled"><a class="page-link" href="/orders?page=4">Tiếp</a></li>'
        '<li><a href="#">Trang sau</a></li>'
        '<li><a href="javascript:void(0)">Next</a></li>'
        "</ul></nav></body></html>"
    )
    res_dis = distill_html(html_disabled, "http://shop.local/orders?page=3")
    assert res_dis["pagination"] == []

    # Active non-disabled pagination link still works
    html_active = (
        "<html><body><nav><ul>"
        '<li class="page-item"><a class="page-link" href="/orders?page=2">Trang trước</a></li>'
        '<li class="page-item disabled"><a class="page-link" href="/orders?page=4">Trang sau</a></li>'
        "</ul></nav></body></html>"
    )
    res_act = distill_html(html_active, "http://shop.local/orders?page=3")
    assert res_act["pagination"] == [
        {"kind": "prev", "text": "Trang trước", "href": "http://shop.local/orders?page=2"}
    ]


def test_distill_html_query_pagination_requires_matching_non_pagination_filters():
    html = (
        "<html><body>"
        '<a href="/orders?status=done&amp;page=2">Đơn hoàn tất</a>'
        '<a href="/orders?page=2">Tất cả đơn</a>'
        '<a href="/orders?status=pending&amp;sort=asc&amp;page=2">Sắp xếp</a>'
        '<a href="/orders?page=2&amp;status=pending">2</a>'
        "</body></html>"
    )
    res = distill_html(html, "http://shop.local/orders?status=pending&page=1")
    assert res["pagination"] == [
        {"kind": "next", "text": "2", "href": "http://shop.local/orders?page=2&status=pending"}
    ]

    # Offset-based pagination must also preserve non-pagination filter params
    html_off = (
        "<html><body>"
        '<a href="/orders?status=cancelled&amp;offset=20">Đã hủy</a>'
        "</body></html>"
    )
    res_off = distill_html(html_off, "http://shop.local/orders?status=pending&offset=0")
    assert res_off["pagination"] == []
