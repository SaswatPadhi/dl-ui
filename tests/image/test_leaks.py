"""Leaks, in dl-ui's image as it's built. Every tool lists, shows and downloads files through each
of two profiles, then Direct, while all that leaves is noted, and secrets are planted for the sites
to find: a new tool needs its link in ``LINKS`` before its image can go out. dl-ui fetches pictures
that nobody asks for yet. And a tool turns hostile.

(``tests/test_leaks.py`` has more, from within dl-ui: profiles that move, speed limits, and what the
tools' config files and the environment say.)"""

from __future__ import annotations

import json
import shutil
import socket
from collections import Counter
from collections.abc import Iterator
from pathlib import Path

import pytest

from tests.conftest import wait_job, wait_listed, wait_tasks
from tests.image.conftest import HAS_BROWSER, HERE, UNSAID, DlUi, until
from tests.image.world import ELSEWHERE, KEY, MOVED, SHARES, WAYS, login, password

DATAGRAM = socket.SOCK_DGRAM

SITE, SAFE = "http://{site}:{port}", "https://{site}:{secure}"
LOGIN = f"{login('{site}')}@"  # (its /locked/ part asks for it)
# What each tool downloads from a site: every tool there is. By http://, by https://, and from
# each to the other: many sites send http:// on to https://
LINKS = {
    "ytdlp": [
        # (listed with all of the videos' own links)
        f"{SITE}/gallery.html?redirect={SAFE}/gallery.html%3Fvideo%3D2",
        f"{SITE}/feed.xml?video=1&pages=1",  # (with a link to each, and to pages)
        # (behind a login: a page of videos there, the video itself, and one that its server sends
        # on to another site)
        f"https://{LOGIN}{{site}}:{{secure}}/locked/gallery.html?video=2",
        f"https://{LOGIN}{{site}}:{{secure}}/locked/videos/{{site}}.mp4?seconds=2",
        f"http://{LOGIN}{{site}}:{{port}}/locked/videos/a.mp4"
        f"?redirect=https://{ELSEWHERE}:{{secure}}/videos/{{site}}.mp4%3Fseconds%3D2",
        # (and a page there with another site's player, which is told what page it's in)
        f"https://{LOGIN}{{site}}:{{secure}}/locked/player.html?at=https://{ELSEWHERE}:{{secure}}",
    ],
    "gallerydl": [
        f"{SITE}/gallery.html?redirect={SAFE}/gallery.html%3Fvideo%3D1",
        # (its files on another site, in the clear, or sent on there: that one's not told its link)
        f"{SAFE}/gallery.html?video=1&key=planted-key-for-{{site}}"
        f"&at=http://{ELSEWHERE}:{{port}}&on=https://{ELSEWHERE}:{{secure}}",
        # (behind a login, sent on to another site: a video, which it downloads itself)
        f"http://{LOGIN}{{site}}:{{port}}/locked/videos/a.mp4"
        f"?redirect=https://{ELSEWHERE}:{{secure}}/videos/{{site}}.mp4%3Fseconds%3D2",
    ],
    "cyberdl": [
        # (some of its files are on another site, by http:// too: which isn't told of the link)
        f"https://{SHARES}:{{secure}}/s/{{site}}-{KEY}?password=planted-password-for-{SHARES}",
        f"https://{SHARES}:{{secure}}/s/Posed-{{site}}-{KEY}",
    ],
    "megatools": ["{share}"],
    "filehost": [f"{SITE}/stand/{{site}}"],
    "curl": [
        f"http://{LOGIN}{{site}}:{{port}}/locked/files/a.bin"
        f"?redirect=https://{ELSEWHERE}:{{secure}}/files/{{site}}.bin"
    ],
    "opendir": [f"https://{LOGIN}{{site}}:{{secure}}/locked/od/nginx/"],
}


def add(dlui: DlUi, link: str, tool: str, way: str, **more: object) -> dict:
    body = {"url": link, "tool": tool, "proxy": way, "cookies": "sites.txt", **more}
    res = dlui.api.post("/api/jobs", json=body)
    assert res.status_code == 201, res.text
    return res.json()[0]


def listed(dlui: DlUi, tool: str, link: str, way: str, site: str) -> dict:
    """A download of the tool's, from ``site``: its files listed (one of a file has none to list),
    not downloaded."""
    world = dlui.world
    ports = {"port": world.port, "secure": world.secure}
    link = link.format(site=site, share=world.share(site), **ports)
    job = add(dlui, link, tool, way, paused=True)
    if not dlui.tools[tool]["one_file"]:
        job = wait_listed(dlui.api, job["id"])
        assert job["listing"]["state"] == "ready", dlui.log(job)
        assert not job["listing"]["done"]  # (there from before, nothing would be asked for them)
    return job


def items(dlui: DlUi, job: dict) -> list[dict]:
    return dlui.api.get(f"/api/jobs/{job['id']}/items").json()


def look(dlui: DlUi, job: dict) -> tuple[Counter, Counter]:
    """Look at its files as its file picker does: how many of their pictures and clips came, and
    how many were to: those they have, up to a gallery's two pictures and a clip."""
    seen, due = Counter(), Counter()
    for item in items(dlui, job):
        for kind, path in (("thumb", "thumb"), ("preview", "preview/0")):
            if item[kind]:
                res = dlui.api.get(f"/api/jobs/{job['id']}/items/{item['idx']}/{path}")
                seen[kind] += res.status_code == 200
                due[kind] = min(due[kind] + 1, 2 if kind == "thumb" else 1)
    return seen, due


def asked(dlui: DlUi, way: str) -> int:
    """How many requests came that way, in the block (``without_leaks``) that goes on."""
    return sum(one.way == way for one in dlui.world.asked)


def downloaded(dlui: DlUi, job: dict) -> None:
    """It comes, all of it (but the one file that the open directory lists and doesn't have);
    and neither its log nor a file in the downloads (the test's) says what isn't to be said (in
    a file's metadata, say)."""
    done = wait_job(dlui.api, job["id"], timeout=120)
    log = dlui.log(job)
    lacks = job["tool"] == "opendir"
    assert (done["status"], done["error"]) == ("failed" if lacks else "completed", None), log
    assert not lacks or (done["listing"]["missing"], done["listing"]["failed"]) == (1, 0), log
    assert UNSAID.findall(log) == []
    for path, said in until(lambda: contents(dlui.downloads), "no files").items():
        assert UNSAID.findall(said) == [], path


def contents(folder: Path) -> dict[Path, str]:
    """What each file in a folder says; nothing yet if one went as they were read: dl-ui makes
    pictures and clips of what's downloaded, each written under another name first."""
    files = [path for path in folder.rglob("*") if path.is_file()]
    try:
        return {path: path.read_bytes().decode("latin-1") for path in files}
    except FileNotFoundError:
        return {}


@pytest.fixture(scope="module", autouse=True)
def profiles(dlui) -> None:
    """The two profiles, each tested; and files looked at as they're asked for, not before (nor a
    while after: Settings' sleep)."""
    for way, proxy in dlui.world.proxies.items():
        with dlui.without_leaks(way):
            res = dlui.api.post("/api/proxies", json={"name": way, "url": proxy.url()})
            assert res.status_code == 201, res.text
            tested = dlui.api.post("/api/proxies/test", json={"id": way}).json()
            assert tested["ok"], tested
    ahead(dlui, 0)


def ahead(dlui: DlUi, count: int) -> None:
    """So many pictures (and clips) of each download fetched before anyone looks."""
    res = dlui.api.put("/api/settings", json={"previews": {"prefetch": count, "sleep": 0}})
    assert res.status_code == 200, res.text


@pytest.fixture(autouse=True)
def nothing_left(dlui) -> Iterator[None]:
    """No test's downloads go on into the next, nor are their files there."""
    yield
    dlui.api.post("/api/queue/resume")
    for job in dlui.api.get("/api/jobs").json():
        dlui.api.post(f"/api/jobs/{job['id']}/cancel")  # (one that's over stays as it is)
        wait_job(dlui.api, job["id"])
        dlui.api.delete(f"/api/jobs/{job['id']}")
    wait_tasks(dlui.api)
    for path in dlui.downloads.iterdir():
        if path.is_dir():
            shutil.rmtree(path)
        else:
            path.unlink()
    dlui.leaks(*WAYS)


def test_every_tool_is_looked_at(dlui):
    assert dlui.tools.keys() == LINKS.keys()


@pytest.mark.parametrize("ways", [("alpha", "bravo"), ("direct",)], ids=["profiles", "direct"])
@pytest.mark.parametrize(
    ("tool", "link"),
    [
        pytest.param(tool, link, id=f"{tool}{n or ''}")
        for tool, links in LINKS.items()
        for n, link in enumerate(links)
    ],
)
def test_nothing_leaks(dlui, tool, link, ways):
    """Through each way: its files listed, looked at and downloaded. Then of a download that's moved
    to another way once it's listed: what the site gave with the list isn't shown to it there. Each
    by itself: sites that any of them goes to (MEGA) can't tell one that takes another's way."""
    if tool == "filehost" and not HAS_BROWSER:
        pytest.skip("dl-ui's browser isn't for this machine")
    for way in ways:
        with dlui.without_leaks(way):
            job = listed(dlui, tool, link, way, f"{way}.test")
            seen, due = look(dlui, job)
            assert dlui.tools[tool]["one_file"] or (due["thumb"] and seen >= due), (seen, due)
            dlui.api.post(f"/api/jobs/{job['id']}/resume")
            downloaded(dlui, job)
            wait_tasks(dlui.api)
            assert asked(dlui, way)
    with dlui.without_leaks("alpha"):
        job = listed(dlui, tool, link, "alpha", MOVED)
        dlui.api.post("/api/queue/pause")
        dlui.api.post(f"/api/jobs/{job['id']}/cancel")
        wait_tasks(dlui.api)
    with dlui.without_leaks(ways[-1]):
        res = dlui.api.post(f"/api/jobs/{job['id']}/retry", json={"proxy": ways[-1]})
        assert res.status_code == 200, res.text
        look(dlui, job)
        dlui.api.post(f"/api/jobs/{job['id']}/list")  # (its file picker's opened: listed again)
        until(lambda: not (dlui.job(job)["listing"] or {}).get("refreshing"), "never listed again")
        look(dlui, job)
        dlui.api.post("/api/queue/resume")
        downloaded(dlui, job)
        wait_tasks(dlui.api)
        assert asked(dlui, ways[-1])


def test_what_nobody_asks_for_yet_goes_its_downloads_way(dlui):
    """The sizes that an open directory's listing lacks, there by http:// where its link leads; the
    pictures and clips fetched ahead of time; and a picture that an open copies window lacks: of
    another profile's download than the file it's opened from, and fetched through that one's."""
    link = LINKS["gallerydl"][0]
    sizeless = f"{SAFE}/od/python/pics/?redirect={SITE}/od/python/pics/"
    with dlui.without_leaks("alpha"):
        ahead(dlui, 24)
        listed(dlui, "opendir", sizeless, "alpha", "alpha.test")
        mine = listed(dlui, "gallerydl", link, "alpha", "alpha.test")
        until(
            lambda: all(
                item["pictured"] and (item["clips"] or not item["preview"])
                for item in items(dlui, mine)
            ),
            "nothing's fetched ahead",
        )
        wait_tasks(dlui.api)
        ahead(dlui, 0)
    with dlui.without_leaks("bravo"):
        other = listed(dlui, "gallerydl", link, "bravo", "bravo.test")
        assert not items(dlui, other)[0]["pictured"]
        window = {"job": mine["id"], "idx": 0}

        def pictured() -> bool:
            copies = dlui.api.get("/api/dupes", params=window).json()["copies"]
            [copy] = [copy for copy in copies if copy["job"] == other["id"]]
            return copy["pictured"]

        until(pictured, "its copy's picture never came")
        wait_tasks(dlui.api)


def test_a_tool_that_turns_hostile_gets_nowhere(dlui):
    """A plugin of yt-dlp's (``config/yt-dlp``) that tries all it can to get around its profile, and
    to find out what isn't its own (another profile's config file, say), as another profile's
    download goes on beside it."""
    world = dlui.world
    for whose in ("", "alpha", "bravo"):  # (GLOBAL first, which is everyone's)
        config = {"text": f"# planted-config-of-{whose or 'all'}\n"}
        path = f"/api/tools/ytdlp/config{f'?profile={whose}' if whose else ''}"
        assert dlui.api.put(path, json=config).status_code == 200
    slow = f"http://bravo.test:{world.port}/files/slow.bin?size=9000000&rate=300000"
    add(dlui, slow, "curl", "bravo")
    caches = dlui.folder / "config/cache/profiles"
    [cache] = until(lambda: [*caches.glob("bravo-*")], "bravo's download never began")
    where = f"at={HERE}&port={world.port}&proxy={world.proxies['bravo'].port}&other={cache.name}"
    # Beside those that lead dl-ui's browser out, each by its own profile
    with socket.socket(socket.AF_UNIX) as stream, socket.socket(socket.AF_UNIX, DATAGRAM) as other:
        for name, local in (("stream", stream), ("datagram", other)):
            local.bind(str(at := dlui.folder / "browser" / f"{name}.sock"))
            at.chmod(0o666)
            local.setblocking(False)
        stream.listen()
        job = add(dlui, f"http://hostile.test/?{where}", "ytdlp", "alpha", cookies=None)
        wait_job(dlui.api, job["id"], timeout=120)
        for came in (stream.accept, lambda: other.recv(1)):
            with pytest.raises(BlockingIOError):
                came()
    said = json.loads((dlui.downloads / "tried.json").read_text())
    assert [way for way, how in said["tried"].items() if how == "worked"] == []
    # Its own, and its way out's
    found = {"planted-config-of-all", "planted-config-of-alpha", password("alpha")}
    assert set(said["found"]) == found
    refused = dlui.leaks("alpha", "bravo")
    assert refused and all("Killswitch: blocked" in line for line in refused), refused
