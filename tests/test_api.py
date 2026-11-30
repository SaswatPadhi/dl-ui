"""API behaviour: validation, proxy profiles, queue control, request guards."""

from __future__ import annotations

from fastapi.testclient import TestClient

from dlui.app import create_app, host_allowed
from tests.conftest import wait_job


def test_job_validation(client):
    assert client.post("/api/jobs", json={"urls": []}).status_code == 422
    assert client.post("/api/jobs", json={"urls": ["ftp://x/y"]}).status_code == 422
    assert (
        client.post("/api/jobs", json={"url": "https://a.b/c", "tool": "nope"}).status_code == 422
    )
    res = client.post(
        "/api/jobs", json={"url": "https://a.b/c", "tool": "dummy", "options": {"steps": 0}}
    )
    assert res.status_code == 422
    assert "Steps" in res.json()["detail"]
    res = client.post("/api/jobs", json={"url": "https://a.b/c", "proxy": "missing"})
    assert res.status_code == 422


def test_dummy_job_lifecycle(client):
    res = client.post(
        "/api/jobs",
        json={"urls": ["https://a.b/1\nhttps://a.b/2", "https://a.b/1"], "tool": "dummy"},
    )
    assert res.status_code == 201
    jobs = res.json()
    assert len(jobs) == 2  # split on newlines, de-duplicated
    for job in jobs:
        done = wait_job(client, job["id"])
        assert done["status"] == "completed"
        assert done["progress"] == 100.0
        assert done["attempts"] == 1
    log = client.get(f"/api/jobs/{jobs[0]['id']}/log").text
    assert "DONE" in log
    assert "PROGRESS 1 3" not in log  # progress lines stay out of the log


def test_failure_retry_and_remove(client):
    job = client.post(
        "/api/jobs", json={"url": "https://a.b/c", "tool": "dummy", "options": {"fail": True}}
    ).json()[0]
    done = wait_job(client, job["id"])
    assert done["status"] == "failed"
    assert done["error"] == "boom"
    assert done["exit_code"] == 3
    res = client.post(f"/api/jobs/{job['id']}/retry", json={"options": {"fail": False}})
    assert res.status_code == 200
    done = wait_job(client, job["id"])
    assert done["status"] == "completed"
    assert done["attempts"] == 2
    assert client.delete(f"/api/jobs/{job['id']}").status_code == 204
    assert client.get(f"/api/jobs/{job['id']}").status_code == 404


def test_cancel_queued_and_running(client):
    client.post("/api/queue/pause")
    job = client.post("/api/jobs", json={"url": "https://a.b/c", "tool": "dummy"}).json()[0]
    assert client.post(f"/api/jobs/{job['id']}/cancel").json()["status"] == "cancelled"
    client.post("/api/queue/resume")

    slow = {"steps": 1000, "delay": "0.05"}
    job = client.post(
        "/api/jobs", json={"url": "https://a.b/d", "tool": "dummy", "options": slow}
    ).json()[0]
    wait_job(client, job["id"], until=("running",))
    client.post(f"/api/jobs/{job['id']}/cancel")
    done = wait_job(client, job["id"], timeout=15)
    assert done["status"] == "cancelled"
    assert done["error"] is None
    assert client.post("/api/jobs/clear").json()["removed"]


def test_pause_holds_queue(client):
    assert client.post("/api/queue/pause").json()["paused"] is True
    job = client.post("/api/jobs", json={"url": "https://a.b/c", "tool": "dummy"}).json()[0]
    assert client.get(f"/api/jobs/{job['id']}").json()["status"] == "queued"
    client.post("/api/queue/resume")
    assert wait_job(client, job["id"])["status"] == "completed"


def test_flat_options_for_explicit_tool(client):
    job = client.post(
        "/api/jobs", json={"url": "https://a.b/c", "tool": "dummy", "options": {"steps": 2}}
    ).json()[0]
    assert job["options"]["steps"] == 2


def test_proxy_profiles_crud(client):
    res = client.post(
        "/api/proxies", json={"name": "Home SSH", "url": "socks5h://me:secret@host:1080"}
    )
    assert res.status_code == 201
    profile = res.json()
    assert profile["id"] == "home-ssh"
    assert profile["url"] == "socks5h://me:••••@host:1080"
    assert "secret" not in client.get("/api/proxies").text

    dup = client.post("/api/proxies", json={"name": "home ssh", "url": "socks5h://h:1"})
    assert dup.status_code == 409
    bad = client.post("/api/proxies", json={"name": "X", "url": "socks5h://nohost"})
    assert bad.status_code == 422

    # editing with the masked URL keeps the stored password
    res = client.put(
        "/api/proxies/home-ssh",
        json={"name": "Home", "url": "socks5h://me:••••@host:1081", "make_default": True},
    )
    assert res.status_code == 200
    state = client.get("/api/proxies").json()
    assert state["default"] == "home-ssh"
    services = client.app.state.services
    stored = client.portal.call(services.store.get_proxy, "home-ssh")
    assert stored.url == "socks5h://me:secret@host:1081"

    # jobs pick up the default profile; in-use profiles can't be deleted
    client.post("/api/queue/pause")
    job = client.post("/api/jobs", json={"url": "https://a.b/c", "tool": "dummy"}).json()[0]
    assert job["proxy"] == "home-ssh"
    assert client.delete("/api/proxies/home-ssh").status_code == 409
    client.post(f"/api/jobs/{job['id']}/cancel")
    assert client.delete("/api/proxies/home-ssh").status_code == 204
    assert client.get("/api/proxies").json()["default"] == "direct"


def test_settings_default_proxy(client):
    assert client.put("/api/settings", json={"default_proxy": "nope"}).status_code == 422
    client.post("/api/proxies", json={"name": "A", "url": "http://p.lan:3128"})
    res = client.put("/api/settings", json={"default_proxy": "a"})
    assert res.json() == {"default_proxy": "a"}


def test_state_and_resolve(client):
    state = client.get("/api/state").json()
    assert {t["id"] for t in state["tools"]} >= {"ytdlp", "gallerydl", "curl"}
    assert state["proxies"]["profiles"][0]["id"] == "direct"
    res = client.post("/api/resolve", json={"urls": ["https://example.com/a.zip", "nonsense"]})
    assert res.json() == [
        {"url": "https://example.com/a.zip", "tool": "curl"},
        {"url": "nonsense", "tool": None},
    ]


def test_cookies_listing_and_validation(client, settings):
    (settings.cookies_dir / "site.txt").write_text("# Netscape HTTP Cookie File\n")
    assert client.get("/api/cookies").json() == ["site.txt"]
    bad = client.post("/api/jobs", json={"url": "https://a.b", "cookies": "../dlui.db"})
    assert bad.status_code == 422


def test_host_guard():
    assert host_allowed("192.168.1.5:8080", [])
    assert host_allowed("[::1]:8080", [])
    assert host_allowed("nas:8080", [])
    assert host_allowed("dl.home.arpa", [])
    assert not host_allowed("evil.example.com", [])
    assert host_allowed("dl.example.com", ["*.example.com"])
    assert host_allowed("anything.com", ["*"])


def test_request_guards(client):
    res = client.get("/api/state", headers={"host": "rebind.attacker.com"})
    assert res.status_code == 421
    res = client.post(
        "/api/queue/pause", headers={"origin": "http://attacker.com", "host": "nas:8080"}
    )
    assert res.status_code == 403
    res = client.post("/api/queue/pause", headers={"origin": "http://nas:8080", "host": "nas:8080"})
    assert res.status_code == 200


def test_password(settings, registry):
    settings.password = "hunter2"  # type: ignore[assignment]
    from pydantic import SecretStr

    settings.password = SecretStr("hunter2")
    with TestClient(create_app(settings, registry)) as c:
        assert c.get("/api/health").status_code == 200  # healthcheck stays open
        assert c.get("/api/state").status_code == 401
        assert c.get("/api/state", auth=("any", "wrong")).status_code == 401
        assert c.get("/api/state", auth=("any", "hunter2")).status_code == 200


def test_event_stream(settings, registry):
    """SSE over a real server: a snapshot first, then live job events."""
    import json
    import socket
    import threading

    import httpx2
    import uvicorn

    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    server = uvicorn.Server(uvicorn.Config(create_app(settings, registry), log_level="warning"))
    thread = threading.Thread(target=server.run, kwargs={"sockets": [sock]}, daemon=True)
    thread.start()
    try:
        base = f"http://127.0.0.1:{port}"
        with httpx2.Client(trust_env=False, timeout=10) as http:
            for _ in range(100):
                if server.started:
                    break
                threading.Event().wait(0.05)
            with http.stream("GET", f"{base}/api/events") as stream:
                lines = stream.iter_lines()
                events: list[tuple[str, dict]] = []
                event = None
                posted = False
                for line in lines:
                    if line.startswith("event: "):
                        event = line[7:]
                    elif line.startswith("data: ") and event:
                        events.append((event, json.loads(line[6:])))
                        if event == "state" and not posted:
                            posted = True
                            http.post(
                                f"{base}/api/jobs", json={"url": "https://a.b", "tool": "dummy"}
                            )
                        if event == "job" and events[-1][1]["status"] == "completed":
                            break
        assert events[0][0] == "state"
        assert "jobs" in events[0][1]
        assert [e for e, _ in events].count("job") >= 2  # queued ... completed
    finally:
        server.should_exit = True
        thread.join(timeout=10)


def test_unwritable_downloads_pause_the_queue(settings, registry):
    import os

    if os.geteuid() == 0:
        import pytest

        pytest.skip("root can write anywhere")
    settings.download_dir.mkdir(parents=True)
    settings.download_dir.chmod(0o500)
    try:
        with TestClient(create_app(settings, registry)) as c:
            c.post("/api/jobs", json={"url": "https://a.b/c", "tool": "dummy"})
            for _ in range(50):
                queue = c.get("/api/state").json()["queue"]
                if queue["paused"]:
                    break
                import time

                time.sleep(0.1)
            assert queue["paused"] is True
            assert "Can't write" in queue["reason"]
    finally:
        settings.download_dir.chmod(0o700)


def test_orphaned_logs_are_cleaned_up(settings, registry):
    settings.ensure_dirs()
    (settings.logs_dir / "deadbeef00.log").write_text("old")
    (settings.jobs_dir / "deadbeef00").mkdir()
    with TestClient(create_app(settings, registry)) as c:
        job = c.post("/api/jobs", json={"url": "https://a.b/c", "tool": "dummy"}).json()[0]
        wait_job(c, job["id"])
    assert not (settings.logs_dir / "deadbeef00.log").exists()
    assert not (settings.jobs_dir / "deadbeef00").exists()
    with TestClient(create_app(settings, registry)):
        pass  # restart: the real job's log survives
    assert (settings.logs_dir / f"{job['id']}.log").exists()
