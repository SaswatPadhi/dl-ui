"""The server itself: whom it answers, what it tells pages, and its logs."""

from __future__ import annotations

import json
import logging
import re
from html.parser import HTMLParser
from urllib.parse import urljoin

import httpx2
import pytest
from fastapi.testclient import TestClient

from dlui.app import create_app, host_allowed
from tests.api.common import JSON, add, add_paused
from tests.conftest import wait_job
from tests.support.servers import serve_app


def test_the_server_log_shows_what_dl_ui_says_but_no_requests(client, caplog):
    """The server log window: the last lines at a level or above, after a line, or with some
    text in them (whatever its case), and how many of each level are kept; never a line for a
    request made to dl-ui."""
    caplog.set_level(logging.DEBUG, logger="dlui")
    said = logging.getLogger("dlui.test")
    said.debug("probing v001.mp4")
    said.info("job x: 3 files listed")
    said.warning("no clip 1 of job x's v001.mp4 for now: ffmpeg: Invalid data found")
    logging.getLogger("uvicorn.access").warning('127.0.0.1:5 - "GET /api/jobs HTTP/1.1" 200')
    try:
        raise OSError("No space left on device")
    except OSError:
        said.exception("looking up sizes for job x failed")

    def lines(**query):
        res = client.get("/api/logs", params=query)
        assert res.status_code == 200, res.text
        found = res.json()
        return found, [line for line in found["lines"] if line["source"] == "dlui.test"]

    found, mine = lines(level="DEBUG")
    assert [line["message"].splitlines()[0] for line in mine] == [
        "probing v001.mp4",
        "job x: 3 files listed",
        "no clip 1 of job x's v001.mp4 for now: ffmpeg: Invalid data found",
        "looking up sizes for job x failed",
    ]
    assert [line["level"] for line in mine] == ["DEBUG", "INFO", "WARNING", "ERROR"]
    assert "OSError: No space left on device" in mine[-1]["message"]  # (its traceback)
    assert not [line for line in found["lines"] if "GET /api/jobs" in line["message"]]
    assert found["logged"] == "DEBUG" and found["counts"]["ERROR"] >= 1
    assert found["last"] == found["lines"][-1]["n"]
    assert [line["level"] for line in lines(level="WARNING")[1]] == ["WARNING", "ERROR"]
    assert lines(level="DEBUG", after=mine[1]["n"])[1] == mine[2:]
    assert lines(level="DEBUG", text="FFMPEG")[1] == [mine[2]]
    assert lines(level="DEBUG", limit=1)[0]["lines"] == found["lines"][-1:]
    assert client.get("/api/logs", params={"level": "LOUD"}).status_code == 422
    assert client.get("/api/logs", params={"limit": 0}).status_code == 422


def test_the_server_log_finds_jobs_by_their_titles(client, caplog):
    """The log window shows a job's title after its id: its filter finds a job's lines by its
    title too (or by its link, until it has one)."""
    caplog.set_level(logging.INFO, logger="dlui")
    named = client.post(
        "/api/jobs", json={"url": "https://a.b/one", "tool": "dummy", "paused": True}
    ).json()[0]
    unnamed = client.post(
        "/api/jobs", json={"url": "https://www.a.b/two", "tool": "dummy", "paused": True}
    ).json()[0]
    manager = client.app.state.services.manager
    client.portal.call(manager.set_title, named["id"], "Holiday Videos")  # (as its tool names it)
    said = logging.getLogger("dlui.test")
    said.info("job %s: 3 files listed", named["id"])
    said.info("job %s: 4 files listed", unnamed["id"])
    said.info("nothing about a job here, holiday or not")

    def found(text):
        res = client.get("/api/logs", params={"text": text})
        return [line["message"] for line in res.json()["lines"] if line["source"] == "dlui.test"]

    assert found("holiday videos") == [f"job {named['id']}: 3 files listed"]
    assert found("a.b/two") == [f"job {unnamed['id']}: 4 files listed"]
    assert found("holiday") == [
        f"job {named['id']}: 3 files listed",
        "nothing about a job here, holiday or not",
    ]


def test_text_that_isnt_unicode_is_turned_down(client):
    """A lone surrogate, which Python's json reads but nothing can write (the database, a log):
    turned down as JSON that doesn't parse is, wherever it is and by each part of the API, with
    nothing saved; a pair (an emoji) is text as any."""
    lone, pair = "\\ud800", "\\ud83d\\ude00"
    for method, url, body in (
        ("post", "/api/jobs", '{"urls": ["https://a.b/c", "https://a.b/%s"], "tool": "dummy"}'),
        ("post", "/api/jobs", '{"url": "https://a.b/c", "tool": "dummy", "options": {"%s": 1}}'),
        ("put", "/api/jobs/x/items", '{"selected": [], "%s": 1}'),
        ("post", "/api/files/delete", '{"paths": ["a%s"]}'),
        ("post", "/api/trash/restore", '{"ids": ["%s"]}'),
        ("post", "/api/resolve", '{"urls": ["https://a.b/%s"]}'),
        ("post", "/api/proxies", '{"name": "a%s", "url": "http://p.lan:3128"}'),
        ("post", "/api/auth/tokens", '{"name": "a%s"}'),
        ("put", "/api/settings", '{"auto": {"exceptions": {"a%s.com": "curl"}}}'),
    ):
        res = client.request(method, url, content=(body % lone).encode(), headers=JSON)
        assert res.status_code == 422 and res.json()["detail"][0]["type"] == "json_invalid"
    assert client.get("/api/jobs").json() == []
    assert len(client.get("/api/proxies").json()["profiles"]) == 1  # (Direct)
    body = '{"url": "https://a.b/' + pair + '", "tool": "dummy", "paused": true}'
    res = client.post("/api/jobs", content=body.encode(), headers=JSON)
    assert res.status_code == 201 and res.json()[0]["url"] == "https://a.b/\U0001f600"


def test_state_and_resolve(client, settings):
    (settings.cookies_dir / "site.txt").write_text("# Netscape HTTP Cookie File\n")
    state = client.get("/api/state").json()
    assert {t["id"] for t in state["tools"]} >= {"ytdlp", "gallerydl", "curl"}
    assert all(t["plugins"] == [] for t in state["tools"])
    (settings.config_dir / "gallery-dl" / "plugins").mkdir(parents=True)
    (settings.config_dir / "gallery-dl" / "plugins" / "mine.py").write_text("")
    plugins = {t["id"]: t["plugins"] for t in client.get("/api/tools").json()}  # (as they're now)
    assert plugins["gallerydl"] == ["mine"] and plugins["ytdlp"] == plugins["curl"] == []
    # Those whose files are named by their folders (the file picker's headings): not yt-dlp's
    # titles, which may have slashes
    folders = {t["id"]: t["folders"] for t in state["tools"]}
    assert [folders[t] for t in ("ytdlp", "gallerydl", "curl", "megatools")] == [
        False,
        True,
        False,
        True,
    ]
    assert state["proxies"]["profiles"][0]["id"] == "direct"
    assert state["cookies"] == ["site.txt"]
    urls = ["https://example.com/a.zip", "https://example.com/get?id=7", "https://x.y/", "nonsense"]
    picks = client.post("/api/resolve", json={"urls": urls}).json()
    assert [pick["url"] for pick in picks] == urls
    assert [(pick["tool"], pick.get("fallback")) for pick in picks] == [
        ("curl", None),
        # Auto's hunches: the tool that takes the link over if it's a web page
        ("curl", "ytdlp"),
        ("opendir", "ytdlp"),
        (None, None),
    ]
    bad = client.post("/api/jobs", json={"url": "https://a.b", "cookies": "../dlui.db"})
    assert bad.status_code == 422


def test_host_guard():
    for host in ("192.168.1.5:8080", "[::1]:8080", "nas:8080", "dl.home.arpa"):
        assert host_allowed(host, [])
    assert not host_allowed("evil.example.com", [])
    assert host_allowed("dl.example.com", ["*.example.com"])
    assert host_allowed("anything.com", ["*"])


def test_other_sites_never_learn_where_dl_ui_is(client):
    for path in ("/", "/api/state", "/docs"):
        assert client.get(path).headers["referrer-policy"] == "same-origin", path


class _Loads(HTMLParser):
    """What a page loads (scripts, style sheets, pictures, icons), and its inline scripts."""

    def __init__(self, text: str) -> None:
        super().__init__()
        self.base, self.urls, self.inline, self._script = "/", [], 0, False
        self.feed(text)

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        a = dict(attrs)
        if tag == "base":
            self.base = a["href"] or "/"
        elif url := a.get("href" if tag == "link" else "src"):
            self.urls.append(url)
        self._script = tag == "script" and "src" not in a

    def handle_data(self, data: str) -> None:
        if self._script and data.strip():
            self.inline += 1


@pytest.mark.parametrize("prefix", ["", "/dl-ui"])
def test_pages_load_only_dl_uis_own_files(settings, registry, prefix):
    """The UI and the API docs need no other site: every script, style sheet, font and
    picture is dl-ui's own, and browsers are told to load nothing else."""
    settings.base_path = prefix
    with TestClient(create_app(settings, registry)) as c:
        for page in ("/", "/docs"):
            res = c.get(prefix + page)
            policy = res.headers["content-security-policy"]
            assert policy.startswith("default-src 'self';") and not re.search(r"//|\*", policy)
            loads = _Loads(res.text)
            assert loads.base == f"{prefix}/" and loads.inline == 0, page  # the policy bans them
            urls = [urljoin(loads.base, url) for url in loads.urls]
            assert len(urls) >= 3 and all(url.startswith(loads.base) for url in urls), urls
            for url in urls:
                file = c.get(url)
                assert file.status_code == 200, url
                if url.endswith(".css"):  # and what it loads: fonts, pictures
                    assert "@import" not in file.text, url
                    for ref in re.findall(r"""url\(\s*['"]?([^'")]+)""", file.text):
                        if not ref.startswith("data:"):
                            assert urljoin(url, ref).startswith(loads.base), ref
                            assert c.get(urljoin(url, ref)).status_code == 200, ref


def test_long_answers_are_compressed(client):
    """Long lists (a channel's files), logs and the page's scripts go compressed; short
    answers don't bother."""
    gzip = {"Accept-Encoding": "gzip"}
    assert client.get("/js/files.js", headers=gzip).headers["content-encoding"] == "gzip"
    urls = [f"https://a.b/{n}" for n in range(20)]
    client.post("/api/jobs", json={"urls": urls, "tool": "dummy", "paused": True})
    assert client.get("/api/jobs", headers=gzip).headers["content-encoding"] == "gzip"
    assert "content-encoding" not in client.get("/api/health", headers=gzip).headers


def test_request_guards(client):
    assert client.get("/api/state", headers={"host": "rebind.attacker.com"}).status_code == 421
    evil = {"origin": "http://attacker.com", "host": "nas:8080"}
    assert client.post("/api/queue/pause", headers=evil).status_code == 403
    same = {"origin": "http://nas:8080", "host": "nas:8080"}
    assert client.post("/api/queue/pause", headers=same).status_code == 200


def test_event_stream(settings, registry):
    """SSE over a real server: a snapshot first, then live job events."""
    events: list[tuple[str, dict]] = []
    with (
        serve_app(create_app(settings, registry)) as port,
        httpx2.Client(base_url=f"http://127.0.0.1:{port}", trust_env=False, timeout=10) as http,
        http.stream("GET", "/api/events") as stream,
    ):
        event = None
        for line in stream.iter_lines():
            if line.startswith("event: "):
                event = line[7:]
            elif line.startswith("data: ") and event:
                events.append((event, json.loads(line[6:])))
                if event == "state":
                    http.post("/api/jobs", json={"url": "https://a.b", "tool": "dummy"})
                elif event == "job" and events[-1][1]["status"] == "completed":
                    break
    assert events[0][0] == "state"
    assert "jobs" in events[0][1]
    assert [e for e, _ in events].count("job") >= 2  # queued ... completed


def test_orphaned_logs_are_cleaned_up(settings, registry):
    settings.ensure_dirs()
    (settings.logs_dir / "deadbeef00.log").write_text("old")
    (settings.jobs_dir / "deadbeef00").mkdir()
    (settings.previews_dir / "deadbeef00" / "thumbs").mkdir(parents=True)
    (settings.previews_dir / "deadbeef00" / "thumbs" / "0123456789abcdef.webp").write_text("")
    with TestClient(create_app(settings, registry)) as c:
        job = add(c)
        wait_job(c, job["id"])
        (settings.previews_dir / job["id"] / "thumbs").mkdir(parents=True)
    assert not (settings.logs_dir / "deadbeef00.log").exists()
    assert not (settings.jobs_dir / "deadbeef00").exists()
    assert not (settings.previews_dir / "deadbeef00").exists()
    with TestClient(create_app(settings, registry)) as c:
        # restart: the real job's log and pictures survive; removed, nothing of it is left
        assert (settings.logs_dir / f"{job['id']}.log").exists()
        assert (settings.previews_dir / job["id"] / "thumbs").is_dir()
        assert c.delete(f"/api/jobs/{job['id']}").status_code == 204
    assert not (settings.logs_dir / f"{job['id']}.log").exists()
    assert not settings.previews_dir.exists()  # nor the folder of them, in the downloads


def test_a_long_log_says_its_lines_are_cut(client, settings):
    """A log's last lines, read from its end (a long one isn't read whole each time), saying
    when there are more; and the whole of it, as a file to save."""
    job = add_paused(client)
    path = settings.logs_dir / f"{job['id']}.log"
    path.write_text("".join(f"line {n} {'é' * (n % 50)}\n" for n in range(1, 30001)))
    res = client.get(f"/api/jobs/{job['id']}/log", params={"tail": 2000})
    lines = res.text.splitlines()
    assert (len(lines), lines[0].split()[1], lines[-1].split()[1]) == (2000, "28001", "30000")
    assert res.headers["X-Log-Cut"] == "1"
    res = client.get(f"/api/jobs/{job['id']}/log", params={"tail": 20000})
    assert len(res.text.splitlines()) == 20000 and res.headers["X-Log-Cut"] == "1"
    whole = client.get(f"/api/jobs/{job['id']}/log", params={"whole": True})
    assert whole.text == path.read_text()
    assert whole.headers["content-disposition"].startswith("attachment")
    path.write_text("one\ntwo\n")  # all of it: not cut
    res = client.get(f"/api/jobs/{job['id']}/log", params={"tail": 2})
    assert (res.text, "X-Log-Cut" in res.headers) == ("one\ntwo\n", False)
    res = client.get(f"/api/jobs/{job['id']}/log", params={"tail": 1})
    assert (res.text, res.headers["X-Log-Cut"]) == ("two\n", "1")
    path.write_text("a" * 200_000 + "\nlast")  # a long first line, no newline at the end
    res = client.get(f"/api/jobs/{job['id']}/log", params={"tail": 1})
    assert (res.text, res.headers["X-Log-Cut"]) == ("last\n", "1")
    res = client.get(f"/api/jobs/{job['id']}/log", params={"tail": 5})
    assert (len(res.text), "X-Log-Cut" in res.headers) == (200_006, False)
