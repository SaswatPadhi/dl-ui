"""Whether each proxy profile works now (queue/liveness.py): asked again and again while a page
wants to know, through each profile as its Test asks, each one a while after its last answer;
nothing's kept, nor asked, once no page wants to know."""

from __future__ import annotations

import socket

from dlui.queue import liveness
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
