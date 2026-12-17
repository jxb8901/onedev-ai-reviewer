"""Shared synthetic HTTP fakes for offline OneDev client tests."""

from __future__ import annotations

import io
import json
import urllib.error
from typing import Any
from urllib.request import Request


class FakeResponse:
    def __init__(self, body: bytes, status: int = 200) -> None:
        self._buf = io.BytesIO(body)
        self.status = status

    def read(self, size: int = -1) -> bytes:
        return self._buf.read(size)

    def getcode(self) -> int:
        return self.status

    def __enter__(self) -> "FakeResponse":
        return self

    def __exit__(self, *args: object) -> None:
        return None


class Router:
    """Map method+path -> response factory for injectable openers."""

    def __init__(self) -> None:
        self.routes: dict[tuple[str, str], Any] = {}
        self.calls: list[Request] = []

    def add(self, method: str, path: str, handler: Any) -> None:
        self.routes[(method.upper(), path)] = handler

    def open(self, request: Request, timeout: float | None = None) -> Any:
        self.calls.append(request)
        full = request.full_url
        without_query = full.split("?", 1)[0]
        marker = "/~api"
        idx = without_query.find(marker)
        if idx < 0:
            raise AssertionError(f"missing API prefix in {full}")
        path = without_query[idx + len(marker) :]
        key = (request.get_method().upper(), path)
        if key not in self.routes:
            raise AssertionError(f"unhandled route {key} from {full}")
        return self.routes[key](request, timeout)


def json_response(payload: Any, status: int = 200) -> Any:
    body = json.dumps(payload).encode("utf-8")

    def handler(request: Request, timeout: float | None) -> FakeResponse:
        return FakeResponse(body, status=status)

    return handler


def http_error(code: int, body: str = "error") -> Any:
    def handler(request: Request, timeout: float | None) -> Any:
        raise urllib.error.HTTPError(
            url=request.full_url,
            code=code,
            msg="error",
            hdrs=None,  # type: ignore[arg-type]
            fp=io.BytesIO(body.encode("utf-8")),
        )

    return handler


def timeout_error() -> Any:
    def handler(request: Request, timeout: float | None) -> Any:
        raise urllib.error.URLError(TimeoutError("timed out"))

    return handler
