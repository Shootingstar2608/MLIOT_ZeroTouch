"""Offline behavior tests for kit/team_agent/web/http_client.py."""
from __future__ import annotations

import gzip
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

