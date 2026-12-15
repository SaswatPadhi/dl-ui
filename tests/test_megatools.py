"""megatools: MEGA's links, run for real against a stand-in for MEGA (``tests/support/mega``),
directly and through the test proxies. Skipped where megatools isn't installed (it's built
from its source: ``docker/megatools.sh``, as CI does)."""

from __future__ import annotations

import os
import shutil
import time
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from tests.conftest import wait_job, wait_listed
from tests.support.mega import EBLOCKED, ENOENT, MegaServer
from tests.support.servers import FAKE_HOST, HttpProxy, Socks5Proxy

pytestmark = [
    pytest.mark.integration,
    pytest.mark.skipif(shutil.which("megatools") is None, reason="megatools isn't installed"),
]


@pytest.fixture
def mega(monkeypatch) -> Iterator[MegaServer]:
    """The stand-in, which megatools comes to instead of MEGA."""
    with MegaServer() as server:
        monkeypatch.setenv("MEGATOOLS_API_URL", server.api_url())
        yield server


def queue(client: TestClient, url: str, **extra: Any) -> dict:
    res = client.post("/api/jobs", json={"url": url, **extra})
    assert res.status_code == 201, res.text
    return res.json()[0]


def items(client: TestClient, job: dict) -> list[dict]:
    return client.get(f"/api/jobs/{job['id']}/items").json()


def log(client: TestClient, job: dict) -> str:
    return client.get(f"/api/jobs/{job['id']}/log").text


def choose(client: TestClient, job: dict, wanted: Callable[[dict], bool]) -> None:
    chosen = [item["idx"] for item in items(client, job) if wanted(item)]
    res = client.put(f"/api/jobs/{job['id']}/items", json={"selected": chosen})
    assert res.status_code == 200, res.text


def eventually(check: Callable[[], Any], timeout: float = 30) -> Any:
    deadline = time.monotonic() + timeout
    while not (result := check()):
        assert time.monotonic() < deadline, "timed out"
        time.sleep(0.05)
    return result


def fetched(mega: MegaServer) -> list[tuple[str, int]]:
    """The data asked for: of which file (handle), from which byte."""
    return [
        (mega.downloads[path.split("/")[2]].handle, int(path.rsplit("/", 1)[1].split("-")[0]))
        for path, _, _ in mega.requests
        if path.startswith("/dl/")
    ]


def test_a_file_link(client, settings, mega):
    data = os.urandom(300_000)
    link, _ = mega.share_file("Holiday video.mp4", data)
    job = queue(client, link)
    assert (job["tool"], job["site"]) == ("megatools", "Mega")  # (Auto)
    done = wait_job(client, job["id"])
    assert done["status"] == "completed", log(client, job)
    assert done["title"] == "Holiday video.mp4" and done["files"] == ["mega/Holiday video.mp4"]
    assert (settings.download_dir / "mega" / "Holiday video.mp4").read_bytes() == data
    assert "megatools dl" in log(client, job)  # (its commands, as megatools_run runs them)
    asked = [path for path, _, _ in mega.requests].count("/cs")
    # Its file, as its record has it (nothing asked, as of any job done), then as MEGA has it
    for again, step in enumerate(("list", "refresh")):
        client.post(f"/api/jobs/{job['id']}/{step}")
        eventually(lambda n=asked + again: [p for p, _, _ in mega.requests].count("/cs") == n)
        assert wait_listed(client, job["id"])["listing"]["state"] == "ready"
        [item] = items(client, job)
        assert (item["name"], item["size"], item["done"]) == ("Holiday video.mp4", 300_000, True)


def test_a_folders_files_chosen(client, settings, mega):
    """A folder's files, listed with their sizes and downloaded as chosen, into its folders;
    two of the same name in one folder too, as megatools numbers them."""
    photos = {n: os.urandom(50_000 + n) for n in (1, 2)}
    share = mega.share_folder(
        "Trip",
        [
            ("notes.txt", b"notes"),
            ("photos/1.jpg", photos[1]),
            ("photos/2.jpg", photos[2]),
            ("dup.txt", b"one"),
            ("dup.txt", b"two!"),
        ],
    )
    job = queue(client, share.link, paused=True)
    listed = wait_listed(client, job["id"])
    assert (listed["listing"]["state"], listed["title"]) == ("ready", "Trip")
    found = [(item["name"], item["size"]) for item in items(client, job)]
    assert sorted(found) == [
        ("dup.txt", 3),
        ("dup.txt", 4),
        ("notes.txt", 5),
        ("photos/1.jpg", round(48.8 * 1024)),  # "48.8 KiB": about, as MEGA's apps say
        ("photos/2.jpg", round(48.8 * 1024)),
    ]
    choose(client, job, lambda item: item["name"] == "photos/2.jpg" or item["size"] == 3)
    client.post(f"/api/jobs/{job['id']}/resume")
    done = wait_job(client, job["id"])
    assert done["status"] == "completed", log(client, job)
    top = settings.download_dir / "mega" / "Trip"
    on_disk = sorted(str(p.relative_to(top)) for p in top.rglob("*") if p.is_file())
    [dup] = [name for name in on_disk if name.startswith("dup")]
    assert on_disk == sorted([dup, "photos/2.jpg"]) and (top / dup).read_bytes() == b"one"
    assert (top / "photos" / "2.jpg").read_bytes() == photos[2]
    marked = {(item["name"], item["size"]) for item in items(client, job) if item["done"]}
    assert marked == {("dup.txt", 3), ("photos/2.jpg", len(photos[2]))}  # (as big as it is)

    # More of them: the job re-opens, and gets them
    choose(client, job, lambda item: True)
    assert client.get(f"/api/jobs/{job['id']}").json()["status"] == "paused"
    client.post(f"/api/jobs/{job['id']}/resume")
    assert wait_job(client, job["id"])["status"] == "completed", log(client, job)
    assert {(top / name).read_bytes() for name in ("dup.txt", "dup (1).txt")} == {b"one", b"two!"}
    assert (top / "photos" / "1.jpg").read_bytes() == photos[1]
    assert all(item["done"] for item in items(client, job))
    assert [path for path, _ in fetched(mega)].count(share.node("photos/2.jpg").handle) == 1


def test_a_stopped_download_carries_on(client, settings, mega):
    data = os.urandom(1_500_000)
    share = mega.share_folder("Big", {"big.bin": data})
    mega.rate = 300_000  # bytes a second
    job = queue(client, share.link)
    folder = settings.download_dir / "mega" / "Big"

    def partly() -> bool:
        parts = list(folder.glob(".megatmp.*")) if folder.is_dir() else []
        return bool(parts) and parts[0].stat().st_size > 100_000

    eventually(partly)
    client.post(f"/api/jobs/{job['id']}/pause")
    assert wait_job(client, job["id"], until=("paused",))["status"] == "paused"
    [part] = folder.glob(".megatmp.*")
    had = part.stat().st_size
    mega.rate = 0
    client.post(f"/api/jobs/{job['id']}/resume")
    assert wait_job(client, job["id"])["status"] == "completed", log(client, job)
    assert (folder / "big.bin").read_bytes() == data and not part.exists()
    starts = [start for _, start in fetched(mega)]
    assert starts[0] == 0 and starts[-1] >= had > 0  # carried on from where it was


def test_files_no_longer_there(client, mega):
    """Files the folder no longer has, or that MEGA took down, are unavailable: the others
    are downloaded, and the job completes."""
    share = mega.share_folder("Old", {"a.txt": b"a", "b.txt": b"b", "c.txt": b"c", "d.txt": b"d"})
    share.node("a.txt").gone = ENOENT
    share.node("b.txt").gone = EBLOCKED
    job = queue(client, share.link, paused=True)
    assert wait_listed(client, job["id"])["listing"]["total"] == 4
    share.nodes.remove(share.node("d.txt"))  # (removed after it was listed)
    client.post(f"/api/jobs/{job['id']}/resume")
    done = wait_job(client, job["id"])
    assert done["status"] == "completed", log(client, job)
    status = {item["name"]: item["gone"] or item["done"] for item in items(client, job)}
    assert status == {"a.txt": "Removed", "b.txt": "Taken down", "c.txt": True, "d.txt": "Removed"}
    assert done["listing"]["gone"] == 3


def test_a_link_thats_gone_fails_for_good(client, mega):
    share = mega.share_folder("Gone", {"a.txt": b"a"})
    share.gone = ENOENT
    link, node = mega.share_file("taken.bin", b"x")
    node.gone = EBLOCKED
    for url, why in ((share.link, "(not on MEGA: removed"), (link, "(taken down by MEGA)")):
        failed = wait_job(client, queue(client, url)["id"])
        assert failed["status"] == "failed" and why in failed["error"], failed
        assert failed["attempts"] == 1  # not tried again


def test_over_the_transfer_quota(client, mega):
    share = mega.share_folder("Popular", {"a.bin": b"a" * 1000})
    mega.quota.add(share.node("a.bin").handle)
    job = queue(client, share.link)

    def stage() -> str:
        return client.get(f"/api/jobs/{job['id']}").json()["stats"].get("stage") or ""

    assert eventually(lambda: "over MEGA's transfer quota: trying again in" in stage())
    client.post(f"/api/jobs/{job['id']}/cancel")
    assert wait_job(client, job["id"])["status"] == "cancelled"


def test_files_there_already(client, settings, mega):
    """A folder downloaded before: its files are downloaded already, for a job of the same
    link, listed or not; new ones are downloaded alone."""
    share = mega.share_folder("Again", {"a.txt": b"alpha", "b/c.txt": b"gamma"})
    assert wait_job(client, queue(client, share.link)["id"])["status"] == "completed"
    asked = len(fetched(mega))
    # Run before it's listed: there already, as megatools says (not downloaded again)
    job = queue(client, share.link)
    done = wait_job(client, job["id"])
    assert done["status"] == "completed" and len(fetched(mega)) == asked, log(client, job)
    # Listed: downloaded already, but a new one
    top = share.nodes[0]
    mega_node = type(top)("new.txt", False, b"new", parent=top)
    share.nodes.append(mega_node)
    job = queue(client, share.link, paused=True)
    wait_listed(client, job["id"])
    done = {item["name"]: item["done"] for item in items(client, job)}
    assert done == {"a.txt": True, "b/c.txt": True, "new.txt": False}
    client.post(f"/api/jobs/{job['id']}/resume")
    assert wait_job(client, job["id"])["status"] == "completed"
    assert [handle for handle, _ in fetched(mega)[asked:]] == [mega_node.handle]
    assert (settings.download_dir / "mega" / "Again" / "new.txt").read_bytes() == b"new"


# --- through proxies --------------------------------------------------------------------------


@pytest.mark.parametrize("kind", ["socks5h", "http"])
def test_through_a_profile(client, mega, monkeypatch, kind):
    """Its listing, title and download go through the job's profile: MEGA's host is one only
    the proxy knows, which it resolves itself; its password is never in the log."""
    monkeypatch.setenv("MEGATOOLS_API_URL", mega.api_url(FAKE_HOST))
    proxy = (
        Socks5Proxy("alice", "s3cret", ports={80: mega.port})
        if kind == "socks5h"
        else HttpProxy("alice", "s3cret", ports={80: mega.port})
    )
    with proxy:
        url = proxy.url("socks5h") if kind == "socks5h" else proxy.url()
        res = client.post("/api/proxies", json={"name": "Auth", "url": url})
        profile = res.json()["id"]
        share = mega.share_folder("Far", {"a.txt": b"far away"})
        job = queue(client, share.link, proxy=profile, paused=True)
        assert wait_listed(client, job["id"])["listing"]["state"] == "ready", log(client, job)
        client.post(f"/api/jobs/{job['id']}/resume")
        assert wait_job(client, job["id"])["status"] == "completed", log(client, job)
        hosts = {host for _, host, _ in proxy.connections}
        assert hosts == {FAKE_HOST} and set(proxy.logins) == {"alice"}
        assert "s3cret" not in log(client, job)


def test_direct_ignores_proxy_environment(client, mega, monkeypatch):
    for var in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "http_proxy", "all_proxy"):
        monkeypatch.setenv(var, "socks5h://127.0.0.1:9")
    share = mega.share_folder("Near", {"a.txt": b"near"})
    done = wait_job(client, queue(client, share.link)["id"])
    assert done["status"] == "completed", done


def test_a_config_files_proxy_is_not_used(client, settings, mega, monkeypatch):
    """megatools' config file (a login, say) can't send it another way than its profile's,
    nor Direct a way at all. It reads a copy, in memory, with the profile's proxy: whose
    password isn't on its command line."""
    rc = settings.config_dir / "megatools" / "megarc"
    rc.parent.mkdir(parents=True, exist_ok=True)
    rc.write_text("[Network]\nProxy = socks5h://127.0.0.1:9\n")
    share = mega.share_folder("Own", {"a.txt": b"own"})
    job = queue(client, share.link)
    assert wait_job(client, job["id"])["status"] == "completed", log(client, job)
    assert "--config '<megarc>'" in log(client, job) and "127.0.0.1:9" not in log(client, job)
    assert Path(settings.download_dir / "mega" / "Own" / "a.txt").read_bytes() == b"own"
    monkeypatch.setenv("MEGATOOLS_API_URL", mega.api_url(FAKE_HOST))
    with Socks5Proxy("alice", "s3cret", ports={80: mega.port}) as proxy:
        res = client.post("/api/proxies", json={"name": "Auth", "url": proxy.url("socks5h")})
        share = mega.share_folder("Far", {"b.txt": b"far"})
        job = queue(client, share.link, proxy=res.json()["id"])
        assert wait_job(client, job["id"])["status"] == "completed", log(client, job)
        assert {host for _, host, _ in proxy.connections} == {FAKE_HOST}
