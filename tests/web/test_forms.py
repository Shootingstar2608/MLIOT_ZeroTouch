"""Offline behavior tests for kit/team_agent/web/forms.py."""
from __future__ import annotations

import unicodedata
import urllib.parse

import pytest

from team_agent.web.forms import submit_form


async def test_confirmation_form_survives_post_only_response_without_refetch(make_ctx):
    requests = []
    headers = [('Content-Type', 'text/html; charset=utf-8')]
    def handler(req):
        requests.append((req['method'], req['target']))
        if req['target'] == '/edit':
            return 200, headers, b'<form action="/review" method="post"><input name="price"><button>Save</button></form>'
        if req['target'] == '/review':
            assert req['method'] == 'POST', 'Confirmation endpoint must never be fetched with GET'
            return 200, headers, b'<form action="/commit" method="post"><input type="hidden" name="csrf" value="one-use"><input type="hidden" name="price" value="123"><button name="confirm" value="yes">Confirm</button></form>'
        assert req['target'] == '/commit' and req['method'] == 'POST'
        fields = dict(urllib.parse.parse_qsl(req['body'].decode()))
        assert fields == {'csrf': 'one-use', 'price': '123', 'confirm': 'yes'}
        return 200, headers, b'<p>Saved</p>'
    ctx = make_ctx(handler)
    first = await submit_form(ctx, 'http://crm.local/edit', {'price': '123'})
    assert first['response_page']['_parsed_forms']
    second = await submit_form(ctx, first['final_url'], {},
                               _observed_page=first['response_page'], submitter='Confirm')
    assert second['ok']
    assert requests == [('GET', '/edit'), ('POST', '/review'), ('POST', '/commit')]


async def test_submit_form_base_href_csrf_readonly_fieldset_legend_select_checkbox_radio(make_ctx):
    source_html = (
        '<html><head><base href="/crm/v2/"></head><body>'
        '<form id="order-form" action="orders/save" method="post">'
        '<input type="hidden" name="_csrf" value="csrf-secret-99">'
        '<input type="text" name="order_code" value="ORD-42" readonly>'
        '<input type="text" name="disabled_direct" value="nope" disabled>'
        '<fieldset disabled>'
        '  <legend><input type="text" name="legend_first" value="keep-me"></legend>'
        '  <legend><input type="text" name="legend_second" value="drop-me"></legend>'
        '  <input type="text" name="inside_disabled_fs" value="drop-me">'
        '</fieldset>'
        '<input type="checkbox" name="agree" checked>'
        '<input type="checkbox" name="newsletter" value="yes">'
        '<input type="radio" name="priority" value="low">'
        '<input type="radio" name="priority" value="high" checked>'
        '<select name="region">'
        '  <optgroup label="Off" disabled><option value="off">Off</option></optgroup>'
        '  <option value="hn">Hà Nội</option>'
        '  <option value="hcm">TP.HCM</option>'
        '</select>'
        '<select name="tags" multiple>'
        '  <option value="vip" selected>VIP</option>'
        '  <option value="urgent" selected>Urgent</option>'
        '  <option value="other">Other</option>'
        '</select>'
        '<textarea name="note">Ghi chú mặc định</textarea>'
        '<input type="text" name="customer" required>'
        '<button type="submit" name="action_btn" value="save">Lưu</button>'
        '<button type="submit" name="action_btn" value="draft" formaction="orders/draft">Lưu nháp</button>'
        '</form></body></html>'
    ).encode("utf-8")

    captured: list[dict] = []

    def handler(req):
        if req["method"] == "GET":
            return 200, [("Content-Type", "text/html; charset=utf-8")], source_html
        captured.append(req)
        return 200, [("Content-Type", "text/html; charset=utf-8")], b"<title>Saved?</title><p>Order draft queued</p>"

    ctx = make_ctx(handler)
    res = await submit_form(
        ctx,
        "http://crm.local/start",
        {"customer": "Nguyễn A", "newsletter": True},
        form_id="order-form",
        submitter="draft",
        allowed_hosts=["crm.local"],
    )
    assert res["ok"] is True
    assert res["submitted_url"] == "http://crm.local/crm/v2/orders/draft"
    assert res["method"] == "POST"
    assert res["status"] == 200
    # Must NOT claim business success merely from HTTP 200
    assert res["outcome_observed"] == "response_received_unverified"
    assert "Order draft queued" in res["observed_summary"]

    assert len(captured) == 1
    sent_pairs = urllib.parse.parse_qsl(captured[0]["body"].decode("utf-8"), keep_blank_values=True)
    sent_dict = dict(sent_pairs)
    assert sent_dict["_csrf"] == "csrf-secret-99"
    assert sent_dict["order_code"] == "ORD-42"
    assert sent_dict["legend_first"] == "keep-me"
    assert "legend_second" not in sent_dict
    assert "disabled_direct" not in sent_dict
    assert "inside_disabled_fs" not in sent_dict
    assert sent_dict["agree"] == "on"
    assert sent_dict["newsletter"] == "yes"
    assert sent_dict["priority"] == "high"
    assert sent_dict["region"] == "hn"
    assert [v for k, v in sent_pairs if k == "tags"] == ["vip", "urgent"]
    assert sent_dict["note"] == "Ghi chú mặc định"
    assert sent_dict["customer"] == "Nguyễn A"
    assert sent_dict["action_btn"] == "draft"
    assert captured[0]["headers"].get("Referer") == "http://crm.local/start"


async def test_submit_form_blocks_when_required_field_missing(make_ctx):
    html = (
        '<form action="/create" method="post">'
        '<input name="email" required>'
        '<button type="submit">Create</button></form>'
    ).encode("utf-8")

    post_calls = []

    def handler(req):
        if req["method"] == "GET":
            return 200, [("Content-Type", "text/html; charset=utf-8")], html
        post_calls.append(req)
        return 200, [("Content-Type", "text/plain")], b"should not run"

    ctx = make_ctx(handler)
    res = await submit_form(ctx, "http://shop.local/new", {}, allowed_hosts=["shop.local"])
    assert res["ok"] is False
    assert res["error"]["code"] == "WEB_MISSING_REQUIRED_FIELDS"
    assert res["missing_fields"] == ["email"]
    assert post_calls == []


async def test_submit_form_multipart_escapes_utf8_filename_and_reports_validation_errors(make_ctx):
    html = (
        '<form action="/upload" method="post" enctype="multipart/form-data">'
        '<input type="hidden" name="token" value="t1">'
        '<input type="file" name="attachment" required>'
        '<input type="checkbox" name="notify" checked>'
        '<button type="submit">Upload</button></form>'
    ).encode("utf-8")

    captured: list[dict] = []

    def handler(req):
        if req["method"] == "GET":
            return 200, [("Content-Type", "text/html; charset=utf-8")], html
        captured.append(req)
        err_html = (
            '<html><body><div role="alert">Invalid attachment type</div>'
            '<input name="attachment" aria-invalid="true"></body></html>'
        ).encode("utf-8")
        return 200, [("Content-Type", "text/html; charset=utf-8")], err_html

    ctx = make_ctx(handler)
    res = await submit_form(
        ctx,
        "http://files.local/form",
        {
            "attachment": {
                "filename": 'báo "cáo"\r\n2026.txt',
                "content": "Nội dung UTF-8",
                "content_type": "text/plain",
            },
            "notify": False,
        },
        allowed_hosts=["files.local"],
    )
    assert res["ok"] is True
    assert res["outcome_observed"] == "validation_errors_detected"
    assert res["invalid_fields"] == ["attachment"]
    assert res["alerts"] == ["Invalid attachment type"]

    req = captured[0]
    assert req["headers"]["Content-Type"].startswith("multipart/form-data; boundary=")
    body_text = req["body"].decode("utf-8")
    assert 'name="token"\r\n\r\nt1' in body_text
    assert 'filename="báo %22cáo%22%0D%0A2026.txt"' in body_text
    assert "Nội dung UTF-8" in body_text
    assert 'name="notify"' not in body_text


async def test_submit_form_get_method_and_action_contains_and_redirect_observed(make_ctx):
    html = (
        '<form action="/other" method="post"><input name="x"></form>'
        '<form action="/search" method="get">'
        '<input type="hidden" name="scope" value="orders">'
        '<input name="q" value="default">'
        '<button type="submit">Go</button></form>'
    ).encode("utf-8")

    def handler(req):
        if req["target"] == "/page":
            return 200, [("Content-Type", "text/html; charset=utf-8")], html
        if req["target"] == "/search?scope=orders&q=DH01":
            return 302, [("Location", "/results/DH01")], b""
        if req["target"] == "/results/DH01":
            return 200, [("Content-Type", "text/html; charset=utf-8")], b"<title>Result</title><p>Found DH01</p>"
        raise AssertionError(req)

    ctx = make_ctx(handler)
    res = await submit_form(
        ctx,
        "http://shop.local/page",
        {"q": "DH01"},
        action_contains="/search",
        allowed_hosts=["shop.local"],
    )
    assert res["ok"] is True
    assert res["method"] == "GET"
    assert res["submitted_url"] == "http://shop.local/search?scope=orders&q=DH01"
    assert res["final_url"] == "http://shop.local/results/DH01"
    assert res["outcome_observed"] == "redirected_response"
    assert "Found DH01" in res["observed_summary"]


async def test_submit_form_refuses_ambiguous_delete_before_save_without_submitter(make_ctx):
    html = (
        '<form action="/orders/save" method="post">'
        '<input type="text" name="title" value="Order 1">'
        '<button type="submit" name="op" value="delete" formaction="/orders/delete">Delete</button>'
        '<button type="submit" name="op" value="save">Save</button>'
        '</form>'
    ).encode("utf-8")

    post_calls: list[dict] = []

    def handler(req):
        if req["method"] == "GET":
            return 200, [("Content-Type", "text/html; charset=utf-8")], html
        post_calls.append(req)
        return 200, [("Content-Type", "text/html; charset=utf-8")], b"<p>Saved</p>"

    ctx = make_ctx(handler)
    # 1. Missing submitter must NOT silently trigger Delete!
    res_none = await submit_form(ctx, "http://shop.local/orders/1", {"title": "Updated"}, allowed_hosts=["shop.local"])
    assert res_none["ok"] is False
    assert res_none["error"]["code"] == "WEB_AMBIGUOUS_SUBMITTER"
    assert res_none["error"]["retryable"] is False
    assert len(res_none["available_submitters"]) == 2
    assert post_calls == []

    # 2. Shared name="op" matching both Delete and Save is also ambiguous!
    res_shared = await submit_form(
        ctx, "http://shop.local/orders/1", {"title": "Updated"}, submitter="op", allowed_hosts=["shop.local"]
    )
    assert res_shared["ok"] is False
    assert res_shared["error"]["code"] == "WEB_AMBIGUOUS_SUBMITTER"
    assert post_calls == []

    # 3. Explicit unique submitter="save" succeeds and posts to /orders/save
    res_save = await submit_form(
        ctx, "http://shop.local/orders/1", {"title": "Updated"}, submitter="save", allowed_hosts=["shop.local"]
    )
    assert res_save["ok"] is True
    assert res_save["submitted_url"] == "http://shop.local/orders/save"
    assert len(post_calls) == 1
    assert b"op=save" in post_calls[0]["body"]


async def test_submit_form_allows_identical_duplicate_buttons_and_ignores_disabled_delete(make_ctx):
    html_dup = (
        '<form action="/save" method="post">'
        '<button type="submit">Save</button>'
        '<input name="x" value="1">'
        '<button type="submit">Save</button>'
        '</form>'
    ).encode("utf-8")
    html_disabled_del = (
        '<form action="/save" method="post">'
        '<button type="submit" name="op" value="delete" formaction="/delete" disabled>Delete</button>'
        '<input name="x" value="1">'
        '<button type="submit" name="op" value="save">Save</button>'
        '</form>'
    ).encode("utf-8")

    def handler(req):
        if req["target"] == "/dup":
            return 200, [("Content-Type", "text/html; charset=utf-8")], html_dup
        if req["target"] == "/dis":
            return 200, [("Content-Type", "text/html; charset=utf-8")], html_disabled_del
        if req["target"] == "/save":
            return 200, [("Content-Type", "text/html; charset=utf-8")], b"<p>OK</p>"
        raise AssertionError(req)

    ctx = make_ctx(handler)
    r1 = await submit_form(ctx, "http://shop.local/dup", {}, allowed_hosts=["shop.local"])
    assert r1["ok"] is True and r1["submitted_url"] == "http://shop.local/save"

    r2 = await submit_form(ctx, "http://shop.local/dis", {}, allowed_hosts=["shop.local"])
    assert r2["ok"] is True and r2["submitted_url"] == "http://shop.local/save"


async def test_submit_form_preserves_in_reply_to_and_references_per_rfc5322(make_ctx):
    reply_html = (
        '<form action="/mail/send" method="post">'
        '<input type="hidden" name="in_reply_to" value="<msg-2@mail.local>">'
        '<input type="hidden" name="references" value="<msg-1@mail.local> <msg-2@mail.local>">'
        '<input type="text" name="subject" value="Re: Báo giá #108">'
        '<textarea name="body" required></textarea>'
        '<button type="submit">Send</button></form>'
    ).encode("utf-8")
    no_reply_html = (
        '<form action="/note" method="post"><input name="text"><button type="submit">Save</button></form>'
    ).encode("utf-8")

    captured: list[dict] = []

    def handler(req):
        if req["target"] == "/mail/reply":
            return 200, [("Content-Type", "text/html; charset=utf-8")], reply_html
        if req["target"] == "/note":
            return 200, [("Content-Type", "text/html; charset=utf-8")], no_reply_html
        captured.append(req)
        return 200, [("Content-Type", "text/html; charset=utf-8")], b"<p>Sent</p>"

    ctx = make_ctx(handler)
    # 1. Passing empty string for in_reply_to/references must NOT wipe valid hidden values
    r1 = await submit_form(
        ctx,
        "http://mail.local/mail/reply",
        {"body": "Đã nhận bản đính chính.", "in_reply_to": "", "references": ""},
        allowed_hosts=["mail.local"],
    )
    assert r1["ok"] is True
    sent1 = dict(urllib.parse.parse_qsl(captured[0]["body"].decode("utf-8")))
    assert sent1["in_reply_to"] == "<msg-2@mail.local>"
    assert sent1["references"] == "<msg-1@mail.local> <msg-2@mail.local>"
    assert r1["preserved_reply_headers"] == {
        "in_reply_to": "<msg-2@mail.local>",
        "references": "<msg-1@mail.local> <msg-2@mail.local>",
    }

    # 2. Explicit in_reply_to targets <msg-3@mail.local> and appends to references without duplicates
    r2 = await submit_form(
        ctx,
        "http://mail.local/mail/reply",
        {"body": "Xác nhận theo thư 3."},
        in_reply_to="<msg-3@mail.local>",
        allowed_hosts=["mail.local"],
    )
    assert r2["ok"] is True
    sent2 = dict(urllib.parse.parse_qsl(captured[1]["body"].decode("utf-8")))
    assert sent2["in_reply_to"] == "<msg-3@mail.local>"
    assert sent2["references"] == "<msg-1@mail.local> <msg-2@mail.local> <msg-3@mail.local>"

    # 3. Explicit in_reply_to on a form lacking an in_reply_to field fails without posting
    r3 = await submit_form(
        ctx,
        "http://mail.local/note",
        {"text": "hi"},
        in_reply_to="<msg-3@mail.local>",
        allowed_hosts=["mail.local"],
    )
    assert r3["ok"] is False
    assert r3["error"]["code"] == "WEB_REPLY_FIELD_NOT_FOUND"
    assert len(captured) == 2


# ---------------------------------------------------------------------------
# Round 3: Hidden+checkbox pairs, outcome classification, and unknown fields
# ---------------------------------------------------------------------------

@pytest.mark.parametrize(
    "form_body_html",
    [
        '<input type="hidden" name="active" value="0">'
        '<input type="checkbox" name="active" value="1">'
        '<input type="hidden" name="flag" value="false">'
        '<input type="checkbox" name="flag" value="true">',
        '<input type="checkbox" name="active" value="1" checked>'
        '<input type="hidden" name="active" value="0">'
        '<input type="checkbox" name="flag" value="true" checked>'
        '<input type="hidden" name="flag" value="false">',
    ],
    ids=["hidden-before-checkbox", "checkbox-before-hidden"],
)
async def test_submit_form_hidden_plus_checkbox_same_name_pair_boolean_overrides(make_ctx, form_body_html):
    html = (
        f'<form action="/settings" method="post">{form_body_html}'
        '<button type="submit">Save</button></form>'
    ).encode("utf-8")
    captured: list[list[tuple[str, str]]] = []

    def handler(req):
        if req["method"] == "GET":
            return 200, [("Content-Type", "text/html; charset=utf-8")], html
        captured.append(urllib.parse.parse_qsl(req["body"].decode("utf-8"), keep_blank_values=True))
        return 200, [("Content-Type", "text/html; charset=utf-8")], b"<p>Saved</p>"

    ctx = make_ctx(handler)

    # Checked via boolean True: must submit checkbox value ("1"/"true") and NEVER stringify Python "True"
    r_true = await submit_form(
        ctx,
        "http://shop.local/settings",
        {"active": True, "flag": True},
        allowed_hosts=["shop.local"],
    )
    assert r_true["ok"] is True
    active_true_vals = [v for k, v in captured[-1] if k == "active"]
    flag_true_vals = [v for k, v in captured[-1] if k == "flag"]
    assert active_true_vals in (["1"], ["0", "1"])
    assert flag_true_vals in (["true"], ["false", "true"])

    # Unchecked via boolean False: must submit ONLY hidden fallback ("0"/"false"), NEVER "False" or checkbox value
    r_false = await submit_form(
        ctx,
        "http://shop.local/settings",
        {"active": False, "flag": False},
        allowed_hosts=["shop.local"],
    )
    assert r_false["ok"] is True
    assert [v for k, v in captured[-1] if k == "active"] == ["0"]
    assert [v for k, v in captured[-1] if k == "flag"] == ["false"]


@pytest.mark.parametrize(
    "alert_text,expected_outcome",
    [
        ("Đã lưu thành công, không có lỗi.", "response_received_unverified"),
        ("Hoàn tất xử lý, 0 errors.", "response_received_unverified"),
        ("Saved successfully with no errors.", "response_received_unverified"),
        ("Không phát hiện lỗi nào.", "response_received_unverified"),
        ("Sai định dạng ngày tháng.", "validation_errors_detected"),
        ("Mã đơn hàng đã tồn tại.", "validation_errors_detected"),
        ("Không tìm thấy bản ghi tương ứng.", "validation_errors_detected"),
        ("Vượt quá hạn mức cho phép.", "validation_errors_detected"),
        ("Không được phép thao tác này.", "validation_errors_detected"),
        (unicodedata.normalize("NFD", "Sai định dạng ngày tháng."), "validation_errors_detected"),
    ],
)
async def test_submit_form_outcome_classification_negated_success_and_vietnamese_error_alerts(
    make_ctx, alert_text, expected_outcome
):
    form_html = (
        '<form action="/save" method="post"><input name="x" value="1"><button type="submit">Save</button></form>'
    ).encode("utf-8")
    resp_html = f'<html><body><div class="alert">{alert_text}</div></body></html>'.encode("utf-8")

    def handler(req):
        if req["method"] == "GET":
            return 200, [("Content-Type", "text/html; charset=utf-8")], form_html
        return 200, [("Content-Type", "text/html; charset=utf-8")], resp_html

    res = await submit_form(make_ctx(handler), "http://shop.local/form", {"x": "2"}, allowed_hosts=["shop.local"])
    assert res["ok"] is True
    assert res["outcome_observed"] == expected_outcome


async def test_submit_form_outcome_mixed_benign_and_real_error_alerts_detects_validation_error(make_ctx):
    form_html = (
        '<form action="/save" method="post"><input name="x" value="1"><button type="submit">Save</button></form>'
    ).encode("utf-8")
    benign_only = b'<html><body><div class="alert">Ki\xe1\xbb\x83m tra c\xc3\xba ph\xc3\xa1p xong, 0 errors.</div></body></html>'
    mixed = (
        '<html><body>'
        '<div class="alert">Kiểm tra cú pháp xong, 0 errors.</div>'
        '<div class="alert">Mã đơn hàng đã tồn tại.</div>'
        '</body></html>'
    ).encode("utf-8")

    # Benign alert alone must NOT be classified as validation error
    r_benign = await submit_form(
        make_ctx(lambda req: (200, [("Content-Type", "text/html; charset=utf-8")], form_html if req["method"] == "GET" else benign_only)),
        "http://shop.local/form",
        {"x": "2"},
        allowed_hosts=["shop.local"],
    )
    assert r_benign["ok"] is True
    assert r_benign["outcome_observed"] == "response_received_unverified"

    # Benign alert paired with genuine Vietnamese error alert MUST classify as validation error
    r_mixed = await submit_form(
        make_ctx(lambda req: (200, [("Content-Type", "text/html; charset=utf-8")], form_html if req["method"] == "GET" else mixed)),
        "http://shop.local/form",
        {"x": "2"},
        allowed_hosts=["shop.local"],
    )
    assert r_mixed["ok"] is True
    assert r_mixed["outcome_observed"] == "validation_errors_detected"


async def test_submit_form_surfaces_unknown_fields_without_flagging_disabled_or_reply_aliases(make_ctx):
    form_html = (
        '<form action="/contact" method="post">'
        '<input type="hidden" name="In-Reply-To" value="<m1@mail.local>">'
        '<input name="customer" value="">'
        '<input name="email" value="">'
        '<input name="locked" value="fixed" disabled>'
        '<button type="submit">Send</button>'
        '</form>'
    ).encode("utf-8")

    def handler(req):
        if req["method"] == "GET":
            return 200, [("Content-Type", "text/html; charset=utf-8")], form_html
        return 200, [("Content-Type", "text/html; charset=utf-8")], b"<p>OK</p>"

    ctx = make_ctx(handler)
    r_typo = await submit_form(
        ctx,
        "http://shop.local/contact",
        {"customer": "An", "emial": "a@b.com", "locked": "override", "in_reply_to": "<m2@mail.local>"},
        allowed_hosts=["shop.local"],
    )
    assert r_typo["ok"] is True
    assert r_typo.get("unknown_fields") == ["emial"]
    assert r_typo.get("skipped_disabled_fields") == ["locked"]

    r_clean = await submit_form(
        ctx,
        "http://shop.local/contact",
        {"customer": "An", "email": "a@b.com"},
        allowed_hosts=["shop.local"],
    )
    assert r_clean["ok"] is True
    assert not r_clean.get("unknown_fields")


async def test_submit_form_matches_submitter_with_inline_markup_label(make_ctx):
    form_html = (
        '<form action="/order" method="post">'
        '<input name="note" value="">'
        '<button type="submit" name="op" value="cancel">H<span>ủ</span>y</button>'
        '<button type="submit" name="op" value="send">G<span>ử</span>i đơn</button>'
        '</form>'
    ).encode("utf-8")
    captured: list[dict] = []

    def handler(req):
        if req["method"] == "GET":
            return 200, [("Content-Type", "text/html; charset=utf-8")], form_html
        captured.append(req)
        return 200, [("Content-Type", "text/html; charset=utf-8")], b"<p>Sent</p>"

    res = await submit_form(
        make_ctx(handler),
        "http://shop.local/order",
        {"note": "OK"},
        submitter="Gửi đơn",
        allowed_hosts=["shop.local"],
    )
    assert res["ok"] is True
    assert len(captured) == 1
    assert b"op=send" in captured[0]["body"]



