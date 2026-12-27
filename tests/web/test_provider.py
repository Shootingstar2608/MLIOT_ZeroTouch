"""Offline provider contract tests for kit/team_agent/web/__init__.py."""
from __future__ import annotations

import inspect
import json
import math
from pathlib import Path
import re

from jsonschema import Draft202012Validator, ValidationError
import pytest

from team_agent.contracts import ToolError, ToolResult
from team_agent.terminal_tools import build_tools as build_core_tools
from team_agent.web import build_tools


def test_build_tools_registers_only_completed_web_tools_in_fixed_order(make_ctx):
    ctx = make_ctx()
    specs = build_tools(ctx)
    names = [s.name for s in specs]
    assert names == ["web_request_page", "web_submit_form", "web_read_attachment", "web_read_batch"]

    core_names = {s.name for s in build_core_tools(ctx)}
    assert not (set(names) & core_names)

    for spec in specs:
        assert re.fullmatch(r"web_[a-z0-9_]+", spec.name)
        assert inspect.iscoroutinefunction(spec.handler)
        assert math.isfinite(spec.timeout_sec) and spec.timeout_sec > 0
        Draft202012Validator.check_schema(spec.parameters)
        assert spec.parameters["type"] == "object"
        assert spec.parameters.get("additionalProperties") is False
        assert "required" in spec.parameters

        validator = Draft202012Validator(spec.parameters)
        with pytest.raises(ValidationError):
            validator.validate({"url": "http://shop/", "unexpected_param": 1})


async def test_web_tools_return_json_serializable_tool_result_and_tool_error(make_ctx):
    html = (
        '<form action="/save" method="post">'
        '<input type="hidden" name="csrf" value="x">'
        '<input name="title" required>'
        '<button type="submit">Save</button></form>'
    ).encode("utf-8")

    def handler(req):
        if req["target"] == "/doc.txt":
            return 200, [("Content-Type", "text/plain; charset=utf-8")], "Nội dung đính kèm".encode("utf-8")
        if req["method"] == "GET":
            return 200, [("Content-Type", "text/html; charset=utf-8")], html
        return 200, [("Content-Type", "text/html; charset=utf-8")], b"<p>Done</p>"

    ctx = make_ctx(handler)
    tools = {s.name: s for s in build_tools(ctx)}

    # Success path for web_request_page
    r_ok = await tools["web_request_page"].handler({"url": "http://shop/form", "allowed_hosts": ["shop"]})
    assert isinstance(r_ok, ToolResult)
    assert r_ok.ok is True and r_ok.error is None
    assert all(not k.startswith("_") for k in r_ok.data)
    assert "ok" not in r_ok.data
    json.dumps(r_ok.data, allow_nan=False)

    # Failure path for web_request_page (must be ToolError, never a dict)
    r_err = await tools["web_request_page"].handler({"url": "http://169.254.169.254/"})
    assert isinstance(r_err, ToolResult)
    assert r_err.ok is False
    assert isinstance(r_err.error, ToolError)
    assert r_err.error.code == "WEB_ALLOWLIST_BLOCKED"
    assert r_err.error.retryable is False
    json.dumps(r_err.data, allow_nan=False)

    # Success path for web_submit_form
    s_ok = await tools["web_submit_form"].handler({
        "url": "http://shop/form",
        "fields": {"title": "Báo cáo"},
        "allowed_hosts": ["shop"],
    })
    assert isinstance(s_ok, ToolResult)
    assert s_ok.ok is True and s_ok.error is None
    assert s_ok.data["outcome_observed"] == "response_received_unverified"
    json.dumps(s_ok.data, allow_nan=False)

    # Failure path for web_submit_form (missing required field)
    s_err = await tools["web_submit_form"].handler({
        "url": "http://shop/form",
        "fields": {},
        "allowed_hosts": ["shop"],
    })
    assert isinstance(s_err, ToolResult)
    assert s_err.ok is False
    assert isinstance(s_err.error, ToolError)
    assert s_err.error.code == "WEB_MISSING_REQUIRED_FIELDS"
    assert s_err.error.retryable is False
    json.dumps(s_err.data, allow_nan=False)

    # Success path for web_read_attachment
    a_ok = await tools["web_read_attachment"].handler({
        "url": "http://shop/doc.txt",
        "allowed_hosts": ["shop"],
    })
    assert isinstance(a_ok, ToolResult)
    assert a_ok.ok is True and a_ok.error is None
    assert a_ok.data["detected_type"] == "text"
    assert "Nội dung đính kèm" in a_ok.data["text_preview"]
    json.dumps(a_ok.data, allow_nan=False)

    # Failure path for web_read_attachment
    a_err = await tools["web_read_attachment"].handler({
        "url": "http://evil.com/doc.txt",
        "allowed_hosts": ["shop"],
    })
    assert isinstance(a_err, ToolResult)
    assert a_err.ok is False
    assert isinstance(a_err.error, ToolError)
    assert a_err.error.code == "WEB_ALLOWLIST_BLOCKED"
    assert a_err.error.retryable is False
    json.dumps(a_err.data, allow_nan=False)


async def test_web_batch_saves_full_bodies_and_reports_partial_failures(make_ctx, tmp_path):
    content = "<html>" + "Dữ liệu chi tiết " * 1000 + "</html>"

    def handler(req):
        if req["target"] == "/item/a":
            return 200, [("Content-Type", "text/html"), ("Set-Cookie", "session=next; Path=/")], content.encode()
        assert req["headers"]["Cookie"] == "session=next"
        return 404, [("Content-Type", "text/plain")], b"missing"

    urls_file = tmp_path / "links.json"
    urls_file.write_text(json.dumps(["/item/a", "/item/a#detail", "/item/b"]))
    ctx = make_ctx(handler)
    batch = next(s for s in build_tools(ctx) if s.name == "web_read_batch")
    outcome = await batch.handler({"base_url": "http://shop/list", "urls_file": str(urls_file)})
    assert outcome.ok
    assert {key: value for key, value in outcome.data.items() if key != "manifest_path"} == {
        "requested_count": 2, "saved_count": 1, "failed_count": 1,
        "unattempted_count": 0,
    }
    records = json.loads(Path(outcome.data["manifest_path"]).read_text())["items"]
    assert [r["status"] for r in records] == [200, 404]
    assert Path(records[0]["saved_path"]).read_text() == content
    assert records[1]["saved_path"] is None
    assert len(ctx.commands) == 1
    assert {r["method"] for r in ctx.transport.requests} == {"GET"}
    assert content[:100] not in json.dumps(outcome.data, ensure_ascii=False)


async def test_web_page_keeps_complete_large_html_from_the_same_request(make_ctx):
    body = ("<html><body>" + "<p>Dữ liệu</p>" * 3000 + "</body></html>").encode()
    ctx = make_ctx(lambda req: (200, [("Content-Type", "text/html; charset=utf-8")], body))
    read = next(s for s in build_tools(ctx) if s.name == "web_request_page")
    result = await read.handler({"url": "http://shop/list", "max_chars": 1000})
    assert result.ok and result.data["truncated"]
    assert Path(result.data["saved_path"]).read_bytes() == body
    assert len(ctx.transport.requests) == 1


async def test_web_batch_selects_rows_from_observed_listing_and_reports_next_offset(make_ctx):
    html = ('<html><table><tr><td>Tháng 09</td><td><a href="/item/1">One</a></td></tr>'
            '<tr><td>Tháng 08</td><td><a href="/item/2">Two</a></td></tr>'
            '<tr><td>Tháng 09</td><td><a href="/item/3">Three</a>'
            '<a href="http://elsewhere/item/4">External</a></td></tr></table>'
            '<p>' + 'x' * 17_000 + '</p></html>').encode()
    ctx = make_ctx(lambda req: (200, [("Content-Type", "text/html")],
                               html if req["target"] == "/list" else b"<html>detail</html>"))
    tools = {s.name: s.handler for s in build_tools(ctx)}
    listing = await tools["web_request_page"]({"url": "http://shop/list"})
    selection = {"saved_path": listing.data["saved_path"], "path_prefix": "/item/",
                 "row_contains": ["THÁNG 09"], "limit": 1}
    result = await tools["web_read_batch"]({"base_url": "http://shop/list", "listing": selection})
    assert result.ok and result.data["matched_count"] == 2 and result.data["next_offset"] == 1
    assert [r["target"] for r in ctx.transport.requests] == ["/list", "/item/1"]
    result = await tools["web_read_batch"]({"base_url": "http://shop/list", "listing": {**selection, "offset": 1}})
    assert result.data["next_offset"] is None
    assert ctx.transport.requests[-1]["target"] == "/item/3"
    mismatch = await tools["web_read_batch"]({"base_url": "http://shop/other", "listing": selection})
    assert mismatch.error.code == "WEB_INVALID_LISTING"
    assert len(ctx.transport.requests) == 3


@pytest.mark.parametrize("bad_url", ["https://shop:80/item", "http://other/item", "http://shop:8080/item"])
async def test_web_batch_rejects_mixed_origins_before_fetching(make_ctx, bad_url):
    ctx = make_ctx(lambda request: pytest.fail("Mixed origins must fail before making HTTP requests"))
    batch = next(s for s in build_tools(ctx) if s.name == "web_read_batch")
    result = await batch.handler({"base_url": "http://shop/list", "urls": ["/good", bad_url]})
    assert not result.ok
    assert result.error.code == "WEB_ALLOWLIST_BLOCKED"
    assert not ctx.transport.requests


# ---------------------------------------------------------------------------
# Round 1: web_read_batch redirects & _select_listing_urls edge cases
# ---------------------------------------------------------------------------

async def test_web_batch_follows_safe_same_origin_redirects_and_rejects_cross_origin_and_login_redirects(make_ctx):
    def handler(req):
        if req["host"] != "shop" or req["scheme"] != "http":
            raise AssertionError(f"Cross-origin redirect target must never be contacted: {req}")
        if req["target"] == "/orders/1":
            return 301, [("Location", "/orders/1/")], b""
        if req["target"] == "/orders/1/":
            return 200, [("Content-Type", "text/html; charset=utf-8")], b"<html><body>Order 1 OK</body></html>"
        if req["target"] == "/orders/2":
            return 302, [("Location", "/login?next=%2Forders%2F2")], b""
        if req["target"] == "/login?next=%2Forders%2F2":
            return 200, [("Content-Type", "text/html; charset=utf-8")], (
                b'<html><body><form action="/login" method="post">'
                b'<input name="u"><input type="password" name="p"></form></body></html>'
            )
        if req["target"] == "/orders/3":
            return 302, [("Location", "http://other.local/orders/3")], b""
        if req["target"] == "/orders/4":
            # Same host and effective port (shop:80), but DIFFERENT scheme (cross-origin!)
            return 302, [("Location", "https://shop:80/orders/4")], b""
        raise AssertionError(req)

    ctx = make_ctx(handler)
    batch = next(s for s in build_tools(ctx) if s.name == "web_read_batch")
    outcome = await batch.handler({
        "base_url": "http://shop/list",
        "urls": ["/orders/1", "/orders/2", "/orders/3", "/orders/4"],
    })
    assert outcome.ok is True
    assert outcome.data["requested_count"] == 4
    assert outcome.data["saved_count"] == 1
    assert outcome.data["failed_count"] == 3
    assert outcome.data["unattempted_count"] == 0

    items = json.loads(Path(outcome.data["manifest_path"]).read_text(encoding="utf-8"))["items"]
    assert len(items) == 4

    # Item 0: safe same-origin 301 /orders/1 -> /orders/1/ followed and saved
    assert items[0]["status"] == 200
    assert items[0]["saved_path"] is not None
    assert Path(items[0]["saved_path"]).read_text(encoding="utf-8") == "<html><body>Order 1 OK</body></html>"

    # Item 1: login redirect rejected as WEB_AUTH_REQUIRED (login HTML must NOT be saved)
    assert items[1]["saved_path"] is None
    assert items[1]["error_code"] == "WEB_AUTH_REQUIRED"

    # Item 2: cross-host redirect blocked before connecting
    assert items[2]["saved_path"] is None
    assert items[2]["error_code"] == "WEB_ALLOWLIST_BLOCKED"

    # Item 3: cross-scheme same-netloc redirect blocked before connecting
    assert items[3]["saved_path"] is None
    assert items[3]["error_code"] == "WEB_ALLOWLIST_BLOCKED"


async def test_web_batch_listing_nested_table_preserves_outer_row_matching(make_ctx):
    html = (
        "<html><body><table>"
        "<tr>"
        "<td>Tháng 09</td>"
        '<td><table class="items">'
        '<tr><td>SKU-A</td><td><a href="/orders/101">Chi tiết</a></td></tr>'
        "<tr><td>SKU-B</td><td>2 cái</td></tr>"
        "</table></td>"
        '<td><a href="/orders/102">Hóa đơn</a></td>'
        "</tr>"
        "<tr>"
        "<td>Tháng 08</td>"
        '<td><table class="items">'
        '<tr><td>SKU-B</td><td><a href="/orders/103">Chi tiết</a></td></tr>'
        "</table></td>"
        '<td><a href="/orders/104">Hóa đơn</a></td>'
        "</tr>"
        "</table><p>" + ("x" * 17_000) + "</p></body></html>"
    ).encode("utf-8")

    ctx = make_ctx(lambda req: (
        200,
        [("Content-Type", "text/html; charset=utf-8")],
        html if req["target"] == "/list" else f"<html>{req['target']}</html>".encode("utf-8"),
    ))
    tools = {s.name: s.handler for s in build_tools(ctx)}
    listing = await tools["web_request_page"]({"url": "http://shop/list"})
    assert listing.ok and listing.data.get("saved_path")

    # Outer row text ("Tháng 09") must match BOTH inner nested-table link (/orders/101) and outer link (/orders/102)
    r_month = await tools["web_read_batch"]({
        "base_url": listing.data["final_url"],
        "listing": {
            "saved_path": listing.data["saved_path"],
            "path_prefix": "/orders/",
            "row_contains": ["Tháng 09"],
        },
    })
    assert r_month.ok is True
    month_items = json.loads(Path(r_month.data["manifest_path"]).read_text(encoding="utf-8"))["items"]
    assert [it["url"] for it in month_items] == ["http://shop/orders/101", "http://shop/orders/102"]

    # Nested table text ("SKU-B") inside outer row 1 must remain visible to outer row matching
    r_nested = await tools["web_read_batch"]({
        "base_url": listing.data["final_url"],
        "listing": {
            "saved_path": listing.data["saved_path"],
            "path_prefix": "/orders/",
            "row_contains": ["Tháng 09", "SKU-B"],
        },
    })
    assert r_nested.ok is True
    nested_urls = [
        it["url"] for it in json.loads(Path(r_nested.data["manifest_path"]).read_text(encoding="utf-8"))["items"]
    ]
    assert "http://shop/orders/102" in nested_urls
    assert "http://shop/orders/103" not in nested_urls
    assert "http://shop/orders/104" not in nested_urls


async def test_web_batch_listing_vietnamese_nfc_nfd_and_inline_markup_in_row_contains(make_ctx):
    import unicodedata

    nfd_row = unicodedata.normalize("NFD", "Tháng 09 — Đã giao")
    html = (
        "<html><body><table>"
        f'<tr><td>{nfd_row}</td><td><a href="/orders/1">Đơn 1</a></td></tr>'
        '<tr><td>Th<span>á</span>ng 09</td><td><b>Đ</b>ã giao</td><td><a href="/orders/2">Đơn 2</a></td></tr>'
        '<tr><td>Tháng 08</td><td>Đã hủy</td><td><a href="/orders/3">Đơn 3</a></td></tr>'
        "</table><p>" + ("x" * 17_000) + "</p></body></html>"
    ).encode("utf-8")

    ctx = make_ctx(lambda req: (
        200,
        [("Content-Type", "text/html; charset=utf-8")],
        html if req["target"] == "/list" else f"<html>{req['target']}</html>".encode("utf-8"),
    ))
    tools = {s.name: s.handler for s in build_tools(ctx)}
    listing = await tools["web_request_page"]({"url": "http://shop/list"})
    assert listing.ok and listing.data.get("saved_path")

    # NFC query matching both NFD row and inline-markup NFC row
    r_nfc = await tools["web_read_batch"]({
        "base_url": listing.data["final_url"],
        "listing": {
            "saved_path": listing.data["saved_path"],
            "path_prefix": "/orders/",
            "row_contains": ["tháng 09", "đã giao"],
        },
    })
    assert r_nfc.ok is True
    nfc_urls = [
        it["url"] for it in json.loads(Path(r_nfc.data["manifest_path"]).read_text(encoding="utf-8"))["items"]
    ]
    assert nfc_urls == ["http://shop/orders/1", "http://shop/orders/2"]

    # NFD uppercase query matching both NFD row and inline-markup NFC row
    r_nfd = await tools["web_read_batch"]({
        "base_url": listing.data["final_url"],
        "listing": {
            "saved_path": listing.data["saved_path"],
            "path_prefix": "/orders/",
            "row_contains": [
                unicodedata.normalize("NFD", "THÁNG 09"),
                unicodedata.normalize("NFD", "ĐÃ GIAO"),
            ],
        },
    })
    assert r_nfd.ok is True
    nfd_urls = [
        it["url"] for it in json.loads(Path(r_nfd.data["manifest_path"]).read_text(encoding="utf-8"))["items"]
    ]
    assert nfd_urls == ["http://shop/orders/1", "http://shop/orders/2"]


async def test_web_batch_listing_handles_html5_optional_unclosed_tr(make_ctx):
    html = (
        "<html><body><table>"
        '<tr><td>Tháng 09<td><a href="/orders/1">One</a>'
        '<tr><td>Tháng 08<td><a href="/orders/2">Two</a>'
        '<tr><td>Tháng 09<td><a href="/orders/3">Three</a>'
        "</table><p>" + ("x" * 17_000) + "</p></body></html>"
    ).encode("utf-8")

    ctx = make_ctx(lambda req: (
        200,
        [("Content-Type", "text/html; charset=utf-8")],
        html if req["target"] == "/list" else f"<html>{req['target']}</html>".encode("utf-8"),
    ))
    tools = {s.name: s.handler for s in build_tools(ctx)}
    listing = await tools["web_request_page"]({"url": "http://shop/list"})
    assert listing.ok and listing.data.get("saved_path")

    res = await tools["web_read_batch"]({
        "base_url": listing.data["final_url"],
        "listing": {
            "saved_path": listing.data["saved_path"],
            "path_prefix": "/orders/",
            "row_contains": ["Tháng 09"],
        },
    })
    assert res.ok is True
    urls = [
        it["url"] for it in json.loads(Path(res.data["manifest_path"]).read_text(encoding="utf-8"))["items"]
    ]
    assert urls == ["http://shop/orders/1", "http://shop/orders/3"]


async def test_web_batch_listing_resolves_base_href_relative_links_query_strings_and_href_whitespace(make_ctx):
    html = (
        "<html><head>"
        '<base target="_blank">'
        '<base href=" /portal/v2/ ">'
        "</head><body><table>"
        '<tr><td>Tháng 09</td><td>'
        '<a href="orders/detail?id=1&amp;tab=items#top">Items</a>'
        '<a href="orders/detail?id=1&amp;tab=items#bottom">Items Dup Frag</a>'
        "</td></tr>"
        '<tr><td>Tháng 09</td><td><a href=" orders/detail?id=2&amp;tab=items ">Padded</a></td></tr>'
        '<tr><td>Tháng 09</td><td><a href="orders/detail?id=1&amp;tab=billing">Billing</a></td></tr>'
        '<tr><td>Tháng 09</td><td><a href="other/99?id=9">Other Prefix</a></td></tr>'
        "</table><p>" + ("x" * 17_000) + "</p></body></html>"
    ).encode("utf-8")

    ctx = make_ctx(lambda req: (
        200,
        [("Content-Type", "text/html; charset=utf-8")],
        html if req["target"] == "/list" else f"<html>{req['target']}</html>".encode("utf-8"),
    ))
    tools = {s.name: s.handler for s in build_tools(ctx)}
    listing = await tools["web_request_page"]({"url": "http://shop/list"})
    assert listing.ok and listing.data.get("saved_path")

    res = await tools["web_read_batch"]({
        "base_url": listing.data["final_url"],
        "listing": {
            "saved_path": listing.data["saved_path"],
            "path_prefix": "/portal/v2/orders/",
            "row_contains": ["Tháng 09"],
        },
    })
    assert res.ok is True
    urls = [
        it["url"] for it in json.loads(Path(res.data["manifest_path"]).read_text(encoding="utf-8"))["items"]
    ]
    assert urls == [
        "http://shop/portal/v2/orders/detail?id=1&tab=items",
        "http://shop/portal/v2/orders/detail?id=2&tab=items",
        "http://shop/portal/v2/orders/detail?id=1&tab=billing",
    ]


# ---------------------------------------------------------------------------
# Round 5: Real POSIX sh heredoc execution (all 4 modes) & cross-feature integration
# ---------------------------------------------------------------------------

def test_real_posix_sh_heredoc_executes_all_runner_modes_against_loopback_server(tmp_path):
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
    import subprocess
    import threading
    from team_agent.web.http_client import _build_exec_command

    pdf_bytes = b"%PDF-1.7\n" + (b"0" * (1024 * 1024))

    class _Handler(BaseHTTPRequestHandler):
        def log_message(self, fmt, *args):
            return

        def do_GET(self):
            if self.path == "/page":
                body = "<html><body><p>Xin chào Việt Nam</p></body></html>".encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Set-Cookie", "sid=loopback; Path=/")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
            elif self.path == "/doc.pdf":
                self.send_response(200)
                self.send_header("Content-Type", "application/pdf")
                self.send_header("Content-Length", str(len(pdf_bytes)))
                self.end_headers()
                self.wfile.write(pdf_bytes)
            elif self.path == "/item/1":
                self.send_response(301)
                self.send_header("Location", "/item/1/")
                self.send_header("Content-Length", "0")
                self.end_headers()
            elif self.path == "/item/1/":
                body = b"<html><body>Batch Item 1 OK</body></html>"
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
            else:
                self.send_response(404)
                self.end_headers()

    server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    cookie_dir = str(tmp_path / "cookies")
    att_dir = str(tmp_path / "attachments")
    host_port = f"127.0.0.1:{port}"

    def run_sh(spec: dict) -> tuple[subprocess.CompletedProcess[str], dict]:
        cmd = _build_exec_command(spec)
        proc = subprocess.run(["sh", "-c", cmd], capture_output=True, text=True, check=False, timeout=20)
        assert proc.returncode == 0, f"stderr={proc.stderr!r} stdout={proc.stdout!r}"
        assert proc.stderr == ""
        return proc, json.loads(proc.stdout)

    try:
        # 1. text mode
        _, res_text = run_sh({
            "mode": "text",
            "url": f"http://{host_port}/page",
            "method": "GET",
            "allowed_hosts": [host_port],
            "cookie_dir": cookie_dir,
            "timeout_sec": 10.0,
        })
        assert res_text["ok"] is True
        assert "Xin chào Việt Nam" in res_text["body_text"]
        assert res_text["cookies_received"] == ["sid"]

        # 2. attachment mode with omit_binary_body on a 1 MiB PDF
        proc_att, res_att = run_sh({
            "mode": "attachment",
            "url": f"http://{host_port}/doc.pdf",
            "method": "GET",
            "allowed_hosts": [host_port],
            "cookie_dir": cookie_dir,
            "attachment_dir": att_dir,
            "save_to_tmp": True,
            "omit_binary_body": True,
            "max_bytes": 2 * 1024 * 1024,
            "timeout_sec": 10.0,
        })
        assert res_att["ok"] is True
        assert len(proc_att.stdout) < 32_768
        assert res_att["detected_type"] == "pdf"
        assert res_att["size_bytes"] == len(pdf_bytes)
        assert Path(res_att["saved_path"]).read_bytes() == pdf_bytes

        # 3. batch mode (follows safe same-origin 301 redirect)
        _, res_batch = run_sh({
            "mode": "batch",
            "base_url": f"http://{host_port}/list",
            "urls": ["/item/1"],
            "cookie_dir": cookie_dir,
            "attachment_dir": att_dir,
            "timeout_sec": 10.0,
        })
        assert res_batch["ok"] is True
        assert res_batch["saved_count"] == 1
        items = json.loads(Path(res_batch["manifest_path"]).read_text(encoding="utf-8"))["items"]
        assert items[0]["status"] == 200
        assert Path(items[0]["saved_path"]).read_text(encoding="utf-8") == "<html><body>Batch Item 1 OK</body></html>"

        # 4. sales_report mode (verifies concatenated _runner.py + _sales_report.py executes without import/syntax errors)
        _, res_sales = run_sh({
            "mode": "sales_report",
            "start_url": f"http://{host_port}/admin",
            "cookie_file": "/app/missing.cookie",
            "output_path": "/app/output/report.json",
            "as_of": "2026-10-11",
            "close_day": 5,
            "delivered_status": "Đã giao",
            "customer_tiers": ["Lẻ"],
            "metrics": [{"key": "c", "kind": "delivered_count", "month": "2026-08"}],
            "timeout_sec": 10.0,
        })
        assert res_sales["ok"] is False
        assert res_sales["error"]["code"] == "WEB_RUNNER_ERROR"
        assert "SyntaxError" not in res_sales["error"]["message"]
        assert "ImportError" not in res_sales["error"]["message"]
        assert "NameError" not in res_sales["error"]["message"]
    finally:
        server.shutdown()
        server.server_close()


async def test_web_request_page_follow_pagination_stops_cleanly_on_disabled_next_link(make_ctx):
    def handler(req):
        if req["target"] == "/items":
            return 200, [("Content-Type", "text/html; charset=utf-8")], (
                '<html><body><p>Page 1</p><a href="/items?page=2">Trang sau</a></body></html>'
            ).encode("utf-8")
        if req["target"] == "/items?page=2":
            return 200, [("Content-Type", "text/html; charset=utf-8")], (
                '<html><body><p>Page 2</p><ul>'
                '<li class="page-item disabled">'
                '<a class="page-link" href="/items?page=3" aria-disabled="true" rel="next">Trang sau</a>'
                "</li></ul></body></html>"
            ).encode("utf-8")
        raise AssertionError(f"Disabled next page must never be fetched: {req}")

    ctx = make_ctx(handler)
    tools = {s.name: s.handler for s in build_tools(ctx)}
    res = await tools["web_request_page"]({
        "url": "http://shop.local/items",
        "allowed_hosts": ["shop.local"],
        "follow_pagination": True,
        "max_pages": 5,
    })
    assert res.ok is True
    assert res.data["pages_fetched"] == 2
    assert res.data["has_more"] is False
    assert res.data["next_url"] is None
    assert res.data["stop_reason"] == "no_next_link"
    assert [r["target"] for r in ctx.transport.requests] == ["/items", "/items?page=2"]
