"""Sign-in, sessions, API tokens and login throttling."""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from dlui.app import create_app
from dlui.auth import SESSION_COOKIE, LoginThrottle
from dlui.config import ConfigError

PASSWORD = "correct horse battery staple"


@pytest.fixture
def secured(settings):
    settings.auth = "password"
    settings.password = PASSWORD
    return settings


@pytest.fixture
def anon(secured, registry):
    with TestClient(create_app(secured, registry)) as client:
        yield client


def sign_in(client: TestClient, password: str = PASSWORD):
    return client.post("/api/auth/login", json={"username": "admin", "password": password})


def test_startup_requires_a_password(settings, registry):
    settings.auth = "password"
    with pytest.raises(ConfigError, match="DLUI_PASSWORD"):
        create_app(settings, registry)


def test_password_file(settings, registry, tmp_path):
    secret = tmp_path / "secret"
    secret.write_text("from-a-file\n")
    settings.auth = "password"
    settings.password_file = secret
    with TestClient(create_app(settings, registry)) as client:
        assert sign_in(client, "from-a-file").status_code == 200


def test_public_and_protected_paths(anon):
    assert anon.get("/api/health").status_code == 200
    assert anon.get("/").status_code == 200  # the sign-in page itself
    assert anon.get("/css/app.css").status_code == 200
    status = anon.get("/api/auth/status").json()
    assert status == {"enabled": True, "authenticated": False, "user": None, "via": None}
    for path in ("/api/state", "/api/jobs", "/api/events", "/docs", "/openapi.json"):
        assert anon.get(path).status_code == 401, path
    assert anon.post("/api/jobs", json={"url": "https://a.b"}).status_code == 401


def test_sign_in_and_out(anon):
    assert sign_in(anon, "wrong").status_code == 401
    res = sign_in(anon)
    assert res.status_code == 200
    cookie = res.headers["set-cookie"]
    assert f"{SESSION_COOKIE}=" in cookie
    assert "HttpOnly" in cookie
    assert "SameSite=lax" in cookie
    assert "Path=/" in cookie
    assert anon.get("/api/state").status_code == 200
    assert anon.get("/api/auth/status").json()["via"] == "session"

    assert anon.post("/api/auth/logout").status_code == 204
    assert anon.get("/api/state").status_code == 401


def test_session_is_revoked_server_side(anon):
    sign_in(anon)
    stolen = anon.cookies.get(SESSION_COOKIE)
    anon.post("/api/auth/logout")
    anon.cookies.set(SESSION_COOKIE, stolen)
    assert anon.get("/api/state").status_code == 401


def test_sign_ins_are_listed_and_can_be_ended(anon):
    """Settings lists where dl-ui is signed in, this browser marked; any can be signed out,
    or all but this one. Tokens can't see or end them."""

    def browser(name: str) -> str:
        anon.cookies.clear()
        anon.headers["User-Agent"] = name
        sign_in(anon)
        return anon.cookies.get(SESSION_COOKIE)

    def be(session: str) -> TestClient:
        anon.cookies.clear()
        anon.cookies.set(SESSION_COOKIE, session)
        return anon

    phone, laptop = browser("Phone"), browser("Laptop")
    listed = be(laptop).get("/api/auth/sessions").json()
    assert sorted((s["user_agent"], s["current"]) for s in listed) == [
        ("Laptop", True),
        ("Phone", False),
    ]
    assert all(len(s["id"]) == 16 and s["last_seen_at"] for s in listed)
    theirs = next(s["id"] for s in listed if not s["current"])
    assert be(laptop).delete(f"/api/auth/sessions/{theirs}").status_code == 204
    assert be(phone).get("/api/state").status_code == 401
    assert be(laptop).get("/api/state").status_code == 200
    assert be(laptop).delete(f"/api/auth/sessions/{theirs}").status_code == 404

    phone = browser("Phone")
    assert be(laptop).delete("/api/auth/sessions").json() == {"ended": 1}
    assert be(phone).get("/api/state").status_code == 401
    assert [s["current"] for s in be(laptop).get("/api/auth/sessions").json()] == [True]

    token = be(laptop).post("/api/auth/tokens", json={"name": "script"}).json()["token"]
    anon.cookies.clear()
    bearer = {"Authorization": f"Bearer {token}"}
    assert anon.get("/api/auth/sessions", headers=bearer).status_code == 403
    assert anon.delete("/api/auth/sessions", headers=bearer).status_code == 403


def test_a_changed_password_signs_everyone_out(secured, registry):
    with TestClient(create_app(secured, registry)) as client:
        sign_in(client)
        assert client.get("/api/state").status_code == 200
    with TestClient(create_app(secured, registry), cookies=client.cookies) as client:
        assert client.get("/api/state").status_code == 200  # the same password: kept
    secured.password = "a new one"
    with TestClient(create_app(secured, registry), cookies=client.cookies) as client:
        assert client.get("/api/state").status_code == 401
        assert sign_in(client, "a new one").status_code == 200
    kept = secured.db_path.parent.joinpath  # (the database keeps no password)
    assert b"a new one" not in kept(secured.db_path.name).read_bytes()


def test_api_tokens(anon):
    sign_in(anon)
    created = anon.post("/api/auth/tokens", json={"name": "iOS Shortcut"})
    assert created.status_code == 201
    token = created.json()["token"]
    assert token.startswith("dlui_")
    listed = anon.get("/api/auth/tokens").json()
    assert [t["name"] for t in listed] == ["iOS Shortcut"]
    assert "token" not in listed[0]  # shown once, never again
    assert anon.post("/api/auth/tokens", json={"name": "  "}).status_code == 422  # no name
    anon.post("/api/auth/logout")

    bearer = {"Authorization": f"Bearer {token}"}
    res = anon.post("/api/jobs", json={"url": "https://a.b/c", "tool": "dummy"}, headers=bearer)
    assert res.status_code == 201
    assert anon.get("/api/auth/status", headers=bearer).json()["via"] == "token"
    # a token can't mint or list tokens
    assert anon.post("/api/auth/tokens", json={"name": "x"}, headers=bearer).status_code == 403
    assert anon.get("/api/jobs", headers={"Authorization": "Bearer dlui_nope"}).status_code == 401

    sign_in(anon)
    token_id = listed[0]["id"]
    assert anon.delete(f"/api/auth/tokens/{token_id}").status_code == 204
    anon.post("/api/auth/logout")
    assert anon.get("/api/jobs", headers=bearer).status_code == 401


def test_failed_sign_ins_are_throttled(anon):
    services = anon.app.state.services
    services.auth.throttle = LoginThrottle(limit=3, window=60)
    for _ in range(3):
        assert sign_in(anon, "wrong").status_code == 401
    res = sign_in(anon)  # even the right password is refused for now
    assert res.status_code == 429
    assert "Try again in 1 minute" in res.json()["detail"]


def test_cross_site_requests_are_blocked(anon):
    sign_in(anon)
    evil = {"Origin": "https://evil.example", "Host": "dl.example.com"}
    assert anon.post("/api/queue/pause", headers=evil).status_code == 403
    proxied = {
        "Origin": "https://dl.example.com",
        "Host": "127.0.0.1:8080",
        "X-Forwarded-Host": "dl.example.com",
    }
    assert anon.post("/api/queue/pause", headers=proxied).status_code == 200


def test_a_proxy_that_drops_the_port_says_why(anon):
    """nginx's $host drops the port: the page's Origin has it. Turned down, the answer says
    what didn't match and how to set the proxy right; a proxy that says the port is fine."""
    sign_in(anon)
    dropped = {"Origin": "https://nas.lan:8443", "Host": "nas.lan"}
    res = anon.post("/api/queue/pause", headers=dropped)
    assert res.status_code == 403
    why = res.json()["detail"]
    assert "https://nas.lan:8443" in why and "nas.lan." in why and "$http_host" in why
    told = {**dropped, "X-Forwarded-Port": "8443"}
    assert anon.post("/api/queue/pause", headers=told).status_code == 200
    evil = {"Origin": "https://evil.example:8443", "Host": "nas.lan", "X-Forwarded-Port": "8443"}
    assert anon.post("/api/queue/pause", headers=evil).status_code == 403


def test_auth_none_keeps_everything_open(settings, registry):
    with TestClient(create_app(settings, registry)) as client:
        assert client.get("/api/state").status_code == 200
        assert client.get("/api/auth/status").json()["enabled"] is False
