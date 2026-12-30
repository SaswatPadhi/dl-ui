"""Whether each proxy profile works now (queue/liveness.py): asked again and again while a page
wants to know, through each profile as its Test asks, each one a while after its last answer;
nothing's kept, nor asked, once no page wants to know."""

from __future__ import annotations

import asyncio
import socket
from typing import Any

from dlui.queue import liveness
from dlui.store import now
from tests.conftest import wait_until
from tests.support.servers import FAKE_HOST, GEO


class Clock:
    """The time as the profiles' asks go by it (``now``), and how often it was looked at."""

    def __init__(self) -> None:
        self.now, self.looks = 0.0, 0

    def monotonic(self) -> float:
        self.looks += 1
        return self.now


def test_each_profile_is_asked_while_a_page_wants_to_know(
    client, file_server, socks_proxy, settings, monkeypatch
):
    """Direct too, each through itself: answers, as Test's, by profile; asked again a while
    after (5 s); a profile gone, its answer too; once no page has said it wants to know for a
    while (15 s), nothing's asked, nor kept."""
    clock = Clock()
    monkeypatch.setattr(liveness, "time", clock)
    monkeypatch.setattr(liveness, "LOOK", 0.01)
    settings.proxy_test_url = file_server.url("/ip", host=FAKE_HOST)
    body = {"name": "Away", "url": socks_proxy.url("socks5h")}
    assert client.post("/api/proxies", json=body).status_code == 201
    asks = lambda: sum(path == "/ip" for _, path, _ in file_server.requests)  # noqa: E731

    assert client.post("/api/proxies/live").json() == {}
    wait_until(lambda: len(client.post("/api/proxies/live").json()) == 2)
    found = client.post("/api/proxies/live").json()
    assert (found["away"]["ok"], found["away"]["ip"]) == (True, GEO["ip"])
    assert found["direct"]["ok"] is False  # (its host is there through the proxy alone)
    before, looks = asks(), clock.looks
    clock.now += liveness.AGAIN / 2
    wait_until(lambda: clock.looks > looks + 20)  # (it looked a while)
    assert asks() == before  # (not asked again yet)
    clock.now += liveness.AGAIN
    wait_until(lambda: asks() > before)

    assert client.delete("/api/proxies/away").status_code == 204
    wait_until(lambda: set(client.post("/api/proxies/live").json()) == {"direct"})

    task = client.app.state.services.manager.live._task
    clock.now += liveness.WANTED + 1
    wait_until(task.done)
    assert client.app.state.services.manager.live.found == {}


def test_one_that_goes_to_another_proxy_is_asked_there_at_once(
    client, file_server, socks_proxy, settings, monkeypatch
):
    """Not a while after the old one has answered, whose answer isn't its."""
    monkeypatch.setattr(liveness, "time", Clock())
    monkeypatch.setattr(liveness, "LOOK", 0.01)
    settings.proxy_test_url = file_server.url("/ip", host=FAKE_HOST)
    with socket.create_server(("127.0.0.1", 0)) as silent:  # (it never answers)
        silent.settimeout(10)
        body = {"name": "Away", "url": f"socks5h://127.0.0.1:{silent.getsockname()[1]}"}
        assert client.post("/api/proxies", json=body).status_code == 201
        client.post("/api/proxies/live")
        with silent.accept()[0]:
            body["url"] = socks_proxy.url("socks5h")
            assert client.put("/api/proxies/away", json=body).status_code == 200
            wait_until(lambda: client.post("/api/proxies/live").json().get("away", {}).get("ok"))


def test_what_the_old_proxy_answered_goes_at_once(client, monkeypatch):
    """As a profile goes to another: its answer, and one on its way, before the new one's asked."""
    monkeypatch.setattr(liveness, "LOOK", 1000)  # (each is asked once)
    stopped = []

    async def check(url: str | None, *_: Any) -> dict[str, Any]:
        if url == "socks5h://127.0.0.1:2":
            try:
                await asyncio.Event().wait()
            finally:
                stopped.append(url)
        return {"ok": True}

    monkeypatch.setattr(liveness, "check_proxy", check)
    for port, name in enumerate(("Known", "Asked"), 1):
        body = {"name": name, "url": f"socks5h://127.0.0.1:{port}"}
        assert client.post("/api/proxies", json=body).status_code == 201
    wait_until(lambda: client.post("/api/proxies/live").json().keys() == {"direct", "known"})
    for name in ("Known", "Asked"):
        body = {"name": name, "url": "socks5h://127.0.0.1:3"}
        assert client.put(f"/api/proxies/{name.lower()}", json=body).status_code == 200
    assert client.post("/api/proxies/live").json().keys() == {"direct"}
    wait_until(lambda: stopped)


def test_another_exit_address_ends_a_wait_for_megas_quota(client, monkeypatch):
    """MEGA's is that address's. The same one, or a check that finds none, changes nothing."""
    monkeypatch.setattr(liveness, "LOOK", 0.01)
    monkeypatch.setattr(liveness, "AGAIN", 0)
    found, asked = {"ok": True}, []

    async def check(*_: Any) -> dict[str, Any]:
        asked.append(found)
        return found

    def waits(address: str | None) -> bool:
        """Whether Direct still does, once its checks have found that address (the third asks
        once the first two have said so)."""
        found["ip"] = address
        asked.clear()
        wait_until(lambda: len(asked) > 2)
        return "direct" in client.get("/api/state").json()["queue"]["mega_quota"]

    monkeypatch.setattr(liveness, "check_proxy", check)
    note = client.app.state.services.manager.quotas.note
    client.portal.call(note, "direct", now(3600))
    client.post("/api/proxies/live")
    assert waits("203.0.113.7") and waits(None) and waits("203.0.113.7")
    assert not waits("203.0.113.8")
    client.portal.call(note, "direct", now(3600))  # (used up there too: it waits again)
    assert waits("203.0.113.8")
