"""CSRF-aware TestClient helpers for bearer vs cookie auth.

Production CSRF exempts only a valid Bearer token with no session cookie. Starlette's
TestClient keeps both after `/api/auth/login`, so API tests would otherwise spuriously
require CSRF. Use ``install_csrf_bearer_isolation`` once per client instead of an ad-hoc
request monkeypatch in conftest.
"""

from __future__ import annotations

from urllib.parse import unquote

import httpx


def install_csrf_bearer_isolation(client) -> None:
    """Strip the session cookie on `/api/` requests that send Authorization: Bearer.

    Set ``client.keep_session_with_bearer = True`` for dual-auth CSRF tests.
    """
    if getattr(client, "_csrf_bearer_isolation", False):
        return
    original = client.request
    client.keep_session_with_bearer = False

    def request(method, url, **kwargs):
        keep_both = bool(getattr(client, "keep_session_with_bearer", False))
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
            saved_jar = client.cookies
            client.cookies = httpx.Cookies()
        try:
            return original(method, url, **kwargs)
        finally:
            if saved_jar is not None:
                client.cookies = saved_jar

    client.request = request  # type: ignore[method-assign]
    client._csrf_bearer_isolation = True


def flash_message_from_cookie(raw: str, settings) -> str | None:
    """Decode a signed import_flash cookie value."""
    from app.security import unsign_flash_message

    return unsign_flash_message(unquote(raw), settings)
