"""Serving under a subpath (DLUI_BASE_PATH) behind a reverse proxy.

A proxy either keeps the prefix in the request path (/dl-ui/api/...) or strips
it (/api/...); both must work. The real-server test matters: the ASGI scope that
uvicorn builds differs from the TestClient's.
"""

from __future__ import annotations

import contextlib
import http.client
import socket
import threading
import time
from collections.abc import Iterator

import pytest
import uvicorn
from fastapi import FastAPI
from fastapi.testclient import TestClient

from dlui.app import create_app


@pytest.fixture
def client(settings, registry):
    settings.base_path = "/dl-ui"
    settings.auth = "password"
    settings.password = "pw"
    with TestClient(create_app(settings, registry)) as c:
        yield c


@contextlib.contextmanager
def serve(app: FastAPI) -> Iterator[int]:
    """Run ``app`` with uvicorn on a free local port; yield the port."""
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    server = uvicorn.Server(uvicorn.Config(app, log_level="warning"))
    thread = threading.Thread(target=server.run, kwargs={"sockets": [sock]}, daemon=True)
    thread.start()
    deadline = time.monotonic() + 10
    while not server.started:
        if not thread.is_alive() or time.monotonic() > deadline:
            raise RuntimeError("uvicorn did not start")
        time.sleep(0.05)
    try:
        yield sock.getsockname()[1]
    finally:
        server.should_exit = True
        thread.join(10)
        sock.close()


def get(port: int, path: str) -> tuple[int, str, str]:
    """GET without following redirects; returns (status, Location, body)."""
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
    try:
        conn.request("GET", path)
        res = conn.getresponse()
        return res.status, res.getheader("location", ""), res.read().decode()
    finally:
        conn.close()


def test_prefix_kept_by_proxy(client):
    page = client.get("/dl-ui/")
    assert page.status_code == 200
    assert '<base href="/dl-ui/">' in page.text
    assert client.get("/dl-ui/api/health").status_code == 200
    assert client.get("/dl-ui/css/app.css").headers["cache-control"] == "no-cache"


def test_prefix_stripped_by_proxy(client):
    assert '<base href="/dl-ui/">' in client.get("/").text
    assert client.get("/api/health").status_code == 200
    assert client.get("/css/app.css").status_code == 200


def test_bare_prefix_redirects_to_trailing_slash(client):
    res = client.get("/dl-ui", follow_redirects=False)
    assert res.status_code == 308
    assert res.headers["location"] == "/dl-ui/"


def test_auth_applies_under_the_prefix(client):
    assert client.get("/dl-ui/api/state").status_code == 401
    assert client.get("/api/state").status_code == 401


def test_session_cookie_is_scoped_to_the_prefix(client):
    res = client.post("/dl-ui/api/auth/login", json={"username": "admin", "password": "pw"})
    assert res.status_code == 200
    assert "Path=/dl-ui/" in res.headers["set-cookie"]
    assert client.get("/dl-ui/api/state").status_code == 200


def test_api_docs_point_at_the_prefix(client):
    client.post("/dl-ui/api/auth/login", json={"username": "admin", "password": "pw"})
    assert "/dl-ui/openapi.json" in client.get("/dl-ui/docs").text
    assert client.get("/dl-ui/openapi.json").json()["servers"] == [{"url": "/dl-ui"}]


def test_no_prefix_by_default(settings, registry):
    with TestClient(create_app(settings, registry)) as c:
        assert '<base href="/">' in c.get("/").text
        assert c.get("/dl-ui/api/health").status_code == 404


def test_real_server_accepts_both_proxy_styles(settings, registry):
    settings.base_path = "/dl-ui"
    with serve(create_app(settings, registry)) as port:
        assert get(port, "/dl-ui/api/health")[0] == 200  # prefix kept
        assert get(port, "/api/health")[0] == 200  # prefix stripped
        assert '<base href="/dl-ui/">' in get(port, "/dl-ui/")[2]
        assert '<base href="/dl-ui/">' in get(port, "/")[2]
        assert get(port, "/dl-ui")[:2] == (308, "/dl-ui/")
