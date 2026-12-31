"""megatools: MEGA's links, run for real against a stand-in for MEGA (``tests/support/mega``),
directly and through the test proxies. Skipped where megatools isn't installed (it's built
from its source: ``scripts/megatools/build.sh``, as CI does)."""

from __future__ import annotations

import io
import json
import os
import shutil
import time
from collections.abc import Callable, Iterator
from datetime import datetime
from typing import Any

import pytest
from fastapi.testclient import TestClient
from PIL import Image

from dlui.downloaders import mega as mega_api
from dlui.media import previews
from dlui.queue import ends, runs
from tests.conftest import enabled, refresh_listing, wait_job, wait_listed, wait_retry
from tests.support.mega import EBLOCKED, ENOENT, MegaServer
from tests.support.servers import FAKE_HOST, HttpProxy, Socks5Proxy, picture, video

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


def parts(mega: MegaServer) -> list[tuple[str, tuple[int, int]]]:
    """The parts of files asked for: of which file (handle), from which byte to which."""
    found = []
    for path, _, _ in mega.requests:
        if path.startswith("/dl/"):
            start, _, end = path.rsplit("/", 1)[1].partition("-")
            found.append((mega.downloads[path.split("/")[2]].handle, (int(start), int(end))))
    return found


def api_commands(mega: MegaServer) -> list[dict]:
    """What was asked of MEGA's API, in order."""
    asked = [json.loads(body) for path, _, body in mega.requests if path == "/cs"]
    return [command for commands in asked for command in commands]


def fetched(mega: MegaServer) -> list[tuple[str, int]]:
    """The data asked for: of which file (handle), from which byte."""
    return [(handle, start) for handle, (start, _) in parts(mega)]


def test_a_file_link(client, settings, mega):
    data = os.urandom(300_000)
    link, file = mega.share_file("Holiday video.mp4", data)
    job = queue(client, link)
    assert (job["tool"], job["site"]) == ("megatools", "MEGA")  # (Auto)
    done = wait_job(client, job["id"])
    assert done["status"] == "completed", log(client, job)
    saved = f"mega/Holiday video [{file.handle}].mp4"
    assert done["title"] == "Holiday video.mp4" and done["files"] == [saved]
    assert (settings.download_dir / saved).read_bytes() == data
    assert "megatools dl" in log(client, job)  # (its commands, as megatools_run runs them)
    asked = [path for path, _, _ in mega.requests].count("/cs")
    # Its file, as its record has it (nothing asked, as of any job done), then as MEGA has it
    # (megatools asks, then dl-ui, for its key and pictures)
    for again, step in ((0, "list"), (2, "refresh")):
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
    top = settings.download_dir / "mega" / f"Trip [{share.handle}]"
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
    folder = settings.download_dir / "mega" / f"Big [{share.handle}]"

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
    are downloaded, and the job failed, for those."""
    share = mega.share_folder("Old", {"a.txt": b"a", "b.txt": b"b", "c.txt": b"c", "d.txt": b"d"})
    share.node("a.txt").gone = ENOENT
    share.node("b.txt").gone = EBLOCKED
    job = queue(client, share.link, paused=True)
    assert wait_listed(client, job["id"])["listing"]["total"] == 4
    share.nodes.remove(share.node("d.txt"))  # (removed after it was listed)
    client.post(f"/api/jobs/{job['id']}/resume")
    done = wait_job(client, job["id"])
    assert done["status"] == "failed" and done["retry_at"] is None, log(client, job)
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


def test_over_the_transfer_quota(client, settings, mega):
    """Over the quota, megatools stops at once (rather than try again by itself, for hours): the
    file it's on and those after it failed, without being asked for, and they're tried again when
    MEGA said (X-MEGA-Time-Left, and a little after), however often that comes. The files before
    are downloaded: the job waits for the others."""
    share = mega.share_folder(
        "Popular", {"a.bin": b"a" * 1000, "b.bin": b"b" * 1000, "c.bin": b"c"}
    )
    mega.quota |= {share.node("b.bin").handle, share.node("c.bin").handle}
    job = wait_listed(client, queue(client, share.link, paused=True)["id"])
    client.post(f"/api/jobs/{job['id']}/resume")
    started = time.time()
    done = wait_retry(client, job["id"], timeout=60)
    assert (done["status"], done["error"]) == ("queued", None), log(client, job)
    assert done["why"] == "Over quota"
    assert time.time() - started < 30  # (no waiting)
    assert done["stats"]["files_failed"] == 2 and done["listing"]["failed"] == 2
    wait = datetime.fromisoformat(done["retry_at"]).timestamp() - time.time()
    assert 1234 < wait <= 1234 + mega_api.QUOTA_MARGIN + 5, done["retry_at"]
    why = {item["name"]: item["failed"] for item in items(client, job)}
    assert why == {
        "a.bin": None,
        "b.bin": "MEGA transfer quota exceeded",
        "c.bin": "MEGA transfer quota exceeded",
    }
    assert "MEGA transfer quota exceeded: retrying the files in 1264 s" in log(client, job)
    # Not a try of theirs: tried again when it comes, as often (the retries of other failures,
    # as Settings has them, run out)
    kept = (settings.jobs_dir / job["id"] / "failed.tsv").read_text()
    assert sorted(line.split("\t")[1] for line in kept.splitlines()) == ["0", "0"]


def test_over_the_transfer_quota_from_the_start(client, mega):
    """None of its files downloaded: the job waits, to be tried again when MEGA said (its file's
    download answer: EOVERQUOTA, with how long), not as a failed try; MEGA saying nothing of how
    long, an hour."""
    link, node = mega.share_file("Popular.bin", b"x" * 1000)
    mega.quota_api[node.handle] = 600
    job = queue(client, link)
    waiting = eventually(
        lambda: (j := client.get(f"/api/jobs/{job['id']}").json())["retry_at"] and j
    )
    assert waiting["status"] == "queued" and waiting["attempts"] == 0, waiting
    assert "Over quota: wait 600 s" in waiting["error"], waiting["error"]
    wait = datetime.fromisoformat(waiting["retry_at"]).timestamp() - time.time()
    assert 600 < wait <= 600 + mega_api.QUOTA_MARGIN + 5, waiting["retry_at"]
    client.post(f"/api/jobs/{job['id']}/cancel")
    manager = client.app.state.services.manager  # (its profile's: else the next waits for it)
    client.portal.call(manager.quotas.clear, "direct")
    other, node = mega.share_file("Other.bin", b"y" * 1000)
    mega.quota.add(node.handle)
    mega.time_left = None  # (its answer says nothing of how long)
    job = queue(client, other)
    waiting = eventually(
        lambda: (j := client.get(f"/api/jobs/{job['id']}").json())["retry_at"] and j
    )
    wait = datetime.fromisoformat(waiting["retry_at"]).timestamp() - time.time()
    assert mega_api.QUOTA_WAIT - 10 < wait <= mega_api.QUOTA_WAIT, waiting["retry_at"]
    client.post(f"/api/jobs/{job['id']}/cancel")


def test_a_profiles_quota_holds_its_mega_downloads_and_clips(client, mega, monkeypatch):
    """Over MEGA's transfer quota on a profile (Direct, here), found as a clip is cut (509, how
    long to wait), its MEGA clips and downloads wait for it, asking MEGA nothing meanwhile: a clip
    says when to ask again (503, Retry-After), a job until when, held by it (``quota``; a paused
    one isn't). Checked again, it's asked about one of its files (until when now); once MEGA lets
    it come, what waited goes on."""
    monkeypatch.setattr(previews, "_PIECE", 16 * 1024)
    share = mega.share_folder("Album", {"film.mp4": video(20)})
    mega.quota.add(share.node("film.mp4").handle)  # (its data: 509, 1234 s to wait)
    job = queue(client, share.link, paused=True)
    wait_listed(client, job["id"])
    [film] = items(client, job)
    base = f"/api/jobs/{job['id']}/items/{film['idx']}/preview"
    clip = client.get(f"{base}/0")
    assert clip.status_code == 503, clip.text
    assert 1234 <= int(clip.headers["Retry-After"]) <= 1234 + mega_api.QUOTA_MARGIN + 2
    until = client.get("/api/state").json()["queue"]["mega_quota"]["direct"]
    assert "quota" not in client.get(f"/api/jobs/{job['id']}").json()  # (paused: nothing holds it)
    asked = len(mega.requests)
    again = client.get(f"{base}/1")
    assert again.status_code == 503 and int(again.headers["Retry-After"]) > 1000
    client.post(f"/api/jobs/{job['id']}/resume")
    time.sleep(1.5)
    waiting = client.get(f"/api/jobs/{job['id']}").json()
    assert (waiting["status"], waiting["retry_at"], waiting.get("quota")) == ("queued", until, True)
    assert len(mega.requests) == asked  # (MEGA not asked: neither for the clip, nor the file)
    still = client.post("/api/proxies/direct/mega-quota/check")
    assert still.status_code == 200 and still.json()["until"] >= until, still.text
    assert len(mega.requests) > asked  # (asked, this time)
    mega.quota.clear()
    assert client.post("/api/proxies/direct/mega-quota/check").json() == {"until": None}
    assert client.get("/api/state").json()["queue"]["mega_quota"] == {}
    assert wait_job(client, job["id"])["status"] == "completed", log(client, job)


def test_one_retried_now_tells_whether_the_quota_is_still_used_up(client, mega):
    """Its profile's MEGA downloads wait for the quota, but one retried by hand is asked for all
    the same. MEGA still saying no, they wait on, till when it says now. Once its data comes, the
    others go on too, while it's still coming."""
    one, node = mega.share_file("One.bin", b"x" * (4 << 20))
    two, _ = mega.share_file("Two.bin", b"y" * 1000)
    mega.quota_api[node.handle] = 600
    until = lambda: client.get("/api/state").json()["queue"]["mega_quota"].get("direct")  # noqa: E731
    first = queue(client, one)
    before = eventually(until)
    second = queue(client, two)
    mega.quota_api[node.handle] = 1200
    client.post(f"/api/jobs/{first['id']}/next")
    eventually(lambda: until() > before)
    for job in (first, second):
        waiting = wait_job(client, job["id"], until=("queued",))
        assert waiting["quota"] and waiting["retry_at"] == until(), waiting
    mega.quota_api.clear()
    mega.rate = 32 << 10  # bytes/s: two minutes, for all of it
    assert "quota" not in client.post(f"/api/jobs/{first['id']}/next").json()
    assert wait_job(client, second["id"])["status"] == "completed", log(client, second)
    assert client.get(f"/api/jobs/{first['id']}").json()["status"] == "running"
    assert until() is None
    mega.rate = 0
    assert wait_job(client, first["id"])["status"] == "completed", log(client, first)


def test_only_data_ends_the_wait_even_if_its_all_here_at_once(client, mega, monkeypatch):
    """One retried by hand that gets none (it's gone, say) changes nothing; a small one, all of it
    here before its run is looked at, does."""
    monkeypatch.setattr(runs, "EMIT_INTERVAL", 60)
    gone, node = mega.share_file("Gone.bin", b"x" * 1000)
    small, _ = mega.share_file("Small.bin", b"y" * 1000)
    mega.quota_api[node.handle] = 600
    quota = lambda: client.get("/api/state").json()["queue"]["mega_quota"]  # noqa: E731
    first = queue(client, gone)
    eventually(quota)
    second = queue(client, small)
    mega.quota_api.clear()
    node.gone = EBLOCKED
    client.post(f"/api/jobs/{first['id']}/next")
    assert wait_job(client, first["id"])["status"] == "failed", log(client, first)
    assert quota() and client.get(f"/api/jobs/{second['id']}").json()["quota"]
    client.post(f"/api/jobs/{second['id']}/next")
    assert wait_job(client, second["id"])["status"] == "completed", log(client, second)
    assert quota() == {}


def test_one_that_ran_as_the_quota_was_used_up_says_nothing_of_it(client, mega):
    """A download under way goes on getting its data once MEGA has turned another down: the
    profile's others wait all the same."""
    one, _ = mega.share_file("One.bin", b"x" * (4 << 20))
    two, node = mega.share_file("Two.bin", b"y" * 1000)
    mega.quota_api[node.handle] = 600
    mega.rate = 32 << 10
    first = queue(client, one)
    has = lambda: client.get(f"/api/jobs/{first['id']}").json()["stats"].get("bytes_done") or 0  # noqa: E731
    eventually(has)
    queue(client, two)
    until = eventually(lambda: client.get("/api/state").json()["queue"]["mega_quota"])
    for _ in range(2):  # (what it has, told twice more)
        had = has()
        eventually(lambda had=had: has() > had)
    assert client.get("/api/state").json()["queue"]["mega_quota"] == until
    client.post(f"/api/jobs/{first['id']}/cancel")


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
    folder = settings.download_dir / "mega" / f"Again [{share.handle}]"
    assert (folder / "new.txt").read_bytes() == b"new"


def test_folders_of_one_name_keep_apart_by_their_ids(client, settings, mega):
    """Two folders of one name have files of one name in them: each is saved in its own, with the ID
    in its link. So has a file of a folder that a link is to; an archive's part has it beside it, as
    the others are found by its name. What an older dl-ui listed is as it was."""
    files = ({"1.jpg": data, "a.zip": b"zip"} for data in (b"one", b"two", b"old"))
    first, second, third = (mega.share_folder("Photos", file) for file in files)
    film = mega.share_folder("Film", {"in/film.mp4": b"film", "film.part1.rar": b"part"})
    its = {name: film.node(name).handle for name in ("in/film.mp4", "film.part1.rar")}
    links = [first.link, second.link, *(f"{film.link}/file/{handle}" for handle in its.values())]
    for link, title in zip(links, ("Photos", "Photos", "film.mp4", "film.part1.rar"), strict=True):
        done = wait_job(client, queue(client, link)["id"])
        assert (done["status"], done["title"]) == ("completed", title), log(client, done)
        assert all(item["done"] for item in items(client, done))
    old = queue(client, third.link, paused=True)
    client.portal.call(client.app.state.services.store.db.execute, "UPDATE jobs SET ids = 0")
    refresh_listing(client, old["id"], wait_listed(client, old["id"])["listing"])
    client.post(f"/api/jobs/{old['id']}/resume")
    assert wait_job(client, old["id"])["status"] == "completed", log(client, old)
    there = settings.download_dir / "mega"
    assert {str(p.relative_to(there)): p.read_bytes() for p in there.rglob("*") if p.is_file()} == {
        f"Photos [{first.handle}]/1.jpg": b"one",
        f"Photos [{first.handle}]/a.zip": b"zip",
        f"Photos [{second.handle}]/1.jpg": b"two",
        f"Photos [{second.handle}]/a.zip": b"zip",
        f"film [{its['in/film.mp4']}].mp4": b"film",
        "film.part1.rar": b"part",
        f"film.part1.rar_{its['film.part1.rar']}.id": b"",
        "Photos/1.jpg": b"old",
        "Photos/a.zip": b"zip",
    }


def test_archives_of_one_name_keep_apart_by_the_ids_beside_them(client, settings, mega):
    """An archive's part keeps its name, which the others are found by: its link's ID is beside it.
    So one there already is known by that, listed or not, and another link's (as big, as parts are)
    isn't taken for it. One from before there were any is, if it's as big: it gets its ID."""
    there = settings.download_dir / "mega"
    there.mkdir()
    (there / "old.zip").write_bytes(b"old")
    (there / "b.zip").write_bytes(b"another's")
    files = (("a.r00", b"one"), ("a.r00", b"two"), ("old.zip", b"old"), ("b.zip", b"b"))
    links, its = zip(*(mega.share_file(*file) for file in files), strict=True)
    for link in (*links, *links):
        done = wait_job(client, queue(client, link)["id"])
        assert done["status"] == "completed", log(client, done)
    first, second, old, other = (file.handle for file in its)
    assert {p.name: p.read_bytes() for p in there.iterdir()} == {
        "a.r00": b"one",
        f"a.r00_{first}.id": b"",
        "a (1).r00": b"two",
        f"a (1).r00_{second}.id": b"",
        "old.zip": b"old",
        f"old.zip_{old}.id": b"",
        "b.zip": b"another's",
        "b (1).zip": b"b",
        f"b (1).zip_{other}.id": b"",
    }
    assert len(fetched(mega)) == 3
    # Listed before it's downloaded: there, only if its own ID is beside it
    third, file = mega.share_file("a.r00", b"3rd")
    job = queue(client, third, paused=True)
    wait_listed(client, job["id"])
    assert [item["done"] for item in items(client, job)] == [False]
    client.post(f"/api/jobs/{job['id']}/resume")
    assert wait_job(client, job["id"])["files"] == ["mega/a (2).r00"]
    assert (there / f"a (2).r00_{file.handle}.id").exists()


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
        mega.add_picture(share.node("a.txt"), 0, picture("red", (120, 120)))
        job = queue(client, share.link, proxy=profile, paused=True)
        assert wait_listed(client, job["id"])["listing"]["state"] == "ready", log(client, job)
        [item] = items(client, job)  # MEGA's picture of it, through the profile too
        assert client.get(f"/api/jobs/{job['id']}/items/{item['idx']}/thumb").status_code == 200
        client.post(f"/api/jobs/{job['id']}/resume")
        assert wait_job(client, job["id"])["status"] == "completed", log(client, job)
        hosts = {host for _, host, _ in proxy.connections}
        assert hosts == {FAKE_HOST} and set(proxy.logins) == {"alice"}
        assert "s3cret" not in log(client, job)


def test_a_downloading_files_end_comes_decrypted_with_its_include_mega(
    client, settings, mega, monkeypatch
):
    """With Settings' File ends' Include MEGA (MEGA counts what it sends against its quota), a
    downloading video's index comes ahead of the rest, from where it is, decrypted; kept till its
    download stops."""
    monkeypatch.setattr(ends, "AFTER", 0)
    film = video(20, index_last=True)
    share = mega.share_folder("Films", {"film.mp4": film})
    assert client.put("/api/settings", json={"previews": {"ends_quota": True}}).status_code == 200
    mega.rate = 100_000  # bytes a second: some 4 s for all of it
    job = queue(client, share.link)
    folder = settings.previews_dir / job["id"] / "ends"
    [end] = eventually(lambda: folder.is_dir() and [path.read_bytes() for path in folder.iterdir()])
    start = (film.rindex(b"moov") - 4) // 32768 * 32768  # (that of the block it's in)
    assert end == film[start:]
    assert (share.node("film.mp4").handle, (start, len(film) - 1)) in parts(mega)
    client.post(f"/api/jobs/{job['id']}/cancel")
    assert wait_job(client, job["id"])["status"] == "cancelled"
    eventually(lambda: not any(folder.iterdir()))


def test_pictures_and_clips_before_its_files_are_downloaded(client, settings, mega, monkeypatch):
    """MEGA's own pictures of a folder's files (its preview, else its thumbnail; none of one it
    keeps none of), and clips of its videos, before they're downloaded: fetched and decrypted by
    dl-ui (megatools has no way to), the first pictures ahead of time, as any site's, but clips
    only as they're asked for (MEGA counts what it sends against its quota); a video's parts as
    FFmpeg seeks to them, a piece at a time."""
    monkeypatch.setattr(previews, "_PIECE", 16 * 1024)  # (a few pieces of the film:
    monkeypatch.setattr(previews, "_PIECES", 64 * 1024)  # 16, 32, then 64 KiB)
    monkeypatch.setattr(previews._Part, "add", lambda *_: None)  # (none kept: each asked for)
    film = video(20)
    share = mega.share_folder("Album", {"red.jpg": b"jpeg", "film.mp4": film, "plain.jpg": b"x"})
    red = share.node("red.jpg")
    mega.add_picture(red, 0, picture("blue", (120, 120)))
    mega.add_picture(red, 1, picture("red"))  # its preview: the bigger one, fetched
    mega.add_picture(share.node("film.mp4"), 0, picture("lime", (120, 120)))  # (one alone)
    job = queue(client, share.link, paused=True)
    wait_listed(client, job["id"])
    files = {item["name"]: item for item in items(client, job)}
    assert [bool(files[name]["thumb"]) for name in ("red.jpg", "film.mp4", "plain.jpg")] == [
        True,
        True,
        False,
    ]
    assert [bool(files[name]["preview"]) for name in files] == [n == "film.mp4" for n in files]
    eventually(lambda: all(i["pictured"] for i in items(client, job) if i["thumb"]))
    eventually(lambda: not client.get("/api/tasks").json())  # (done ahead of time)
    assert not parts(mega) and not [i for i in items(client, job) if i["clips"]]  # (no clips)
    base = f"/api/jobs/{job['id']}/items"

    def pixel(name: str) -> tuple[int, ...]:
        res = client.get(f"{base}/{files[name]['idx']}/thumb")
        assert res.status_code == 200 and res.headers["content-type"] == "image/webp", res.text
        with Image.open(io.BytesIO(res.content)) as image:
            return image.convert("RGB").getpixel((5, 5))

    assert pixel("red.jpg")[0] > 200 and pixel("film.mp4")[1] > 200  # red, and lime
    assert client.get(f"{base}/{files['plain.jpg']['idx']}/thumb").status_code == 404
    clips = [client.get(f"{base}/{files['film.mp4']['idx']}/preview/{n}") for n in range(5)]
    assert [res.headers["content-type"] for res in clips] == ["video/mp4"] * 5
    assert len({res.content for res in clips}) == 5  # from five places across it
    spans = [span for handle, span in parts(mega) if handle == share.node("film.mp4").handle]
    assert all(end - start < 64 * 1024 for start, end in spans), spans  # (pieces)
    assert {end - start + 1 for start, end in spans} >= {16 * 1024, 32 * 1024, 64 * 1024}
    assert any(start % (16 * 1024) for start, _ in spans), spans  # (where FFmpeg seeks)
    asked = [command.get("a") for command in api_commands(mega)]
    assert asked.count("ufa") == 2 and asked.count("g") == 1, asked  # (a source: kept a while)
    # What a picture says of itself, not looked at ahead of time (its quota): its window's asking,
    # its start, as its clips are (Settings' clips_quota)
    assert client.get(f"{base}/{files['red.jpg']['idx']}/about").status_code == 200
    assert (red.handle, (0, 3)) in parts(mega)
    assert not (settings.download_dir / "mega").exists() or not any(
        path.is_file() for path in (settings.download_dir / "mega").rglob("*")
    )


def test_a_collection(client, settings, mega, monkeypatch):
    """A collection (MEGA's shared album), which megatools can't read: dl-ui lists it (its name,
    and its files' keys, names, sizes and pictures, as MEGA's API has them), and megatools
    downloads those chosen, each named to it, into a folder of the collection's name; a file
    named as one before it, numbered. Its pictures and clips, as a folder's files' are."""
    monkeypatch.setattr(previews, "_PIECE", 16 * 1024)
    film = video(4)
    files = [("a.jpg", b"one"), ("film.mp4", film), ("a.jpg", b"two"), ("b.txt", b"three")]
    album = mega.share_collection("Trip", files)
    mega.add_picture(album.file("film.mp4"), 1, picture("lime"))
    job = queue(client, album.link, paused=True)
    assert job["tool"] == "megatools"  # (Auto)
    assert wait_listed(client, job["id"])["listing"]["state"] == "ready", log(client, job)
    assert client.get(f"/api/jobs/{job['id']}").json()["title"] == "Trip"
    listed = items(client, job)
    named = [(f["name"], f["size"], bool(f["thumb"])) for f in listed]
    assert named == [
        ("a.jpg", 3, False),
        ("film.mp4", len(film), True),
        ("a (1).jpg", 3, False),
        ("b.txt", 5, False),
    ]
    base = f"/api/jobs/{job['id']}/items"
    assert client.get(f"{base}/1/thumb").status_code == 200
    clip = client.get(f"{base}/1/preview/0")
    assert clip.headers["content-type"] == "video/mp4", clip.text
    choose(client, job, lambda f: f["name"] != "b.txt")
    client.post(f"/api/jobs/{job['id']}/resume")
    assert wait_job(client, job["id"])["status"] == "completed", log(client, job)
    folder = settings.download_dir / "mega" / f"Trip [{album.handle}]"
    assert {p.name: p.read_bytes() for p in folder.iterdir()} == {
        "a.jpg": b"one",
        "a (1).jpg": b"two",
        "film.mp4": film,
    }
    assert [f["done"] for f in items(client, job)] == [True, True, True, False]
    asked = [command.get("a") for command in api_commands(mega)]
    assert "f" not in asked and asked.count("aft") == 1, asked  # (listed by dl-ui, once)


def test_a_collection_queued_is_listed_first(client, settings, mega):
    """Queued at once (not paused), a collection's files are listed before its run, which
    names them to megatools: all of them."""
    sizes = {"x.bin": 1000, "y.bin": 2000}
    album = mega.share_collection("Album", [(n, os.urandom(s)) for n, s in sizes.items()])
    job = queue(client, album.link)
    assert wait_job(client, job["id"])["status"] == "completed", log(client, job)
    folder = settings.download_dir / "mega" / f"Album [{album.handle}]"
    assert {p.name: p.stat().st_size for p in folder.iterdir()} == sizes
    assert all(f["done"] for f in items(client, job))


def test_a_collection_thats_gone(client, mega):
    album = mega.share_collection("Gone", [("x.bin", b"x")])
    album.gone = ENOENT
    job = queue(client, album.link, paused=True)
    listing = wait_listed(client, job["id"])["listing"]
    assert listing["state"] == "error" and "not on MEGA" in listing["error"], listing


def test_mega_sees_one_program(client, mega, monkeypatch):
    """Each request of a job to MEGA is megatools', in all that MEGA's told: its listing and
    download, and dl-ui's own (the files' keys, pictures and a video's parts)."""
    monkeypatch.setattr(previews, "_PIECE", 16 * 1024)
    film = video(4)
    share = mega.share_folder("Album", {"red.jpg": b"jpeg", "film.mp4": film})
    mega.add_picture(share.node("red.jpg"), 1, picture("red"))
    job = queue(client, share.link, paused=True)
    wait_listed(client, job["id"])
    files = {item["name"]: item for item in items(client, job)}
    # red.jpg's MEGA picture is prefetched; film.mp4's video-frame fallback is deferred for quota
    eventually(lambda: next(i for i in items(client, job) if i["name"] == "red.jpg")["pictured"])
    res = client.get(f"/api/jobs/{job['id']}/items/{files['film.mp4']['idx']}/preview/0")
    assert res.headers["content-type"] == "video/mp4", res.text
    client.post(f"/api/jobs/{job['id']}/resume")
    assert wait_job(client, job["id"])["status"] == "completed", log(client, job)
    said: dict[str, set[tuple]] = {}  # by kind (cs, dl, fa): the ways it's asked
    for path, headers in mega.asked:
        way = tuple((k, v) for k, v in headers if k not in ("Host", "Content-Length"))
        said.setdefault(path.split("/")[1], set()).add(way)
    assert {kind: len(ways) for kind, ways in said.items()} == {"cs": 1, "dl": 1, "fa": 1}, said
    [api], [picture_of] = said["cs"], said["fa"]
    assert [pair for pair in picture_of if pair not in api] == [
        ("Content-Type", "application/octet-stream")
    ]
    queries = [query for path, query, _ in mega.requests if path == "/cs"]
    assert {" ".join(query) for query in queries} == {"id v lang domain n"}


def test_a_file_links_picture(client, mega):
    link, node = mega.share_file("photo.jpg", b"jpeg")
    mega.add_picture(node, 1, picture("red"))
    job = queue(client, link, paused=True)
    wait_listed(client, job["id"])
    [item] = items(client, job)
    res = client.get(f"/api/jobs/{job['id']}/items/{item['idx']}/thumb")
    assert res.status_code == 200 and res.headers["content-type"] == "image/webp", res.text


def test_direct_ignores_proxy_environment(client, mega, monkeypatch):
    for var in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "http_proxy", "all_proxy"):
        monkeypatch.setenv(var, "socks5h://127.0.0.1:9")
    share = mega.share_folder("Near", {"a.txt": b"near"})
    done = wait_job(client, queue(client, share.link)["id"])
    assert done["status"] == "completed", done


def test_a_config_it_doesnt_take_isnt_saved(client, settings):
    """It says so itself, and where."""
    file = settings.config_dir / "megatools" / "megarc"
    first = file.read_text()
    for text, why in (
        ("[Network]\nSpeedLimit = fast\n", "megatools: invalid SpeedLimit (line 2)"),
        ("[Network]\nParallelTransfers = 99\n", "ParallelTransfers must be 1 to 16 (line 2)"),
        ("[Network\n", " (line 1)"),
    ):
        answer = client.put("/api/tools/megatools/config", json={"text": text})
        assert answer.status_code == 422, answer.text
        assert answer.json()["detail"].endswith(why), answer.json()
    assert file.read_text() == first
    answer = client.put("/api/tools/megatools/config", json={"text": enabled(first)})
    assert answer.status_code == 200, answer.text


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
    own = settings.download_dir / "mega" / f"Own [{share.handle}]"
    assert (own / "a.txt").read_bytes() == b"own"
    monkeypatch.setenv("MEGATOOLS_API_URL", mega.api_url(FAKE_HOST))
    with Socks5Proxy("alice", "s3cret", ports={80: mega.port}) as proxy:
        res = client.post("/api/proxies", json={"name": "Auth", "url": proxy.url("socks5h")})
        share = mega.share_folder("Far", {"b.txt": b"far"})
        job = queue(client, share.link, proxy=res.json()["id"])
        assert wait_job(client, job["id"])["status"] == "completed", log(client, job)
        assert {host for _, host, _ in proxy.connections} == {FAKE_HOST}
