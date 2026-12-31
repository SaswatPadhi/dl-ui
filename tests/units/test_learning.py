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
from dlui.filehosts.hosts import Host
from dlui.filehosts.learning import Learned, meaning
from dlui.filehosts.proposals import extended, improved, new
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
        {"wait": r"^\d+$", "in": "#left"},
        {"press": "#file"},
        {"press": "#get"},
        {"press": "#free"},
    ]
    assert [step.why for step in learned.steps if step.about == "pressed"] == [
        "3. Clicked “Download file”",
        "2. Clicked “Get link”",
        "1. Clicked “Free download”",
    ]
    assert learned.captcha is None
    assert parts(learned) == [
        ("“Accept all”", "close", "Closed an overlay"),
        ("“Get it now”", "out", "Opened an ad"),
        ("“Fast download”", "out", "Opened /premium, then returned"),
        ("“Pay”", "out", "No effect"),
        ("“Free download”", "step", None),
        ("Countdown from 30 s", "count", None),
        ("“Get link”", "step", None),
        ("“Download file”", "step", None),
        ("“You won”", "out", "Opened an ad"),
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
        *("“Free download”", "Empty area", "Icon")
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
    assert (learned.captcha, learned.box) == ("clicked “Get link”", "#ask")
    assert parts(learned)[:-1] == [
        ("“Show more”", "step", None),
        ("“Got it”", "close", None),
        ("“Free download”", "step", None),
        ("Countdown from 5 s", "out", None),
        ("Clicked “Get link”", "captcha", None),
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
        told.counts(60)
        told.shows(60_000, get="Get link")
        told.press("get")
        learned = told.learned()
        assert learned.captcha == "selected 2 images, then “Verify”"
        assert ("Selected 2 images, then “Verify”", "captcha", None) in parts(learned)
        assert json.loads(new(learned).text)["captcha"] == {"box": box}
        assert steps(learned) == [
            {"wait": r"^\d+$", "in": "#left", "alone": True},
            {"press": "#get"},
            {"press": "#free"},
        ]
        # If the user says that it's no captcha, its pictures are theirs to tell too
        again = [part[:2] for part in parts(told.learned(tags={sent: "step"}))]
        assert again[1:4] == [("Icon", "out"), ("Icon", "out"), ("“Verify”", "step")]
    told = Told()
    told.page(LINK, send="Go")
    form = [{"n": 90, "size": [300, 200], "over": False, "by": "#ask"}]
    told.say("typed", n=70, name="code", type="text", by="#code", up=[*form, *form])
    told.press("send", within=form)
    learned = told.learned()
    assert (learned.captcha, learned.box) == ("entered text, then “Go”", "#ask")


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
    told.say("mark", n=70, up=[{"n": 70, "size": [300, 65], "over": False, "by": "#ts"}])
    told.counts(5)
    told.t += 5000
    learned = told.learned()
    made = json.loads(new(learned).text)
    assert "captcha" not in made and "alone" not in made
    assert steps(learned) == [
        {"wait": r"^\d+$", "in": "#left", "alone": True},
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
    assert [step.why for step in learned.steps] == [*("4. Clicked “Finish”", "3. Clicked “Next”")]
    assert [(part.tag, part.note, part.fixed) for part in learned.parts] == [
        ("step", "Clicked by the plugin", True),
        ("count", None, True),
        ("step", "Already in the plugin", True),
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
    ("sentence", "words"),
    [
        ("You have to wait 1 hour, 30 minutes till the next download", "till the next download"),
        (
            "You have reached the\u00a0limit for free downloads. Come back in 1 hour and 5 min.",
            r"You have reached the limit for free downloads\. Come back in",
        ),
        (
            "You have reached the limit for free downloads from this address today: wait 2 h",
            "You have reached the limit for free downloads from this address",
        ),
        ("The file Night.Sky.2.mkv was removed (404)", "was removed"),
        ("Removed on December 12, 2026 by its owner", "by its owner"),
        ("D\u00e9sol\u00e9 : r\u00e9essayez dans 2h 5m", "D\u00e9sol\u00e9 : r\u00e9essayez dans"),
        ("Premium only (why?)", r"Premium only \(why\?"),
        ("1 hour, 5 minutes", r"\d+\s*(d|h|m)"),
        ("in 45 s", r"^in \d+ s$"),
        ("a" * 80, "a" * 64),
    ],
)
def test_what_a_page_means_is_told_by_words_that_are_the_same_the_next_time(sentence, words):
    """In the element that has them: the most of them between its times, other numbers and names of
    files; where there are none, by its kind of time, as a countdown may be in the same place."""
    step = meaning("limit", sentence, "#notice")
    assert step.does == {"name": "download limit", "limit": words, "in": "#notice"}


@pytest.mark.parametrize(
    ("by", "says", "line", "step"),
    [
        ("#left", "29", "Wait 30 s", {"wait": r"^\d+$", "in": "#left"}),
        ("#box", "Please wait 29 s", "Please wait 30 s", {"wait": "Please wait", "in": "#box"}),
        ("#box > :nth-child(2)", "29", "30", {"wait": r"^\d+$", "in": "#box > :nth-child(2)"}),
        ("#box > :nth-child(2)", "29", "Wait 30 s", {"wait": r"Wait \d+ s", "in": "body"}),
        (None, None, "Wait 30 s", {"wait": r"Wait \d+ s", "in": "body"}),
    ],
)
def test_a_countdown_is_found_in_its_element_or_else_by_its_line(by, says, line, step):
    """Of one without a name, its place on the page may be another the next time: that's gone by if
    it has nothing else."""
    told = Told()
    told.page(LINK, free="Free download")
    told.press("free")
    told.counts(30, by, says=says, line=line)
    told.shows(30_000, get="Get link")
    told.press("get")
    assert steps(told.learned())[0] == step


def test_what_the_user_marks_goes_into_the_plugin():
    """A countdown, once, though nothing came of it as it ended; and a captcha that nothing was
    pressed or typed for, as a slider's isn't: the part of the page that it's in is shown."""
    told = Told()
    told.page(LINK, free="Free download")
    count = told.counts(90, by="#timer")
    told.counts(85, by="#timer", marked=True)
    form = {"n": 90, "size": [300, 200], "over": False, "by": "#puzzle"}
    slider = {"n": 80, "size": [40, 40], "over": False, "by": ".knob"}
    told.say("mark", n=70, up=[{**slider, "n": 70, "by": "#ad"}])
    told.say("mark", n=80, up=[slider, form])
    told.press("free")
    learned = told.learned()
    assert steps(learned) == [{"wait": r"^\d+$", "in": "#timer"}, {"press": "#free"}]
    assert (learned.captcha, learned.box) == ("selected on the page", "#puzzle")
    made = json.loads(new(learned).text)
    assert made["captcha"] == {"box": "#puzzle"} and "alone" not in made
    assert parts(learned)[:2] == [
        ("Countdown from 90 s", "count", None),
        ("Selected on the page", "captcha", None),
    ]
    assert steps(told.learned(tags={count: "out"})) == [{"press": "#free"}]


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
    said = [meaning("limit", "Wait 5 min", ".err")]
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
        made = extended(empty, None, [meaning("gone", "Not here", "#it")])
        assert made is not None
        step = {"name": "file removed", "gone": "Not here", "in": "#it"}
        assert json.loads(made.text)["steps"] == [step]


def test_a_file_that_isnt_a_plugin_isnt_added_to():
    for text in ("", "[]", "{}", '{"steps": 1}', '{"steps": [}'):
        assert extended(text, stuck()) is None


BY_HAND = """{
  "name": "Vault",
  "links": "^https?://vault\\\\.example/",
  "pages": "^https?://vault\\\\.example/",
  "steps": [
    {"name": "missing", "gone": "File Not Found|No such file"},
    {"name": "between", "limit": "Come back in (\\\\d+) minutes", "seconds": 3600},
    {"name": "free", "press": "#free", "wait": "id=\\"left\\"[^>]*>(\\\\d+)"},
    {"name": "get", "press": "#get"}
  ]
}
"""


def works(text: str = BY_HAND, **more: Any) -> Any:
    """What a run of a plugin that works shows to be better in it."""
    told = Told()
    told.page(LINK, free="Free download")
    told.press("free", known="free")
    told.counts(30, by="#left")
    told.t += 30_000
    told.shows(get="Get it")
    told.press("get", known="get")
    host = Host.made("vault", json.loads(text))
    return improved(text, host, told.learned("https://cdn.example/a/Night.Sky.mkv"), **more)


def test_a_plugin_that_works_is_made_better_by_what_its_run_showed():
    """What it looks for on the whole page is read from its own element: a countdown that a button
    starts, in a step by itself, as it isn't there before; a pattern that's for more than was seen
    stays, after a step for that. And what else it lacks. Each says why; its buttons stay as they
    are, as does all else."""
    limit = ("limit", "Come back in 45 minutes", "#sorry")
    made = works(ended=limit, whole=True)
    given, now = json.loads(BY_HAND), json.loads(made.text)
    assert now["steps"] == [
        given["steps"][0],
        {**given["steps"][1], "limit": "Come back in", "in": "#sorry"},
        {"name": "countdown", "wait": r"^\d+$", "in": "#left"},
        {"name": "free", "press": "#free"},
        given["steps"][3],
    ]
    assert (now["alone"], now["no_resume"]) == (True, True)
    assert now["file"] == [r"^https?://([\w-]+\.)*cdn\.example/"]
    assert {k: now[k] for k in ("name", "links", "pages")} == {
        k: given[k] for k in ("name", "links", "pages")
    }
    assert sorted(made.better) == ["alone", "file", "limit", "no_resume", "wait"]
    lines, old = made.text.split("\n"), BY_HAND.split("\n")
    kept = [line for n, line in enumerate(lines, 1) if n not in made.added]
    taken = "\n".join(made.removed.values()).split("\n")
    assert kept == [line for line in old if line not in taken]
    assert {note["about"] for note in made.notes} == {*made.better}
    for note in made.notes:
        assert note["line"] in made.added
    said = {note["about"]: lines[note["line"] - 1] for note in made.notes}
    assert '"#sorry"' in said["limit"] and '"#left"' in said["wait"] and '"file"' in said["file"]
    gone = works(ended=("gone", "No such file here", "#sorry"), ignored=made.better)
    first, second, *_ = json.loads(gone.text)["steps"]
    assert first == {"name": "file removed", "gone": "No such file here", "in": "#sorry"}
    assert second == given["steps"][0] and gone.better == ["gone"] and not gone.removed


def test_a_plugin_that_lacks_nothing_is_left_as_it_is():
    """Nor is one for what the user has ignored, or what's nowhere but on the whole page; nor what
    a plugin has from the one that it's like."""
    limit = ("limit", "Come back in 45 minutes", "#sorry")
    made = works(ended=limit, whole=True)
    assert works(made.text, ended=limit, whole=True) is None
    assert works(ended=limit, whole=True, ignored=made.better) is None
    assert works(ended=("limit", limit[1], "body"), ignored=["alone", "file", "wait"]) is None
    assert improved("[]", Host.made("vault", json.loads(BY_HAND)), None, limit) is None
    like = Host.made("like", {**json.loads(BY_HAND), "alone": True, "no_resume": True})
    assert improved(BY_HAND, like, None, None, whole=True) is None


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
        {"k": "sent", **about, "headers": [
            ["Cookie", "sid=abc; lang=en"], ["X-A", "203.0.113.9"], ["X-Auth-Token", "jkl"],
            ["x-api-key", "mno"], ["X-XSRF-TOKEN", "pqr"],
        ]},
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
    those = ("abc", "def", "ghi", "jkl", "mno", "pqr")
    for secret in ("203.0.113.9", "me@mail", "me%40mail", "7Kq", *those):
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
    first_sent = "my%20code=7K&q=1"
    in_json = json.dumps({"my code": 7, "all": [{"q": typed}]})
    for n, sent in enumerate((in_json, f"q={typed}", first_sent)):
        ask = {"id": f"raw{n}", "tab": 1, "type": "xmlhttprequest", "method": "POST"}
        told.say("ask", **ask, url="https://vault.example/api", raw=sent)
    ctrl_a = ("key", "a", True, False)
    told.recording.hand(
        [("text", "old"), ctrl_a, ("text", f"{typed}x"), ("key", "Backspace", 0, 0)]
    )
    assert told.recording.typed == ["old", typed]
    har = json.loads(json.dumps(told.recording.har("4.0", "162.0.2", None)))["log"]
    first, *_, one, other, last = [entry["request"] for entry in har["entries"]]
    second = har["entries"][1]["request"]
    assert (first["url"], second["url"]) == (LINK, f"{LINK}?my+code=***&q=***")
    assert json.loads(one["postData"]["text"]) == {"my code": "***", "all": [{"q": "***"}]}
    assert other["postData"]["text"] == "q=***"
    assert last["postData"]["text"] == "my%20code=***&q=1"
    pages = [event["url"] for event in har["_events"] if event["k"] == "page"]
    assert pages == [LINK, second["url"]] and "Hello ***" in json.dumps(har["_events"])
    assert [event["t"] for event in har["_events"]] == [one.t for one in told.recording.events]
