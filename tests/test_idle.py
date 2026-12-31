"""Listed files' pictures fetched from their sites while their downloads' proxy profile has nothing
else to do (``queue.idle``)."""

from __future__ import annotations

import asyncio
import threading
import time

import pytest
from fastapi.testclient import TestClient

from dlui.media import thumbs
from dlui.queue import idle
from tests.conftest import refresh_listing, wait_listed, wait_until
from tests.support.dummy import Dummy
from tests.support.servers import FileServer, Socks5Proxy


@pytest.fixture(autouse=True)
def quickly(monkeypatch) -> None:
    """One right after another."""
    monkeypatch.setattr(idle, "EVERY", 0.01)


def begin(monkeypatch) -> None:
    """Profiles with nothing else to do are idle from now on."""
    monkeypatch.setattr(idle, "QUIET", 0.05)


def queued(client: TestClient, url: str, thumb: str, proxy: str = "direct", **options) -> dict:
    """A download that waits, its files listed, each with a picture at ``thumb``."""
    body = {"url": url, "tool": "dummy", "proxy": proxy, "options": {"thumb": thumb, **options}}
    [job] = client.post("/api/jobs", json=body).json()
    return wait_listed(client, job["id"])


def fetched(server: FileServer) -> list[str]:
    """The pictures asked for so far, by name, in order."""
    paths = [path for _, path, _ in server.requests if path.startswith("/pics/")]
    return [path.rpartition("/")[2].partition(".")[0] for path in paths]


def test_each_download_gets_some_before_any_gets_all(client, file_server, monkeypatch):
    """While a profile has nothing else to do, each of its downloads gets a few pictures in turn,
    the last added first, then each a few more, till all are there: a cancelled one none. (Their
    files are listed as they're looked through: looked through again.)"""
    monkeypatch.setattr(idle, "ROUND", 2)
    look, looked = idle.Idle._look, set()

    async def looking(self, job_id: str):
        if job_id in looked:
            return await look(self, job_id)
        looked.add(job_id)
        for listed in [*self._downloads]:
            self.changed(listed)
        return idle._Download()

    monkeypatch.setattr(idle.Idle, "_look", looking)
    client.post("/api/queue/pause")
    pics = file_server.url("/pics/red/{name}.png")
    for name in ("old", "gone", "new"):
        job = queued(client, f"https://a.b/{name}", pics, files=f"{name}1,{name}2,{name}3")
        if name == "gone":
            client.post(f"/api/jobs/{job['id']}/cancel")
    assert fetched(file_server) == []  # (they wait to download: none ahead of time)
    begin(monkeypatch)
    wait_until(lambda: len(fetched(file_server)) == 6, timeout=60)
    assert fetched(file_server) == ["new1", "new2", "old1", "old2", "new3", "old3"]
    more = queued(client, "https://a.b/more", pics, files="more1")
    wait_until(lambda: fetched(file_server)[6:] == ["more1"], timeout=60)  # (what comes since)
    [item] = client.get(f"/api/jobs/{more['id']}/items").json()
    wait_until(lambda: client.get(f"/api/jobs/{more['id']}/items").json()[0]["pictured"])
    assert client.get(f"/api/jobs/{more['id']}/items/{item['idx']}/thumb").status_code == 200
    assert len(fetched(file_server)) == 7  # (there already)


def test_purged_ones_are_fetched_again_only_as_theyre_shown(client, file_server, monkeypatch):
    """Thumbnails purged in Settings: not while the profile's idle, but as their window asks."""
    begin(monkeypatch)
    client.post("/api/queue/pause")
    job = queued(client, "https://a.b/c", file_server.url("/pics/red/{name}.png"), files="a,b")
    items = f"/api/jobs/{job['id']}/items"
    kept = client.app.state.services.manager.pictures.kept
    # (each one's fingerprint is kept after it)
    wait_until(
        lambda: sum(name.endswith(".phash") for name in kept(job["id"], "thumbs")) == 2, timeout=60
    )
    assert client.delete("/api/storage/thumbnails").status_code == 204
    first, second = client.get(items).json()
    assert not first["pictured"] and not second["pictured"]
    its = client.app.state.services.manager.idle
    assert not client.portal.call(its._look, job["id"]).left
    assert client.get(f"{items}/{first['idx']}/thumb").status_code == 200
    assert [item["pictured"] for item in client.get(items).json()] == [True, False]


def test_only_what_goes_through_the_same_profile_holds_them_up(
    client, settings, file_server, socks_proxy, monkeypatch
):
    """A download under way holds up the pictures through its own profile, not another's; nor does
    what's made of downloaded files here, or shown of them."""
    making = asyncio.Event()

    async def never(*args) -> bool:
        making.set()
        return await asyncio.Event().wait()

    monkeypatch.setattr(thumbs, "from_file", never)
    settings.download_dir.mkdir(exist_ok=True)
    (settings.download_dir / "a.png").write_bytes(b"x")
    pics = file_server.url("/pics/red/{name}.png")
    profile = {"name": "Home", "url": socks_proxy.url()}
    home = client.post("/api/proxies", json=profile).json()["id"]
    client.put("/api/settings", json={"max_active": 1})
    running = queued(client, "https://a.b/run", "", files="r", delay="60")
    wait_until(lambda: client.get(f"/api/jobs/{running['id']}").json()["status"] == "running")
    away = pics.replace("127.0.0.1", "media.test")
    queued(client, "https://a.b/busy", pics, files="busy1,busy2")
    queued(client, "https://a.b/idle", away, home, files="idle1,idle2")
    manager = client.app.state.services.manager
    client.portal.start_task_soon(manager.copies.folder.peeks.picture, "a.png")  # (its window asks)
    client.portal.call(making.wait)
    begin(monkeypatch)
    wait_until(lambda: fetched(file_server) == ["idle1", "idle2"], timeout=60)
    time.sleep(0.2)
    assert len(fetched(file_server)) == 2
    client.post("/api/queue/pause")  # (it goes back in line)
    wait_until(lambda: fetched(file_server)[2:] == ["busy1", "busy2"], timeout=60)


def test_a_site_that_turns_them_down_is_left_alone(client, file_server, monkeypatch):
    """A site that doesn't have them for now is asked for a few, then for none for a while, and so
    is one download whose links have expired: its files aren't listed again for that, but once
    they are, they're asked for again. The other downloads get theirs."""
    monkeypatch.setattr("dlui.queue.listings.RELIST_AFTER", 0)
    monkeypatch.setattr(Dummy, "listed_source", lambda self, item, link: bool(link))
    listed, list_items = [], Dummy.list_items

    async def listing(self, url, *args, **kwargs):
        listed.append(url)
        return await list_items(self, url, *args, **kwargs)

    monkeypatch.setattr(Dummy, "list_items", listing)
    client.put("/api/settings", json={"previews": {"prefetch": 1}})
    client.post("/api/queue/pause")
    pics = file_server.url("/pics/red/{name}.png")
    queued(client, "https://fine.test/f", pics, files=",".join(f"f{n}" for n in range(6)))
    for name, status in (("busy", 503), ("old", 403)):
        files = ",".join(f"{name}{n}" for n in range(6))
        job = queued(client, f"https://{name}.test/x", f"{pics}?status={status}", files=files)
        queued(client, f"https://{name}.test/y", pics, files=f"{name}y")
    begin(monkeypatch)

    def asked() -> dict[str, int]:
        names = [name.rstrip("0123456789") for name in fetched(file_server)]
        return {name: names.count(name) for name in set(names)}

    # (busy.test's other download waits for it too; old.test's doesn't: its own links are fine)
    want = {"f": 6, "busy": 3, "busyy": 1, "old": 3, "oldy": 1}
    wait_until(lambda: asked() == want, timeout=60)
    time.sleep(0.3)
    assert (asked(), len(listed)) == (want, 5)
    monkeypatch.setattr("dlui.queue.listings.RELIST_AFTER", 3600)
    refresh_listing(client, job["id"], client.get(f"/api/jobs/{job['id']}").json()["listing"])
    # (its first and its last as it's listed again, as ever; then these again, till it's enough)
    wait_until(lambda: asked() == want | {"old": 3 + 2 + 3}, timeout=60)


def test_a_profile_takes_them_along_to_another_proxy(client, file_server, monkeypatch):
    """One about to be fetched as its profile goes to another proxy goes that way too, as all after
    it do; and a site that turned the old one down is asked again."""
    client.post("/api/queue/pause")
    commands = client.app.state.services.manager.commands
    context, made, moved = commands.context, threading.Event(), asyncio.Event()

    async def slowly(job):
        its = await context(job)
        made.set()
        await moved.wait()
        return its

    with Socks5Proxy() as first, Socks5Proxy() as second:
        profile = client.post("/api/proxies", json={"name": "Home", "url": first.url()}).json()

        def goes(way: Socks5Proxy) -> None:
            body = {"name": "Home", "url": way.url()}
            assert client.put(f"/api/proxies/{profile['id']}", json=body).status_code == 200

        pics = file_server.url("/pics/red/{name}.png?status=503").replace("127.0.0.1", "media.test")
        queued(client, "https://a.b/x", pics, profile["id"], files="a,b,c,d")
        monkeypatch.setattr(commands, "context", slowly)
        begin(monkeypatch)
        assert made.wait(30)
        goes(second)
        client.portal.call(moved.set)
        wait_until(lambda: len(fetched(file_server)) == 3, timeout=60)
        assert (len(first.connections), len(second.connections)) == (0, 3)
        goes(first)
        wait_until(lambda: len(fetched(file_server)) == 6, timeout=60)
        assert (len(first.connections), len(second.connections)) == (3, 3)
        assert {*fetched(file_server)} == {*"abcd"}  # (the one it was at too)


@pytest.mark.parametrize("how", ["gone", "later"])
def test_what_comes_of_a_download_removed_meanwhile_counts_for_nothing(
    client, file_server, monkeypatch, how
):
    """Its links may have expired by then; or, stopped as it goes, it's not its site that turned it
    down."""
    monkeypatch.setattr(idle, "TURNED_DOWN", 1)
    client.post("/api/queue/pause")
    job = queued(client, "https://a.b/x", file_server.url("/pics/red/{name}.png"), files="a,b")
    manager = client.app.state.services.manager

    async def quietly(job_id: str, idx: int) -> str:
        await manager.remove(job_id)
        return how

    monkeypatch.setattr(manager.pictures, "quietly", quietly)

    async def fetch() -> None:
        has = await manager.idle._left(job["id"])
        await manager.idle._fetch(job["id"], has, ("direct", "a.b"))

    client.portal.call(fetch)
    assert not (manager.idle._expired or manager.idle._refused or manager.idle._resting)


def test_full_images_come_only_if_settings_has_them(client, file_server, settings, monkeypatch):
    """A picture that's the file itself is fetched ahead of time only if Settings has full images
    fetched, and only of a file chosen (it's its download then) while downloads aren't held."""
    client.put("/api/settings", json={"max_active": 1})
    running = queued(client, "https://a.b/run", "", files="r", delay="60")
    wait_until(lambda: client.get(f"/api/jobs/{running['id']}").json()["status"] == "running")
    pics = file_server.url("/pics/red/{name}.png")
    job = queued(client, "https://a.b/w", pics, files="a,b", whole=True)
    url = f"/api/jobs/{job['id']}"
    client.put(f"{url}/items", json={"selected": [0]})
    # (the running one goes through another profile, as far as this goes)
    monkeypatch.setattr(client.app.state.services.manager.tasks, "fetching_jobs", set)
    begin(monkeypatch)
    client.post("/api/queue/pause")
    client.put("/api/settings", json={"previews": {"full_images": True}})
    time.sleep(0.3)
    assert fetched(file_server) == []  # (downloads are held)
    client.put("/api/settings", json={"previews": {"full_images": False}})
    client.post("/api/queue/resume")  # (the running one goes on: this one waits)
    time.sleep(0.3)
    assert fetched(file_server) == []  # (Settings has none)
    client.put("/api/settings", json={"previews": {"full_images": True}})
    wait_until(lambda: client.get(url).json()["listing"]["done"] == 1, timeout=60)
    time.sleep(0.3)
    assert [p.name for p in (settings.download_dir / "dummy").iterdir()] == ["a.bin"]
    assert fetched(file_server) == ["a"]  # (not the other's: not chosen)


def test_they_show_among_the_running_tasks_under_their_download(client, file_server, monkeypatch):
    """What's fetched while a profile's idle shows under it and its download, with how many wait,
    though the navbar doesn't count it; and it stops from there."""
    client.post("/api/queue/pause")
    held = file_server.url("/pics/red/{name}.png?hold=1")  # (none answered)
    job = queued(client, "https://a.b/c", held, files="a,b,c")
    assert client.get("/api/state").json()["tasks"] == 1  # (it's in line)
    begin(monkeypatch)

    def shown() -> list[tuple]:
        return [
            (profile["profile"], its["id"], [t["what"] for t in group["tasks"]], group["waiting"])
            for profile in client.get("/api/tasks").json()
            for its in profile["jobs"]
            for group in its["groups"]
            if group["kind"] == "pictures"
        ]

    wait_until(lambda: shown() == [("direct", job["id"], ["a.bin"], 2)])
    assert client.get("/api/state").json()["tasks"] == 1
    client.post("/api/tasks/stop", json={"job": job["id"], "kind": "pictures"})
    wait_until(lambda: shown() == [])
    time.sleep(0.3)
    assert shown() == [] and not {"b", "c"} & {*fetched(file_server)}
