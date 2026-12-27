"""How dl-ui's requests look to a site (``dlui.look``), against the real Firefox's, recorded
(``tests.support.asked``): each kind's headers, and all of it (its TLS and HTTP/2 too) as curl makes
it, and curl_cffi. And how the tools' do: as they do without dl-ui."""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys

import pytest

from dlui import look
from tests.conftest import wait_job
from tests.support.asked import FIREFOX, Asked, Site
from tests.support.servers import Socks5Proxy

ASKED = {ask["name"]: ask for ask in FIREFOX["asked"]}
# Said by libcurl, for what it does: its host, a part, how long what it sends is, HTTP/2's own
ITS_OWN = {"host", "range", "content-length", "te", "cookie"}


@pytest.fixture(autouse=True)
def version(monkeypatch):
    """The one that was recorded."""
    monkeypatch.setattr(look, "AGENT", look.agent(FIREFOX["version"]))


def built() -> None:
    """What the image has (``scripts/firefox``): CI too, where a test without it fails."""
    if not look.CURL or not look.LIBRARY:
        (pytest.fail if os.environ.get("CI") else pytest.skip)("scripts/firefox isn't built here")


def way(ask: dict, over: str) -> tuple[str, dict]:
    """Its link, and how it's asked for, over that."""
    scheme = "http" if over == "plain" else "https"
    page = ask["page"] and ask["page"].replace("https", scheme)
    part = ask["kind"] == "script" and bool(said(ask[over], "range"))
    return ask["link"].replace("https", scheme), {"page": page, "own": ask["own"], "part": part}


def said(headers: list[str], name: str) -> str:
    """What a header says ("": it's not there)."""
    return next((h.split(": ", 1)[1] for h in headers if h.lower().startswith(f"{name}: ")), "")


def is_firefoxs(asked: Asked, ask: dict, over: str) -> None:
    """A request can't be told from the real one's."""
    assert asked.headers == ask[over]
    if over == "plain":
        return
    assert asked.hello == {
        **FIREFOX["hello"],
        "shares": [tuple(s) for s in FIREFOX["hello"]["shares"]],
    }
    if over == "h2":
        opened = asked.opens, asked.stream, asked.weight
        assert opened == (FIREFOX["opens"], FIREFOX["first"], ask["weight"])


def test_its_the_browsers_images_firefox():
    """Which is compared with each new Firefox (``tests/browser``)."""
    protocol = pytest.importorskip("dlui_browser.protocol", reason="dl-ui's image hasn't it")
    assert protocol.CURL == {"impersonate": look.TARGET, "curves": look.CURVES}


@pytest.mark.parametrize("over", ["h1", "plain"])
@pytest.mark.parametrize("name", ASKED)
def test_each_kinds_headers_are_firefoxs(name, over):
    ask = ASKED[name]
    link, how = way(ask, over)
    said = [line.split(": ", 1) for line in ask[over]]
    wanted = {name: value for name, value in said if name.lower() not in ITS_OWN}
    assert look.headers(ask["kind"], link, **how) == wanted


def by_curl(ask: dict, over: str, link: str, page: str | None, *more: str) -> None:
    """A link asked for by curl, as Firefox's is, from the page at ``page``."""
    argv, headers = look.curl(ask["kind"], link, **way(ask, over)[1] | {"page": page})
    argv += [arg for name, value in headers.items() for arg in ("-H", f"{name}: {value}")]
    argv += ["--range", part.removeprefix("bytes=")] if (part := said(ask[over], "range")) else []
    argv += ["--head"] if ask["method"] == "HEAD" else []
    argv += ["-sS", "--insecure", "--noproxy", "*", "--max-time", "20", "-o", os.devnull, link]
    done = subprocess.run([*argv, *more], capture_output=True, text=True)
    assert done.returncode == 0, done.stderr


@pytest.mark.parametrize("over", ["h2", "h1", "plain"])
@pytest.mark.parametrize("name", ASKED)
def test_curl_asks_as_firefox_does(name, over):
    """In all that a site sees: its hello, what it opens HTTP/2 with, its headers in their order."""
    built()
    ask = ASKED[name]
    link, how = way(ask, over)
    more = ["--cookie", cookie] if (cookie := said(ask[over], "cookie")) else []
    more += ["--data", "{}"] if ask["method"] == "POST" else []
    with Site(over) as site:
        by_curl(ask, over, link, how["page"], *more, "--connect-to", f"::127.0.0.1:{site.port}")
        is_firefoxs(site.asked.get(timeout=5), ask, over)


@pytest.mark.parametrize(
    ("over", "to"),
    [
        ("plain", "https://site.test/there"),
        ("plain", "https://cdn.test/there"),
        ("h2", "http://site.test/there"),
        ("h2", "https://img.site.test/there"),
        ("h2", "https://cdn.test/there"),
    ],
)
@pytest.mark.parametrize(
    "name", ["a link typed in", "a link clicked", "a picture", "a video", "a script's HEAD"]
)
def test_a_site_thats_sent_on_to_is_asked_as_firefox_does(name, over, to):
    """What it's told is the same as if it was asked at once (as from the real one, seen to): how
    far it is from the page, not what the first one was; what's for https alone, or none of it."""
    built()
    ask = ASKED[name]
    link, how = way(ask, over)
    with Site(over, to) as here, Site("h2" if to.startswith("https") else "plain") as there:
        at = [f"site.test:{443 if over == 'h2' else 80}:127.0.0.1:{here.port}"]
        at += [f"::127.0.0.1:{there.port}"]
        more = [arg for one in at for arg in ("--connect-to", one)]
        by_curl(ask, over, link, how["page"], "--location", *more)
        by_curl(ask, over, to, how["page"], *more)
        sent_on, at_once = there.asked.get(timeout=5), there.asked.get(timeout=5)
    assert sent_on.headers == at_once.headers


PYTHON = """
import json, sys
import curl_cffi
for asked in json.loads(sys.argv[2]):
    with curl_cffi.Session(proxy=sys.argv[1], verify=False, trust_env=False) as session:
        session.curl_options[curl_cffi.CurlOpt.SSL_EC_CURVES] = sys.argv[4].encode()
        session.request(**asked, impersonate=sys.argv[3], default_headers=False, timeout=20)
"""


@pytest.mark.parametrize("over", ["h2", "h1", "plain"])
def test_curl_cffi_asks_as_firefox_does(over):
    """As a file host's download has it: ``look.LIBRARY`` loaded before it."""
    built()
    requests = []
    for ask in ASKED.values():
        link, how = way(ask, over)
        own = dict(how.pop("own"))
        for name in ("Cookie", "Range"):
            if value := said(ask[over], name.lower()):
                own[name] = value
        headers = look.headers(ask["kind"], link, **how, own=own)
        data = "{}" if ask["method"] == "POST" else None
        requests.append({"method": ask["method"], "url": link, "headers": headers, "data": data})
    with Site(over) as site:
        ports = {80: site.port, 443: site.port}
        with Socks5Proxy(hosts=("site.test", "cdn.test"), ports=ports) as proxy:
            argv = [sys.executable, "-c", PYTHON, proxy.url(), json.dumps(requests)]
            argv += [look.TARGET, look.CURVES]
            env = {**os.environ, "LD_PRELOAD": str(look.LIBRARY)}
            done = subprocess.run(argv, capture_output=True, text=True, env=env, timeout=90)
        assert done.returncode == 0, done.stderr
        for ask in ASKED.values():
            is_firefoxs(site.asked.get(timeout=5), ask, over)


# Each tool as it's run by itself, and the config file that has it take any certificate too
ALONE = {
    "ytdlp": (
        ["yt-dlp", "--ignore-config", "--no-check-certificates", "-P"],
        ("yt-dlp/config", "--no-check-certificates"),
    ),
    "gallerydl": (
        ["gallery-dl", "--config-ignore", "--no-check-certificate", "-d"],
        ("gallery-dl/config.json", '{"extractor": {"verify": false}}'),
    ),
}


@pytest.mark.parametrize("tool", ALONE)
def test_a_tool_asks_as_it_does_by_itself(client, settings, tmp_path, tool):
    """Nothing that dl-ui gives a tool shows in what it asks a site, which sees one more of its
    users."""

    def asked(site: Site) -> list[tuple]:
        got = [site.asked.get(timeout=5), *(site.asked.get() for _ in range(site.asked.qsize()))]
        # (yt-dlp says it's one Chrome or another, each time)
        return [([re.sub(r"Chrome/[\d.]+", "Chrome", h) for h in a.headers], a.hello) for a in got]

    alone, (config, text) = ALONE[tool]
    (settings.config_dir / config).parent.mkdir(parents=True, exist_ok=True)
    (settings.config_dir / config).write_text(text)
    with Site("h1") as site:
        link = f"https://127.0.0.1:{site.port}/a.png"
        [job] = client.post("/api/jobs", json={"url": link, "tool": tool}).json()
        wait_job(client, job["id"])
        by_dlui = asked(site)
        subprocess.run([*alone, tmp_path / "alone", link], capture_output=True, timeout=60)
        by_itself = asked(site)
    assert all(ask in by_itself for ask in by_dlui)
