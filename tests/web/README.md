# Tests owned by D

Offline behavior tests for `kit/team_agent/web/`. All tests run in-process
against `FakeToolContext` and `FakeHTTPTransport` (`conftest.py`) with zero
dependency on other modules' implementations, API keys, Docker, network access,
or real task data. Add runtime evidence separately in `docs/modules/D-web.md`.

## Test modules

- `test_http_client.py` — container HTTP runner, RFC 6265 cookies, redirects, allowlist/SSRF guards, pagination, and email integration
- `test_html.py` — HTML distillation, inline/block boundaries, HTML5 table & label parsing, pagination link filtering
- `test_forms.py` & `test_form_selection.py` — WHATWG form discovery/selection/submission, hidden+checkbox pairs, outcome classification, RFC 5322 reply fields
- `test_mail.py` — HTML/JSON/plain-text thread reconstruction, quote isolation, Vietnamese dates/timezones, amendment & negation detection, ancestor `References` chains
- `test_attachments.py` — RFC 6266/8187 filename decoding, magic-byte/ZIP CRC validation, UTF-16/UTF-8/CSV handling, image `ToolResult.images`, vision resilience, disk/stdout hygiene
- `test_provider.py` — `build_tools` contract/JSON Schema validation and `web_read_batch` listing selection & same-origin redirect guards
- `test_sales_report.py` — in-container sales report table parsing, pagination, date/money formats, same-origin redirects, and concurrent cookie persistence

## Running

```bash
pytest tests/web -q
```
