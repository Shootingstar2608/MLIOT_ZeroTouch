"""Offline behavior tests for email thread reconstruction, amendments, timestamps, and reply headers."""
from __future__ import annotations

from datetime import datetime, timezone
import json
import unicodedata
import urllib.parse

import pytest

from team_agent.web._mail import (
    detect_amendment,
    extract_mail_thread_from_html,
    extract_mail_thread_from_json,
    parse_mail_timestamp,
)
from team_agent.web.forms import submit_form
from team_agent.web.http_client import request_page


# ---------------------------------------------------------------------------
# (a) Wrapper containers in _HTMLMailExtractor
# ---------------------------------------------------------------------------

@pytest.mark.parametrize(
    "html,expect_ids",
    [
        (
            '<div class="message-list">'
            '<article class="message" data-message-id="<m1@mail.local>">'
            '<div class="message-header">'
            '<h3 class="message-subject">Báo giá #1</h3>'
            '<span class="message-sender">sales@mail.local</span>'
            '<time class="message-date" datetime="2026-03-01T09:00:00Z">2026-03-01 09:00</time>'
            "</div>"
            '<div class="message-body"><p>Giá ban đầu 100k.</p></div>'
            "</article>"
            '<article class="message" data-message-id="<m2@mail.local>" data-in-reply-to="<m1@mail.local>">'
            '<div class="message-header">'
            '<h3 class="message-subject">Re: Báo giá #1</h3>'
            '<span class="message-sender">ops@mail.local</span>'
            '<time class="message-date" datetime="2026-03-01T10:00:00Z">2026-03-01 10:00</time>'
            "</div>"
            '<div class="message-body"><p>Đính chính giá mới 120k.</p></div>'
            "</article>"
            "</div>",
            True,
        ),
        (
            '<div class="email-container">'
            '<div class="message-item" data-message-id="<m1@mail.local>">'
            '<h3 class="subject">Báo giá #1</h3><span class="sender">sales@mail.local</span>'
            '<time datetime="2026-03-01T09:00:00Z">09:00</time>'
            '<div class="body">Giá ban đầu 100k.</div>'
            "</div>"
            '<div class="message-item" data-message-id="<m2@mail.local>" data-in-reply-to="<m1@mail.local>">'
            '<h3 class="subject">Re: Báo giá #1</h3><span class="sender">ops@mail.local</span>'
            '<time datetime="2026-03-01T10:00:00Z">10:00</time>'
            '<div class="body">Đính chính giá mới 120k.</div>'
            "</div>"
            "</div>",
            True,
        ),
        (
            '<section class="message-thread">'
            '<div class="email">'
            '<h3 class="subject">Báo giá #1</h3><span class="sender">sales@mail.local</span>'
            '<time datetime="2026-03-01T09:00:00Z">09:00</time>'
            '<div class="body">Giá ban đầu 100k.</div>'
            "</div>"
            '<div class="email">'
            '<h3 class="subject">Re: Báo giá #1</h3><span class="sender">ops@mail.local</span>'
            '<time datetime="2026-03-01T10:00:00Z">10:00</time>'
            '<div class="body">Đính chính giá mới 120k.</div>'
            "</div>"
            "</section>",
            False,
        ),
        (
            '<div class="email-thread"><ul class="mail-list">'
            '<li class="email">'
            '<h3 class="subject">Báo giá #1</h3><span class="sender">sales@mail.local</span>'
            '<time datetime="2026-03-01T09:00:00Z">09:00</time>'
            '<div class="body">Giá ban đầu 100k.</div>'
            "</li>"
            '<li class="email">'
            '<h3 class="subject">Re: Báo giá #1</h3><span class="sender">ops@mail.local</span>'
            '<time datetime="2026-03-01T10:00:00Z">10:00</time>'
            '<div class="body">Đính chính giá mới 120k.</div>'
            "</li>"
            "</ul></div>",
            False,
        ),
    ],
    ids=[
        "div-message-list-article-message",
        "div-email-container-div-message-item",
        "section-message-thread-div-email",
        "div-email-thread-ul-mail-list-li-email",
    ],
)
def test_wrapper_containers_extract_every_child_email(html, expect_ids):
    thread = extract_mail_thread_from_html(f"<html><body>{html}</body></html>")
    assert thread is not None
    assert thread["message_count"] == 2
    assert [m["sender"] for m in thread["messages"]] == ["sales@mail.local", "ops@mail.local"]
    assert thread["messages"][0]["is_amendment"] is False
    assert thread["messages"][1]["is_amendment"] is True
    assert thread["has_amendment"] is True
    assert len(thread["amendment_messages"]) == 1
    if expect_ids:
        assert [m["message_id"] for m in thread["messages"]] == ["<m1@mail.local>", "<m2@mail.local>"]
        assert thread["latest_message_id"] == "<m2@mail.local>"
        assert thread["reply_headers"]["in_reply_to"] == "<m2@mail.local>"


# ---------------------------------------------------------------------------
# (b) Quoted replies & forwarded blocks
# ---------------------------------------------------------------------------

def test_quoted_html_blockquote_does_not_flag_amendment_or_hijack_headers():
    html = (
        "<html><body>"
        '<article class="mail-message" data-message-id="<m1@mail.local>">'
        '<h3 class="subject">Báo giá #10</h3>'
        '<span class="sender">sales@mail.local</span>'
        '<time datetime="2026-03-01T08:00:00Z">01/03/2026 08:00</time>'
        '<div class="mail-text"><p>Đính chính đơn giá thành 200k. Thay thế báo giá cũ.</p></div>'
        "</article>"
        '<article class="mail-message" data-in-reply-to="<m1@mail.local>">'
        '<h3 class="subject">Re: Báo giá #10</h3>'
        '<span class="sender">buyer@mail.local</span>'
        '<time datetime="2026-03-01T10:00:00Z">01/03/2026 10:00</time>'
        '<div class="mail-text">'
        "<p>Cảm ơn anh, tôi đã xác nhận đơn hàng.</p>"
        "<blockquote>"
        '<span class="sender">sales@mail.local</span>'
        '<time datetime="2026-03-01T08:00:00Z">01/03/2026 08:00</time>'
        "<p>From: sales@mail.local</p>"
        "<p>Date: Sun, 01 Mar 2026 08:00:00 +0000</p>"
        "<p>Message-ID: &lt;m1@mail.local&gt;</p>"
        "<p>Đính chính đơn giá thành 200k. Thay thế báo giá cũ.</p>"
        "</blockquote>"
        "</div>"
        "</article>"
        "</body></html>"
    )
    thread = extract_mail_thread_from_html(html)
    assert thread is not None
    assert thread["message_count"] == 2
    first, reply = thread["messages"]
    assert first["message_id"] == "<m1@mail.local>"
    assert first["is_amendment"] is True

    assert reply["sender"] == "buyer@mail.local"
    assert reply["date"] == "2026-03-01T10:00:00Z"
    assert reply["message_id"] == ""
    assert reply["is_amendment"] is False
    assert reply["amendment_signals"] == []
    assert [m["message_id"] for m in thread["amendment_messages"]] == ["<m1@mail.local>"]


def test_quoted_plaintext_lines_and_original_message_divider_ignored_for_amendment_and_headers():
    # 1. JSON thread with '>' quoted lines and '--- Original Message ---' divider
    json_payload = {
        "messages": [
            {
                "message_id": "<m1@mail.local>",
                "subject": "Báo giá #10",
                "from": "sales@mail.local",
                "date": "2026-03-01T08:00:00Z",
                "body": "Đính chính số lượng từ 10 lên 15.",
            },
            {
                "message_id": "<m2@mail.local>",
                "in_reply_to": "<m1@mail.local>",
                "subject": "Re: Báo giá #10",
                "from": "buyer@mail.local",
                "date": "2026-03-01T09:00:00Z",
                "body": (
                    "Cảm ơn anh, tôi đã xác nhận.\n\n"
                    "On Sun, Mar 1, 2026 sales@mail.local wrote:\n"
                    "> Đính chính số lượng từ 10 lên 15.\n"
                    "> Hủy bỏ báo giá cũ."
                ),
            },
            {
                "message_id": "<m3@mail.local>",
                "in_reply_to": "<m2@mail.local>",
                "subject": "Re: Báo giá #10",
                "from": "ops@mail.local",
                "date": "2026-03-01T10:00:00Z",
                "body": (
                    "OK giao hàng chiều nay.\n\n"
                    "--- Original Message ---\n"
                    "From: sales@mail.local\n"
                    "Date: Sun, 01 Mar 2026 08:00:00 +0000\n"
                    "Subject: Đính chính báo giá #10\n"
                    "Message-ID: <m1@mail.local>\n\n"
                    "Thay thế báo giá cũ."
                ),
            },
        ]
    }
    t_json = extract_mail_thread_from_json(json_payload)
    assert t_json is not None
    assert t_json["message_count"] == 3
    assert [m["is_amendment"] for m in t_json["messages"]] == [True, False, False]
    assert [m["message_id"] for m in t_json["amendment_messages"]] == ["<m1@mail.local>"]

    # 2. HTML container reply with '--- Original Message ---' must not hijack Message-ID or flag amendment
    html_div_quote = (
        "<html><body>"
        '<article class="mail-message" data-in-reply-to="<m1@mail.local>">'
        '<h3 class="subject">Re: Báo giá #10</h3>'
        '<span class="sender">buyer@mail.local</span>'
        '<time datetime="2026-03-01T11:00:00Z">2026-03-01 11:00</time>'
        '<div class="body">'
        "<p>Xác nhận giao chiều nay.</p>"
        "<p>--- Original Message ---</p>"
        "<p>From: sales@mail.local</p>"
        "<p>Date: Sun, 01 Mar 2026 08:00:00 +0000</p>"
        "<p>Message-ID: &lt;m1@mail.local&gt;</p>"
        "<p>Đính chính giá mới 200k.</p>"
        "</div>"
        "</article>"
        "</body></html>"
    )
    t_html = extract_mail_thread_from_html(html_div_quote)
    assert t_html is not None and t_html["message_count"] == 1
    msg_html = t_html["messages"][0]
    assert msg_html["sender"] == "buyer@mail.local"
    assert msg_html["date"] == "2026-03-01T11:00:00Z"
    assert msg_html["message_id"] == ""
    assert msg_html["is_amendment"] is False

    # 3. Plain-text <pre> fallback must not split quoted '--- Original Message ---' into a second email
    html_pre = (
        "<html><body><pre>"
        "From: buyer@mail.local\n"
        "Date: Sun, 01 Mar 2026 11:00:00 +0000\n"
        "Subject: Re: Báo giá #10\n"
        "In-Reply-To: &lt;m1@mail.local&gt;\n\n"
        "Đã xác nhận đơn hàng.\n\n"
        "--- Original Message ---\n"
        "From: sales@mail.local\n"
        "Date: Sun, 01 Mar 2026 08:00:00 +0000\n"
        "Subject: Đính chính báo giá #10\n"
        "Message-ID: &lt;m1@mail.local&gt;\n\n"
        "Đính chính số lượng thành 15.\n"
        "</pre></body></html>"
    )
    t_pre = extract_mail_thread_from_html(html_pre)
    assert t_pre is not None
    assert t_pre["message_count"] == 1
    assert t_pre["messages"][0]["sender"] == "buyer@mail.local"
    assert t_pre["messages"][0]["message_id"] == ""
    assert t_pre["messages"][0]["is_amendment"] is False


# ---------------------------------------------------------------------------
# (c) Vietnamese date formats & mixed timezone ordering
# ---------------------------------------------------------------------------

def test_parse_mail_timestamp_vietnamese_ddmmyyyy_formats_and_rejects_invalid():
    ts_date = parse_mail_timestamp("15/03/2026")
    ts_hm = parse_mail_timestamp("15/03/2026 09:30")
    ts_hms = parse_mail_timestamp("15/03/2026 09:30:45")
    ts_single = parse_mail_timestamp("5/4/2026 8:05")

    assert ts_date == datetime(2026, 3, 15, 0, 0, 0, tzinfo=timezone.utc).timestamp()
    assert ts_hm == datetime(2026, 3, 15, 9, 30, 0, tzinfo=timezone.utc).timestamp()
    assert ts_hms == datetime(2026, 3, 15, 9, 30, 45, tzinfo=timezone.utc).timestamp()
    assert ts_single == datetime(2026, 4, 5, 8, 5, 0, tzinfo=timezone.utc).timestamp()

    assert parse_mail_timestamp("32/03/2026") is None
    assert parse_mail_timestamp("15/13/2026 10:00") is None
    assert parse_mail_timestamp("15/03/2026 25:00") is None


def test_mixed_aware_plus07_and_naive_timestamps_preserve_thread_order():
    # Case A: Aware +07:00 messages with a naive Vietnamese timestamp in the middle (input newest-first)
    t_linked = extract_mail_thread_from_json({
        "messages": [
            {
                "message_id": "<m3@mail.local>",
                "in_reply_to": "<m2@mail.local>",
                "references": "<m1@mail.local> <m2@mail.local>",
                "subject": "Re: Báo giá #7",
                "from": "sales@mail.local",
                "date": "2026-03-01T16:00:00+07:00",
                "body": "Đính chính cuối cùng: 300k.",
            },
            {
                "message_id": "<m2@mail.local>",
                "in_reply_to": "<m1@mail.local>",
                "subject": "Re: Báo giá #7",
                "from": "buyer@mail.local",
                "date": "01/03/2026 15:00",
                "body": "Vui lòng xác nhận lại giá.",
            },
            {
                "message_id": "<m1@mail.local>",
                "subject": "Báo giá #7",
                "from": "sales@mail.local",
                "date": "2026-03-01T14:00:00+07:00",
                "body": "Báo giá ban đầu 250k.",
            },
        ]
    })
    assert t_linked is not None
    assert [m["message_id"] for m in t_linked["messages"]] == [
        "<m1@mail.local>",
        "<m2@mail.local>",
        "<m3@mail.local>",
    ]
    assert t_linked["latest_message_id"] == "<m3@mail.local>"
    assert t_linked["reply_headers"]["in_reply_to"] == "<m3@mail.local>"

    # Case B: No Message-ID/In-Reply-To — consistent +07:00 thread offset must anchor naive timestamp
    t_unlinked = extract_mail_thread_from_json({
        "messages": [
            {
                "subject": "Re: Đơn #8",
                "from": "ops@mail.local",
                "date": "2026-03-01T16:00:00+07:00",
                "body": "Step 3",
            },
            {
                "subject": "Re: Đơn #8",
                "from": "buyer@mail.local",
                "date": "2026-03-01 15:00",
                "body": "Step 2",
            },
            {
                "subject": "Đơn #8",
                "from": "sales@mail.local",
                "date": "2026-03-01T14:00:00+07:00",
                "body": "Step 1",
            },
        ]
    })
    assert t_unlinked is not None
    assert [m["body_preview"] for m in t_unlinked["messages"]] == ["Step 1", "Step 2", "Step 3"]

    # Case C: Naive parent + aware +07:00 child linked via In-Reply-To
    t_parent_naive = extract_mail_thread_from_json({
        "messages": [
            {
                "message_id": "<c2@mail.local>",
                "in_reply_to": "<c1@mail.local>",
                "subject": "Re: Đơn #9",
                "from": "buyer@mail.local",
                "date": "2026-03-01T11:00:00+07:00",
                "body": "Child reply",
            },
            {
                "message_id": "<c1@mail.local>",
                "subject": "Đơn #9",
                "from": "sales@mail.local",
                "date": "2026-03-01 10:00",
                "body": "Parent email",
            },
        ]
    })
    assert t_parent_naive is not None
    assert [m["message_id"] for m in t_parent_naive["messages"]] == ["<c1@mail.local>", "<c2@mail.local>"]


# ---------------------------------------------------------------------------
# (d) Amendment detection precision & Vietnamese phrases
# ---------------------------------------------------------------------------

@pytest.mark.parametrize(
    "text,expected_signal",
    [
        ("Thông báo thu hồi báo giá cũ số 12.", "thu hồi"),
        ("Chúng tôi rút lại đề nghị giao hàng ngày mai.", "rút lại"),
        ("Gửi anh bảng giá mới thay cho bản ngày 01/03.", "thay cho"),
        ("Công ty hủy hiệu lực phụ lục hợp đồng #4.", "hủy hiệu lực"),
        ("Báo giá trước đây không còn hiệu lực kể từ hôm nay.", "không còn hiệu lực"),
        (unicodedata.normalize("NFD", "Thu hồi báo giá số 12."), "thu hồi"),
    ],
)
def test_detect_amendment_recognizes_vietnamese_revocation_and_superseding_phrases(text, expected_signal):
    is_amend, signals = detect_amendment("", text)
    assert is_amend is True
    assert expected_signal in signals


@pytest.mark.parametrize(
    "text",
    [
        "Xác nhận số liệu đúng, không cần đính chính gì thêm.",
        "Chúng tôi không thay thế nhà cung cấp hiện tại.",
        "Khách hàng xác nhận không hủy đơn hàng này.",
        "Đơn giá giữ nguyên, không điều chỉnh trong quý này.",
        unicodedata.normalize("NFD", "Hồ sơ đầy đủ, không cần đính chính."),
    ],
)
def test_detect_amendment_avoids_false_positives_on_negated_vietnamese_phrases(text):
    is_amend, signals = detect_amendment("", text)
    assert is_amend is False
    assert signals == []


def test_detect_amendment_keeps_real_signal_when_another_phrase_is_negated():
    is_amend, signals = detect_amendment(
        "Re: Đơn hàng #55",
        "Chúng tôi không hủy đơn hàng này, nhưng xin đính chính số lượng từ 10 lên 20.",
    )
    assert is_amend is True
    assert "đính chính" in signals
    assert "hủy đơn" not in signals


# ---------------------------------------------------------------------------
# (e) HTML block boundary text gluing in _HTMLMailExtractor
# ---------------------------------------------------------------------------

def test_html_block_tags_insert_boundaries_preventing_header_and_paragraph_gluing():
    html = (
        "<html><body>"
        '<div class="mail-item">'
        "<div>From: sales@mail.local</div>"
        "<div>Subject: Báo giá #5</div>"
        "<div>Date: 2026-03-01T09:00:00Z</div>"
        "<div>Message-ID: &lt;m5@mail.local&gt;</div>"
        '<div class="body"><p>Dòng một.</p><p>Dòng hai.<br>Dòng ba.</p>'
        "<table><tr><td>SKU-1</td><td>200k</td></tr></table></div>"
        "</div>"
        "</body></html>"
    )
    thread = extract_mail_thread_from_html(html)
    assert thread is not None
    assert thread["message_count"] == 1
    msg = thread["messages"][0]
    assert msg["sender"] == "sales@mail.local"
    assert msg["subject"] == "Báo giá #5"
    assert msg["date"] == "2026-03-01T09:00:00Z"
    assert msg["message_id"] == "<m5@mail.local>"
    assert "Dòng một.Dòng hai." not in msg["body_preview"]
    assert "Dòng hai.Dòng ba." not in msg["body_preview"]
    assert "SKU-1200k" not in msg["body_preview"]
    assert "Dòng một." in msg["body_preview"]
    assert "Dòng hai." in msg["body_preview"]
    assert "Dòng ba." in msg["body_preview"]
    assert "SKU-1" in msg["body_preview"] and "200k" in msg["body_preview"]


# ---------------------------------------------------------------------------
# (f) Pagination mail dedup without Message-ID (http_client.py)
# ---------------------------------------------------------------------------

async def test_paginated_mail_deduplicates_overlapping_messages_without_message_id(make_ctx):
    msg1 = {
        "subject": "Báo giá #20",
        "from": "sales@mail.local",
        "date": "2026-03-01T09:00:00Z",
        "body": "Giá ban đầu 100k.",
    }
    msg2_amend = {
        "subject": "Re: Báo giá #20",
        "from": "sales@mail.local",
        "date": "2026-03-01T10:00:00Z",
        "body": "Đính chính giá mới 120k.",
    }
    msg3 = {
        "subject": "Re: Báo giá #20",
        "from": "buyer@mail.local",
        "date": "2026-03-01T11:00:00Z",
        "body": "Đã xác nhận.",
    }

    def handler(req):
        headers = [("Content-Type", "application/json; charset=utf-8")]
        if req["target"] == "/thread":
            headers.append(("Link", '</thread?page=2>; rel="next"'))
            payload = {"messages": [msg1, msg2_amend]}
        elif req["target"] == "/thread?page=2":
            # Overlapping page boundary repeats msg2_amend without any Message-ID
            payload = {"messages": [msg2_amend, msg3]}
        else:
            raise AssertionError(req)
        return 200, headers, json.dumps(payload, ensure_ascii=False).encode("utf-8")

    res = await request_page(
        make_ctx(handler),
        "http://mail.local/thread",
        allowed_hosts=["mail.local"],
        follow_pagination=True,
        max_pages=2,
    )
    assert res["ok"] is True
    assert res["pages_fetched"] == 2
    mt = res["mail_thread"]
    assert mt["message_count"] == 3
    assert len(mt["amendment_messages"]) == 1
    assert [m["body_preview"] for m in mt["messages"]] == [
        "Giá ban đầu 100k.",
        "Đính chính giá mới 120k.",
        "Đã xác nhận.",
    ]


# ---------------------------------------------------------------------------
# (g) Reply-form canonical alias mapping (forms.py) & ancestor References chain (_mail.py)
# ---------------------------------------------------------------------------

async def test_reply_form_maps_canonical_alias_keys_without_duplicate_fields(make_ctx):
    reply_html = (
        '<form action="/mail/send" method="post">'
        '<input type="hidden" name="In-Reply-To" value="<m1@mail.local>">'
        '<input type="hidden" name="References" value="<m1@mail.local>">'
        '<input type="text" name="subject" value="Re: Báo giá #10">'
        '<textarea name="body" required></textarea>'
        '<button type="submit">Send</button></form>'
    ).encode("utf-8")
    captured: list[dict] = []

    def handler(req):
        if req["method"] == "GET":
            return 200, [("Content-Type", "text/html; charset=utf-8")], reply_html
        captured.append(req)
        return 200, [("Content-Type", "text/html; charset=utf-8")], b"<p>Sent</p>"

    res = await submit_form(
        make_ctx(handler),
        "http://mail.local/reply",
        {
            "body": "Đã xác nhận theo bản đính chính.",
            "in_reply_to": "<m2@mail.local>",
            "references": "<m1@mail.local> <m2@mail.local>",
        },
        allowed_hosts=["mail.local"],
    )
    assert res["ok"] is True
    assert len(captured) == 1
    sent_pairs = urllib.parse.parse_qsl(captured[0]["body"].decode("utf-8"), keep_blank_values=True)
    sent_keys = [k for k, _ in sent_pairs]
    assert "in_reply_to" not in sent_keys
    assert "references" not in sent_keys
    sent_dict = dict(sent_pairs)
    assert sent_dict["In-Reply-To"] == "<m2@mail.local>"
    assert sent_dict["References"] == "<m1@mail.local> <m2@mail.local>"


def test_reply_headers_reconstructs_full_ancestor_references_chain():
    thread = extract_mail_thread_from_json({
        "messages": [
            {
                "message_id": "<m1@mail.local>",
                "subject": "Báo giá #30",
                "from": "sales@mail.local",
                "date": "2026-03-01T08:00:00Z",
                "body": "Bản gốc.",
            },
            {
                "message_id": "<m2@mail.local>",
                "in_reply_to": "<m1@mail.local>",
                "subject": "Re: Báo giá #30",
                "from": "buyer@mail.local",
                "date": "2026-03-01T09:00:00Z",
                "body": "Hỏi lại giá.",
            },
            {
                "message_id": "<m3@mail.local>",
                "in_reply_to": "<m2@mail.local>",
                "subject": "Re: Báo giá #30",
                "from": "sales@mail.local",
                "date": "2026-03-01T10:00:00Z",
                "body": "Đính chính giá mới.",
            },
        ]
    })
    assert thread is not None
    assert thread["reply_headers"]["in_reply_to"] == "<m3@mail.local>"
    assert thread["reply_headers"]["references"] == "<m1@mail.local> <m2@mail.local> <m3@mail.local>"
