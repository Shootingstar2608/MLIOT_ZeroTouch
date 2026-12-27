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
