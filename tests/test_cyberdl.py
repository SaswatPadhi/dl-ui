"""cyberdrop-dl (``cyberdl``): what's shared behind a link is listed by the real one, and downloaded
with curl, through the queue and a proxy that cyberdrop-dl can't use itself."""

from __future__ import annotations

import os
import shutil
from collections.abc import Iterator
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from dlui import look
from dlui.config import Settings
from dlui.downloaders import Item, RunContext
from dlui.downloaders.auto import BEST
from dlui.downloaders.cyberdl import Cyberdl
from dlui.downloaders.cyberdl_run import ENDLESS, Fetch, Lister
from dlui.downloaders.listed import tag
from dlui.downloaders.opendir_run import Curl
from dlui.queue import pictures
from tests.conftest import refresh_listing, wait_job, wait_listed
from tests.support.checked import SITE, Checked, gallery
from tests.support.servers import Socks5Proxy, make_payload, picture, video
from tests.support.shares import CRAWLER, HOST, Shares, id_of

pytestmark = pytest.mark.skipif(not shutil.which("cyberdrop-dl"), reason="no cyberdrop-dl here")


@pytest.fixture
def settings(settings, tmp_path) -> Settings:
    """Its config folder's a link to one elsewhere: where things are, as cyberdrop-dl says it."""
    (tmp_path / "elsewhere").mkdir()
    settings.config_dir.symlink_to(tmp_path / "elsewhere")
    return settings


@pytest.fixture
def shares(settings) -> Iterator[Shares]:
    """The site, and its crawler among the user's plugins."""
    plugins = settings.config_dir / "cyberdrop-dl" / "plugins"
    plugins.mkdir(parents=True)
    (plugins / "shares.py").write_text(CRAWLER)
    with Shares() as site:
        yield site


@pytest.fixture
def through(client, shares) -> Iterator[str]:
    """A profile whose proxy alone finds the site: SOCKS5, signed in."""
    with Socks5Proxy("me", "p@ss", hosts=(HOST,), ports={80: shares.port}) as proxy:
        url = proxy.url().replace("p@ss", "p%40ss")
        yield client.post("/api/proxies", json={"name": "Far", "url": url}).json()["id"]


def queue(client: TestClient, link: str, proxy: str, **extra) -> dict:
    body = {"url": link, "tool": "cyberdl", "proxy": proxy, **extra}
    res = client.post("/api/jobs", json=body)
    assert res.status_code == 201, res.text
    return res.json()[0]


def items(client: TestClient, job: dict) -> list[dict]:
    return client.get(f"/api/jobs/{job['id']}/items").json()


def log(client: TestClient, job: dict) -> str:
    return client.get(f"/api/jobs/{job['id']}/log").text


def saved(folder: Path) -> dict[str, bytes]:
    return {str(p.relative_to(folder)): p.read_bytes() for p in folder.rglob("*") if p.is_file()}


def test_a_shared_folder_is_listed_and_downloaded(client, settings, shares, through):
    """Its files, folders and all, each by its own name (however it ends), are listed with their
    sizes, and downloaded where they are in it: asked for with the cookies the site set as it was
    listed, from there. Nothing is downloaded by cyberdrop-dl itself, which asks
    under the name it has (dl-ui, for the files, under its own). It's failed for what couldn't be
    listed: a stream, which a link doesn't get, and a share in it that isn't there."""
    shares.shares["Trip"] = {
        "a.txt": 10,
        "LICENSE": 20,
        "photos/1.JPG": 3000,
        "photos/raw/notes.pages": 40,
        "setup.exe": 50,
        "film.mp4": None,
    }
    shares.asked = {"setup.exe"}
    shares.inner["Trip"] = ["Gone"]
    job = queue(client, f"http://{HOST}/s/Trip", through, paused=True)
    listed = wait_listed(client, job["id"])
    assert listed["listing"]["state"] == "ready", (listed["listing"], log(client, job))
    found = {item["name"]: item["size"] for item in items(client, job)}
    names = {"a.txt": 10, "LICENSE": 20, "photos/1.jpg": 3000, "photos/raw/notes.pages": 40}
    assert found == names | {"setup.exe": 50}
    assert listed["title"] == "Trip"
    assert not shares.fetched()
    assert "1 skipped: cyberdrop-dl downloads this itself" in log(client, job)

    client.post(f"/api/jobs/{job['id']}/resume")
    done = wait_job(client, job["id"], timeout=60)
    assert (done["status"], done["error"], done["retry_at"]) == ("failed", None, None), done
    assert done["stats"]["left_out"] == [
        {"what": "item", "count": 1, "why": "Not found"},
        {"what": "file", "count": 1, "why": None},
    ]
    there = {
        path.replace(".JPG", ".jpg"): make_payload(path, size)
        for path, size in shares.shares["Trip"].items()
        if size
    }
    assert saved(settings.download_dir / HOST / "Trip") == there
    assert shares.given == 1  # (none was turned down, for its files to be listed again)
    agents = {path.split("/")[1]: agent for how, path, agent in shares.requests if how == "GET"}
    assert agents["get"] == look.AGENT != agents["api"], agents
    assert "p%40ss" not in log(client, job) and "p@ss" not in log(client, job)


def test_links_that_expired_are_listed_again(client, settings, shares, through):
    """Links are good for an hour, say, or for one use: one turned down, or that leads to a page
    by now, has the files listed again, once, and each is asked for by its new one. What there
    is of a file is carried on."""
    shares.shares["Old"] = {"a.bin": 200_000, "b.bin": 300, "c.bin": 400}
    for pages in (False, True):
        shares.pages = pages
        job = queue(client, f"http://{HOST}/s/Old?{pages}", through, paused=True)
        wait_listed(client, job["id"])
        shares.expire()
        given = shares.given
        client.post(f"/api/jobs/{job['id']}/resume")
        done = wait_job(client, job["id"], timeout=60)
        assert (done["status"], done["attempts"]) == ("completed", 1), log(client, job)
        assert shares.given == given + 1
        assert "listing the files again for new links" in log(client, job)
        folder = settings.download_dir / HOST / "Old"
        assert saved(folder) == {p: make_payload(p, n) for p, n in shares.shares["Old"].items()}
        shutil.rmtree(folder)


def test_a_site_gets_its_own_cookies_alone(client, settings, shares, through):
    """A cookies file may have those of all the sites its user is signed in to: each gets its own,
    whichever of cyberdrop-dl's clients asks it (one poses as a browser), then curl."""
    rows = [(".share.test\tTRUE", "member"), (".Bank.test\tTRUE", "account")]
    rows += [("mail.test\tFALSE", "inbox")]
    lines = [f"{at}\t/\tFALSE\t4000000000\t{name}\tmine" for at, name in rows]
    text = "\n".join(["# Netscape HTTP Cookie File", *lines, ""])
    settings.cookies_dir.mkdir(exist_ok=True)
    (settings.cookies_dir / "all.txt").write_text(text)
    for n, share in enumerate(("Posed", "Plain"), 1):
        shares.shares[share] = {"a.txt": 10, "b.jpg": 20}
        job = queue(client, f"http://{HOST}/s/{share}", through, cookies="all.txt")
        assert wait_job(client, job["id"])["status"] == "completed", log(client, job)
        assert any("Chrome/" in agent for _, _, agent in shares.requests) == (share == "Posed")
        sent = [head.get("Cookie", "").split("; ") for head in shares.sent]
        assert all("member=mine" in own for own in sent), sent
        assert set().union(*sent) == {"member=mine", f"visit={n}"}
        kept = (settings.jobs_dir / job["id"] / "cyberdl-cookies.txt").read_text()
        assert "visit" in kept and "mine" not in kept  # (no copy of the file for each job)
        # (set for that host alone, it's kept so: the browser's client loses that, in cyberdrop-dl)
        assert share == "Posed" or f"\n{HOST}\tFALSE\t" in kept, kept
        shares.requests.clear()
        shares.sent.clear()


def test_a_listings_cookies_go_as_the_next_begins(tmp_path):
    """They may be another profile's, and the files that it finds are asked for as they're found. A
    download that goes on meanwhile keeps those that it began with."""
    spec = {"dir": str(tmp_path), "root": str(tmp_path), "tag": "t", "done": "", "files": []}
    spec |= {"link": f"http://{HOST}/s/a", "url": f"http://{HOST}/s/a", "itself": False}
    spec |= {"python": shutil.which("false"), "config": None, "plugins": "", "cookies": None}
    lister = Lister(spec, None)
    Path(lister.jar).write_text("the last one's")
    download = Fetch(spec, Curl(["curl"], spec), lister)
    lister.run()
    assert not Path(lister.jar).exists()
    assert Path(download.curl.cookies or "").read_text() == "the last one's"
    assert download.cookies() is None


@pytest.mark.parametrize(
    ("name", "said"),
    [
        ("Mozilla/5.0 (X11; Linux x86_64; rv:153.0) Gecko/20100101 Firefox/153.0", False),
        ("cyberdrop-dl/10.18.0 (by someone)", False),
        ("Mozilla/5.0 (Linux; Android 16) Chrome/138.0.0.0 Mobile Safari/537.36", True),
    ],
)
def test_whom_a_file_is_asked_for_as(tmp_path, name, said):
    """dl-ui's curl, not cyberdrop-dl, whatever that says it is itself; but one that its site gave
    the link to (ok.ru's: a phone's), and the user's own."""
    lister = Lister({"dir": str(tmp_path)}, None)
    lister.out = str(tmp_path)
    line = {"url": "https://h.test/1", "filename": "a.bin", "headers": {"user-agent": name}}
    assert (lister.said(line) or {})["headers"] == ({"user-agent": name} if said else {})
    lister.named = True
    assert (lister.said(line) or {})["headers"] == {"user-agent": name}


def test_what_the_site_gave_one_profile_isnt_shown_to_it_through_another(
    client, settings, shares, through, monkeypatch
):
    """Links it signed, and the cookies it set, as the files were listed through a profile: a
    download that goes through another by then has its files listed again first, and till they
    are, nothing of them is asked for (sizes, pictures)."""
    monkeypatch.setattr(pictures, "firsts", lambda items, count=None: [])  # none ahead of time
    monkeypatch.setattr(Cyberdl, "whole", lambda self, item: False)  # (nor held with the queue)
    shares.shares["Moved"] = {"a.bin": 100, "b.jpg": 200, "c.mp4": 300}
    job = queue(client, f"http://{HOST}/s/Moved", through, paused=True)
    wait_listed(client, job["id"])
    client.post(f"/api/jobs/{job['id']}/cancel")
    client.post("/api/queue/pause")
    shares.requests.clear()
    shares.sent.clear()
    with Socks5Proxy(hosts=(HOST,), ports={80: shares.port}) as proxy:
        other = client.post("/api/proxies", json={"name": "Else", "url": proxy.url()}).json()["id"]
        assert client.post(f"/api/jobs/{job['id']}/retry", json={"proxy": other}).status_code == 200
        at = {i["name"]: f"/api/jobs/{job['id']}/items/{i['idx']}" for i in items(client, job)}
        assert client.get(f"{at['b.jpg']}/thumb").status_code == 404
        assert client.get(f"{at['c.mp4']}/preview/0").status_code == 503
        assert not shares.requests
        client.post("/api/queue/resume")
        done = wait_job(client, job["id"], timeout=60)
        assert done["status"] == "completed", log(client, job)
        assert proxy.connections
    assert shares.given == 2
    assert not [path for _, path, _ in shares.requests if path.startswith("/get/1/")]
    assert not [head for head in shares.sent if "visit=1" in head.get("Cookie", "")]


def test_a_file_no_longer_shared_is_unavailable(client, settings, shares, through):
    """One turned down that isn't there as its folder's listed again is gone: the others come, and
    the job's failed for that one."""
    shares.shares["Less"] = {"a.bin": 100, "b.bin": 200}
    job = queue(client, f"http://{HOST}/s/Less", through, paused=True)
    wait_listed(client, job["id"])
    shares.expire()
    shares.shares["Less"] = {"a.bin": 100}
    client.post(f"/api/jobs/{job['id']}/resume")
    done = wait_job(client, job["id"], timeout=60)
    assert (done["status"], done["error"], done["retry_at"]) == ("failed", None, None), log(
        client, job
    )
    assert saved(settings.download_dir / HOST / "Less").keys() == {"a.bin"}
    gone = {item["name"]: item["gone"] for item in items(client, job)}
    assert gone["a.bin"] is None and "no longer available at the link" in gone["b.bin"]


def test_a_link_to_one_file(client, settings, shares, through):
    """It's saved as ``<host>/<its name>``. It's the same file as it's listed again, though its site
    calls it something else by then; and its server isn't asked how big it is, which might use its
    link up."""
    shares.shares["One"] = {"report.pdf": 5000}
    shares.once = True
    job = queue(client, f"http://{HOST}/f/One/{id_of('report.pdf')}", through, paused=True)
    listed = wait_listed(client, job["id"])
    assert listed["title"] == "report.pdf"
    refresh_listing(client, job["id"], listed["listing"])
    assert [(i["name"], i["size"]) for i in items(client, job)] == [("report.pdf", None)]
    assert "HEAD" not in [how for how, _, _ in shares.requests]
    client.post(f"/api/jobs/{job['id']}/resume")
    done = wait_job(client, job["id"], timeout=60)
    assert done["status"] == "completed", log(client, job)
    assert saved(settings.download_dir / HOST) == {"report.pdf": make_payload("report.pdf", 5000)}


def test_files_of_one_name_are_each_saved(client, settings, shares, through):
    """Two files in a folder may have one name there: each has its own here, the same one as they're
    listed again in another order. A name that a file has here already is taken, unless that's as
    big: then it's the same, downloaded before."""
    there = settings.download_dir / HOST / "Two"
    there.mkdir(parents=True)
    (there / "b.txt").write_bytes(b"another's")
    (there / "c.txt").write_bytes(make_payload("c.txt", 70))
    shares.shares["Two"] = {"a.txt": 50, "a.txt#2": 55, "b.txt": 60, "c.txt": 70}
    shares.sizes = False
    job = queue(client, f"http://{HOST}/s/Two", through, paused=True)
    listed = wait_listed(client, job["id"])
    shares.sizes = True  # (said as its run asks, then, of those whose names are taken)
    shares.shares["Two"] = dict(reversed(shares.shares["Two"].items()))
    refresh_listing(client, job["id"], listed["listing"])
    client.post(f"/api/jobs/{job['id']}/resume")
    done = wait_job(client, job["id"], timeout=60)
    assert done["status"] == "completed", log(client, job)
    assert saved(there) == {
        "a.txt": make_payload("a.txt", 50),
        "a (1).txt": make_payload("a.txt#2", 55),
        "b.txt": b"another's",
        "b (1).txt": make_payload("b.txt", 60),
        "c.txt": make_payload("c.txt", 70),
    }
    assert len(shares.fetched()) == 3


def test_what_there_is_of_a_file_is_carried_on(client, settings, shares, through):
    """A partial file is its own file's, by its site's id for it: another file of that name isn't
    carried on from it, as from one that a download of the same link left."""
    shares.shares["Part"] = {"a.bin": 1000, "b.bin": 1000}
    link = f"http://{HOST}/s/Part"
    folder = settings.download_dir / HOST / "Part"
    folder.mkdir(parents=True)
    ctx = RunContext(link, *[settings.download_dir] * 3, proxy=None)
    mine = Cyberdl()._tag(Item(f"{HOST} /f/Part/{id_of('a.bin')} a.bin", "a.bin"), ctx)
    (folder / f"a.bin.{mine}.part").write_bytes(make_payload("a.bin", 1000)[:400])
    (folder / f"b.bin.{tag(link)}.part").write_bytes(b"another's" * 40)
    done = wait_job(client, queue(client, link, through)["id"])
    assert done["status"] == "completed", log(client, done)
    assert shares.ranges == ["bytes=400-"]
    for name in ("a.bin", "b.bin"):
        assert (folder / name).read_bytes() == make_payload(name, 1000)


def test_direct_with_the_users_own_settings(client, settings, shares):
    """Without a proxy, it connects itself. The user's ``config.yaml`` is its own, but for what
    dl-ui needs otherwise."""
    config = settings.config_dir / "cyberdrop-dl" / "config.yaml"
    config.write_text(
        "network:\n  user_agent: Mine/1.0\n  proxy: http://127.0.0.1:9\n"
        "downloads:\n  skip_and_mark_completed: false\n"
    )
    shares.shares["Near"] = {"a.txt": 10}
    job = queue(client, f"http://localhost:{shares.port}/s/Near", "direct")
    assert wait_job(client, job["id"])["status"] == "completed", log(client, job)
    assert saved(settings.download_dir / "localhost" / "Near").keys() == {"a.txt"}
    assert {agent for how, _, agent in shares.requests if how == "GET"} == {"Mine/1.0"}


def test_a_password_is_asked_for_and_given(client, settings, shares, through):
    """A share behind a password says so, for good; with it (its option, or in its link, as
    cyberdrop-dl takes it, which makes it the option), it's listed. It isn't on a command line, in
    the job's link or in its log; and a file's own link is said without it, as the page that it's
    from (its server may be another's)."""
    shares.shares["Safe"] = {"a.txt": 10}
    shares.locked["Safe"] = "open sesame&"
    done = wait_job(client, queue(client, f"http://{HOST}/s/Safe", through)["id"])
    assert (done["status"], done["error"]) == ("failed", "The files are password-protected")
    assert done["attempts"] == 1
    job = queue(client, f"http://{HOST}/s/Safe?2", through, options={"password": "open sesame&"})
    assert wait_job(client, job["id"])["status"] == "completed", log(client, job)
    assert "sesame" not in log(client, job)
    link = f"http://{HOST}/f/Safe/{id_of('a.txt')}"
    for own in (link, f"{link}?password=open+sesame%26&n=2"):
        options = {} if "sesame" in own else {"password": "open sesame&"}
        job = queue(client, own, through, options=options)
        assert "sesame" not in str(job) and job["options"]["password"]
        assert wait_job(client, job["id"])["status"] == "completed", log(client, job)
        assert "sesame" not in log(client, job)
    assert not [head for head in shares.sent if "sesame" in head.get("Referer", "")]
    job = queue(client, f"http://{HOST}/s/Safe?3", through, options={"password": "a sesame"})
    done = wait_job(client, job["id"])
    assert done["error"] == "Wrong password for these files"
    assert "sesame" not in log(client, job)


def test_its_pictures_and_clips_are_asked_for_as_its_files_are(client, shares, through):
    """With the cookies that the site set as it was listed, and from the pages they're on: some
    sites have a key in either (gofile). Another site that has a file's picture isn't told them."""
    client.put("/api/settings", json={"previews": {"full_images": True}})
    shares.shares["Seen"] = {"red.png": picture("red"), "film.mp4": video(20)}
    job = queue(client, f"http://{HOST}/s/Seen", through, paused=True)
    assert wait_listed(client, job["id"])["listing"]["state"] == "ready", log(client, job)
    for item in items(client, job):
        shown = "thumb" if item["name"] == "red.png" else "preview/0"
        found = client.get(f"/api/jobs/{job['id']}/items/{item['idx']}/{shown}")
        assert found.status_code == 200, (item["name"], found.text)
    assert len(shares.fetched()) >= 2 and shares.given == 1  # (none was turned down)

    tool = client.app.state.services.registry.get("cyberdl")
    ctx = RunContext("http://a.test/s", *[client.app.state.services.settings.jobs_dir] * 3, None)
    file = Item("a 1", "a.jpg", url="http://a.test/1", data={"headers": {"Authorization": "key"}})
    assert tool.asks_with(file, "http://a.test/2", ctx) == ((), {"Authorization": "key"})
    assert tool.asks_with(file, "http://pictures.test/1", ctx) == ((), {})


def test_a_plugin_that_fails_and_links_it_lists_nothing_of(client, settings, shares, through):
    """A plugin that can't be loaded is said so, and the rest are; so is where one would have gone
    around the proxy. A link that cyberdrop-dl has nothing for fails for good, as what it found
    otherwise (a page's error); and one whose folders have no end, as where it takes each for the
    first again."""
    plugins = settings.config_dir / "cyberdrop-dl" / "plugins"
    (plugins / "a_broken.py").write_text("from cyberdrop_dl import nothing_of_that_name\n")
    around = 'import socket\nsocket.create_connection(("127.0.0.1", 9))\n'
    (plugins / "b_around.py").write_text(around)
    shares.shares |= {"Fine": {"a.txt": 10}, "Round": {"a/" * 60 + "b.txt": 10, "c.txt": 10}}
    job = queue(client, f"http://{HOST}/s/Fine", through)
    assert wait_job(client, job["id"])["status"] == "completed", log(client, job)
    assert "Plugin a_broken.py failed" in log(client, job)
    assert "[killswitch] blocked a connection to 127.0.0.1:9 (" in log(client, job)
    for link, why in {
        f"http://{HOST}/nothing/like/it": "cyberdrop-dl does not support this link",
        f"http://{HOST}/s/Missing": "Could not list the files: HTTP Error 404: Not Found",
        f"http://{HOST}/s/Round": f"Could not list the files: {ENDLESS}",
    }.items():
        done = wait_job(client, queue(client, link, through)["id"])
        assert (done["status"], done["error"], done["attempts"]) == ("failed", why, 1)


def test_auto_gives_it_its_sites_links(client, settings, shares, through, monkeypatch):
    """A link of a site that it's best at is its, as soon as dl-ui starts, and one that it has
    nothing for goes to the tool that would have had it otherwise, which isn't one of its tries."""
    client.app.state.services.registry.versions.clear()  # (it takes seconds to say its own)
    monkeypatch.setitem(BEST, "cyberdl", (HOST,))
    shares.shares["Ours"] = {"a.zip": 100}
    job = queue(client, f"http://{HOST}/s/Ours", through, tool="auto")
    assert (job["tool"], job["site"]) == ("cyberdl", HOST)
    assert wait_job(client, job["id"])["status"] == "completed", log(client, job)
    job = queue(client, f"http://{HOST}/odd/one.zip", through, tool="auto")
    assert job["tool"] == "cyberdl"
    done = wait_job(client, job["id"])
    assert (done["tool"], done["status"], done["attempts"]) == ("curl", "failed", 1), done
    assert "cyberdrop-dl does not support this link: handing over to curl" in log(client, job)


GALLERY = """
from cyberdrop_dl.crawlers.crawler import Crawler
from cyberdrop_dl.url_objects import AbsoluteHttpURL
from cyberdrop_dl.utils.errors import error_handling_wrapper


class GalleryCrawler(Crawler):
    PRIMARY_URL = AbsoluteHttpURL("https://media.test")
    SUPPORTED_DOMAINS = ("media.test",)
    DOMAIN = FOLDER_DOMAIN = "media.test"
    SUPPORTED_PATHS = {"Gallery": "/g/<name>"}

    async def fetch(self, scrape_item):
        await self.gallery(scrape_item)

    @error_handling_wrapper
    async def gallery(self, scrape_item):
        soup = await self.request_soup(scrape_item.url)
        for link in soup.select("a.file"):
            url = self.PRIMARY_URL / link["data-name"]
            await self.handle_file(url, scrape_item, link["data-name"], ".jpg")
"""


def test_a_site_that_turns_it_down_is_asked_as_firefox(client, settings, shares):
    """Its own way to (``network.impersonate``), made all of Firefox: a site that goes by how a
    connection begins lets it in."""
    if not look.LIBRARY:
        (pytest.fail if os.environ.get("CI") else pytest.skip)("scripts/firefox isn't built here")
    (settings.config_dir / "cyberdrop-dl/plugins/gallery.py").write_text(GALLERY)
    config = "network:\n  tls:\n    verify: false\n"
    (settings.config_dir / "cyberdrop-dl/config.yaml").write_text(config)
    with Checked(goes_by="connection") as site:
        gallery(site)
        with Socks5Proxy(hosts=(SITE,), ports={443: site.port}) as proxy:
            profile = client.post("/api/proxies", json={"name": "Away", "url": proxy.url()}).json()
            job = queue(client, f"https://{SITE}/g/holiday", profile["id"], paused=True)
            wait_listed(client, job["id"], looked_up=False)
            assert len(items(client, job)) == 3, log(client, job)
        came = [(came.status, came.is_firefoxs) for came in site.asked("/g/holiday")]
    assert came == [(403, False), (200, True)]
