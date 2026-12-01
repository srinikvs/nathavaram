"""A fresh database and admin session for each test."""

from __future__ import annotations

from types import SimpleNamespace

import pytest


def _bearer_skips_session_cookie(client):
    """When Authorization: Bearer is set, do not send the session cookie.

    Matches the CSRF contract: bearer API clients are exempt only without a session
    cookie. TestClient otherwise keeps both from /api/auth/login, which is not how
    browsers or API clients behave in production.

    Set ``client.keep_session_with_bearer = True`` to opt out (CSRF dual-auth tests).
    """
    import httpx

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
        if (
            auth.lower().startswith("bearer ")
            and not keep_both
            and (path.startswith("/api/") or path.startswith("http") and "/api/" in path)
        ):
            # API bearer calls must not also send the session cookie (CSRF contract).
            # Web routes ignore Authorization (cookie-only) — keep the jar for those.
            saved_jar = client.cookies
            client.cookies = httpx.Cookies()
        try:
            return original(method, url, **kwargs)
        finally:
            if saved_jar is not None:
                client.cookies = saved_jar

    client.request = request  # type: ignore[method-assign]
    return client


@pytest.fixture
def ctx(tmp_path, monkeypatch):
    db_path = tmp_path / "app.db"
    monkeypatch.setenv("DATABASE_URL", "sqlite:///" + db_path.as_posix())
    monkeypatch.setenv("SECRET_KEY", "test-secret-key-0123456789")
    monkeypatch.setenv("ADMIN_USERNAME", "admin")
    monkeypatch.setenv("ADMIN_PASSWORD", "admin-pass-123")
    monkeypatch.setenv("BCRYPT_ROUNDS", "4")
    monkeypatch.setenv("APP_ENV", "test")
    # Existing import/export tests expect voters to land immediately. Approval-required
    # behaviour is covered explicitly in test_voter_imports (settings override / env on).
    monkeypatch.setenv("NATHAVARAM_IMPORT_APPROVAL_FULL", "false")
    monkeypatch.setenv("NATHAVARAM_IMPORT_APPROVAL_PARTIAL", "false")
    from fastapi.testclient import TestClient

    from app.main import create_app

    app = create_app()
    with TestClient(app) as client:
        set_must_change("admin", False)  # normal session; force-change tests opt back in
        login = client.post(
            "/api/auth/login",
            json={"username": "admin", "password": "admin-pass-123"},
        )
        assert login.status_code == 200, login.text
        token = login.json()["access_token"]
        _bearer_skips_session_cookie(client)
        yield SimpleNamespace(
            client=client,
            auth={"Authorization": f"Bearer {token}"},
            db_path=db_path,
        )


def search(ctx, **filters):
    """POST search with synthetic filters. Filters never go in the URL."""
    return ctx.client.post("/api/voters/search", headers=ctx.auth, json=filters)


def set_must_change(username: str, value: bool) -> None:
    """Flip must_change_password directly in the test database."""
    from app import database
    from app.models import User

    db = database.SessionLocal()
    try:
        user = db.query(User).filter(User.username == username).one()
        user.must_change_password = value
        db.commit()
    finally:
        db.close()


def make_user(
    ctx,
    username: str = "field.user",
    password: str = "field-pass-123",
    role: str = "user",
    must_change: bool = False,
):
    """Create a user as the owner and return Bearer headers for that user.

    By default the forced-change flag is cleared so the session is usable.
    """
    created = ctx.client.post(
        "/api/users",
        headers=ctx.auth,
        json={"username": username, "password": password, "role": role},
    )
    assert created.status_code == 201, created.text
    set_must_change(username, must_change)
    login = ctx.client.post("/api/auth/login", json={"username": username, "password": password})
    assert login.status_code == 200, login.text
    ctx.client.cookies.clear()  # keep tests on Bearer auth; no stray session cookie
    return {"Authorization": f"Bearer {login.json()['access_token']}"}


def csrf_from_page(html: str) -> str:
    import re

    match = re.search(r'name="csrf_token" value="([0-9a-f]+)"', html)
    assert match, "page has no csrf_token field"
    return match.group(1)


def voter_payload(**overrides) -> dict:
    data = {
        "booth": "12A",
        "booth_s_no": "101",
        "ward": "3",
        "ward_s_no": "15",
        "voter_id": "ZZZ1000001",
        "first_name": "Testperson",
        "last_name": "Alpha",
        "relative_name": "Relative Alpha",
        "house_no": "12-A",
        "age": 34,
        "street": "Sample Street",
        "mobile": "9000000021",
        "caste": "SampleGroupA",
        "village": "Samplevillage",
        "panchayath": "Samplepanchayath",
        "mandal": "Samplemandal",
        "constituency": "Sampleconstituency",
        "current_city": "Nathavaram",
        "is_local": True,
        "party": "TDP",
    }
    data.update(overrides)
    return data
