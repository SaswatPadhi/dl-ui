"""The browser's image, as dl-ui runs it: whole runs on stand-in hosts, from a link to the request
for its file; how they end otherwise; and that nothing of one is left, nor gets to another."""

from __future__ import annotations

import base64
import http.client
import http.server
import io
import json
import queue
import ssl
import subprocess
import threading
import time
from urllib.parse import parse_qsl

from PIL import Image

from dlui.filehosts.checking import check
from dlui.filehosts.hosts import OURS
from dlui.filehosts.learning import learn
from dlui.filehosts.proposals import new
from dlui.filehosts.recording import Recording
from tests.browser.half import SEALED, Run, docker
from tests.browser.hosts import AUTHORITY, FILE, Hosts
from tests.browser.plugins import FORMS, SCRIPTED


def picture(message: dict) -> Image.Image:
    shown = Image.open(io.BytesIO(base64.b64decode(message["picture"])))
    assert shown.size == (message["width"], message["height"])
    return shown


def solve(run, width: int) -> None:
    """Tick the captcha's box, once it's there and of that width."""
    until = time.monotonic() + 30
    while True:
        message = run.next("captcha")
        assert time.monotonic() < until, "the captcha never came whole"
        if not message["picture"] or message["width"] != width:
            continue
        colors = picture(message).getcolors()
        if colors is None or len(colors) > 2:  # (its frame is there before what's in it)
            time.sleep(0.5)  # (no person is quicker, and Firefox takes no click on what just came)
            return run.tap(26, 32)


def fetched(link: dict, hosts: Hosts) -> tuple[int, bytes]:
    """The file, asked for as dl-ui's curl would: by its link, its headers and a form's fields."""
    context = ssl.create_default_context(cafile=str(AUTHORITY))
    conn = http.client.HTTPSConnection("127.0.0.1", hosts.port, context=context)
    context.check_hostname = False
    path = link["url"].removeprefix("https://media.test")
    conn.putrequest(link["method"], path, skip_host=True, skip_accept_encoding=True)
    for name, value in link["headers"]:
        conn.putheader(name, value)
    conn.endheaders(link.get("body", "").encode())
    answer = conn.getresponse()
    return answer.status, answer.read()


def test_a_link_leads_to_its_files_request(half, hosts):
    """A countdown, a captcha the user ticks, and a link that works once: it's handed over with
    the headers Firefox had ready, and not asked for. An ad that a page opens isn't either."""
    with half.run("https://media.test/file/abc", SCRIPTED, hosts.port) as run:
        assert run.next("pressed")["step"] == "start"
        assert run.next("wait")["seconds"] == 2
        solve(run, 300)
        ended = run.next("ended")
    assert ended["how"] == "link", ended.get("why")
    link = ended["link"]
    assert link["url"] == "https://media.test/dl?r=index&session_id=k7Q" and not link["asked"]
    names = [name for name, _ in link["headers"]]
    assert names[:2] == ["Host", "User-Agent"] and names[-1] != "Content-Length"
    headers = dict(link["headers"])
    assert headers["Cookie"] == "session=1" and "Firefox/" in headers["User-Agent"]
    assert headers["Referer"] == "https://media.test/download/captcha"
    assert headers["Sec-Fetch-User"] == "?1"
    asked = [(asked.host, asked.path) for asked in hosts.asked if asked.path != "/favicon.ico"]
    assert asked == [
        ("media.test", "/file/abc"),
        ("media.test", "/download/captcha"),
        ("challenges.cloudflare.com", "/turnstile"),
        ("media.test", "/download/captcha"),
    ]
    assert fetched(link, hosts) == (200, FILE)


def marked(run: Run, kind: str) -> dict:
    """What's next outlined of that kind, for those who watch."""
    while True:
        for mark in run.next("marks")["marks"]:
            if mark["as"] == kind:
                return mark


def test_what_its_plugin_does_is_told_for_those_who_watch(half, hosts):
    """Where it is on its window, as it comes: what it presses; a captcha, which the user's hand
    goes to anywhere on the window, after which the plugin goes on; and what ends it, with what has
    those words, where the plugin looked for them on the whole page."""
    with half.run("https://media.test/file/abc", SCRIPTED, hosts.port) as run:
        pressed = marked(run, "press")
        assert pressed["text"] == "Slow download" and min(pressed["box"]) > 0
        x, y, width, height = marked(run, "captcha")["box"]
        assert (width, height) == (300, 65)
        time.sleep(1)  # (Firefox takes no click on what just came)
        run.click(x + 26, y + 32)
        ended = run.next("ended")
    assert ended["how"] == "link", ended.get("why")
    whole = {**FORMS, "steps": [{"limit": "You have to wait (?<hours>\\d+) hour", "seconds": 60}]}
    with half.run("https://media.test/taken", whole, hosts.port) as run:
        limit = marked(run, "limit")
        ended = run.next("ended")
    assert limit["box"] and limit["seconds"] == ended["seconds"] == 3600
    assert (ended["how"], ended["text"]) == ("limit", "You have to wait 1 hour") and ended["by"]


def test_a_challenge_grows_and_the_last_form_leads_to_the_file(half, hosts):
    """A captcha that opens a challenge, which is then what's shown; and a file that a form is
    answered with, by way of a redirect."""
    with half.run("https://media.test/part1", FORMS, hosts.port) as run:
        assert run.next("wait")["seconds"] == 2
        solve(run, 302)
        solve(run, 400)
        ended = run.next("ended")
    assert ended["how"] == "link", ended.get("why")
    assert ended["link"]["url"] == "https://media.test/files/9f/part1.rar"
    assert not ended["link"]["asked"]
    assert [asked.path for asked in hosts.asked if asked.path.startswith("/files")] == []
    assert fetched(ended["link"], hosts) == (200, FILE)


def test_a_captcha_of_the_hosts_own(half, hosts):
    """Its box is shown, with its button: the user types in it, and drags in it, as on any page;
    what they press sends it."""
    plugin = {**FORMS, "captcha": {"box": "#own"}, "steps": [{"refused": "Premium only"}]}
    plugin["title"] = ".name"
    with half.run("https://media.test/own", plugin, hosts.port) as run:
        assert run.next("title")["text"] == "Part 1"
        shown = run.next("captcha")
        assert (shown["width"], shown["height"], shown["typing"]) == (250, 150, True)
        time.sleep(0.5)
        run.tap(60, 20)
        for text in ("W8k-xy", "W8k-q!"):  # (typed again, as it was wrong)
            run.write(text)
        run.point(18, 68, True)
        for x in range(20, 240, 20):
            run.point(x, 68, True)
        run.point(240, 68, False)
        run.tap(50, 120)
        ended = run.next("ended")
        assert ended["how"] == "refused", ended.get("html")


def test_a_captcha_thats_typed_into_another_sites_frame(half, hosts):
    """Which can't be seen from the page: its plugin says so."""
    plugin = {**FORMS, "captcha": {"box": "#own", "typing": True}}
    plugin["steps"] = [{"refused": "Premium only"}]
    with half.run("https://media.test/framed", plugin, hosts.port) as run:
        assert run.next("captcha")["typing"] is True
        time.sleep(1)
        run.tap(60, 20)
        for text in ("7Kx", "7Kq"):  # (the second in place of the first)
            run.write(text)
        ended = run.next("ended")
    assert ended["how"] == "refused", ended.get("html")


def test_nothing_gets_at_a_browser_by_its_debugger(half, hosts):
    """Which put its extension in: nobody finds it any more, once that is."""
    code = "import pathlib; print(*pathlib.Path('/runs').glob('*/home/*'), sep='\\n')"
    with half.run("https://media.test/own", {**FORMS, "steps": []}, hosts.port) as run:
        run.next("opened")
        there = [path.rpartition("/")[2] for path in half.python(code).split()]
        assert "profile" in there and "debugger" not in there


def test_a_key_thats_held_down_isnt_repeated(half, hosts):
    """By its display: what's typed would have a letter more than once, if the machine stalls as
    its key is down."""
    code = """
import os
from Xlib.display import Display
shown = [Display(f":{name[1:]}") for name in os.listdir("/tmp/.X11-unix")]
print([one.get_keyboard_control().global_auto_repeat for one in shown])
"""
    with half.run("https://media.test/own", {**FORMS, "steps": []}, hosts.port) as run:
        run.next("opened")
        assert set(json.loads(half.python(code))) == {0}


def test_a_host_that_has_nothing_to_solve(half, hosts):
    """Its button is told from the others by its words; from its countdown on, nobody's needed."""
    steps = [
        {"name": "slow", "press": "button", "says": r"^slow\s+for free$"},
        {"wait": r"starts in (?<hours>\d+):(?<minutes>\d+):(?<seconds>\d+)", "alone": True},
    ]
    with half.run("https://media.test/alone", {**FORMS, "steps": steps}, hosts.port) as run:
        assert run.next("pressed")["step"] == "slow"
        wait = run.next("wait")
        assert (wait["seconds"], wait["alone"]) == (2, True)
        ended = run.next("ended")
    assert ended["how"] == "link" and "captcha" not in run.heard
    assert ended["link"]["url"] == "https://media.test/files/a0/part1.rar"


def test_its_screen_is_sent_as_it_changes_while_dl_ui_watches(half, hosts):
    """Firefox's window, bars and all, where its desktop put it: all of it first, with its mouse;
    then what changes, as the plugin presses its button; nothing more once dl-ui lets go of it, and
    the run goes on to its end."""
    steps = [
        {"name": "slow", "press": "button", "says": r"^slow\s+for free$"},
        {"wait": r"starts in (?<hours>\d+):(?<minutes>\d+):(?<seconds>\d+)", "alone": True},
    ]
    with half.run("https://media.test/alone", {**FORMS, "steps": steps}, hosts.port) as run:
        desktop = run.next("opened")["desktop"]
        wide = desktop["screen"][0] - desktop["left"] - desktop["right"]  # (its window)
        high = desktop["screen"][1] - desktop["top"] - desktop["bottom"]
        with run.watched() as screen:
            (whole,) = screen.next()
            width, height = screen.size
            assert whole == (0, 0, width, height) and (width, height) == (wide, high)
            assert screen.mouse and screen.mouse[0] < width and screen.mouse[1] < height
            pixels = screen.pixels
            colors = {bytes(pixels[i : i + 3]) for i in range(0, len(pixels), 4 * 1009)}
            assert len(colors) > 2  # (what Firefox drew, not a screen of one color)
            run.next("pressed")
            while not screen.next():  # (its mouse alone, as it goes to the button)
                pass
            assert screen.size == (width, height)
        ended = run.next("ended")
    assert ended["how"] == "link", ended.get("why")


def test_it_reports_its_containers_usage(half):
    """As dl-ui asks, for the Tasks window: the CPU time and memory of its own container (its
    cgroup's), the CPU time growing as it runs."""
    half.say(do="usage")
    first = half.usages.get(timeout=10)
    time.sleep(1)
    half.say(do="usage")
    second = half.usages.get(timeout=10)
    assert all(isinstance(first[key], int) and first[key] > 0 for key in ("cpu", "memory")), first
    assert second["at"] - first["at"] >= 1 and second["cpu"] >= first["cpu"], (first, second)


def test_a_file_the_plugin_doesnt_know_is_handed_over_as_asked_for(half, hosts):
    plugin = {"pages": SCRIPTED["pages"], "steps": [{"press": "a.btn-free"}]}
    with half.run("https://media.test/surprise", plugin, hosts.port) as run:
        ended = run.next("ended")
    link = ended["link"]
    assert ended["how"] == "link" and link["asked"]
    assert link["url"] == "https://media.test/get?id=7"
    # As it was asked for, so are what's handed over: each header, in its place
    asked = next(asked for asked in hosts.asked if asked.path == "/get?id=7")
    assert [tuple(header) for header in link["headers"]] == asked.headers


def test_a_link_thats_a_file_elsewhere(half, hosts):
    """Typed, it comes from no page of the host's: it's the file all the same."""
    with half.run("https://media.test/direct", SCRIPTED, hosts.port) as run:
        ended = run.next("ended")
    assert ended["how"] == "link", ended.get("why")
    assert ended["link"]["url"] == "https://ads.test/cdn/part9.rar" and ended["link"]["asked"]


def test_a_link_thats_said_to_come_from_a_page(half, hosts):
    """It's opened as one that was clicked there: that page, whole, is what its host and its own
    scripts are told, and what goes with a file's request. It's never asked for."""
    page = "https://forum.test/topic/12?page=3"
    with half.run("https://media.test/referrer", None, hosts.port, referer=page):
        assert found(hosts, "referrer") == {"referrer": page}
    said = dict(hosts.asked[0].headers)
    assert said["Referer"] == page
    assert (said["Sec-Fetch-Site"], said["Sec-Fetch-User"]) == ("cross-site", "?1")
    with half.run("https://media.test/direct", SCRIPTED, hosts.port, referer=page) as run:
        ended = run.next("ended")
    assert ended["how"] == "link", ended.get("why")
    assert dict(ended["link"]["headers"])["Referer"] == page
    assert {asked.host for asked in hosts.asked} == {"media.test", "ads.test"}


def test_a_secure_page_isnt_told_to_a_site_that_isnt(half):
    """As in any browser: nothing's said of a page of https:// to a site of http://."""
    told: queue.Queue = queue.Queue()

    class Site(http.server.BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            if self.path == "/a":
                told.put(self.headers.get("Referer"))
            self.send_response(200)
            self.send_header("Content-Type", "text/html")
            self.end_headers()

        def log_message(self, *args: object) -> None:
            pass

    with http.server.ThreadingHTTPServer(("127.0.0.1", 0), Site) as site:
        threading.Thread(target=site.serve_forever, daemon=True).start()
        for page, said in (("https://forum.test/a?b", None), ("http://forum.test/a?b",) * 2):
            with half.run("http://media.test/a", None, site.server_port, referer=page):
                assert told.get(timeout=60) == said
        site.shutdown()


def test_a_file_thats_a_forms_answer(half, hosts):
    """Its fields are handed over as Firefox sends them, and the host hasn't had them."""
    with half.run("https://media.test/form", FORMS, hosts.port) as run:
        ended = run.next("ended")
    link = ended["link"]
    assert ended["how"] == "link" and (link["method"], link["asked"]) == ("POST", False)
    assert not hosts.sent
    headers = dict(link["headers"])
    assert headers["Origin"] == "https://media.test"
    assert headers["Content-Type"] == "application/x-www-form-urlencoded"
    assert int(headers["Content-Length"]) == len(link["body"])
    assert fetched(link, hosts) == (200, FILE)
    given = [("op", "get"), ("name", "Café & co.rar"), ("7", "a"), ("op", "x")]
    assert sorted(parse_qsl(hosts.sent[0])) == sorted(given)


def test_a_host_goes_on_in_a_new_tab(half, hosts):
    """That's the run's then, its page asked for once, as that form does; what a frame of the page
    plays isn't the file."""
    with half.run("https://media.test/tab", FORMS, hosts.port) as run:
        assert run.next("wait")["seconds"] == 2
        solve(run, 302)
        solve(run, 400)
        ended = run.next("ended")
    assert ended["how"] == "link", ended.get("why")
    assert ended["link"]["url"] == "https://media.test/files/9f/part1.rar"
    pages = [(asked.verb, asked.path, dict(asked.headers)) for asked in hosts.asked]
    pages = [page for page in pages if page[1] in ("/tab", "/part1")]
    assert [page[:2] for page in pages] == [("GET", "/tab"), ("POST", "/part1"), ("POST", "/part1")]
    assert pages[1][2]["Referer"] == "https://media.test/tab"
    assert pages[1][2]["Sec-Fetch-Site"] == "same-origin"


def test_a_host_that_gets_in_the_way_is_got_past(half, hosts):
    """What Firefox asks for a page isn't over its buttons, nor is leaving one asked about; what a
    page itself says or asks in a box is answered with OK. A tab that the host's own address opens
    for an ad is closed, whichever way it's led there, and the run goes on where it was; its own
    tab, led to an ad, is gone back from, whatever that ad does about it. (``hosts.PUSHY``)"""
    steps = [{"refused": "Premium only"}]
    steps += [{"name": name, "press": f"#{name}"} for name in ("first", "second")]
    plugin = {"pages": SCRIPTED["pages"], "steps": steps}
    with half.run("https://media.test/pushy", plugin, hosts.port) as run:
        pressed = [run.next("pressed")["step"] for _ in range(4)]
        assert run.next("ended")["how"] == "refused"
    assert pressed == ["first", "second"] * 2
    assert [seen["url"] for seen in run.recorded if seen["k"] == "ad"] == ["https://ads.test/"] * 2


def test_by_hand_a_site_that_only_led_to_the_host_opens_no_tab(half, hosts):
    """A link that came by way of another site's: that one's pop-ups are closed, as any other's, and
    so is one by the host's own address that leads there. The user is where they were."""
    with half.run("https://ads.test/hop", None, hosts.port) as run:
        desktop = run.next("opened")["desktop"]
        places = found(hosts, "at")
        assert run.seen("page")["url"] == "https://media.test/tabs"
        for button, url in (("download", "brief"), ("out", "")):
            time.sleep(0.5)
            run.click(*middle(desktop, places["at"], places[button]))
            assert run.seen("ad", "page")["url"] == f"https://ads.test/{url}"
        fields(run, middle(desktop, places["at"], places["name"]))
        run.click(*middle(desktop, places["at"], places["picture"]))
        assert run.seen("ad", "page")["url"] == "https://media.test/tabs"


def test_one_captcha_after_another_on_a_page(half, hosts):
    """The answer to the first isn't one to the second, which has the user's time anew."""
    steps = [{"refused": "Premium only"}, {"press": "#btn_download"}]
    plugin = {"pages": SCRIPTED["pages"], "captcha": {"within": 60}, "steps": steps}
    with half.run("https://media.test/both", plugin, hosts.port) as run:
        solve(run, 300)
        solve(run, 302)
        solve(run, 400)
        ended = run.next("ended")
        assert ended["how"] == "refused", ended.get("html")


def test_a_host_says_why_there_is_no_file(half, hosts):
    ends = {
        ("later", "SCRIPTED"): {"how": "limit", "seconds": 7200},
        ("waiting", "FORMS"): {"how": "limit", "seconds": 5025},
        ("gone", "SCRIPTED"): {"how": "gone", "text": "File not found"},
        ("premium", "FORMS"): {"how": "refused", "text": "Premium only"},
        ("taken", "THERE"): {
            "how": "limit",
            "seconds": 5400,
            "text": "You have to wait 1 hour, 30 minutes till the next download",
        },
        ("times", "SPACED"): {
            "how": "limit",
            "seconds": 5400,
            "text": "Come back in 1 hour, 30 minutes",
        },
    }
    # What's looked for in one element, and is elsewhere on the page alone, isn't there; nor is a
    # limit there taken for a countdown
    steps = [
        {"gone": "Free download", "in": "#sorry"},
        {"wait": "wait", "in": "#sorry"},
        {"limit": "You have to wait", "in": "p"},
    ]
    plugins = {"SCRIPTED": SCRIPTED, "FORMS": FORMS, "THERE": {**FORMS, "steps": steps}}
    plugins["SPACED"] = {**FORMS, "steps": [{"limit": "Come back in", "in": "#two"}]}
    for (path, plugin), expected in ends.items():
        with half.run(f"https://media.test/{path}", plugins[plugin], hosts.port) as run:
            ended = run.next("ended")
        assert {key: ended.get(key) for key in expected} == expected and "wait" not in run.heard


def test_a_captcha_answered_too_late_isnt_sent(half, hosts):
    """The browser's gone before its page could send anything."""
    plugin = {**SCRIPTED, "captcha": {"within": 3}}
    with half.run("https://media.test/download/captcha", plugin, hosts.port) as run:
        assert run.next("captcha")["seconds"] <= 3
        ended = run.next("ended", timeout=20)
    assert ended["how"] == "late"
    assert [asked.verb for asked in hosts.asked if asked.verb == "POST"] == []


def test_a_page_that_no_step_is_for_is_sent_back(half, hosts):
    """With its address, its source and a picture: what its plugin is mended by. Of one that has
    a lot to it, in letters that take more than a byte, as much as can be told."""
    with (
        half.run("https://media.test/new", SCRIPTED, hosts.port) as run,
        half.run("https://media.test/huge", SCRIPTED, hosts.port) as other,
    ):
        for one, path in ((run, "new"), (other, "huge")):
            ended = one.next("ended", timeout=90)
            assert ended["how"] == "failed" and "no plugin step matched this page" in ended["why"]
            page = {"address": f"https://media.test/{path}", "title": "part1.rar", "status": 200}
            assert ended["page"] == page
            assert "<p>We have a new design</p>" in ended["html"]
            picture = Image.open(io.BytesIO(base64.b64decode(ended["picture"])))
            assert picture.size[0] >= 1366
    assert 2 << 20 < len(json.dumps(ended["html"], ensure_ascii=False).encode()) <= 3 << 20


# A wall over its button, which no step is for (held.html): stuck, at the button
HELD = {**FORMS, "steps": [FORMS["steps"][1], {"name": "free", "press": "#free"}]}


def found(hosts, key: str, test=lambda _: True, timeout: float = 30) -> dict:
    """What a page of the tests' own sends next that has ``key``, as ``test`` has it."""
    until = time.monotonic() + timeout
    while True:
        said = hosts.found.get(timeout=max(0.1, until - time.monotonic()))
        if key in said and test(said[key]):
            return said


def middle(desktop: dict, at: list, box: list) -> tuple[int, int]:
    """Where an element's middle is (by where its page found it), on Firefox's window, as sent."""
    inner_x, inner_y, ratio = at
    left, top = (desktop["left"], desktop["top"]) if desktop["x11"] else (0, 0)
    x, y, width, height = box
    across = round((inner_x + x + width / 2) * ratio) - left
    return across, round((inner_y + y + height / 2) * ratio) - top


def fields(run, where: tuple[int, int]) -> None:
    """Till where a page's text fields are is told, one of them there."""
    x, y = where
    while not any(
        left <= x < left + width and top <= y < top + height
        for left, top, width, height in run.next("fields")["boxes"]
    ):
        pass


def marks(run) -> list[dict]:
    """What's to be outlined on a run's page, as it's told next that there's anything."""
    while not (told := run.next("marks")["marks"]):
        pass
    return told


def test_a_run_its_plugin_gets_stuck_in_is_held_and_taken_over_to_its_file(half, hosts):
    """Told to hold it, dl-ui's told how it is, as it would be of its failure, and it waits. The
    user's hand goes to it anywhere on its window, as a person's; where its text fields are is told
    as they come; and its file's request ends it, as ever."""
    with half.run("https://media.test/held", HELD, hosts.port, hold=True) as run:
        desktop = run.next("opened")["desktop"]
        places = found(hosts, "at")
        stuck = run.next("stuck", timeout=60)
        assert stuck["why"] == "free: another element covers it"
        page = {"address": "https://media.test/held", "title": "part1.rar", "status": 200}
        assert stuck["page"] == page and "Accept all" in stuck["html"]
        assert Image.open(io.BytesIO(base64.b64decode(stuck["picture"]))).size[0] >= 1366
        run.click(*middle(desktop, places["at"], places["accept"]))
        found(hosts, "accepted")
        code = middle(desktop, places["at"], places["code"])
        fields(run, code)  # (none, while the wall was over it)
        run.click(*code)
        found(hosts, "focused")
        run.key("a")
        run.type("7Kq")
        found(hosts, "typed", lambda value: value == "a7Kq")
        run.key("Backspace")
        found(hosts, "typed", lambda value: value == "a7K")
        run.key("a", ctrl=True)
        run.type("x")
        found(hosts, "typed", lambda value: value == "x")
        run.key("Enter")
        assert found(hosts, "entered")["entered"] == "x"
        run.wheel(code[0], code[1] + 200, 3)
        found(hosts, "scrolled", lambda y: y > 0)
        run.wheel(code[0], code[1] + 200, -20)
        found(hosts, "scrolled", lambda y: y == 0)
        run.click(*middle(desktop, places["at"], places["free"]))
        ended = run.next("ended")
    assert (ended["how"], ended["link"]["url"]) == ("link", "https://media.test/files/hd/part1.rar")
    assert "pressed" not in run.heard


def test_taken_over_its_plugin_presses_nothing_and_its_hosts_word_ends_it(half, hosts):
    """On the page the user goes to, as on the one it was stuck at: nothing's pressed there, nor
    scrolled to, where its text fields are is told; and the host's word that there's no file now
    ends it."""
    with half.run("https://media.test/held", HELD, hosts.port, hold=True) as run:
        desktop = run.next("opened")["desktop"]
        places = found(hosts, "at")
        run.next("stuck", timeout=60)
        run.click(*middle(desktop, places["at"], places["accept"]))
        found(hosts, "accepted")
        run.click(*middle(desktop, places["at"], places["mirror"]))
        mirror = found(hosts, "later")
        fields(run, middle(desktop, mirror["at"], mirror["name"]))  # (said only once it's theirs)
        run.click(*middle(desktop, mirror["at"], mirror["later"]))
        ended = run.next("ended")
    assert (ended["how"], ended["seconds"]) == ("limit", 120) and "wait 2 minutes" in ended["text"]
    assert "pressed" not in run.heard
    while not hosts.found.empty():
        said = hosts.found.get_nowait()
        assert "pressed" not in said and "scrolled" not in said, said


def test_a_profiles_browser_is_the_users_from_a_blank_page_its_address_bar_a_field(half, hosts):
    """No link, no plugin: Firefox's address bar is the first of its text fields from the start, and
    what's typed there is gone to. A file's request is stopped there, as ever, and ends nothing; a
    page's text fields come after the bar. It's over once dl-ui ends it."""
    with half.run(None, None, hosts.port, browse=True) as run:
        desktop = run.next("opened")["desktop"]
        boxes = run.next("fields")["boxes"]
        assert len(boxes) == 1  # (its page is blank)
        x, y, width, height = bar = boxes[0]
        run.click(x + width // 2, y + height // 2)
        run.type("https://ads.test/cdn/part9.rar\n")
        until = time.monotonic() + 30
        while not any(asked.path == "/cdn/part9.rar" for asked in hosts.asked):
            assert time.monotonic() < until, "the file was never asked for"
            time.sleep(0.05)
        run.click(x + width // 2, y + height // 2)
        run.type("https://media.test/held\n")
        places = found(hosts, "at")
        run.click(*middle(desktop, places["at"], places["accept"]))
        found(hosts, "accepted")
        code = middle(desktop, places["at"], places["code"])
        while True:  # (till the page's field is told, after the bar: as it comes, not 45 s on)
            boxes = run.next("fields", timeout=30)["boxes"]
            if any(
                left <= code[0] < left + width and top <= code[1] < top + height
                for left, top, width, height in boxes[1:]
            ):
                break
        assert boxes[0] == bar
        run.end()
        assert run.next("ended")["how"] == "stopped"
    assert "link" not in run.heard and "pressed" not in run.heard


def test_a_profiles_browser_leaves_its_users_tabs_alone(half, hosts):
    """A link that opens in a tab of its own, an ad over that, which closes itself: the others stay,
    and the text fields told are those of the one in view."""
    with half.run(None, None, hosts.port, browse=True) as run:
        desktop = run.next("opened")["desktop"]
        (bar,) = run.next("fields")["boxes"]

        def told(where: tuple[int, int]) -> None:
            while run.next("fields")["boxes"] != [bar]:  # (the last one's are gone)
                pass
            fields(run, where)

        run.click(bar[0] + bar[2] // 2, bar[1] + bar[3] // 2)
        run.type("https://media.test/tabs\n")
        places = found(hosts, "at")
        name, picture, download, leave = (
            middle(desktop, places["at"], places[thing])
            for thing in ("name", "picture", "download", "leave")
        )
        fields(run, name)
        run.click(*picture)
        found(hosts, "at")
        told(name)
        run.click(*download)
        told(name)  # (the ad has come and gone)
        run.click(*leave)
        told(name)  # (the album's)
        run.end()
        assert run.next("ended")["how"] == "stopped"


def test_a_download_done_by_hand_is_recorded_and_its_plugin_does_it_again(half, hosts):
    """No plugin: the user's from the start. A pop-up is closed before it's asked for, and opened
    after all as they want it; what they point at is told, and so is what may be a limit, and the
    countdown. What's recorded of what they do, up to the file's request, makes a plugin that gets
    there by itself."""
    link = "https://media.test/taken"
    recording = Recording(link)
    with half.run(link, None, hosts.port) as run:
        desktop = run.next("opened")["desktop"]
        places = found(hosts, "#free")
        x, y = middle(desktop, places["at"], places["#sorry"])
        *_, width, height = places["#sorry"]
        box = [x - width // 2, y - height // 2, width, height]
        sentence = "You have to wait 1 hour, 30 minutes till the next download"
        sorry = {"box": box, "text": sentence, "seconds": 5400, "by": "#sorry"}
        assert run.read(x - 200, y + 8) == sorry
        assert run.read(x - 200, y + 500) is None  # (nothing's there)
        assert marks(run) == [{"as": "limit", **sorry}]
        run.click(*middle(desktop, places["at"], places[".close-offer"]))
        ad = run.seen("ad")
        found(hosts, "closed")
        assert ad["url"] == "https://ads.test/brief"
        assert not [asked for asked in hosts.asked if asked.host == "ads.test"]
        run.open(ad["url"])
        assert run.seen("page")["url"] == ad["url"]  # (it closes itself then)
        while run.read(x - 200, y + 8) != sorry:
            time.sleep(0.5)
        run.click(*middle(desktop, places["at"], places["#free"]))
        places |= found(hosts, ".get-link")
        time.sleep(0.5)  # (nobody presses what's only just there)
        run.click(*middle(desktop, places["at"], places[".get-link"]))  # (on an ad's layer)
        assert run.seen("ad")["url"] == "https://more-ads.test/win"
        time.sleep(0.5)
        run.click(*middle(desktop, places["at"], places[".get-link"]))
        ended = run.next("ended")
        for said in run.recorded:
            assert recording.add(said) is not None, said
    assert (ended["how"], ended["link"]["url"]) == ("link", "https://media.test/files/tk/part1.rar")
    page = next(one for one in recording.requests if one.asked.url == link)
    assert page.answered.status == 200 and b"Free users" in page.body
    file = ended["link"]["url"]
    learned = learn(recording, file)
    assert [(part.says, part.note) for part in learned.parts if part.tag == "out"] == [
        ("“Get link (2 MB)”", "Opened an ad")
    ]
    states = [
        attributes.get("data-state")
        for event in recording.events
        for _, _, attributes in getattr(event, "nodes", {}).values()
        if attributes.get("id") == "free"
    ]
    assert states == [None, "counting"]  # (told again, once it's another)
    text = new(learned).text
    made = json.loads(text)
    assert [step["name"] for step in made["steps"]] == [
        *("close offer", "countdown", "get link", "free download")
    ], text
    assert made["steps"][2] == {"name": "get link", "press": "button.get-link", "says": "^Get link"}
    assert made["title"] == "h1.file-name" and made["alone"] is True
    assert check(recording, made, file).why is None
    by_itself = Recording(link)
    with half.run(link, {k: v for k, v in made.items() if k not in OURS}, hosts.port) as run:
        assert run.next("pressed")["step"] == "close offer"  # (an icon: its words aren't on it)
        assert run.next("pressed")["step"] == "free download"
        assert run.next("wait")["seconds"] == 3
        ended = run.next("ended")
        for said in run.recorded:
            assert by_itself.add(said) is not None, said
    assert (ended["how"], ended["link"]["asked"]) == ("link", False)
    asked = [request for request in by_itself.requests if request.asked.type == "main_frame"]
    assert asked and not any(request.sent or request.body for request in asked)
    done = check(by_itself, made, file)
    assert (done.why, done.way) == (None, ["free download", "get link"])


def test_what_a_page_has_is_read_as_a_person_would_and_marked(half, hosts):
    """However it says how long something is; and a countdown's told as it goes. What the user says
    that an element is, is recorded with where it is: a captcha that nothing's known of, say."""
    with half.run("https://media.test/times", None, hosts.port) as run:
        desktop = run.next("opened")["desktop"]
        places = found(hosts, "times")
        for box, text, seconds in places["times"]:
            said = run.read(*middle(desktop, places["at"], box))
            assert (said["text"], said["seconds"]) == (text, seconds)
        x, y, width, height = places["second"]  # (beside it: of two lines, the one that's there)
        said = run.read(*middle(desktop, places["at"], [x + 600, y, width, height]))
        assert (said["text"], said["by"]) == ("Come\u00a0back in 1\u00a0hour, 30 minutes", "#two")
        count = run.seen("count")
        assert (count["from"], count["by"], count.get("marked")) == (90, "#left", None)
        (mark,) = marks(run)
        assert mark["as"] == "count" and 80 < mark["seconds"] < 90
        x, y = middle(desktop, places["at"], places["left"])
        left, top, width, height = mark["box"]
        assert left <= x < left + width and top <= y < top + height
        assert run.read(*middle(desktop, places["at"], places["puzzle"]))["text"] is None
        run.mark("captcha")
        assert run.seen("mark")["up"][0]["by"] == "body > :nth-child(10)"  # (it has no name)
        assert run.read(x, y)["by"] == "#left"
        run.mark("count")
        assert run.seen("count")["marked"] is True
        run.end()
        assert run.next("ended")["how"] == "stopped"


def test_a_page_that_says_that_there_is_no_file_is_told_of(half, hosts):
    """With where it says so, for the user to confirm it. A limit is one though it counts down: it's
    for longer than anybody waits there."""
    for page, kind, text in (("gone", "gone", "File not found"), ("clock", "limit", "1:05:0")):
        with half.run(f"https://media.test/{page}", None, hosts.port) as run:
            (mark,) = marks(run)
        assert mark["as"] == kind and text in mark["text"] and mark["box"]
        assert mark["seconds"] is None if kind == "gone" else 3900 < mark["seconds"] < 3909
        assert mark["by"] == "body > :nth-child(1)"  # (it has no name)


def test_what_goes_wrong_is_said(half, hosts):
    """A host that can't be reached; a plugin that isn't one; what isn't a link; a browser that
    ends by itself."""
    with half.run("https://nowhere.test/a", SCRIPTED, hosts.port) as run:
        assert "cannot be reached" in run.next("ended")["why"]
    broken = {**SCRIPTED, "file": ["("]}
    with half.run("https://media.test/new", broken, hosts.port) as run:
        assert "an invalid pattern" in run.next("ended")["why"]
    with half.run("https://media.test/new", {"steps": []}, hosts.port) as run:
        assert "pages" in run.next("ended")["why"]
    with half.run("file:///etc/passwd", SCRIPTED, hosts.port) as run:
        assert "link" in run.next("ended")["why"]
    with half.run("https://media.test/new", SCRIPTED, hosts.port) as run:
        run.next("opened")
        half.python(
            "import os, pathlib as p\n"
            "for f in p.Path('/proc').glob('[0-9]*/comm'):\n"
            "    if f.read_text() == 'Xvfb\\n': os.kill(int(f.parts[2]), 9)"
        )
        assert "exited unexpectedly" in run.next("ended", timeout=20)["why"]


def test_its_health_says_whether_dl_ui_can_use_it(half):
    """The image checks that by itself: well while it's connected to dl-ui, else why not."""

    def health(container: str) -> tuple[int, str]:
        check = ["docker", "exec", container, *how[1:]]
        done = subprocess.run(check, capture_output=True, text=True)
        return done.returncode, done.stdout.strip()

    how = json.loads(docker("inspect", "-f", "{{json .Config.Healthcheck.Test}}", half.container))
    assert how[0] == "CMD" and health(half.container) == (0, "ok")
    alone = docker("run", "-d", *SEALED, half.image)  # (no dl-ui there)
    try:
        until = time.monotonic() + 30
        while (said := health(alone)) != (1, "Not connected to dl-ui"):
            assert time.monotonic() < until and said[0] == 1, said
            time.sleep(0.5)
    finally:
        docker("rm", "-f", alone)


def test_dl_ui_goes_away_and_comes_back(half, hosts):
    """Its browsers end with it; the container greets it again."""
    with half.run("https://media.test/new", SCRIPTED, hosts.port) as run:
        run.next("opened")
        half.hang_up()
        assert half.greetings.get(timeout=30) == half.hello
        assert (
            json.loads(half.python("import json, os; print(json.dumps(os.listdir('/runs')))")) == []
        )
        run.heard.append("ended")
