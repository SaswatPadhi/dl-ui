"""Plugins learned from downloads that the user did by hand (filehosts/recording.py, learning.py and
proposals.py), on what a browser tells of them (tests/support/recorded.py)."""

from __future__ import annotations

import base64
import json
import re
from typing import Any
from urllib.parse import quote_plus

import pytest

from dlui.filehosts import recording
from dlui.filehosts.hosts import Host, python_pattern
from dlui.filehosts.learning import Learned, meaning, seconds
from dlui.filehosts.proposals import extended, new
from dlui.filehosts.recording import Recording
from tests.support.recorded import FILE, LINK, Told


def steps(learned: Learned) -> list[dict[str, Any]]:
    return [{k: v for k, v in step.does.items() if k != "name"} for step in learned.steps]


def parts(learned: Learned) -> list[tuple[str, str, str | None]]:
    return [(part.says, part.tag, part.note) for part in learned.parts]


def test_what_led_to_the_file_is_told_from_what_did_nothing():
    """A wrong turn, an ad on a button and a layer with one, a press that did nothing: none of them
    is in it, and each says why. A button that came later goes before the one it came of; the
    countdown between two is in it; a notice over the page is closed first."""
    told = Told()
    told.page(LINK, premium="Fast download", free="Free download", ok="Accept all", ad="Get it now")
    told.closes("ok")
    told.ad("ad")
    told.press("premium")
    told.page("https://vault.example/premium", pay="Pay")
    told.press("pay")
    told.t += 6000
    told.page(LINK, premium="Fast download", free="Free download")
    told.press("free")
    told.counts(30)
    told.shows(30_000, get="Get link")
    told.press("get")
    told.page("https://vault.example/ready", file="Download file", ad="You won")
    told.press("file")
    told.ad("ad")
    learned = told.learned()
    assert steps(learned) == [
        {"close": "#ok"},
        {"wait": r"Please wait (?<seconds>\d+) seconds?"},
        {"press": "#file"},
        {"press": "#get"},
        {"press": "#free"},
    ]
    assert [step.why for step in learned.steps if step.about == "pressed"] == [
        "3. You pressed “Download file”",
        "2. You pressed “Get link”",
        "1. You pressed “Free download”",
    ]
    assert learned.captcha is None
    assert parts(learned) == [
        ("“Accept all”", "close", "Took away what covered the page"),
        ("“Get it now”", "out", "Only opened an ad"),
        ("“Fast download”", "out", "Led to /premium, and you came back"),
        ("“Pay”", "out", "Nothing came of it"),
        ("“Free download”", "step", None),
        ("Counted down from 30 s", "count", None),
        ("“Get link”", "step", None),
        ("“Download file”", "step", None),
        ("“You won”", "out", "Only opened an ad"),
        ("Night.Sky.mkv", "file", None),
    ]


def test_an_icon_and_an_ads_empty_layer_are_told_by_what_they_are():
    told = Told()
    told.page(LINK, layer="", icon="", free="Free download")
    told.press("layer", under="Free download\n2 GB")
    for size in ([1200, 800], [24, 24]):
        n = told.number("icon")
        told.press("icon", up=[{"n": n, "size": size, "over": False}])
    told.press("free")
    assert [part.says for part in told.learned().parts][:3] == [
        *("“Free download”", "An empty part of the page", "An icon")
    ]


def test_the_user_has_the_last_word_on_what_each_was():
    """A step more, one less; one that only closes something, or a captcha's button; a countdown
    that isn't to be waited for. What they said has no other reason."""
    told = Told()
    told.page(LINK, more="Show more", ok="Got it", free="Free download")
    more, ok, free = told.press("more"), told.press("ok"), told.press("free")
    count = told.counts(5)
    told.shows(5000, get="Get link")
    get = told.press("get")
    as_it_is = told.learned()
    assert [step["press"] for step in steps(as_it_is) if "press" in step] == ["#get", "#free"]
    form = {"by": "#ask", "size": [300, 200], "over": False}
    told.recording.events[get].up.append(type(told.recording.events[get].up[0])(n=9, **form))
    learned = told.learned(tags={more: "step", ok: "close", get: "captcha", count: "out"})
    assert steps(learned) == [{"close": "#ok"}, {"press": "#free"}, {"press": "#more"}]
    assert (learned.captcha, learned.box) == ("pressed “Get link”", "#ask")
    assert parts(learned)[:-1] == [
        ("“Show more”", "step", None),
        ("“Got it”", "close", None),
        ("“Free download”", "step", None),
        ("Counted down from 5 s", "out", None),
        ("Pressed “Get link”", "captcha", None),
    ]
    assert [part.id for part in learned.parts] == [more, ok, free, count, get, None]
    assert steps(told.learned(tags={free: "out"})) == steps(as_it_is)[:-1]


def test_a_captcha_of_the_hosts_own_is_shown_by_whats_around_it():
    """Pictures pressed, or letters typed, near a button since the last that was pressed: its box is
    the smallest part of the page that has them all, or of a big one, the parts in it. None of those
    presses is a step; a countdown after it needs nobody."""
    for wide, box in ((300, "#tiles"), (900, "#tiles img, #tiles canvas, #tiles button")):
        told = Told()
        told.page(LINK, free="Free download")
        told.press("free")
        told.shows(500, first="", second="", send="Verify")
        within = [{"n": 90, "size": [wide, 200], "over": False, "by": "#tiles"}]
        for name in ("first", "second"):
            told.press(
                name, picture=True, within=[{"n": 80, "size": [9, 9], "over": False}, *within]
            )
        sent = told.press("send", within=within)
        told.counts(60, line="01:00")
        told.shows(60_000, get="Get link")
        told.press("get")
        learned = told.learned()
        assert learned.captcha == "pressed 2 pictures, then “Verify”"
        assert ("Pressed 2 pictures, then “Verify”", "captcha", None) in parts(learned)
        assert json.loads(new(learned).text)["captcha"] == {"box": box}
        assert steps(learned) == [
            {"wait": r"(?<minutes>\d+):(?<seconds>\d+)", "alone": True},
            {"press": "#get"},
            {"press": "#free"},
        ]
        # If the user says that it's no captcha, its pictures are theirs to tell too
        again = [part[:2] for part in parts(told.learned(tags={sent: "step"}))]
        assert again[1:4] == [("An icon", "out"), ("An icon", "out"), ("“Verify”", "step")]
    told = Told()
    told.page(LINK, send="Go")
    form = [{"n": 90, "size": [300, 200], "over": False, "by": "#ask"}]
    told.say("typed", n=70, name="code", type="text", by="#code", up=[*form, *form])
    told.press("send", within=form)
    learned = told.learned()
    assert (learned.captcha, learned.box) == ("typed letters, then “Go”", "#ask")


def test_a_host_with_a_long_name_has_a_plugin_too():
    told = Told(f"https://{'a' * 63}.example/f/9k2m7x4t1q")
    told.page(told.recording.link, free="Free download")
    told.press("free")
    assert Host.made("a", json.loads(new(told.learned()).text)).name == "A" + "a" * 39


def test_a_captcha_thats_known_by_its_frame_needs_no_box():
    told = Told()
    told.page(LINK, free="Free download")
    told.press("free")
    told.say("captcha", 2000, kind="Turnstile")
    told.say("captcha", 9000, kind="Turnstile", answered=True)
    told.counts(5, line="Wait {} sec")
    told.t += 5000
    learned = told.learned()
    made = json.loads(new(learned).text)
    assert "captcha" not in made and "alone" not in made
    assert steps(learned) == [
        {"wait": r"Wait (?<seconds>\d+) secs?", "alone": True},
        {"press": "#free"},
    ]


def test_what_a_plugin_did_or_has_isnt_learned_again():
    """All of what came before it was the user's, and a press on what it would press: they're fixed
    as they are, and count among the steps."""
    told = Told()
    told.page(LINK, free="Free download")
    told.press("free")
    told.counts(60)
    told.shows(60_000, get="Get link")
    told.recording.handed("")
    told.press("get", known="get")
    told.shows(500, next="Next")
    told.press("next")
    told.shows(500, end="Finish")
    told.press("end")
    learned = told.learned(tags=dict.fromkeys(range(told.recording.mine), "out"))
    assert [step.why for step in learned.steps] == [
        *("4. You pressed “Finish”", "3. You pressed “Next”")
    ]
    assert [(part.tag, part.note, part.fixed) for part in learned.parts] == [
        ("step", "Done by the plugin", True),
        ("count", None, True),
        ("step", "In the plugin already", True),
        ("step", None, False),
        ("step", None, False),
        ("file", None, True),
    ]


@pytest.mark.parametrize(
    ("link", "others", "strangers"),
    [
        (
            "https://www.vault.example/f/9k2m7x4t1q/Night.Sky.mkv.html",
            ["http://vault.example/f/ab12cd34ef", "https://eu.vault.example/f/0000000000/a.zip"],
            [
                "https://vault.example/faq",
                "https://other.example/f/9k2m7x4t1q",
                "https://x.example",
            ],
        ),
        (
            "https://vault.example/9k2m7x4t1q.html",
            ["https://vault.example/ab12cd34ef.html", "https://vault.example/00000000ef/"],
            ["https://vault.example/login", "https://vault.example/f/9k2m7x4t1q"],
        ),
        (
            "https://vault.example/file/KdRtPqWs",
            ["https://vault.example/file/XxYyZzAa"],
            ["https://vault.example/file/", "https://vault.example/help/KdRtPqWs"],
        ),
        (
            "https://vault.example/d.php?f=9k2m7x4t&lang=en",
            ["https://vault.example/d.php?lang=de&f=00000000"],
            ["https://vault.example/d.php?lang=german12", "https://vault.example/e?f=9k2m7x4t"],
        ),
    ],
)
def test_the_links_of_a_host_are_told_by_one(link, others, strangers):
    """By what tells its file from the others: so two links to one file are the same, too."""
    told = Told(link)
    told.page(link, free="Free download")
    told.press("free")
    host = Host.made("vault", json.loads(new(told.learned()).text))
    ids = {(host.of(url) or {}).get("id") for url in (link, *others)}
    assert len(ids) == len(others) + 1 and None not in ids
    assert [url for url in strangers if host.of(url)] == []


@pytest.mark.parametrize(
    ("file", "pattern"),
    [
        ("https://fs12.vault.example/x/a.zip", r"^https?://fs\d+\.vault\.example/"),
        ("https://a1.cdn.example/9f/a.zip", r"^https?://([\w-]+\.)*cdn\.example/"),
        ("https://vault.example/get/9f/a.zip", r"^https?://[^/]+/get/"),
        ("https://vault.example/f/get?token=1f", r"[?&]token="),
        ("https://vault.example/f/9k2m7x4t1q/a.zip", None),
    ],
)
def test_a_files_address_is_told_from_the_pages(file, pattern):
    told = Told()
    told.page(LINK, free="Free download")
    told.ask("https://cdn.example.org/ad?get=1", "sub_frame")
    told.press("free")
    learned = told.learned(file)
    assert learned.file_pattern == pattern
    assert json.loads(new(learned).text).get("file") == ([pattern] if pattern else None)


@pytest.mark.parametrize(
    ("sentence", "wait", "others"),
    [
        ("Wait 90 seconds", 90, {"wait 1 second": 1}),
        ("Delay must be not less than 120 min.", 7200, {"Delay must be not less than 1 min.": 60}),
        (
            "You have to wait 1 hour, 23 minutes, 45 seconds till next download",
            5025,
            {"You have to wait 5 minutes, 1 second till next download": 301},
        ),
        ("Next one in 01:30:00 (your IP: 203.0.113.9)", 5400, {
            "Next one in 00:10 (your IP: 198.51.100.200)": 10,
        }),
        ("Come back in 2h 5m", 7500, {"Come back in 2h ": 7200}),
        ("Try again tomorrow", None, {}),
    ],
)  # fmt: skip
def test_a_limits_sentence_says_how_long_the_next_time_too(sentence, wait, others):
    step = meaning("limit", sentence)
    pattern = step.does["limit"]
    assert seconds(pattern, sentence) == wait
    assert {text: seconds(pattern, text) for text in others} == others
    assert re.search(python_pattern(pattern), sentence, re.I)


def test_what_else_a_page_can_mean():
    gone = meaning("gone", "File 12 was removed (404)")
    assert gone.does == {"name": "file removed", "gone": r"File \d+ was removed \(\d+\)"}
    assert meaning("refused", "Premium only").does["refused"] == "Premium only"


PLUGIN = """{
  "name": "Vault",
  "links": "^https?://vault\\\\.example/",
  "pages": "^https?://vault\\\\.example/",
  "file": ["^https?://fs\\\\d+\\\\.vault\\\\.example/"],
  "steps": [
    {"gone": "File not found"},
    {"name": "free", "press": "#free"}
  ],
  "notes": "Mine: \\"steps\\" are from May"
}
"""


def stuck(file: str = FILE) -> Learned:
    """What was done on a page that the plugin got stuck on, up to the file."""
    told = Told()
    told.page(LINK, ok="Accept all", free="Free download", slow="Slow download")
    told.closes("ok")
    told.press("slow", within=[{"n": 91, "size": [300, 200], "over": False, "by": "#ask"}])
    told.recording.events.insert(-1, told.recording.add({
        "k": "typed", "t": told.t - 200, "doc": told.doc, "n": 70, "type": "text", "by": "#code",
        "up": [{"n": n, "size": [9, 9], "over": False} for n in (70, 91)],
    }))  # fmt: skip
    told.page("https://mirror.example/get", get="Get it")
    told.press("get")
    return told.learned(file)


def test_a_plugin_that_got_stuck_gets_what_it_lacked_and_loses_nothing():
    """Each line that was there is there still, as it was written; what closes something goes before
    its steps, and so does what the user said that a page means; the rest after them."""
    learned = stuck("https://cdn.example/a/Night.Sky.mkv")
    said = [meaning("limit", "Wait 5 min")]
    made = extended(PLUGIN, learned, said)
    assert made is not None
    given, now = json.loads(PLUGIN), json.loads(made.text)
    assert [step.get("name") for step in now["steps"]] == [
        *("download limit", "accept all", None, "free", "get it")
    ]
    assert re.search(now["pages"], "https://mirror.example/get") and re.search(now["pages"], LINK)
    assert now["file"] == [*given["file"], r"^https?://([\w-]+\.)*cdn\.example/"]
    assert now["captcha"] == {"box": "#ask"}
    assert (now["notes"], now["links"]) == (given["notes"], given["links"])
    before = [line.rstrip(",") for line in PLUGIN.split("\n")]
    after = [line.rstrip(",") for line in made.text.split("\n")]
    changed = [line for line in before if line not in after]
    assert [line.split('"')[1] for line in changed] == ["pages", "file"]  # (longer now)
    assert [line for line in after if line in before] == [li for li in before if li not in changed]
    new_ones = [after[n - 1].split('"')[1] for n in made.added]
    assert new_ones == ["pages", "file", "captcha", *["name"] * 3]
    abouts = ["file", "captcha", "said", "closed", "pressed"]
    assert [(note["line"], note["about"]) for note in made.notes] == [
        *zip(made.added[1:], abouts, strict=True)
    ]
    assert extended(made.text, learned, said) is None  # (it lacks nothing now)


def test_a_plugin_on_one_line_is_added_to_too():
    text = json.dumps(json.loads(PLUGIN))
    made = extended(text, stuck())
    assert made is not None and made.text.count("\n") == 0
    assert [step.get("name") for step in json.loads(made.text)["steps"]] == [
        *("accept all", None, "free", "get it")
    ]
    for empty in ('{"steps": []}', '{"steps":[ ]}'):
        made = extended(empty, None, [meaning("gone", "Not here")])
        assert made is not None
        assert json.loads(made.text)["steps"] == [{"name": "file removed", "gone": "Not here"}]


def test_a_file_that_isnt_a_plugin_isnt_added_to():
    for text in ("", "[]", "{}", '{"steps": 1}', '{"steps": [}'):
        assert extended(text, stuck()) is None


# --- the recording --------------------------------------------------------------------------------


def test_what_isnt_as_it_should_be_isnt_recorded(monkeypatch):
    one = Recording(LINK)
    page = {"k": "page", "t": 1, "doc": "d", "tab": 1, "url": LINK}
    for wrong in (
        None,
        [],
        "page",
        {**page, "k": "else"},
        {**page, "tab": None},
        {**page, "url": "x" * 30_000},
        {key: value for key, value in page.items() if key != "t"},
        {"k": "look", "t": 1, "doc": "d", "on": list(range(500)), "fresh": {}},
        {"k": "body", "t": 1, "id": "1", "body": "not base64!"},
    ):
        assert one.add(wrong) is None, wrong
    assert one.add(page) is not None and len(one.events) == 1
    monkeypatch.setattr(recording, "WORDS", 2 * len(json.dumps(page)))
    few = Recording(LINK)
    assert [few.add(page) is not None for _ in range(4)] == [True, True, False, False]


def test_a_har_of_it_has_nothing_of_the_users(monkeypatch):
    """Their cookies' values, their address and what they typed aren't in it, however it's written;
    nor are more bodies than there's room for."""
    monkeypatch.setattr(recording, "BODIES", 400)
    one = Recording(LINK)
    one.typed += ["me@mail.example", "7Kq"]
    about, then = {"t": 1000, "id": "1"}, {"t": 1000, "id": "2"}
    first = {"tab": 1, "type": "main_frame"}
    form = {"mail": ["me@mail.example"], "op": ["go"], "code": ["7Kq"]}
    url = "https://vault.example/in?mail=me%40mail.example&ip=203.0.113.9"
    field = {"n": 1, "type": "text", "by": "input", "up": [], "doc": "d"}
    page = b"<h1>me@mail.example</h1>caf\xc3\xa9 at 203.0.113.9"
    stuck = {"t": 1, "id": "0", **first, "method": "GET", "url": LINK}
    assert one.add({"k": "ask", **stuck}) and one.add(
        {"k": "answer", "t": 1, "id": "0", "status": 503, "headers": []}
    )
    one.handed("<p>Hello 203.0.113.9</p>")
    for said in (
        {"k": "page", "t": 1, "doc": "d", "tab": 1, "url": LINK},
        {"k": "typed", "t": 2, "name": "code", **field},
        {"k": "ask", **about, **first, "method": "POST", "url": url, "form": form},
        {"k": "sent", **about, "headers": [["Cookie", "sid=abc; lang=en"], ["X-A", "203.0.113.9"]]},
        {"k": "answer", **about, "t": 1500, "status": 200, "headers": [
            ["Content-Type", "text/html"], ["Set-Cookie", "sid=def; Path=/; HttpOnly\nb=ghi"],
        ]},
        {"k": "body", **about, "body": base64.b64encode(page).decode()},
        {"k": "done", **about, "t": 1800},
        {"k": "ask", **then, "tab": 1, "type": "image", "method": "GET", "url": LINK},
        {"k": "answer", **then, "status": 200, "headers": [["Content-Type", "image/png"]]},
        {"k": "body", **then, "body": base64.b64encode(b"\x89PNG" * 90).decode()},
    ):  # fmt: skip
        assert one.add(said) is not None, said
    har = one.har("4.0", "162.0.2", "203.0.113.9")
    text = json.dumps(har, ensure_ascii=False)
    for secret in ("203.0.113.9", "me@mail", "me%40mail", "abc", "def", "ghi", "7Kq"):
        assert secret not in text, secret
    before, asked, picture = har["log"]["entries"]
    assert (before["request"]["url"], before["response"]["status"]) == (LINK, 503)
    assert before["response"]["content"]["text"] == "<p>Hello ***</p>"
    assert asked["request"]["url"] == "https://vault.example/in?mail=***&ip=***"
    assert asked["request"]["postData"]["text"] == "mail=%2A%2A%2A&op=go&code=%2A%2A%2A"
    assert asked["request"]["headers"][0]["value"] == "sid=***; lang=***"
    assert asked["response"]["headers"][1]["value"] == "sid=***; Path=/; HttpOnly\nb=***"
    assert asked["response"]["content"]["text"] == "<h1>***</h1>café at ***"
    assert (asked["time"], asked["timings"]) == (800, {"send": 0, "wait": 500, "receive": 300})
    assert "text" not in picture["response"]["content"]  # (no room for it)


@pytest.mark.parametrize("typed", ["true", "1798", 'me & "you" caf\u00e9'])
def test_what_was_typed_is_left_out_of_a_har_wherever_it_is(typed):
    """It may be in a time as well, or a word of JSON's own; and what was typed in a field is known
    by its name too, in an address or in JSON, however short."""
    told = Told()
    told.t = 1_798_000_000_000
    told.page(LINK, free="Free download")
    told.say("typed", n=9, name="my code", type="text", by="#code", up=[])
    told.press("free")
    told.page(f"{LINK}?my+code=7K&q={quote_plus(typed)}", get=f"Hello {typed}")
    for n, sent in enumerate((json.dumps({"my code": 7, "all": [{"q": typed}]}), f"q={typed}")):
        ask = {"id": f"raw{n}", "tab": 1, "type": "xmlhttprequest", "method": "POST"}
        told.say("ask", **ask, url="https://vault.example/api", raw=sent)
    ctrl_a = ("key", "a", True, False)
    told.recording.hand(
        [("text", "old"), ctrl_a, ("text", f"{typed}x"), ("key", "Backspace", 0, 0)]
    )
    assert told.recording.typed == ["old", typed]
    har = json.loads(json.dumps(told.recording.har("4.0", "162.0.2", None)))["log"]
    first, *_, one, other = [entry["request"] for entry in har["entries"]]
    second = har["entries"][1]["request"]
    assert (first["url"], second["url"]) == (LINK, f"{LINK}?my+code=***&q=***")
    assert json.loads(one["postData"]["text"]) == {"my code": "***", "all": [{"q": "***"}]}
    assert other["postData"]["text"] == "q=***"
    pages = [event["url"] for event in har["_events"] if event["k"] == "page"]
    assert pages == [LINK, second["url"]] and "Hello ***" in json.dumps(har["_events"])
    assert [event["t"] for event in har["_events"]] == [one.t for one in told.recording.events]
