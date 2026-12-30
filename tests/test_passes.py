"""Sites that take a tool for a bot (queue/passes.py): it asks again as Firefox, then with what
dl-ui's browser was let in with, and goes on so. The site is as strict as can be
(tests/support/checked.py), the tools are the real ones, and the browser's container is a stand-in
(tests/support/browser.py)."""

from __future__ import annotations

import contextlib
import json
import os
import platform
import threading
import time
from collections.abc import Callable, Iterator
from typing import Any

import pytest

from dlui import look
from dlui.filehosts import browser as the_browser
from dlui.queue import passes, solving
from dlui.reasons import short
from tests.conftest import wait_job, wait_until
from tests.support.browser import StandIn, Visit
from tests.support.checked import FILES, SITE, Checked, gallery, page
from tests.support.servers import Socks5Proxy, make_payload

LINK = f"https://{SITE}/g/holiday"
# The site's galleries, for gallery-dl: a page, then an API asked for each picture's link (another
# server's, if the page says so). Where that turns it down (and says why), it tries another address
# of the site's, which has none
EXTRACTOR = """
from gallery_dl import text
from gallery_dl.extractor.common import Extractor, Message


class AtticGalleryExtractor(Extractor):
    category, subcategory = "attic", "gallery"
    directory_fmt = ("{category}", "{gallery}")
    pattern = r"https://media\\.test/g/(\\w+)"
    example = "https://media.test/g/ID"

    def items(self):
        page = self.request(f"https://media.test/g/{self.groups[0]}").text
        if "unreadable" in page:
            raise self.exc.AbortExtraction("Unable to extract the gallery's data")
        self.api = text.extr(page, 'data-api="', '"') or "https://media.test/api/link"
        yield Message.Directory, "", {"gallery": text.extr(page, "<title>", "</title>")}
        for name in text.extract_iter(page, 'data-name="', '"'):
            try:
                url = self.link(name)
            except self.exc.HttpError as exc:
                self.log.error("%s: %s", exc.__class__.__name__, exc)
                continue
            yield Message.Url, url, text.nameext_from_url(name)

    def link(self, name):
        asks = {"method": "POST", "json": {"name": name}}
        asks["headers"] = {"Referer": "https://media.test/"}
        try:
            return self.request_json(self.api, **asks)["url"]
        except self.exc.HttpError as exc:
            if exc.status not in (403, 429, 503) or not exc.response.text:
                raise
            return self.request_json("https://media.test/api/other", **asks)["url"]
"""


@pytest.fixture(autouse=True)
def built() -> None:
    """What the image has (``scripts/firefox``): CI too, where a test without it fails."""
    if not look.CURL or not look.LIBRARY:
        (pytest.fail if os.environ.get("CI") else pytest.skip)("scripts/firefox isn't built here")


@pytest.fixture
def settings(settings, file_server, monkeypatch):
    # (the browser's image is for Intel and AMD alone: its stand-in, for this machine)
    monkeypatch.setattr(the_browser, "_MACHINES", (platform.machine(),))
    settings.browser_dir.mkdir()
    settings.proxy_test_url = file_server.url("/ip")
    (plugins := settings.config_dir / "gallery-dl/plugins").mkdir(parents=True)
    (plugins / "attic.py").write_text(EXTRACTOR)
    config = {"extractor": {"verify": False, "retries": 0}, "downloader": {"verify": False}}
    (plugins.parent / "config.json").write_text(json.dumps(config))
    (settings.config_dir / "yt-dlp").mkdir()
    (settings.config_dir / "yt-dlp/config").write_text("--no-check-certificates --retries 0\n")
    return settings


@pytest.fixture
def site() -> Iterator[Checked]:
    with Checked() as started:
        gallery(started)
        yield started


@pytest.fixture
def add(client, site) -> Iterator[Callable[..., dict]]:
    """Queue a link, through a proxy that knows the site."""
    with Socks5Proxy(hosts=(SITE, FILES), ports={443: site.port}) as proxy:
        away = client.post("/api/proxies", json={"name": "Away", "url": proxy.url()}).json()["id"]

        def one(link: str = LINK, tool: str = "gallerydl", **more: Any) -> dict:
            body = {"url": link, "tool": tool, "proxy": away, **more}
            res = client.post("/api/jobs", json=body)
            assert res.status_code == 201, res.text
            return res.json()[0]

        yield one


def lets_in(site: Checked, visit: Visit) -> None:
    """The site lets the browser in: as whoever asks as it does, from the same address."""
    who = next(came.who() for came in reversed(site.came) if came.is_firefoxs)
    token = f"visit-{len(visit.container.seen)}"
    site.let_in[token] = who, time.time()
    cookie = {"name": "cf_clearance", "value": token, "domain": visit.order["link"].split("/")[2]}
    flags = {"alone": False, "secure": True, "http": True, "until": time.time() + 365 * 86400}
    visit.ends("in", cookies=[{**cookie, "path": "/", **flags}, {"name": "a", "value": "b\tc"}])


def by_itself(site: Checked) -> Callable[[Visit], None]:
    return lambda visit: lets_in(site, visit)


def container(settings, script: Callable[[Visit], None]) -> StandIn:
    """The browser's, as its image is now."""
    curl = {"impersonate": look.TARGET, "curves": look.CURVES}
    return StandIn(settings.browser_dir, script, visit=True, curl=curl)


def until(client, job: dict, check: Callable[[dict], Any], timeout: float = 60) -> dict:
    """The job, once ``check`` holds of it."""
    now: dict = {}

    def so() -> bool:
        now.update(client.get(f"/api/jobs/{job['id']}").json())
        return bool(check(now))

    wait_until(so, timeout)
    return now


def listed(job: dict) -> bool:
    return (job["listing"] or {}).get("state") == "ready"


def log(client, job: dict) -> str:
    return client.get(f"/api/jobs/{job['id']}/log").text


def came(site: Checked, path: str) -> list[tuple[int, bool]]:
    """How a page was answered each time, and whether it was Firefox who asked, one after another
    (a title's and a list's requests, asked at once, as one)."""
    said = [(came.status, came.is_firefoxs) for came in site.asked(path)]
    return [one for n, one in enumerate(said) if not n or one != said[n - 1]]


def saved(settings) -> dict[str, bytes]:
    there = settings.download_dir.rglob("*.jpg")
    return {path.name: path.read_bytes() for path in there if ".dl-ui" not in path.parts}


PICTURES = {
    name: make_payload(name, 40_000) for name in ("photo-1.jpg", "photo-2.jpg", "photo-3.jpg")
}


def test_turned_down_a_tool_asks_as_firefox(client, settings, site, add):
    """With no browser there. A site that goes by how a connection begins lets it in; its next job
    there asks so from the start, another tool as itself first: it's not told that both are one."""
    site.goes_by = "connection"
    done = wait_job(client, add()["id"], timeout=60)
    assert done["status"] == "completed", log(client, done)
    assert saved(settings) == PICTURES
    assert came(site, "/g/holiday") == [(403, False), (200, True)]
    assert {came.agent for came in site.came if came.is_firefoxs} == {look.AGENT}
    site.came.clear()
    assert wait_job(client, add(f"{LINK}?again")["id"], timeout=60)["status"] == "completed"
    assert came(site, "/g/holiday") == [(200, True)]
    site.came.clear()
    site.routes["/v/clip"] = lambda came: page('<video src="/clip.mp4"></video>', "Clip")
    wait_job(client, add(f"https://{SITE}/v/clip", tool="ytdlp")["id"], timeout=60)
    assert came(site, "/v/clip")[:2] == [(403, False), (200, True)]


def test_a_cookie_that_a_site_sets_is_sent_once(client, settings, site, add):
    """By gallery-dl, whose own cookies it is that go (curl_cffi would keep them too)."""
    site.goes_by, its = "connection", site.routes["/g/holiday"]

    def sets(came):
        status, headers, body = its(came)
        return status, {**headers, "set-cookie": "seen=1; Path=/"}, body

    site.routes["/g/holiday"] = sets
    done = wait_job(client, add()["id"], timeout=60)
    assert done["status"] == "completed", log(client, done)
    assert {came.headers.get("cookie") for came in site.asked("/api/link")} == {"seen=1"}


def test_turned_down_so_too_it_has_what_the_browser_was_let_in_with(client, settings, site, add):
    """The browser goes to the gallery's own page, whichever address of its site's checks who comes
    (here one asked for its files). Each time, the first of those is enough: the tool's stopped, not
    left to go on to what's never answered. All it's given is in its own cookies file; what isn't a
    cookie isn't."""
    site.checks = lambda came: came.path == "/api/link"
    over = threading.Event()
    site.routes["/api/other"] = lambda came: over.wait(120) and (404, {}, b"")
    with container(settings, by_itself(site)) as there, contextlib.ExitStack() as last:
        last.callback(over.set)
        job = add()
        done = wait_job(client, job["id"], timeout=60)
        assert done["status"] == "completed", log(client, done)
        assert saved(settings) == PICTURES
        (visit,) = there.seen
        assert visit.order["link"] == LINK and visit.order["visit"] is True
        assert "recipe" not in visit.order and visit.order["exit"]["address"]
        site.came.clear()
        again = wait_job(client, add(f"{LINK}?again")["id"], timeout=60)  # (with the same)
        assert again["status"] == "completed", log(client, again)
        assert {c.status for c in site.asked("/api/link")} == {200} and len(there.seen) == 1


def test_a_profile_that_goes_takes_what_sites_let_it_in_with_along(client, settings, site, add):
    store = client.app.state.services.manager.store

    def kept() -> list:
        return json.loads(client.portal.call(store.get_setting, passes.PASSES) or "[]")

    with container(settings, by_itself(site)):
        job = add()
        assert wait_job(client, job["id"], timeout=60)["status"] == "completed"
    assert "cf_clearance" in json.dumps(kept())
    assert client.delete(f"/api/proxies/{job['proxy']}").status_code == 204
    assert kept() == []


def test_what_it_was_let_in_with_runs_out_in_the_middle(client, settings, site, add):
    """The browser goes there again each time, and the download goes on: nothing's fetched twice,
    and it's no failed try."""

    def picture(name: str) -> Callable:
        def answer(came):
            if came.method == "GET":  # (each picture's the last that it's good for)
                site.let_in.clear()
            return 200, {"content-type": "image/jpeg"}, PICTURES[name]

        return answer

    with container(settings, by_itself(site)) as there:
        job = add(paused=True)
        wait_until(
            lambda: (
                (client.get(f"/api/jobs/{job['id']}").json()["listing"] or {}).get("state")
                == "ready"
            ),
            60,
        )
        site.routes |= {f"/{name}": picture(name) for name in PICTURES}
        site.came.clear()
        before = len(there.seen)
        client.post(f"/api/jobs/{job['id']}/resume")
        done = wait_job(client, job["id"], timeout=60)
        assert (done["status"], done["attempts"]) == ("completed", 1), log(client, done)
        assert len(there.seen) - before == 2
    assert saved(settings) == PICTURES
    fetched = [came.path for came in site.came if came.host == FILES and came.method == "GET"]
    assert sorted(fetched) == [f"/{name}" for name in PICTURES]


def test_a_captcha_there_is_the_users_on_the_jobs_card(client, settings, site, add):
    """As a file host's is: its card says so, and their tap goes to it."""

    def script(visit: Visit) -> None:
        visit.captcha()
        visit.tapped()
        visit.captcha(None)
        lets_in(site, visit)

    def now() -> dict:
        return client.get(f"/api/jobs/{job['id']}").json()["solve"] or {}

    with container(settings, script):
        job = add(paused=True)
        wait_until(lambda: now().get("picture"), 60)
        assert (now()["state"], now()["phase"], now()["visit"]) == ("going", "captcha", True)
        assert "[browser] captcha to solve" in log(client, job)  # (as it goes)
        ids = {"ids": [job["id"]]}
        assert client.post("/api/jobs/solve", json=ids).json() == {"solving": ids["ids"]}
        points = {"points": [[30, 40, True, 0], [30, 40, False, 80]]}
        assert client.post(f"/api/jobs/{job['id']}/captcha", json=points).status_code == 204
        until(client, job, listed)
        assert not now()


def test_nobody_there_or_no_way_in_it_waits_for_another_try(
    client, settings, site, add, monkeypatch
):
    """The captcha isn't left open for long. The browser doesn't go there for each of its other jobs
    then: they're told no at once, and what they said last isn't why (a 404, of another address of
    the site's); the user's own Retry has it go again."""
    monkeypatch.setattr(solving, "ALONE", 0.5)
    site.checks = lambda came: came.path == "/api/link"

    def unanswered(visit: Visit) -> None:
        visit.captcha()
        visit.tapped()

    with container(settings, unanswered) as there:
        first = add()
        until(client, first, lambda now: now["retry_at"])
        now = client.get(f"/api/jobs/{first['id']}").json()
        assert (now["status"], now["why"]) == ("queued", "Blocked by site"), log(client, now)
        assert len(there.seen) == 1
        second = until(client, add(f"{LINK}?another"), lambda now: now["retry_at"])
        assert second["why"] == "Blocked by site", log(client, second)
        assert "blocked the download as a bot" in second["listing"]["error"]
        assert len(there.seen) == 1 and site.asked("/api/other")
        there.script = by_itself(site)
        client.post(f"/api/jobs/{first['id']}/next")
        assert wait_job(client, first["id"], timeout=60)["status"] == "completed"
        assert len(there.seen) == 2


def says_no(came: Any) -> tuple[int, dict[str, str], bytes]:
    """An address's answer to whoever asks, with no check to get past."""
    words = "<title>No</title><style>h1 { color: red }</style><h1>Not from\n here</h1>"
    return 403, {"content-type": "text/html"}, words.encode()


def test_a_plain_403_is_asked_once_more_as_firefox_and_thats_all(client, settings, site, add):
    """It's no check, so it's never the browser's to see to, with no retry left either; and the card
    says what the site did. The next one there is asked for as its tool goes, first."""
    site.checks, site.routes["/g/holiday"] = lambda came: False, says_no
    client.app.state.services.manager.retries = 0, 300  # (its first try's its last)
    with container(settings, by_itself(site)) as there:
        for link in (LINK, f"{LINK}?another"):
            site.came.clear()
            job = add(link, paused=True)
            until(client, job, lambda now: (now["listing"] or {}).get("state") == "error")
            client.post(f"/api/jobs/{job['id']}/resume")
            done = wait_job(client, job["id"], timeout=60)
            assert (done["status"], done["why"]) == ("failed", "Access denied"), log(client, done)
            as_firefox = [came.is_firefoxs for came in site.came]
            assert not as_firefox[0]
            # (each time that its title or its files were asked for, once more; its run, not)
            assert 1 <= as_firefox.count(True) < as_firefox.count(False), log(client, done)
        assert not there.seen


@pytest.mark.parametrize(
    "says",
    [{"cf-mitigated": "challenge"}, {"x-amzn-waf-action": "captcha"}, {"server": "ddos-guard"}],
)
def test_what_says_that_its_a_check_has_the_browser_after_firefox(
    client, settings, site, add, says
):
    """Whoever's it is. (Told of in an answer's headers, which a tool has seen as it goes as
    Firefox; by its own words, it may know sooner.)"""
    site.says = says
    with container(settings, by_itself(site)) as there:
        done = wait_job(client, add()["id"], timeout=60)
        assert done["status"] == "completed", log(client, done)
        assert came(site, "/g/holiday")[:2] == [(403, False), (403, True)]
        assert len(there.seen) == 1


def apart(site: Checked) -> None:
    """The site lets Firefox in, and its API is another server's."""
    site.goes_by, files = "connection", site.routes["/g/holiday"]
    api = f'<p data-api="https://{FILES}/api/link">'
    site.routes["/g/holiday"] = lambda came: page(files(came)[2].decode() + api)


@pytest.mark.parametrize(
    ("status", "says", "why"),
    [
        (403, {"cf-mitigated": "challenge"}, "Blocked by site"),
        (403, {}, "Access denied"),
        (429, {}, "Too many requests"),
        (503, {}, "Server error"),
    ],
)
def test_a_404_isnt_why_where_another_address_turned_it_down(
    client, settings, site, add, status, says, why
):
    """Its tool tells of that as Firefox, and tries the site's other address then: a download says
    what the first did, and is tried again, and so does a list. The browser's sent for a list's
    check alone (a download's isn't at the site's own address)."""
    apart(site)

    def no(came: Any) -> tuple[int, dict[str, str], bytes]:
        # (a check, once: what else turns it down after that isn't why)
        _, kind, words = says_no(came)
        return status, kind | (says if b"photo-1" in came.body else {}), words

    with container(settings, by_itself(site)) as there:
        first = add(paused=True)
        until(client, first, listed)
        site.routes["/api/link"] = no
        client.post(f"/api/jobs/{first['id']}/resume")
        now = until(client, first, lambda now: now["retry_at"] or now["status"] == "failed")
        assert (now["status"], now["why"]) == ("queued", why), log(client, now)
        assert "404" in now["error"] and not there.seen
        assert "[dl-ui] response (cloudflare): No Not from here\n" in log(client, now)
        second = add(f"{LINK}?another", paused=True)
        now = until(client, second, lambda now: (now["listing"] or {}).get("state") == "error")
        assert short(now["listing"]["error"]) == why, log(client, now)
        assert bool(there.seen) == (why == "Blocked by site")


def test_what_else_is_for_good_is_so_after_a_check_too(client, settings, site, add):
    """A sign-in, say."""
    apart(site)
    with container(settings, by_itself(site)) as there:
        job = add(paused=True)
        until(client, job, listed)
        site.routes["/api/link"] = lambda came: (403, site.says, b"No")
        site.routes["/api/other"] = lambda came: (401, {}, b"")
        client.post(f"/api/jobs/{job['id']}/resume")
        done = wait_job(client, job["id"], timeout=60)
        assert (done["status"], done["why"]) == ("failed", "Sign in required"), log(client, done)
        assert not there.seen


def test_a_403_that_its_tool_doesnt_tell_of_isnt_guessed_at(client, settings, site, add):
    """gallery-dl, as it goes, says what the last address did: it isn't there, for good."""
    site.checks, site.routes["/api/link"] = lambda came: False, says_no
    with container(settings, by_itself(site)) as there:
        done = wait_job(client, add()["id"], timeout=60)
        assert (done["status"], done["why"]) == ("failed", "Not found"), log(client, done)
        assert not there.seen and not any(came.is_firefoxs for came in site.came)


def test_a_plain_403_takes_nothing_from_what_the_browser_was_let_in_with(
    client, settings, site, add
):
    """A gallery whose page the browser got past the check of, and whose files are nobody's: that's
    what it says, and the site's others have what the browser got."""
    link, site.checks = site.routes["/api/link"], lambda came: came.path.startswith("/g/")
    site.routes |= {"/api/link": says_no, "/api/other": says_no}
    with container(settings, by_itself(site)) as there:
        now = until(client, add(), lambda now: now["retry_at"] or now["status"] == "failed")
        assert (now["status"], now["why"]) == ("queued", "Access denied"), log(client, now)
        assert "as a bot" not in now["listing"]["error"]
        site.routes["/api/link"] = link
        done = wait_job(client, add(f"{LINK}?another")["id"], timeout=60)
        assert done["status"] == "completed", log(client, done)
        assert len(there.seen) == 1


@pytest.mark.parametrize(
    ("answer", "why"),
    [
        ((401, {}, b""), "Sign in required"),
        ((429, {}, b""), "Too many requests"),
        ((500, {}, b""), "Server error"),
        ((503, {}, b""), "Server error"),
        (page("unreadable"), "Can't read page"),
    ],
)
def test_nothing_else_is_asked_for_as_another(client, settings, site, add, answer, why):
    """With no check, but for a 403, it's the site's answer, whoever asks."""
    site.checks, site.routes["/g/holiday"] = lambda came: False, lambda came: answer
    with container(settings, by_itself(site)) as there:
        now = until(client, add(), lambda now: now["retry_at"] or now["status"] == "failed")
        assert now["why"] == why, log(client, now)
        assert not there.seen and not any(came.is_firefoxs for came in site.came)


def test_what_isnt_there_isnt_asked_for_as_another(client, settings, site, add):
    """404 is an answer, whoever asks."""
    site.checks = lambda came: False
    with container(settings, by_itself(site)) as there:
        done = wait_job(client, add(f"https://{SITE}/g/gone")["id"], timeout=60)
        assert (done["status"], done["why"]) == ("failed", "Not found")
        assert not there.seen
    assert {came.is_firefoxs for came in site.came} == {False}


def test_a_files_own_server_isnt_the_browsers_to_see_to(client, settings, site, add):
    """One elsewhere than the site, that checks who comes too: its files fail, and the browser isn't
    opened for them."""
    site.checks = lambda came: True
    with container(settings, by_itself(site)) as there:
        job = add()
        until(client, job, lambda now: now["retry_at"] or now["status"] == "failed")
        assert site.asked("/photo-1.jpg"), log(client, job)
        assert [visit.order["link"] for visit in there.seen] == [LINK]


@pytest.mark.parametrize("what", ["/g/holiday", "/api/link"])
def test_a_site_that_checks_only_since_it_was_listed(client, settings, site, add, what):
    """A download that waited: its run asks for the gallery's page and its files' links again, and
    goes the same way."""
    site.checks = lambda came: False
    with container(settings, by_itself(site)) as there:
        job = add(paused=True)
        until(client, job, listed)
        site.checks = lambda came: came.path == what  # (from now on)
        client.post(f"/api/jobs/{job['id']}/resume")
        done = wait_job(client, job["id"], timeout=60)
        assert (done["status"], done["attempts"]) == ("completed", 1), log(client, done)
        assert len(there.seen) == 1
    assert saved(settings) == PICTURES


def test_a_run_let_in_for_nothing_ends(client, settings, site, add):
    """Its site goes on checking its tool, whatever the browser was let in with: it goes there once,
    and the download waits for another try."""
    site.checks = lambda came: False
    with container(settings, lambda visit: visit.ends("in", cookies=[])) as there:
        job = add(paused=True)
        until(client, job, listed)
        site.checks = lambda came: came.path == "/api/link"
        client.post(f"/api/jobs/{job['id']}/resume")
        now = until(client, job, lambda now: now["retry_at"] or now["status"] == "failed")
        assert (now["status"], now["why"]) == ("queued", "Blocked by site"), log(client, now)
        assert len(there.seen) == 1


def test_what_comes_of_a_gallery_comes_without_the_rest(client, settings, site, add, monkeypatch):
    """Of one that's let in but for a file, with nobody there for that: the others."""
    monkeypatch.setattr(solving, "ALONE", 0.5)
    site.checks = lambda came: came.path == "/api/link" and b"photo-2" in came.body
    with container(settings, lambda visit: (visit.captcha(), visit.tapped())) as there:
        job = add(paused=True)
        until(client, job, listed)
        names = [item["name"] for item in client.get(f"/api/jobs/{job['id']}/items").json()]
        assert names == ["photo-1.jpg", "photo-3.jpg"], log(client, job)
        assert len(there.seen) == 1


def test_a_title_isnt_a_sites_word_for_a_check(client, settings, site, add):
    """Whatever it's called."""
    site.checks, files = lambda came: False, site.routes["/g/holiday"]
    site.routes["/g/holiday"] = lambda came: page(files(came)[2].decode(), "I am not a robot")
    with container(settings, by_itself(site)) as there:
        done = wait_job(client, add()["id"], timeout=60)
        assert done["status"] == "completed" and "not a robot" in done["title"], log(client, done)
        assert not there.seen and not any(came.is_firefoxs for came in site.asked("/g/holiday"))
