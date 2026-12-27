"""Offline behavior tests for kit/team_agent/web/http_client.py."""
from __future__ import annotations

import gzip
import json
import unicodedata
import urllib.parse
import zlib

import pytest

from team_agent.contracts import ExecResult
from team_agent.web.http_client import request_page


# ---------------------------------------------------------------------------
# (a) Fixture thiếu cookie / hết phiên
# ---------------------------------------------------------------------------

async def test_missing_cookie_401_flags_auth_required(make_ctx):
    def handler(req):
        return 401, [
            ("Content-Type", "text/html; charset=utf-8"),
            ("WWW-Authenticate", 'Bearer realm="portal"'),
        ], b"<html><body><h1>Unauthorized</h1></body></html>"

    ctx = make_ctx(handler)
    res = await request_page(ctx, "http://shop/orders", allowed_hosts=["shop"])
    assert res["ok"] is True
    assert res["status"] == 401
    assert res["auth_required_suspected"] is True
    assert res["cookies_sent"] == []
    assert res["cookies_received"] == []


async def test_expired_session_redirect_to_login_flags_auth_required(make_ctx):
    def handler(req):
        if req["target"] == "/account":
            return 302, [("Location", "/login?next=%2Faccount")], b""
        if req["target"].startswith("/login"):
            html = (
                "<html><head><title>Sign In</title></head><body>"
                '<div class="alert error">Session expired</div>'
                '<form method="post" action="/login">'
                '<input name="user"><input type="password" name="pw"></form>'
                "</body></html>"
            ).encode("utf-8")
            return 200, [("Content-Type", "text/html; charset=utf-8")], html
        raise AssertionError(f"Unexpected target: {req['target']}")

    ctx = make_ctx(handler)
    res = await request_page(ctx, "http://portal.local/account", allowed_hosts=["portal.local"])
    assert res["ok"] is True
    assert res["status"] == 200
    assert res["final_url"] == "http://portal.local/login?next=%2Faccount"
    assert res["auth_required_suspected"] is True
    assert res["cookies_sent"] == []
    assert res["alerts"] == ["Session expired"]
    assert res["redirect_chain"] == [
        {"from": "http://portal.local/account", "status": 302, "to": "http://portal.local/login?next=%2Faccount"}
    ]


async def test_cookie_max_age_overrides_expires_and_deletes_immediately(make_ctx):
    def handler(req):
        if req["target"] == "/login":
            return 200, [
                ("Content-Type", "text/plain"),
                ("Set-Cookie", "sid=alive123; Path=/; HttpOnly"),
            ], b"logged in"
        if req["target"] == "/logout":
            # Max-Age=0 MUST win over a far-future Expires per RFC 6265
            return 200, [
                ("Content-Type", "text/plain"),
                ("Set-Cookie", "sid=gone; Path=/; Max-Age=0; Expires=Wed, 21 Oct 2099 07:28:00 GMT"),
            ], b"logged out"
        if req["target"] == "/secret":
            if "sid=alive123" in req["headers"].get("Cookie", ""):
                return 200, [("Content-Type", "text/plain")], b"top-secret"
            return 401, [("Content-Type", "text/plain")], b"login required"
        raise AssertionError(req["target"])

    ctx = make_ctx(handler)
    r1 = await request_page(ctx, "http://shop/login", allowed_hosts=["shop"], session_id="s1")
    assert r1["cookies_received"] == ["sid"]

    r2 = await request_page(ctx, "http://shop/secret", allowed_hosts=["shop"], session_id="s1")
    assert r2["status"] == 200 and r2["cookies_sent"] == ["sid"]

    # Isolated session_id does not inherit s1 cookies
    r_iso = await request_page(ctx, "http://shop/secret", allowed_hosts=["shop"], session_id="s2")
    assert r_iso["status"] == 401 and r_iso["cookies_sent"] == []

    # Logout deletes cookie immediately
    await request_page(ctx, "http://shop/logout", allowed_hosts=["shop"], session_id="s1")
    r3 = await request_page(ctx, "http://shop/secret", allowed_hosts=["shop"], session_id="s1")
    assert r3["status"] == 401
    assert r3["cookies_sent"] == []
    assert r3["auth_required_suspected"] is True


# ---------------------------------------------------------------------------
# (b) Fixture redirect & session cookie trên localhost / đơn nhãn / UTF-8 NFC
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("host,set_cookie", [
    ("localhost", "sid=tok_local; Domain=localhost; Path=/"),
    ("shop", "sid=tok_shop; Domain=shop; Path=/"),
    ("mail", "sid=tok_mail; Domain=; Path=/"),
])
async def test_302_post_to_get_and_session_cookie_on_local_and_single_label_hosts(
    make_ctx, host, set_cookie
):
    def handler(req):
        if req["target"] == "/do-login":
            assert req["method"] == "POST"
            return 302, [
                ("Location", "/dashboard"),
                ("Set-Cookie", set_cookie),
            ], b""
        if req["target"] == "/dashboard":
            assert req["method"] == "GET"
            assert req["body"] is None
            assert "Content-Type" not in req["headers"]
            assert "sid=" in req["headers"].get("Cookie", "")
            return 200, [("Content-Type", "text/html; charset=utf-8")], b"<title>Home</title><p>Welcome</p>"
        raise AssertionError(req)

    ctx = make_ctx(handler)
    res = await request_page(
        ctx,
        f"http://{host}/do-login",
        method="POST",
        form={"user": "alice"},
        allowed_hosts=[host],
    )
    assert res["ok"] is True
    assert res["status"] == 200
    assert res["final_url"] == f"http://{host}/dashboard"
    assert res["cookies_received"] == ["sid"]
    assert res["cookies_sent"] == ["sid"]
    assert res["redirect_chain"] == [
        {"from": f"http://{host}/do-login", "status": 302, "to": f"http://{host}/dashboard"}
    ]


async def test_307_preserves_post_and_vietnamese_utf8_nfc_body(make_ctx):
    nfd_name = unicodedata.normalize("NFD", "Nguyễn Văn Ánh — đơn hàng số 1")
    nfc_name = unicodedata.normalize("NFC", nfd_name)

    def handler(req):
        if req["target"] == "/v1/submit":
            return 307, [("Location", "/v2/submit")], b""
        if req["target"] == "/v2/submit":
            assert req["method"] == "POST"
            assert req["body"] is not None
            parsed = dict(urllib.parse.parse_qsl(req["body"].decode("utf-8")))
            assert parsed["customer"] == nfc_name
            assert "application/x-www-form-urlencoded" in req["headers"].get("Content-Type", "")
            return 200, [("Content-Type", "application/json")], b'{"saved": true}'
        raise AssertionError(req)

    ctx = make_ctx(handler)
    res = await request_page(
        ctx,
        "http://shop.local/v1/submit",
        method="POST",
        form={"customer": nfd_name},
        allowed_hosts=["shop.local"],
    )
    assert res["ok"] is True
    assert res["status"] == 200
    assert res["final_url"] == "http://shop.local/v2/submit"
    assert '"saved":true' in res["text_preview"]


async def test_redirect_loop_detected(make_ctx):
    def handler(req):
        if req["target"] == "/a":
            return 302, [("Location", "/b")], b""
        if req["target"] == "/b":
            return 302, [("Location", "/a")], b""
        raise AssertionError(req)

    ctx = make_ctx(handler)
    res = await request_page(ctx, "http://shop/a", allowed_hosts=["shop"])
    assert res["ok"] is False
    assert res["error"]["code"] == "WEB_REDIRECT_LOOP"
    assert res["error"]["retryable"] is False
    assert len(res["redirect_chain"]) == 2


async def test_cross_host_redirect_strips_authorization_header(make_ctx):
    seen_headers: list[tuple[str, dict[str, str]]] = []

    def handler(req):
        seen_headers.append((req["host"], dict(req["headers"])))
        if req["host"] == "api.local":
            return 302, [("Location", "http://cdn.local/data")], b""
        return 200, [("Content-Type", "text/plain")], b"ok"

    ctx = make_ctx(handler)
    res = await request_page(
        ctx,
        "http://api.local/item",
        headers={"Authorization": "Bearer secret-token"},
        allowed_hosts=["api.local", "cdn.local"],
    )
    assert res["ok"] is True
    assert seen_headers[0][0] == "api.local"
    assert seen_headers[0][1].get("Authorization") == "Bearer secret-token"
    assert seen_headers[1][0] == "cdn.local"
    assert "Authorization" not in seen_headers[1][1]


async def test_gzip_deflate_and_max_bytes_truncation(make_ctx):
    payload_text = "Xin chào " * 500
    gz_bytes = gzip.compress(payload_text.encode("utf-8"))
    df_bytes = zlib.compress(b"hello-deflate")

    def handler(req):
        if req["target"] == "/gz":
            return 200, [("Content-Type", "text/plain; charset=utf-8"), ("Content-Encoding", "gzip")], gz_bytes
        if req["target"] == "/df":
            return 200, [("Content-Type", "text/plain; charset=utf-8"), ("Content-Encoding", "deflate")], df_bytes
        raise AssertionError(req)

    ctx = make_ctx(handler)
    r_gz = await request_page(ctx, "http://shop/gz", allowed_hosts=["shop"], max_bytes=1024, max_chars=200)
    assert r_gz["ok"] is True
    assert r_gz["truncated"] is True
    assert r_gz["text_preview"].startswith("Xin chào")

    r_df = await request_page(ctx, "http://shop/df", allowed_hosts=["shop"])
    assert r_df["ok"] is True
    assert r_df["text_preview"] == "hello-deflate"


# ---------------------------------------------------------------------------
# (c) Fixture nguồn ngoài allowlist & chống URL parser confusion
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("bad_url", [
    "http://evil.com/steal",
    "http://shop.local.evil.com/steal",
    "http://evil-shop.local/steal",
    "http://shop.local:9000/wrong-port",
    "//evil.com/proto-relative",
    r"http://evil.com\@shop.local/",
    "http://shop.local@evil.com/",
    "file:///etc/passwd",
    "http://169.254.169.254/latest/meta-data/",
    "http://metadata.google.internal/computeMetadata/v1/",
    "http://0.0.0.0/",
    "http://[::ffff:169.254.169.254]/",
    "http://2852039166/",
    "http://0xa9fea9fe/",
    "http://0251.0376.0251.0376/",
    "http://127.1/",
    " http://shop.local/",
    "http://shop.local/\nInjected",
])
async def test_allowlist_and_parser_confusion_blocked_before_exec(make_ctx, bad_url):
    ctx = make_ctx(lambda req: (_ for _ in ()).throw(AssertionError("Must never connect")))
    res = await request_page(ctx, bad_url, allowed_hosts=["shop.local:80"])
    assert res["ok"] is False
    assert res["error"]["code"] == "WEB_ALLOWLIST_BLOCKED"
    assert res["error"]["retryable"] is False
    assert ctx.commands == []


async def test_redirect_to_host_outside_allowlist_is_blocked(make_ctx):
    def handler(req):
        assert req["host"] == "shop.local"
        return 302, [("Location", "http://evil.com/exfil")], b""

    ctx = make_ctx(handler)
    res = await request_page(ctx, "http://shop.local/go", allowed_hosts=["shop.local"])
    assert res["ok"] is False
    assert res["error"]["code"] == "WEB_ALLOWLIST_BLOCKED"
    assert res["error"]["retryable"] is False
    assert len(ctx.transport.requests) == 1
    assert res["redirect_chain"] == [
        {"from": "http://shop.local/go", "status": 302, "to": "http://evil.com/exfil"}
    ]


# ---------------------------------------------------------------------------
# (d) Tôn trọng budget, exit_code != 0, shell-safety, và chưng cất HTML
# ---------------------------------------------------------------------------

async def test_respects_remaining_seconds_and_nonzero_exit_code(make_ctx):
    ctx_exhausted = make_ctx(remaining=0.0)
    res_budget = await request_page(ctx_exhausted, "http://shop/x", allowed_hosts=["shop"])
    assert res_budget["ok"] is False
    assert res_budget["error"]["code"] == "WEB_BUDGET_EXCEEDED"
    assert ctx_exhausted.commands == []

    ctx_low = make_ctx(lambda req: (200, [("Content-Type", "text/plain")], b"ok"), remaining=6.0)
    res_low = await request_page(ctx_low, "http://shop/x", allowed_hosts=["shop"], timeout_sec=30.0)
    assert res_low["ok"] is True
    assert ctx_low.commands[0][1] <= 6.0

    ctx_fail = make_ctx(force_exec_result=ExecResult(exit_code=1, stdout='{"ok":true}', stderr="python3 crashed"))
    res_fail = await request_page(ctx_fail, "http://shop/x", allowed_hosts=["shop"])
    assert res_fail["ok"] is False
    assert res_fail["error"]["code"] == "WEB_EXEC_FAILED"
    assert res_fail["error"]["retryable"] is True
    assert "python3 crashed" in res_fail["error"]["message"]


async def test_html_distillation_and_shell_metacharacters_safety(make_ctx):
    html = (
        "<html><head><title>Đơn hàng</title>"
        '<base href="/portal/v2/">'
        "<style>.hidden{display:none}</style>"
        "<script>var secret='SHOULD_NOT_APPEAR';</script>"
        "</head><body>"
        "<noscript>No JS</noscript><svg><text>SVG_NOISE</text></svg><template>TPL_NOISE</template>"
        '<div role="alert">Cảnh báo tồn kho</div>'
        "<table><tr><th>Mã</th><th>Trạng thái</th></tr><tr><td>DH01</td><td>Mới</td></tr></table>"
        '<a href="orders/DH01">Chi tiết</a><a href="orders?page=2" rel="next">Tiếp</a>'
        '<form id="f1" action="orders/update" method="post">'
        '<input type="hidden" name="csrf" value="abc">'
        '<input name="note" required>'
        '<button type="submit">Lưu</button></form>'
        "</body></html>"
    ).encode("utf-8")

    def handler(req):
        return 200, [("Content-Type", "text/html; charset=utf-8")], html

    ctx = make_ctx(handler)
    res = await request_page(
        ctx,
        "http://shop.local/start?q=$(whoami)&x=`id`",
        allowed_hosts=["shop.local"],
        max_chars=500,
    )
    assert res["ok"] is True
    assert res["title"] == "Đơn hàng"
    for noise in ("SHOULD_NOT_APPEAR", ".hidden", "No JS", "SVG_NOISE", "TPL_NOISE"):
        assert noise not in res["text_preview"]
    assert res["alerts"] == ["Cảnh báo tồn kho"]
    assert res["tables"] == [{"headers": ["Mã", "Trạng thái"], "rows": [["DH01", "Mới"]], "truncated": False}]
    assert res["links"][0]["href"] == "http://shop.local/portal/v2/orders/DH01"
    assert res["pagination"] == [{"kind": "next", "text": "Tiếp", "href": "http://shop.local/portal/v2/orders?page=2"}]
    assert res["forms"][0]["action"] == "http://shop.local/portal/v2/orders/update"
    assert res["forms"][0]["id"] == "f1"


async def test_cookie_path_boundary_and_past_expires_and_308(make_ctx):
    def handler(req):
        if req["target"] == "/set":
            return 200, [
                ("Content-Type", "text/plain"),
                ("Set-Cookie", "admin_tok=secret; Path=/admin"),
                ("Set-Cookie", "old_tok=dead; Path=/; Expires=Wed, 21 Oct 2015 07:28:00 GMT"),
            ], b"set"
        if req["target"] == "/admin/panel":
            assert req["headers"].get("Cookie") == "admin_tok=secret"
            return 200, [("Content-Type", "text/plain")], b"panel"
        if req["target"] == "/admin2":
            # RFC 6265 §5.4: Path=/admin MUST NOT match /admin2
            assert "Cookie" not in req["headers"]
            return 200, [("Content-Type", "text/plain")], b"other"
        if req["target"] == "/p1":
            return 308, [("Location", "/p2")], b""
        if req["target"] == "/p2":
            assert req["method"] == "POST"
            assert req["body"] == b'{"k":1}'
            return 200, [("Content-Type", "application/json")], b'{"ok":1}'
        raise AssertionError(req)

    ctx = make_ctx(handler)
    await request_page(ctx, "http://shop/set", allowed_hosts=["shop"])
    r_admin = await request_page(ctx, "http://shop/admin/panel", allowed_hosts=["shop"])
    assert r_admin["cookies_sent"] == ["admin_tok"]
    r_admin2 = await request_page(ctx, "http://shop/admin2", allowed_hosts=["shop"])
    assert r_admin2["cookies_sent"] == []
    r_308 = await request_page(ctx, "http://shop/p1", method="POST", json_body={"k": 1}, allowed_hosts=["shop"])
    assert r_308["ok"] is True and r_308["final_url"] == "http://shop/p2"


def test_real_posix_sh_executes_runner_heredoc_without_shell_expansion():
    import json
    import subprocess
    from team_agent.web.http_client import _build_exec_command

    # Blocked metadata host guarantees zero network while exercising real sh + python3 fd3 heredoc.
    cmd = _build_exec_command({
        "url": "http://169.254.169.254/latest?x=$(echo_pwned)&y=`id`",
        "method": "GET",
        "headers": {"X-Note": "Tiếng Việt $HOME $(uname)"},
    })
    proc = subprocess.run(["sh", "-c", cmd], capture_output=True, text=True, check=False)
    assert proc.returncode == 0, proc.stderr
    parsed = json.loads(proc.stdout)
    assert parsed["ok"] is False
    assert parsed["error"]["code"] == "WEB_ALLOWLIST_BLOCKED"


# ---------------------------------------------------------------------------
# PR 2: Fixture phân trang (RFC 8288 Link header + nhãn tiếng Việt + chống lặp)
# ---------------------------------------------------------------------------

async def test_pagination_rfc8288_link_header_vietnamese_labels_and_cycle_stop(make_ctx):
    def handler(req):
        if req["target"] == "/orders":
            html = b"<html><body><table><tr><th>ID</th></tr><tr><td>O1</td></tr></table></body></html>"
            return 200, [
                ("Content-Type", "text/html; charset=utf-8"),
                ("Link", '</orders?page=2>; rel="next", </orders?page=5>; rel="last"'),
            ], html
        if req["target"] == "/orders?page=2":
            html = (
                "<html><body><table><tr><th>ID</th></tr><tr><td>O2</td></tr></table>"
                '<a href="/orders?page=3">Trang sau »</a></body></html>'
            ).encode("utf-8")
            return 200, [("Content-Type", "text/html; charset=utf-8")], html
        if req["target"] == "/orders?page=3":
            html = (
                "<html><body><table><tr><th>ID</th></tr><tr><td>O3</td></tr></table>"
                '<a href="/orders?page=4">Tiếp</a></body></html>'
            ).encode("utf-8")
            return 200, [("Content-Type", "text/html; charset=utf-8")], html
        if req["target"] == "/loop":
            return 200, [("Content-Type", "text/html; charset=utf-8")], (
                '<html><body><p>Page A</p><a href="/loop?page=2">Trang sau</a></body></html>'
            ).encode("utf-8")
        if req["target"] == "/loop?page=2":
            return 200, [("Content-Type", "text/html; charset=utf-8")], (
                '<html><body><p>Page B</p><a href="/loop">Trang sau</a></body></html>'
            ).encode("utf-8")
        if req["target"] == "/evil-next":
            return 200, [("Content-Type", "text/html; charset=utf-8")], (
                '<html><body><p>Safe Page 1</p><a rel="next" href="http://evil.com/p2">Next</a></body></html>'
            ).encode("utf-8")
        raise AssertionError(req)

    ctx = make_ctx(handler)
    res = await request_page(
        ctx,
        "http://shop.local/orders",
        allowed_hosts=["shop.local"],
        follow_pagination=True,
        max_pages=3,
    )
    assert res["ok"] is True
    assert res["pages_fetched"] == 3
    assert res["has_more"] is True
    assert res["next_url"] == "http://shop.local/orders?page=4"
    assert res["tables"][0]["rows"] == [["O1"], ["O2"], ["O3"]]

    # Cycle detection stops deterministically after 2 distinct pages
    r_loop = await request_page(
        ctx,
        "http://shop.local/loop",
        allowed_hosts=["shop.local"],
        follow_pagination=True,
        max_pages=5,
    )
    assert r_loop["ok"] is True
    assert r_loop["pages_fetched"] == 2
    assert r_loop["has_more"] is False
    assert r_loop["next_url"] is None
    assert r_loop["pagination_stopped_reason"] == "cycle_detected"

    # Out-of-allowlist pagination next link is NEVER fetched
    r_evil = await request_page(
        ctx,
        "http://shop.local/evil-next",
        allowed_hosts=["shop.local"],
        follow_pagination=True,
        max_pages=3,
    )
    assert r_evil["ok"] is True
    assert r_evil["pages_fetched"] == 1
    assert r_evil["has_more"] is False
    assert r_evil["pagination_stopped_reason"] == "allowlist_blocked"
    assert all(r["host"] == "shop.local" for r in ctx.transport.requests)


# ---------------------------------------------------------------------------
# PR 2: Fixture nhiều thư và bản đính chính (sắp xếp + cờ is_amendment + reply_headers)
# ---------------------------------------------------------------------------

async def test_email_thread_reconstruction_amendment_detection_and_reply_headers(make_ctx):
    # Intentionally out of chronological order in HTML to verify deterministic timestamp sorting
    thread_html = (
        "<html><body>"
        '<article class="mail-message" data-message-id="<msg-3@mail.local>" '
        'data-in-reply-to="<msg-2@mail.local>" data-references="<msg-1@mail.local> <msg-2@mail.local>">'
        '<h3 class="subject">Re: Trả lời: Đính chính báo giá #108</h3>'
        '<span class="sender">sales@mail.local</span>'
        '<time datetime="2026-03-01T12:30:00Z">Sun, 01 Mar 2026 12:30:00 +0000</time>'
        '<div class="mail-text">Đính chính số lượng từ 10 lên 15 và đơn giá mới 200.000đ.</div>'
        "</article>"
        '<article class="mail-message" data-message-id="<msg-1@mail.local>">'
        '<h3 class="subject">Báo giá #108</h3>'
        '<span class="sender">sales@mail.local</span>'
        '<time>Sun, 01 Mar 2026 09:00:00 +0000</time>'
        '<div class="mail-text">Gửi anh báo giá ban đầu: số lượng 10, đơn giá 180.000đ.</div>'
        "</article>"
        '<article class="mail-message" data-message-id="<msg-2@mail.local>" '
        'data-in-reply-to="<msg-1@mail.local>" data-references="<msg-1@mail.local>">'
        '<h3 class="subject">Re: Báo giá #108</h3>'
        '<span class="sender">buyer@mail.local</span>'
        '<time>Sun, 01 Mar 2026 10:15:00 +0000</time>'
        '<div class="mail-text">Vui lòng kiểm tra lại số lượng giúp tôi.</div>'
        "</article>"
        "</body></html>"
    ).encode("utf-8")

    ctx = make_ctx(lambda req: (200, [("Content-Type", "text/html; charset=utf-8")], thread_html))
    res = await request_page(ctx, "http://mail.local/threads/108", allowed_hosts=["mail.local"])
    assert res["ok"] is True
    thread = res["mail_thread"]
    assert thread["message_count"] == 3
    assert [m["message_id"] for m in thread["messages"]] == [
        "<msg-1@mail.local>",
        "<msg-2@mail.local>",
        "<msg-3@mail.local>",
    ]
    assert thread["messages"][0]["is_amendment"] is False
    assert thread["messages"][2]["is_amendment"] is True
    assert "đính chính" in thread["messages"][2]["amendment_signals"]
    assert thread["has_amendment"] is True
    assert len(thread["amendment_messages"]) == 1
    assert thread["amendment_messages"][0]["message_id"] == "<msg-3@mail.local>"
    assert thread["normalized_subject"] == "Báo giá #108"
    assert thread["reply_headers"] == {
        "in_reply_to": "<msg-3@mail.local>",
        "references": "<msg-1@mail.local> <msg-2@mail.local> <msg-3@mail.local>",
        "subject": "Re: Trả lời: Đính chính báo giá #108",
    }


async def test_pagination_stops_on_no_new_content_and_json_mail_thread_amendment(make_ctx):
    import json as _json

    def handler(req):
        if req["target"] in ("/dup-list", "/dup-list?page=2"):
            body = b'<html><body><p>Same item list</p><a href="/dup-list?page=2">Trang sau</a></body></html>'
            return 200, [("Content-Type", "text/html; charset=utf-8")], body
        if req["target"] == "/api/thread":
            payload = {
                "messages": [
                    {
                        "message_id": "<a@mail.local>",
                        "subject": "Order #5",
                        "from": "ops@mail.local",
                        "date": "2026-03-02T08:00:00Z",
                        "body": "Initial qty: 5",
                    },
                    {
                        "message_id": "<b@mail.local>",
                        "in_reply_to": "<a@mail.local>",
                        "references": "<a@mail.local>",
                        "subject": "Re: Order #5 (Correction)",
                        "from": "ops@mail.local",
                        "date": "2026-03-02T09:00:00Z",
                        "body": "Correction: qty superseded to 8.",
                    },
                ]
            }
            return 200, [("Content-Type", "application/json")], _json.dumps(payload).encode("utf-8")
        raise AssertionError(req)

    ctx = make_ctx(handler)
    r_dup = await request_page(
        ctx,
        "http://shop.local/dup-list",
        allowed_hosts=["shop.local"],
        follow_pagination=True,
        max_pages=4,
    )
    assert r_dup["ok"] is True
    assert r_dup["pages_fetched"] == 1
    assert r_dup["has_more"] is False
    assert r_dup["pagination_stopped_reason"] == "no_new_content"

    r_json = await request_page(ctx, "http://mail.local/api/thread", allowed_hosts=["mail.local"])
    assert r_json["ok"] is True
    mt = r_json["mail_thread"]
    assert mt["has_amendment"] is True
    assert mt["latest_message_id"] == "<b@mail.local>"
    assert mt["reply_headers"]["in_reply_to"] == "<b@mail.local>"
    assert mt["reply_headers"]["references"] == "<a@mail.local> <b@mail.local>"


@pytest.mark.parametrize("body_prefix", ["", "Nội dung tham khảo. " * 40], ids=["short-body", "beyond-preview"])
async def test_pagination_preserves_amendment_detected_in_message_body(make_ctx, body_prefix):
    original = "<original@mail.local>"
    correction = "<correction@mail.local>"

    def handler(req):
        headers = [("Content-Type", "application/json; charset=utf-8")]
        if req["target"] == "/thread":
            headers.append(("Link", '</thread?page=2>; rel="next"'))
            message = {"message_id": original, "subject": "Báo giá", "body": "Giá 100."}
        else:
            assert req["target"] == "/thread?page=2"
            message = {
                "message_id": correction,
                "in_reply_to": original,
                "subject": "Re: Báo giá",
                "body": body_prefix + "Đính chính giá mới 120.",
            }
        return 200, headers, json.dumps({"messages": [message]}, ensure_ascii=False).encode("utf-8")

    result = await request_page(
        make_ctx(handler),
        "http://mail.local/thread",
        allowed_hosts=["mail.local"],
        follow_pagination=True,
    )

    assert result["pages_fetched"] == 2
    thread = result["mail_thread"]
    assert [message["message_id"] for message in thread["messages"]] == [original, correction]
    assert thread["has_amendment"] is True
    assert [message["message_id"] for message in thread["amendment_messages"]] == [correction]
    assert thread["amendment_messages"][0]["amendment_signals"] == ["đính chính"]
    assert thread["reply_headers"]["in_reply_to"] == correction
    assert len(thread["messages"][1]["body_preview"]) <= 600


async def test_pagination_merges_30_rows_across_3_pages_in_compact_mode(make_ctx):
    def make_table_page(page_num: int, has_next: bool) -> bytes:
        rows = "".join(
            f"<tr><td>R{(page_num - 1) * 10 + i}</td><td>Val{i}</td></tr>"
            for i in range(1, 11)
        )
        nxt = f'<a href="/rows?page={page_num + 1}">Trang sau</a>' if has_next else ""
        return f"<html><body><table><tr><th>ID</th><th>Name</th></tr>{rows}</table>{nxt}</body></html>".encode("utf-8")

    def handler(req):
        if req["target"] == "/rows":
            return 200, [("Content-Type", "text/html; charset=utf-8")], make_table_page(1, True)
        if req["target"] == "/rows?page=2":
            return 200, [("Content-Type", "text/html; charset=utf-8")], make_table_page(2, True)
        if req["target"] == "/rows?page=3":
            return 200, [("Content-Type", "text/html; charset=utf-8")], make_table_page(3, False)
        raise AssertionError(req)

    ctx = make_ctx(handler)
    res = await request_page(
        ctx,
        "http://shop.local/rows",
        allowed_hosts=["shop.local"],
        detail="compact",
        follow_pagination=True,
        max_pages=3,
    )
    assert res["ok"] is True
    assert res["pages_fetched"] == 3
    assert len(res["tables"]) == 1
    assert len(res["tables"][0]["rows"]) == 30
    assert res["tables"][0]["rows"][0] == ["R1", "Val1"]
    assert res["tables"][0]["rows"][-1] == ["R30", "Val10"]
    assert res["tables"][0]["truncated"] is False
    assert res["total_rows_fetched"] == 30
    assert res["returned_rows"] == 30
    assert res["tables_truncated"] is False
    assert res["stop_reason"] == "no_next_link"
    assert res["next_url"] is None


async def test_pagination_water_filling_preserves_short_pages_when_exceeding_ceiling(make_ctx):
    p1_huge = "A" * 35_000
    p1_20k = "X" * 20_000
    p2_exact = "B" * 490 + "END_PAGE_2"
    p3_exact = "C" * 490 + "END_PAGE_3"
    assert len(p2_exact) == 500 and len(p3_exact) == 500

    def handler(req):
        if req["target"] == "/big":
            return 200, [
                ("Content-Type", "text/plain; charset=utf-8"),
                ("Link", '</big?page=2>; rel="next"'),
            ], p1_huge.encode("utf-8")
        if req["target"] == "/big?page=2":
            return 200, [
                ("Content-Type", "text/plain; charset=utf-8"),
                ("Link", '</big?page=3>; rel="next"'),
            ], p2_exact.encode("utf-8")
        if req["target"] == "/big?page=3":
            return 200, [("Content-Type", "text/plain; charset=utf-8")], p3_exact.encode("utf-8")
        if req["target"] == "/skew":
            return 200, [
                ("Content-Type", "text/plain; charset=utf-8"),
                ("Link", '</skew?page=2>; rel="next"'),
            ], p1_20k.encode("utf-8")
        if req["target"] == "/skew?page=2":
            return 200, [
                ("Content-Type", "text/plain; charset=utf-8"),
                ("Link", '</skew?page=3>; rel="next"'),
            ], p2_exact.encode("utf-8")
        if req["target"] == "/skew?page=3":
            return 200, [("Content-Type", "text/plain; charset=utf-8")], p3_exact.encode("utf-8")
        raise AssertionError(req)

    ctx = make_ctx(handler)
    # Case A: total exceeds hard 32,000 ceiling (max_chars=12000 * 3 -> capped at 32000)
    r_ceil = await request_page(
        ctx,
        "http://shop.local/big",
        allowed_hosts=["shop.local"],
        follow_pagination=True,
        max_pages=3,
        max_chars=12_000,
    )
    assert r_ceil["ok"] is True
    assert r_ceil["pages_fetched"] == 3
    assert r_ceil["text_truncated"] is True
    assert len(r_ceil["text_preview"]) == 32_000
    assert f"[Page 2] {p2_exact}" in r_ceil["text_preview"]
    assert f"[Page 3] {p3_exact}" in r_ceil["text_preview"]
    p1_segment = r_ceil["text_preview"].split("\n\n[Page 2] ")[0]
    assert len(p1_segment) > 30_000

    # Case B: total (21,000) exceeds effective_max_chars (4000 * 3 = 12,000)
    r_skew = await request_page(
        ctx,
        "http://shop.local/skew",
        allowed_hosts=["shop.local"],
        follow_pagination=True,
        max_pages=3,
        max_chars=4000,
    )
    assert r_skew["ok"] is True
    assert r_skew["text_truncated"] is True
    assert len(r_skew["text_preview"]) == 12_000
    assert f"[Page 2] {p2_exact}" in r_skew["text_preview"]
    assert f"[Page 3] {p3_exact}" in r_skew["text_preview"]
    p1_skew_seg = r_skew["text_preview"].split("\n\n[Page 2] ")[0]
    assert len(p1_skew_seg) > 10_000


async def test_pagination_keeps_100_percent_when_under_effective_max_chars(make_ctx):
    p1 = "P1_" + ("a" * 2400) + "_TAIL1"
    p2 = "P2_" + ("b" * 2400) + "_TAIL2"
    p3 = "P3_" + ("c" * 2400) + "_TAIL3"

    def handler(req):
        if req["target"] == "/fit":
            return 200, [("Content-Type", "text/plain"), ("Link", '</fit?page=2>; rel="next"')], p1.encode()
        if req["target"] == "/fit?page=2":
            return 200, [("Content-Type", "text/plain"), ("Link", '</fit?page=3>; rel="next"')], p2.encode()
        if req["target"] == "/fit?page=3":
            return 200, [("Content-Type", "text/plain")], p3.encode()
        raise AssertionError(req)

    ctx = make_ctx(handler)
    # 3 * ~2409 chars = ~7258 < effective_max_chars (4000 * 3 = 12000)
    res = await request_page(
        ctx,
        "http://shop.local/fit",
        allowed_hosts=["shop.local"],
        follow_pagination=True,
        max_pages=3,
        max_chars=4000,
    )
    assert res["ok"] is True
    assert res["pages_fetched"] == 3
    assert res["text_truncated"] is False
    assert res["truncated"] is False
    assert res["text_preview"] == f"[Page 1] {p1}\n\n[Page 2] {p2}\n\n[Page 3] {p3}"


async def test_pagination_metadata_next_url_and_stop_reason_when_max_pages_reached(make_ctx):
    def handler(req):
        pages_map = {
            "/items": (b"<p>Item 1</p>", '</items?page=2>; rel="next"'),
            "/items?page=2": (b"<p>Item 2</p>", '</items?page=3>; rel="next"'),
            "/items?page=3": (b"<p>Item 3</p>", '</items?page=4>; rel="next"'),
            "/items?page=4": (b"<p>Item 4</p>", None),
        }
        body, link = pages_map[req["target"]]
        hdrs = [("Content-Type", "text/html; charset=utf-8")]
        if link:
            hdrs.append(("Link", link))
        return 200, hdrs, body

    ctx = make_ctx(handler)
    r_capped = await request_page(
        ctx,
        "http://shop.local/items",
        allowed_hosts=["shop.local"],
        follow_pagination=True,
        max_pages=3,
    )
    assert r_capped["ok"] is True
    assert r_capped["pages_fetched"] == 3
    assert r_capped["stop_reason"] == "max_pages_reached"
    assert r_capped["next_url"] == "http://shop.local/items?page=4"
    assert r_capped["has_more"] is True

    r_all = await request_page(
        ctx,
        "http://shop.local/items",
        allowed_hosts=["shop.local"],
        follow_pagination=True,
        max_pages=5,
    )
    assert r_all["ok"] is True
    assert r_all["pages_fetched"] == 4
    assert r_all["stop_reason"] == "no_next_link"
    assert r_all["next_url"] is None
    assert r_all["has_more"] is False


async def test_email_thread_orders_newest_first_without_timestamps_via_in_reply_to(make_ctx):
    # Webmail displays newest-first and dates are non-standard relative labels (unparseable timestamps)
    html = (
        "<html><body>"
        '<article class="mail-message" data-message-id="<m3@mail.local>" data-in-reply-to="<m2@mail.local>">'
        '<h3 class="subject">Re: Đính chính đơn hàng</h3>'
        '<span class="date">14:30 hôm nay</span>'
        '<div class="mail-text">Đính chính tổng tiền thành 500k.</div>'
        "</article>"
        '<article class="mail-message" data-message-id="<m2@mail.local>" data-in-reply-to="<m1@mail.local>">'
        '<h3 class="subject">Re: Đơn hàng</h3>'
        '<span class="date">10:00 hôm nay</span>'
        '<div class="mail-text">Cho tôi hỏi lại tổng tiền.</div>'
        "</article>"
        '<article class="mail-message" data-message-id="<m1@mail.local>">'
        '<h3 class="subject">Đơn hàng</h3>'
        '<span class="date">Hôm qua</span>'
        '<div class="mail-text">Tổng tiền ban đầu 400k.</div>'
        "</article>"
        "</body></html>"
    ).encode("utf-8")

    ctx = make_ctx(lambda req: (200, [("Content-Type", "text/html; charset=utf-8")], html))
    res = await request_page(ctx, "http://mail.local/thread/newest-first", allowed_hosts=["mail.local"])
    assert res["ok"] is True
    mt = res["mail_thread"]
    assert [m["message_id"] for m in mt["messages"]] == [
        "<m1@mail.local>",
        "<m2@mail.local>",
        "<m3@mail.local>",
    ]
    assert mt["latest_message_id"] == "<m3@mail.local>"
    assert mt["reply_headers"]["in_reply_to"] == "<m3@mail.local>"
    assert mt["has_amendment"] is True


async def test_email_fallback_plain_text_splits_when_from_precedes_message_id(make_ctx):
    plain_html = (
        "<html><body><pre>"
        "From: a@mail.local\n"
        "Date: Sun, 01 Mar 2026 09:00:00 +0000\n"
        "Subject: Quote #9\n"
        "Message-ID: <p1@mail.local>\n"
        "Initial quote 100.\n\n"
        "From: b@mail.local\n"
        "Date: Sun, 01 Mar 2026 11:00:00 +0000\n"
        "Subject: Re: Quote #9\n"
        "In-Reply-To: <p1@mail.local>\n"
        "Message-ID: <p2@mail.local>\n"
        "Đính chính giá mới 120.\n"
        "</pre></body></html>"
    ).encode("utf-8")

    ctx = make_ctx(lambda req: (200, [("Content-Type", "text/html; charset=utf-8")], plain_html))
    res = await request_page(ctx, "http://mail.local/plain/9", allowed_hosts=["mail.local"])
    assert res["ok"] is True
    mt = res["mail_thread"]
    assert mt["message_count"] == 2
    assert mt["messages"][0]["sender"] == "a@mail.local"
    assert mt["messages"][0]["message_id"] == "<p1@mail.local>"
    assert mt["messages"][0]["body_preview"] == "Initial quote 100."
    assert mt["messages"][1]["sender"] == "b@mail.local"
    assert mt["messages"][1]["subject"] == "Re: Quote #9"
    assert mt["messages"][1]["message_id"] == "<p2@mail.local>"
    assert mt["messages"][1]["is_amendment"] is True
    assert "Đính chính giá mới 120." in mt["messages"][1]["body_preview"]


# ---------------------------------------------------------------------------
# Round 1: Cookie merging, case-insensitive header hygiene, redirect & pagination security
# ---------------------------------------------------------------------------

def _single_header_ci(headers: dict[str, str], name: str) -> str:
    matches = [v for k, v in headers.items() if k.lower() == name.lower()]
    assert len(matches) == 1, f"Expected exactly 1 {name!r} header, got keys {[k for k in headers if k.lower() == name.lower()]}"
    return matches[0]


def _parse_cookie_pairs(cookie_header: str) -> list[tuple[str, str]]:
    pairs: list[tuple[str, str]] = []
    for part in cookie_header.split(";"):
        part = part.strip()
        if not part or "=" not in part:
            continue
        k, v = part.split("=", 1)
        pairs.append((k.strip(), v.strip()))
    return pairs


async def test_cookie_header_merges_caller_and_jar_with_case_insensitive_dedup(make_ctx):
    seen_cookie_headers: list[dict[str, str]] = []

    def handler(req):
        seen_cookie_headers.append(dict(req["headers"]))
        if req["target"] == "/login":
            return 200, [
                ("Content-Type", "text/plain"),
                ("Set-Cookie", "sid=jar_fresh; Path=/"),
                ("Set-Cookie", "jar_only=from_jar; Path=/"),
            ], b"ok"
        if req["target"] == "/orders":
            return 200, [("Content-Type", "text/plain")], b"orders"
        if req["target"] == "/refresh":
            return 302, [
                ("Location", "/after"),
                ("Set-Cookie", "sid=rotated; Path=/"),
            ], b""
        if req["target"] == "/after":
            return 200, [("Content-Type", "text/plain")], b"after"
        raise AssertionError(req)

    ctx = make_ctx(handler)
    await request_page(ctx, "http://shop/login", allowed_hosts=["shop"], session_id="merge")

    # Canonical "Cookie" header: jar overrides stale sid, preserves distinct caller cookies & '=' padding
    r1 = await request_page(
        ctx,
        "http://shop/orders",
        headers={"Cookie": "sid=caller_stale; caller_only=keep; token=abc=="},
        allowed_hosts=["shop"],
        session_id="merge",
    )
    assert r1["ok"] is True
    pairs1 = _parse_cookie_pairs(_single_header_ci(seen_cookie_headers[-1], "Cookie"))
    names1 = [k for k, _ in pairs1]
    assert names1.count("sid") == 1
    assert dict(pairs1) == {
        "sid": "jar_fresh",
        "jar_only": "from_jar",
        "caller_only": "keep",
        "token": "abc==",
    }

    # Lowercase "cookie" header: MUST NOT emit duplicate cookie + Cookie headers
    r2 = await request_page(
        ctx,
        "http://shop/orders",
        headers={"cookie": "sid=caller_stale; caller_only=keep"},
        allowed_hosts=["shop"],
        session_id="merge",
    )
    assert r2["ok"] is True
    pairs2 = _parse_cookie_pairs(_single_header_ci(seen_cookie_headers[-1], "Cookie"))
    assert [k for k, _ in pairs2].count("sid") == 1
    assert dict(pairs2) == {
        "sid": "jar_fresh",
        "jar_only": "from_jar",
        "caller_only": "keep",
    }

    # Same-origin redirect updates sid in jar while keeping distinct caller cookie
    r3 = await request_page(
        ctx,
        "http://shop/refresh",
        headers={"cookie": "sid=caller_stale; extra=stay"},
        allowed_hosts=["shop"],
        session_id="merge",
    )
    assert r3["ok"] is True and r3["final_url"] == "http://shop/after"
    pairs3 = _parse_cookie_pairs(_single_header_ci(seen_cookie_headers[-1], "Cookie"))
    assert [k for k, _ in pairs3].count("sid") == 1
    assert dict(pairs3) == {
        "sid": "rotated",
        "jar_only": "from_jar",
        "extra": "stay",
    }


@pytest.mark.parametrize(
    "start_url,target_url,allowed_hosts,cookie_key,seed_target_jar",
    [
        ("http://api.local/start", "http://cdn.local/file", ["api.local", "cdn.local"], "Cookie", False),
        ("http://api.local/start", "http://cdn.local/file", ["api.local", "cdn.local"], "cookie", False),
        ("http://api.local/start", "http://cdn.local/file", ["api.local", "cdn.local"], "cookie", True),
        ("http://api.local:8080/start", "http://api.local:9090/file", ["api.local:8080", "api.local:9090"], "COOKIE", False),
        ("https://shop.local/start", "http://shop.local/plain", ["shop.local"], "Cookie", False),
        ("https://shop.local:8443/start", "http://shop.local:8443/plain", ["shop.local:8443"], "cookie", False),
    ],
    ids=[
        "cross-host-title",
        "cross-host-lower",
        "cross-host-lower-with-target-jar",
        "cross-port-upper",
        "https-downgrade-default-port",
        "https-downgrade-same-port",
    ],
)
async def test_cross_origin_and_https_downgrade_redirects_strip_cookie_header_any_casing(
    make_ctx, start_url, target_url, allowed_hosts, cookie_key, seed_target_jar
):
    seen: list[dict[str, str]] = []

    def handler(req):
        if req["target"] == "/seed-cdn":
            return 200, [("Content-Type", "text/plain"), ("Set-Cookie", "cdn_sid=ok; Path=/")], b"seeded"
        seen.append(dict(req["headers"]))
        if req["target"] == "/start":
            return 302, [("Location", target_url)], b""
        return 200, [("Content-Type", "text/plain")], b"done"

    ctx = make_ctx(handler)
    if seed_target_jar:
        await request_page(ctx, "http://cdn.local/seed-cdn", allowed_hosts=allowed_hosts, session_id="redir")

    res = await request_page(
        ctx,
        start_url,
        headers={cookie_key: "caller_secret=topsecret", "Authorization": "Bearer secret-tok"},
        allowed_hosts=allowed_hosts,
        session_id="redir",
    )
    assert res["ok"] is True
    assert len(seen) == 2
    assert "caller_secret=topsecret" in _single_header_ci(seen[0], "Cookie")
    assert _single_header_ci(seen[0], "Authorization") == "Bearer secret-tok"

    hop1_auth = [k for k in seen[1] if k.lower() == "authorization"]
    assert hop1_auth == []
    hop1_cookies = [v for k, v in seen[1].items() if k.lower() == "cookie"]
    if seed_target_jar:
        assert hop1_cookies == ["cdn_sid=ok"]
    else:
        assert hop1_cookies == []


async def test_lowercase_content_length_header_is_deduplicated_when_body_present(make_ctx):
    seen: list[tuple[str, dict[str, str], bytes | None]] = []

    def handler(req):
        seen.append((req["target"], dict(req["headers"]), req["body"]))
        if req["target"] == "/v1":
            return 307, [("Location", "/v2")], b""
        return 200, [("Content-Type", "application/json")], b'{"ok":true}'

    ctx = make_ctx(handler)
    res = await request_page(
        ctx,
        "http://shop/v1",
        method="POST",
        json_body={"a": 1},
        headers={"content-length": "999"},
        allowed_hosts=["shop"],
    )
    assert res["ok"] is True
    assert len(seen) == 2
    for target, hdrs, body in seen:
        assert body == b'{"a":1}', target
        assert _single_header_ci(hdrs, "Content-Length") == str(len(body))


@pytest.mark.parametrize(
    "next_href",
    ["http://archive.local/items?page=2", "http://api.local/items?page=2"],
    ids=["cross-host-pagination", "https-to-http-downgrade-pagination"],
)
async def test_pagination_cross_origin_and_downgrade_strip_auth_and_cookie_headers(make_ctx, next_href):
    seen: list[tuple[str, str, dict[str, str]]] = []

    def handler(req):
        seen.append((req["scheme"], req["host"], dict(req["headers"])))
        if req["target"] == "/items":
            return 200, [
                ("Content-Type", "text/html; charset=utf-8"),
                ("Link", f'<{next_href}>; rel="next"'),
            ], b"<p>Page 1</p>"
        return 200, [("Content-Type", "text/html; charset=utf-8")], b"<p>Page 2</p>"

    ctx = make_ctx(handler)
    res = await request_page(
        ctx,
        "https://api.local/items",
        headers={"Authorization": "Bearer secret", "cookie": "priv=1", "X-Trace": "t1"},
        allowed_hosts=["api.local", "archive.local"],
        follow_pagination=True,
        max_pages=2,
    )
    assert res["ok"] is True
    assert res["pages_fetched"] == 2
    assert len(seen) == 2
    assert _single_header_ci(seen[0][2], "Authorization") == "Bearer secret"
    assert "priv=1" in _single_header_ci(seen[0][2], "Cookie")
    assert seen[0][2].get("X-Trace") == "t1"
    assert [k for k in seen[1][2] if k.lower() in {"authorization", "proxy-authorization", "cookie"}] == []
    assert seen[1][2].get("X-Trace") == "t1"





