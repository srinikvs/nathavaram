"""CSRF-aware TestClient helpers for bearer vs cookie auth.

Production CSRF skips requests with no session cookie. Starlette's TestClient keeps
both a cookie and Bearer after ``/api/auth/login``, so API tests would otherwise
spuriously require CSRF. Use ``BearerIsolatingClient`` (or ``install_csrf_bearer_isolation``)
instead of monkeypatching ``TestClient.request``.
"""

from __future__ import annotations

from urllib.parse import unquote

import httpx
from starlette.testclient import TestClient


class BearerIsolatingClient(TestClient):
    """TestClient that strips the session cookie on Bearer ``/api/`` requests.

    Set ``keep_session_with_bearer = True`` for dual-auth CSRF tests.
    """

    keep_session_with_bearer: bool = False

    def request(self, method, url, **kwargs):  # type: ignore[override]
        keep_both = bool(getattr(self, "keep_session_with_bearer", False))
        headers = kwargs.get("headers") or {}
        auth = ""
        for key, value in headers.items():
            if str(key).lower() == "authorization":
                auth = str(value)
                break
        saved_jar = None
        path = str(url)
        api_path = path.startswith("/api/") or (
            path.startswith("http") and "/api/" in path
        )
        if auth.lower().startswith("bearer ") and not keep_both and api_path:
            saved_jar = self.cookies
            self.cookies = httpx.Cookies()
        try:
            return super().request(method, url, **kwargs)
        finally:
            if saved_jar is not None:
                self.cookies = saved_jar


def install_csrf_bearer_isolation(client) -> None:
    """No-op when ``client`` is already a ``BearerIsolatingClient``; else raise.

    Prefer constructing ``BearerIsolatingClient(app)`` in fixtures.
    """
    if isinstance(client, BearerIsolatingClient):
        return
    raise TypeError(
        "install_csrf_bearer_isolation expects BearerIsolatingClient; "
        "construct BearerIsolatingClient(app) instead of monkeypatching request"
    )


def flash_message_from_cookie(raw: str, settings) -> str | None:
    """Decode a signed import_flash cookie value."""
    from app.security import unsign_flash_message

    return unsign_flash_message(unquote(raw), settings)
