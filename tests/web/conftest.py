"""Offline test fixtures for Owner D (kit/team_agent/web). No network or Docker."""
from __future__ import annotations

from email.message import Message
import io
import json
import re
from typing import Any, Callable

import pytest

from team_agent.contracts import ExecResult, ImageInput, ImageResult
from team_agent.web._runner import run_http_spec

_PAYLOAD_HEREDOC_RE = re.compile(
    r"3<<'(?P<delim>__WEB_PAYLOAD_EOF(?:_X)*__)'\n.*?\n__WEB_RUNNER_EOF(?:_X)*__\n(?P<payload>.*?)\n(?P=delim)\Z",
    re.DOTALL,
)


class FakeHTTPResponse:
    def __init__(self, status: int, headers: list[tuple[str, str]], body: bytes) -> None:
        self.status = status
        msg = Message()
        for k, v in headers:
            msg.add_header(k, v)
        self.headers = msg
        self._buf = io.BytesIO(body)

    def read(self, amt: int | None = None) -> bytes:
        return self._buf.read(amt)


class FakeHTTPConnection:
    def __init__(
        self,
        transport: FakeHTTPTransport,
        scheme: str,
        host: str,
        port: int | None,
        timeout: float,
    ) -> None:
        self._transport = transport
        self.scheme = scheme
        self.host = host
        self.port = port
        self.timeout = timeout
        self.sock = None
        self._response: FakeHTTPResponse | None = None

    def request(
        self,
        method: str,
        url: str,
        body: bytes | None = None,
        headers: dict[str, str] | None = None,
    ) -> None:
        record = {
            "scheme": self.scheme,
            "host": self.host,
            "port": self.port,
            "timeout": self.timeout,
            "method": method,
            "target": url,
            "headers": dict(headers or {}),
            "body": body,
        }
        self._transport.requests.append(record)
        self._response = self._transport.dispatch(record)

    def getresponse(self) -> FakeHTTPResponse:
        assert self._response is not None
        return self._response

    def close(self) -> None:
        pass


class FakeHTTPTransport:
    def __init__(self, handler: Callable[[dict[str, Any]], tuple[int, list[tuple[str, str]], bytes]]) -> None:
        self._handler = handler
        self.requests: list[dict[str, Any]] = []

    def connect(self, scheme: str, host: str, port: int | None, timeout: float) -> FakeHTTPConnection:
        return FakeHTTPConnection(self, scheme, host, port, timeout)

    def dispatch(self, req: dict[str, Any]) -> FakeHTTPResponse:
        status, headers, body = self._handler(req)
        return FakeHTTPResponse(status, headers, body)


class FakeToolContext:
    """Offline ToolContext executing web/_runner.py in-process against FakeHTTPTransport."""

    def __init__(
        self,
        transport: FakeHTTPTransport | None = None,
        *,
        cookie_dir: str,
        attachment_dir: str,
        remaining: float = 120.0,
        force_exec_result: ExecResult | None = None,
        vision_handler: Callable[[list[ImageInput], str], ImageResult] | None = None,
    ) -> None:
        self.transport = transport
        self.cookie_dir = cookie_dir
        self.attachment_dir = attachment_dir
        self._remaining = remaining
        self.force_exec_result = force_exec_result
        self._vision_handler = vision_handler
        self.commands: list[tuple[str, float]] = []
        self.vision_calls: list[tuple[list[ImageInput], str]] = []

    async def exec(self, command: str, timeout_sec: float = 30.0) -> ExecResult:
        self.commands.append((command, timeout_sec))
        if self.force_exec_result is not None:
            return self.force_exec_result
        match = _PAYLOAD_HEREDOC_RE.search(command)
        if not match:
            return ExecResult(exit_code=2, stderr="Unexpected command format (missing fd3 payload heredoc)")
        spec = json.loads(match.group("payload"))
        spec["cookie_dir"] = self.cookie_dir
        spec["attachment_dir"] = self.attachment_dir
        assert self.transport is not None, "FakeHTTPTransport required when exec is invoked"
        result = run_http_spec(spec, connection_factory=self.transport.connect)
        return ExecResult(exit_code=0, stdout=json.dumps(result, ensure_ascii=False, allow_nan=False))

    async def upload_file(self, local_path: str, task_path: str) -> None:
        raise NotImplementedError

    async def download_file(self, task_path: str, local_path: str) -> None:
        raise NotImplementedError

    async def vision(self, images: list[ImageInput], prompt: str) -> ImageResult:
        self.vision_calls.append((list(images), prompt))
        if self._vision_handler is not None:
            return self._vision_handler(images, prompt)
        return ImageResult(text="fake vision output", uncertain_fields=[])

    def remaining_seconds(self) -> float:
        return self._remaining


@pytest.fixture
def make_ctx(tmp_path):
    def _factory(
        handler: Callable[[dict[str, Any]], tuple[int, list[tuple[str, str]], bytes]] | None = None,
        *,
        remaining: float = 120.0,
        force_exec_result: ExecResult | None = None,
        cookie_subdir: str = "cookies",
        vision_handler: Callable[[list[ImageInput], str], ImageResult] | None = None,
    ) -> FakeToolContext:
        transport = FakeHTTPTransport(handler) if handler is not None else None
        return FakeToolContext(
            transport,
            cookie_dir=str(tmp_path / cookie_subdir),
            attachment_dir=str(tmp_path / "attachments"),
            remaining=remaining,
            force_exec_result=force_exec_result,
            vision_handler=vision_handler,
        )

    return _factory
