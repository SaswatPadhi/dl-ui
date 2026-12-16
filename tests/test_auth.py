"""Sign-in, sessions, API tokens and login throttling."""

from __future__ import annotations

import time
from datetime import UTC, datetime, timedelta

import pytest
from fastapi.testclient import TestClient

from dlui.app import create_app
from dlui.auth import SESSION_COOKIE, LoginThrottle, client_key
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


def test_sign_ins_are_limited_per_client_and_overall():
    """A forwarded client (X-Forwarded-For) can be any, as can a LAN's machine's: past the
    overall limit none signs in for a while (signed-in browsers carry on). An IPv6 client is
    its /64. Only failures in the window are kept."""
    throttle = LoginThrottle(limit=3, window=60, overall=5)
    for _ in range(3):
        throttle.failed("10.0.0.1")
    assert throttle.retry_after("10.0.0.1") > 0 and throttle.retry_after("10.0.0.2") == 0
    throttle.failed("10.0.1.1")
    throttle.failed("10.0.1.2")
    assert throttle.retry_after("10.9.9.9") > 0  # (5 in all)
    throttle.succeeded("10.0.0.1")
    assert throttle.retry_after("10.0.0.1") == throttle.retry_after("10.9.9.9") == 0
    v6 = LoginThrottle(limit=2, window=60)
    v6.failed("2001:db8::1")
    v6.failed("2001:db8::ffff")
    assert v6.retry_after("2001:db8::2") > 0 and v6.retry_after("2001:db8:0:1::1") == 0
    assert client_key("::ffff:10.0.0.1") == "10.0.0.1" and client_key("testclient") == "testclient"
    brief = LoginThrottle(limit=1, window=0.05)
    brief.failed("10.0.0.1")
    time.sleep(0.1)
    assert brief.retry_after("10.0.0.1") == 0 and not brief._failures


def test_forwarded_headers_are_trusted_from_this_machine_alone(secured):
    """A reverse proxy anywhere else is to be listed: any machine there could say it's any
    client."""
    assert secured.trusted_proxies == "127.0.0.1,::1"


def test_a_session_in_use_keeps_its_cookie(anon):
    """Renewed past half its life, as it's used: its cookie too (else the browser drops it at
    its first Max-Age, used or not)."""
    assert sign_in(anon).status_code == 200
    db = anon.app.state.services.store.db
    soon = (datetime.now(UTC) + timedelta(days=1)).isoformat(timespec="seconds")
    anon.portal.call(db.execute, "UPDATE sessions SET expires_at = ?", (soon,))
    res = anon.get("/api/jobs")
    assert res.status_code == 200
    cookie = res.headers["set-cookie"]
    assert cookie.startswith(f"{SESSION_COOKIE}=") and "Max-Age=2592000" in cookie
    assert "HttpOnly" in cookie and "SameSite=lax" in cookie
    assert "set-cookie" not in anon.get("/api/jobs").headers  # (renewed: not again)
    anon.portal.call(db.execute, "UPDATE sessions SET expires_at = ?", (soon,))
    assert "Max-Age=2592000" in anon.get("/api/auth/status").headers["set-cookie"]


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
    # A page sent in the clear (anyone on its way could have written it), to dl-ui over HTTPS
    clear = {**proxied, "Origin": "http://dl.example.com", "X-Forwarded-Proto": "https"}
    assert anon.post("/api/queue/pause", headers=clear).status_code == 403
    tls = {**clear, "Origin": "https://dl.example.com"}
    assert anon.post("/api/queue/pause", headers=tls).status_code == 200


def test_blocked_requests_are_logged_so_many_times_at_most(anon, caplog):
    """Each says its Origin, which anyone can make up: the log, and what's kept of them, don't
    grow without end."""
    for n in range(150):
        evil = {"Origin": f"https://evil{n}.example", "Host": "dl.example.com"}
        assert anon.post("/api/queue/pause", headers=evil).status_code == 403
    assert len([r for r in caplog.records if "evil" in r.getMessage()]) == 100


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
