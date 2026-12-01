"""ASGI middleware: refuse oversize import uploads before the body is fully buffered."""

from __future__ import annotations

from typing import Callable

from starlette.types import ASGIApp, Message, Receive, Scope, Send

from app.constants import IMPORT_BYTE_LIMIT
from app.deps import IMPORT_UPLOAD_PATHS
from app.services.voter_imports.constants import MULTIPART_OVERHEAD


class ImportUploadTooLarge(Exception):
    """Raised when an import upload body exceeds the configured size budget."""


def _header(scope: Scope, name: str) -> str | None:
    target = name.lower().encode("latin-1")
    for key, value in scope.get("headers") or []:
        if key == target:
            return value.decode("latin-1")
    return None


class ImportUploadSizeLimitMiddleware:
    """Wrap ``receive`` so oversized import POSTs fail before multipart parsing."""

    def __init__(self, app: ASGIApp, *, limit: int | None = None) -> None:
        self.app = app
        self.limit = limit if limit is not None else IMPORT_BYTE_LIMIT + MULTIPART_OVERHEAD

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        method = scope.get("method") or ""
        if method not in {"POST", "PUT", "PATCH"}:
            await self.app(scope, receive, send)
            return
        path = scope.get("path") or ""
        if path not in IMPORT_UPLOAD_PATHS and not any(
            path.startswith(p.rstrip("/") + "/") for p in IMPORT_UPLOAD_PATHS
        ):
            await self.app(scope, receive, send)
            return

        raw_len = _header(scope, "content-length")
        if raw_len is not None:
            try:
                if int(raw_len) > self.limit:
                    await self._send_413(send)
                    return
            except ValueError:
                await self._send_413(send)
                return

        received = 0
        response_started = False

        async def limited_receive() -> Message:
            nonlocal received
            message = await receive()
            if message["type"] == "http.request":
                body = message.get("body", b"") or b""
                received += len(body)
                if received > self.limit:
                    raise ImportUploadTooLarge()
            return message

        async def tracking_send(message: Message) -> None:
            nonlocal response_started
            if message["type"] == "http.response.start":
                response_started = True
            await send(message)

        try:
            await self.app(scope, limited_receive, tracking_send)
        except ImportUploadTooLarge:
            # Never start a second response if the app already began one.
            if not response_started:
                await self._send_413(send)

    async def _send_413(self, send: Send) -> None:
        body = b'{"detail":"Upload larger than 5 MB"}'
        await send(
            {
                "type": "http.response.start",
                "status": 413,
                "headers": [
                    (b"content-type", b"application/json"),
                    (b"content-length", str(len(body)).encode("ascii")),
                ],
            }
        )
        await send({"type": "http.response.body", "body": body})
