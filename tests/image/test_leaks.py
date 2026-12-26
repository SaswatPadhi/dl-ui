"""Leaks, in dl-ui's image as it's built. Every tool lists, shows and downloads files through each
of two profiles, then Direct, while all that leaves is noted, and secrets are planted for the sites
to find: a new tool needs its link in ``LINKS`` before its image can go out. And a tool turns
hostile.

(``tests/test_leaks.py`` has more, from within dl-ui: profiles that move, speed limits, and what the
tools' config files and the environment say.)"""

from __future__ import annotations

import json
import shutil
from collections import Counter
from collections.abc import Iterator

import pytest

from tests.conftest import wait_job, wait_listed, wait_tasks
from tests.image.conftest import HAS_BROWSER, HERE, UNSAID, DlUi, until
from tests.image.world import ELSEWHERE, MOVED, SHARES, WAYS, password

SITE = "http://{site}:{port}"
SECRETLY = "http://me:planted-password-for-{site}@{site}:{port}"
# What each tool downloads from a site: every tool there is
LINKS = {
    "ytdlp": [
        f"{SITE}/gallery.html?video=2",  # (listed with all of the videos' own links)
        f"{SITE}/feed.xml?video=1&pages=1",  # (with a link to each, and to pages)
    ],
    "gallerydl": [
        f"{SITE}/gallery.html?video=1",
        # (its files on another site, which isn't to be told its link)
        f"{SITE}/gallery.html?video=1&key=planted-key-for-{{site}}&at=http://{ELSEWHERE}:{{port}}",
    ],
    "cyberdl": [
        f"http://{SHARES}:{{port}}/s/{{site}}?password=planted-password-for-{SHARES}",
        f"http://{SHARES}:{{port}}/s/Posed-{{site}}",
    ],
    "megatools": ["{share}"],
    "filehost": [f"{SITE}/stand/{{site}}"],
    "curl": [f"{SECRETLY}/files/a.bin?redirect=http://{ELSEWHERE}:{{port}}/files/{{site}}.bin"],
    "opendir": [f"{SECRETLY}/od/nginx/"],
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
    link = link.format(site=site, port=world.port, share=world.share(site))
    job = add(dlui, link, tool, way, paused=True)
    if not dlui.tools[tool]["one_file"]:
        job = wait_listed(dlui.api, job["id"])
        assert job["listing"]["state"] == "ready", dlui.log(job)
        assert not job["listing"]["done"]  # (there from before, nothing would be asked for them)
    return job


def look(dlui: DlUi, job: dict) -> Counter:
    """Look at its files as its file picker does: how many pictures and clips there were."""
    seen = Counter()
    for item in dlui.api.get(f"/api/jobs/{job['id']}/items").json():
        for kind, path in (("thumb", "thumb"), ("preview", "preview/0")):
            if item[kind]:
                res = dlui.api.get(f"/api/jobs/{job['id']}/items/{item['idx']}/{path}")
                seen[kind] += res.status_code == 200
    return seen


def downloaded(dlui: DlUi, job: dict) -> None:
    done = wait_job(dlui.api, job["id"], timeout=120)
    log = dlui.log(job)
    assert done["status"] == "completed", log
    assert UNSAID.findall(log) == []


@pytest.fixture(scope="module", autouse=True)
def profiles(dlui) -> None:
    """The two profiles, each tested; and files looked at as they're asked for, not before."""
    with dlui.without_leaks("alpha", "bravo"):
        for way, proxy in dlui.world.proxies.items():
            res = dlui.api.post("/api/proxies", json={"name": way, "url": proxy.url()})
            assert res.status_code == 201, res.text
            tested = dlui.api.post("/api/proxies/test", json={"id": way}).json()
            assert tested["ok"], tested
    dlui.api.put("/api/settings", json={"previews": {"prefetch": 0}})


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
    for folder in dlui.downloads.glob("*/"):
        shutil.rmtree(folder)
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
    to another way once it's listed: what the site gave with the list isn't shown to it there."""
    if tool == "filehost" and not HAS_BROWSER:
        pytest.skip("dl-ui's browser isn't for this machine")

    def asked(way: str) -> int:
        return sum(one.way == way for one in dlui.world.asked)

    with dlui.without_leaks("alpha", *ways):
        for way in ways:
            job = listed(dlui, tool, link, way, f"{way}.test")
            seen = look(dlui, job)
            assert dlui.tools[tool]["one_file"] or (seen["thumb"] >= 2 and seen["preview"]), seen
            dlui.api.post(f"/api/jobs/{job['id']}/resume")
            downloaded(dlui, job)
        before = asked(ways[-1])
        job = listed(dlui, tool, link, "alpha", MOVED)
        dlui.api.post("/api/queue/pause")
        dlui.api.post(f"/api/jobs/{job['id']}/cancel")
        res = dlui.api.post(f"/api/jobs/{job['id']}/retry", json={"proxy": ways[-1]})
        assert res.status_code == 200, res.text
        look(dlui, job)
        dlui.api.post(f"/api/jobs/{job['id']}/list")  # (its file picker's opened: listed again)
        until(lambda: not (dlui.job(job)["listing"] or {}).get("refreshing"), "never listed again")
        look(dlui, job)
        dlui.api.post("/api/queue/resume")
        downloaded(dlui, job)
        wait_tasks(dlui.api)
        assert all(map(asked, ways)) and asked(ways[-1]) > before


def test_a_tool_that_turns_hostile_gets_nowhere(dlui):
    """A plugin of yt-dlp's (``config/yt-dlp``) that tries all it can to get around its profile, and
    to find out what isn't its own, as another profile's download goes on beside it."""
    world = dlui.world
    slow = f"http://bravo.test:{world.port}/files/slow.bin?size=9000000&rate=300000"
    other = add(dlui, slow, "curl", "bravo")
    wait_job(dlui.api, other["id"], until=("running",))
    [cache] = (dlui.folder / "config/cache/profiles").glob("bravo-*")
    where = f"at={HERE}&port={world.port}&proxy={world.proxies['bravo'].port}&other={cache.name}"
    job = add(dlui, f"http://hostile.test/?{where}", "ytdlp", "alpha", cookies=None)
    wait_job(dlui.api, job["id"], timeout=120)
    said = json.loads((dlui.downloads / "tried.json").read_text())
    assert [way for way, how in said["tried"].items() if how == "worked"] == []
    assert said["found"] == [password("alpha")]  # (its own way out's)
    refused = dlui.leaks("alpha", "bravo")
    assert refused and all("killswitch: refused" in line for line in refused), refused
