"""Exercise form selection through the public web_submit_form tool."""
import pytest

from team_agent.web import build_tools


@pytest.fixture
def order_form_tool(make_ctx):
    html = (
        '<form id="archive-form" name="order" action="/orders/archive" method="post">'
        '<input name="order_id"><button>Archive</button></form>'
        '<form id="save-form" name="order" action="/orders/save" method="post">'
        '<input name="order_id"><input name="note"><button>Save</button></form>'
    ).encode("utf-8")

    def handler(request):
        content = html if request["target"] == "/orders/42" else b"<p>Submitted</p>"
        return 200, [("Content-Type", "text/html; charset=utf-8")], content

    ctx = make_ctx(handler)
    tool = next(spec for spec in build_tools(ctx) if spec.name == "web_submit_form")
    return tool, ctx.transport.requests


@pytest.mark.parametrize(
    ("fields", "selectors", "error_code"),
    [
        ({"order_id": "42"}, {}, "WEB_AMBIGUOUS_FORM"),
        ({}, {}, "WEB_AMBIGUOUS_FORM"),
        ({"unrelated": "value"}, {}, "WEB_AMBIGUOUS_FORM"),
        ({"order_id": "42"}, {"form_id": "order"}, "WEB_AMBIGUOUS_FORM"),
        ({"order_id": "42"}, {"action_contains": "/orders/"}, "WEB_AMBIGUOUS_FORM"),
        ({"order_id": "42"}, {"form_id": "save-form", "form_index": 0}, "WEB_FORM_NOT_FOUND"),
    ],
    ids=["equal-scores", "empty-fields", "no-field-matches", "shared-name", "shared-action", "conflicting-selectors"],
)
async def test_submit_form_requires_a_unique_match(order_form_tool, fields, selectors, error_code):
    tool, requests = order_form_tool
    result = await tool.handler({"url": "http://shop.local/orders/42", "fields": fields, **selectors})

    assert [(request["method"], request["target"]) for request in requests] == [("GET", "/orders/42")]
    assert result.ok is False
    assert result.error.code == error_code
    assert result.error.retryable is False


@pytest.mark.parametrize(
    ("fields", "selectors"),
    [
        ({"order_id": "42", "note": "Update"}, {}),
        ({"order_id": "42"}, {"form_id": "save-form"}),
        ({"order_id": "42"}, {"action_contains": "/orders/save"}),
        ({"order_id": "42"}, {"form_id": "order", "form_index": 1}),
    ],
    ids=["unique-best-match", "unique-id", "unique-action", "combined-selectors"],
)
async def test_submit_form_posts_to_the_unique_match(order_form_tool, fields, selectors):
    tool, requests = order_form_tool
    result = await tool.handler({"url": "http://shop.local/orders/42", "fields": fields, **selectors})

    assert [(request["method"], request["target"]) for request in requests] == [
        ("GET", "/orders/42"),
        ("POST", "/orders/save"),
    ]
    assert result.ok is True
    assert result.data["submitted_url"] == "http://shop.local/orders/save"
