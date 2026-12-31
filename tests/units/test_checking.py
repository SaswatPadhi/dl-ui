"""Plugins tried on the recording of a run (filehosts/checking.py), without a browser: whether each
gets to the file, and if not, what it stops at and why."""

from __future__ import annotations

import json
from typing import Any

import pytest

from dlui.filehosts.checking import Checked, check
from dlui.filehosts.proposals import new
from tests.support.recorded import FILE, LINK, Told

PAGES = r"^https?://vault\.example/"


def plugin(*steps: str | dict[str, Any], **more: Any) -> dict[str, Any]:
    """One that presses these buttons, by their ids."""
    made = [{"name": s, "press": f"#{s}"} if isinstance(s, str) else s for s in steps]
    return {"pages": PAGES, "steps": made, **more}


def said(found: Checked) -> tuple[str | None, str | None]:
    return found.where, found.why


@pytest.fixture
def told() -> Told:
    """A run with all of it: a wrong turn, a notice over the page, a countdown that began with a
    press, a captcha of the host's own, and a button that came of that."""
    told = Told()
    told.page(LINK, free="Free download", premium="Fast download", ok="Accept all")
    told.ad("free")
    told.press("premium")
    told.page("https://vault.example/premium", free="Free trial", pay="Pay")
    told.t += 6000
    told.page(LINK, free="Free download", premium="Fast download", ok="Accept all")
    told.closes("ok")
    told.press("free")
    told.page("https://vault.example/wait", start="Create link", premium="Fast download")
    told.t += 2000
    told.press("start")
    told.counts(60)
    told.shows(60_000, get="Get link")
    told.press("get")
    told.page("https://vault.example/code", send="Continue")
    form = [{"n": 90, "size": [300, 200], "over": False, "by": "#ask"}]
    nodes = {90: [1, "form", {"id": "ask"}], 70: [90, "input", {"id": "code"}]}
    field = {"n": 70, "size": [90, 30], "over": False}
    told.say("typed", n=70, type="text", by="#code", up=[field, *form], nodes=nodes)
    told.press("send", within=form)
    told.shows(1000, gone="send", file="Download file")
    told.press("file")
    told.learned()
    return told


def test_a_plugin_gets_to_the_file_by_what_was_learned(told):
    learned = told.learned()
    done = check(told.recording, json.loads(new(learned).text), FILE)
    assert (said(done), done.stop) == ((None, None), None)
    assert done.way == ["free download", "create link", "get link", "download file", "captcha"]


@pytest.mark.parametrize(
    ("without", "where", "why"),
    [
        ("accept all", "“Free download”", "Covered until “Accept all” is clicked"),
        ("free download", "“Free download”", "Leads to the next page, but no step clicks it"),
        ("create link", "“Get link”", "Appears only after “Create link”"),
        ("countdown", "the countdown", "Times out after 45 s without this step"),
        ("get link", "“Get link”", "Leads to the next page, but no step clicks it"),
        ("captcha", "“Download file”", "Appears only after “Continue”"),
        ("download file", "“Download file”", "Leads to the file, but no step clicks it"),
    ],
)
def test_each_part_that_mattered_is_missed(told, without, where, why):
    """And it's said where: at what was pressed, though the plugin leaves it out."""
    made = json.loads(new(told.learned()).text)
    made["steps"] = [step for step in made["steps"] if step["name"] != without]
    if without == "captcha":
        del made["captcha"]
    done = check(told.recording, made, FILE)
    assert said(done) == (where, why)
    event = told.recording.events[done.stop or 0]
    assert event.k == ("count" if without == "countdown" else "press")


def test_a_step_that_presses_something_else_too_is_wrong():
    """What comes of that isn't known. It's said at the press that the step's from: of several that
    it would do, the one that the user called a step."""
    told = Told()
    told.page(LINK, new="Sign up", free="Free download", more="Show more")
    presses = {name: told.press(name) for name in ("more", "free")}
    told.page("https://vault.example/next", more="Show more", file="Download file")
    told.press("file")
    told.learned()
    steps = ["more", "file", "free"]
    done = check(told.recording, plugin(*steps), FILE)
    assert (done.stop, done.why) == (presses["more"], "Also clicks “Show more” on /next")
    every = plugin({"name": "x", "press": "button"})
    for tags, name in ({presses["more"]: "step"}, "more"), ({}, "free"):
        done = check(told.recording, every, FILE, tags)
        assert (done.stop, done.why) == (presses[name], "Also clicks “Sign up” on this page")
    assert check(told.recording, plugin("file", "free"), FILE).why is None


def test_a_page_may_put_another_element_in_ones_place():
    """As many scripts do, once the page is there: it's the one that was pressed. Its words may
    have another number by then. But one that was there beside it is another."""
    told = Told()
    told.page(LINK, free="Free (30)")
    told.shows(1000, gone="free", free="Free (12)")
    told.press("free")
    told.learned()
    assert check(told.recording, plugin("free"), FILE).why is None
    told = Told()
    told.page(LINK, free="Free (30)")
    told.there[2] = told.there[2] | {"says": "Free (12)"}
    told.press("free")
    told.learned()
    assert check(told.recording, plugin("free"), FILE).why is None
    told = Told()
    told.page(LINK, free="Free")
    told.shows(1000, free="Free")
    first = told.there.pop(2)
    told.press("free")
    told.learned()
    assert first["names"] == ["#free"]
    assert check(told.recording, plugin("free"), FILE).why == "Also clicks “Free” on this page"


def test_a_button_is_pressed_again_as_the_user_did():
    """Its first press only opened an ad, or another did something meanwhile. But no more often
    than page.js presses one."""
    for times in (2, 4):
        told = Told()
        told.page(LINK, free="Free download")
        for _ in range(times - 1):
            told.press("free")
            told.say("look", 100, on=[2], fresh={})
        told.press("free")
        told.learned()
        done = check(told.recording, plugin("free"), FILE)
        assert (done.why is None) == (times < 4)


def test_a_button_that_only_opened_an_ad_leads_on_the_next_time():
    """The user went elsewhere meanwhile, and came back: the plugin presses it again at once."""
    told = Told()
    told.page(LINK, free="Free download", premium="Fast download")
    told.ad("free")
    told.press("premium")
    told.page("https://vault.example/premium", pay="Pay")
    told.t += 6000
    told.page(LINK, free="Free download", premium="Fast download")
    told.press("free")
    told.page("https://vault.example/ready", file="Download file")
    told.press("file")
    told.learned()
    done = check(told.recording, plugin("file", "free"), FILE)
    assert (done.why, done.way) == (None, ["free", "free", "file"])


@pytest.mark.parametrize(
    ("box", "works"), [("#ask", True), ("#other", False), (".x + #ask", True), (None, False)]
)
def test_a_captcha_of_the_hosts_own_has_to_be_shown(box, works):
    """By a box that's there (or that can't be told). It's the user's word that it's one."""
    told = Told()
    told.page(LINK, send="I'm not a robot")
    up = [{"n": 90, "size": [300, 200], "over": False, "by": "#ask"}]
    sent = told.press("send", within=up, nodes={90: [1, "div", {"id": "ask"}]})
    told.learned()
    made = plugin(**({"captcha": {"box": box}} if box else {}))
    assert check(told.recording, made, FILE).why == "Leads to the file, but no step clicks it"
    done = check(told.recording, made, FILE, {sent: "captcha"})
    assert (done.why is None) == works
    assert done.way == (["captcha"] if works else [])


def test_a_known_captcha_is_waited_for():
    """Nothing's pressed while it's there; and what came once it's answered came of that."""
    told = Told()
    told.page(LINK, free="Free download")
    told.press("free")
    told.say("captcha", 2000, kind="Turnstile")
    told.shows(100, later="Not yet")
    told.say("captcha", 9000, kind="Turnstile", answered=True)
    told.shows(500, gone="later", get="Get link")
    told.press("get")
    told.learned()
    done = check(told.recording, plugin("get", "later", "free"), FILE)
    assert (done.why, done.way) == (None, ["free", "get", "Turnstile"])
    told = Told()
    told.page(LINK, free="Free download", more="More")
    told.say("captcha", 2000, kind="Turnstile")
    told.press("more")
    told.say("captcha", 9000, kind="Turnstile", answered=True)
    told.shows(500, get="Get link")
    told.press("get")
    told.learned()
    assert check(told.recording, plugin("get"), FILE).why is None  # (not of what was pressed)


@pytest.mark.parametrize(
    ("changes", "why"),
    [
        ({"links": "^https?://other/"}, "“links” does not match this link"),
        ({"links": r"vault\.example/f/(?<id>\w{10})"}, None),
        ({"pages": r"vault\.example/f/"}, "“pages” does not match /code"),
        ({"pages": None}, "“pages” does not match /f/9k2m7x4t1q/Night.Sky.mkv.html"),
        ({"file": [r"/x/", r"/code$"]}, "“file” also matches /code"),
        ({"file": [r"^https?://fs\d+\."]}, None),
    ],
)
def test_the_addresses_that_it_knows_are_right(changes, why):
    told = Told()
    told.page(LINK, free="Free download")
    told.press("free")
    told.page("https://vault.example/code", file="Download file")
    told.press("file")
    told.learned()
    assert check(told.recording, plugin("file", "free", **changes), FILE).why == why


@pytest.mark.parametrize(
    ("step", "why"),
    [
        ({"limit": r"wait (?<minutes>\d+)"}, "“wait 90” matches “Download limit”"),
        ({"gone": "not found"}, None),
        ({"refused": "Premium", "on": "/premium"}, None),
        ({"limit": "users wait", "in": "#notice"}, None),  # (that they weren't in it isn't known)
    ],
)  # fmt: skip
def test_a_page_that_led_on_says_nothing_that_ends_it(step, why):
    told = Told()
    told.page(LINK, free="Free download")
    told.say("text", lines=["Free users wait 90 min", "Premium users don't"])
    told.press("free")
    told.learned()
    assert check(told.recording, plugin(step, "free"), FILE).why == why


def test_a_plugin_that_goes_round_in_circles_is_told():
    told = Told()
    told.page(LINK, free="Free download", other="Other ways")
    told.press("free")
    told.page("https://vault.example/busy", back="Back")
    told.press("back")
    told.page(LINK, free="Free download", other="Other ways")
    told.press("other")
    told.learned()
    done = check(told.recording, plugin("free", "back", "other"), FILE)
    assert done.why == "Endless loop" and done.where in ("“Free download”", "“Back”")
    assert check(told.recording, plugin("other", "free", "back"), FILE).why is None


@pytest.mark.parametrize(
    ("made", "why"),
    [
        (plugin({"press": "a:nth-child(2)"}), "Cannot check this selector: a:nth-child(2)"),
        (plugin({"press": "button", "says": "(a"}), "Cannot check this pattern: (a"),
    ],
)
def test_whats_not_known_is_said_so(made, why):
    told = Told()
    told.page(LINK, free="Free download")
    told.press("free")
    told.learned()
    done = check(told.recording, made, FILE)
    assert (done.why, done.unsure, done.stop) == (why, True, None)


def test_a_plugin_thats_being_written_stops_somewhere(told):
    for made in ({}, {"pages": 1}, {"pages": PAGES, "steps": {}, "file": 1, "captcha": []}):
        assert check(told.recording, made, FILE).why is not None
    odd = plugin({"press": 1}, {"close": None}, {}, "free")
    assert check(told.recording, odd, FILE).unsure is False
