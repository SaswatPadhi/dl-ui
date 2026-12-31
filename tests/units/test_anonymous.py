"""Recordings that are saved for good (filehosts/anonymous.py): nothing tells what they're of, or
whose; and a plugin does on them as it did."""

from __future__ import annotations

import functools
import json
import re
from urllib.parse import quote, unquote

import pytest

from dlui.filehosts.anonymous import anonymous
from dlui.filehosts.checking import check
from dlui.filehosts.proposals import new
from dlui.filehosts.recording import Recording
from tests.support.recorded import Told

ID, NAME = "9k2m7x4t1q", "Night.Sky.Timelapse.mkv"
LINK = f"https://vault.example/f/{ID}/{NAME}.html"
FILE = f"https://fs12.vault.example/get/1fA9bC27/{NAME}?token=6b86b273ff34&op=download2"
# As a page's script writes an address in another: encodeURIComponent, encodeURI
encoded = functools.partial(quote, safe="!'()*")
encode_uri = functools.partial(quote, safe="!'()*;,/?:@&=+$#")


@pytest.fixture
def told() -> Told:
    told = Told(LINK)
    told.page(LINK, free=f"Free download of {NAME}", faq="FAQ")
    told.say("names", all=[{"text": "Night.Sky.Time…mkv", "by": "h1"}])
    told.say("text", lines=[
        f"{NAME} (2.4 GB)", "Night.Sky.Time…mkv", "Your IP: 203.0.113.9 (me+x@mail.example)",
        "From 2001:db8:0:1:2:3:4:5", "Free users wait 90 min",
    ])  # fmt: skip
    told.press("free", leads=f"/go/{ID}?back=https://vault.example/f/{ID}/x&key=abc")
    told.page(f"https://vault.example/wait.php?file={ID}&step=download2", get="Get link")
    told.say("text", lines=["http://[no-address/"])
    told.press("get", nodes={9: [2, "a", {"href": f"/user/KdRtPqWs/{NAME}", "id": "free-user2"}]})
    told.learned(FILE)
    return told


def test_nothing_of_the_file_or_the_user_is_in_it(told):
    kept = {**told.recording.kept(), "file": FILE}
    before = json.dumps(kept)
    saved = anonymous(kept, [ID, NAME])
    text = json.dumps(saved, ensure_ascii=False)
    secrets = (
        ID,
        NAME,
        "Timelapse",
        "Night.Sky",
        "203.0.113.9",
        "me+x@mail",
        "2001:db8",
        "KdRtPqWs",
    )
    for secret in (*secrets, "1fA9bC27", "6b86b273ff34"):
        assert secret not in text, secret
    # What people named, or is short, is as it was
    for name in ("Free download of ", "FAQ", "free-user2", "download2", "wait.php", "key=abc"):
        assert name in text, name
    assert "Free users wait 90 min" in text and ".mkv" in text
    assert json.dumps(kept) == before


def test_a_plugin_does_on_it_as_it_did(told):
    """Each part's in its place still; an address that was the same as another is the same."""
    learned = told.learned(FILE)
    plugin = json.loads(new(learned).text)
    saved = anonymous({**told.recording.kept(), "file": FILE}, [ID, NAME])
    again = Recording.again(json.loads(json.dumps(saved)))
    assert [event.k for event in again.events] == [event.k for event in told.recording.events]
    for steps in (plugin["steps"], plugin["steps"][1:]):
        plugin["steps"] = steps
        done = check(told.recording, plugin, FILE)
        assert check(again, plugin, saved["file"]) == done
        assert (done.why is None) == (len(steps) == 2)


@pytest.mark.parametrize(
    ("said", "secret"),
    [
        ("https://vault.example/f/x#!/dl/Kd8RtPqW", "Kd8RtPqW"),
        ("/get?sig=Abc12345%2Fxyz67890%3d%3d", "Abc12345"),
        ("/get?sig=Abc12345%2Fxyz67890%3d%3d", "xyz67890"),
        ("/get?Kd8RtPqW", "Kd8RtPqW"),
        ("/get?of=My+own+holiday%3f", "holiday"),
        ("https://Kd8RtPqW:x@vault.example/f", "Kd8RtPqW"),
        ("https://admin:hunter2@vault.example/f", "admin"),
        ("https://admin:hunter2@vault.example/f", "hunter2"),
        ("https://me@vault.example/f", "//me@"),
        ("/get?pass=holiday&op=next", "holiday"),  # (typed in a field of that name)
        ("/a1b2c", "a1b2c"),  # its link's own code
        ("the file a1B2C, of 3 MB", "a1B2C"),
        ("/get/my%20own%20file.rar", "own%20file"),  # its name, in another case
        ("MY.OWN.FILE.RAR", "OWN.FILE"),
        ("Скачать мой отпуск", "отпуск"),
        ("From 2001:db8::1.", "2001:db8"),
        ("From ::ffff:203.0.113.9", "113.9"),
    ],
)
def test_nor_however_its_written(said, secret):
    told = Told("https://vault.example/a1b2c")
    told.page(told.recording.link, free=said)
    told.say("typed", n=9, name="pass", type="password", by="#pass", up=[])
    names = ["a1b2c", "My.Own.File.rar", "Мой_отпуск.rar"]
    kept = anonymous({**told.recording.kept(), "file": FILE}, names)
    (free,) = next(event for event in kept["seen"] if event["k"] == "look")["fresh"].values()
    assert secret.lower() not in free["says"].lower() and len(free["says"]) == len(said)
    assert re.findall("%..", free["says"]) == re.findall("%..", said)
    assert ("vault.example" in free["says"]) == ("vault.example" in said)


def test_what_the_user_typed_isnt_in_it_nor_a_name_written_as_a_form_sends_it():
    """Where a page says it: their name, say. Not known as typed any more, once it's saved."""
    told = Told("https://vault.example/a1b2c")
    told.page(told.recording.link, free="Free download", me="Hello, Swordfish")
    told.page("https://vault.example/get?of=My+own+holiday", get="Get My own holiday")
    told.recording.hand([("text", "swordfish"), ("key", "Tab", False, False), ("text", "unseen")])
    kept = told.recording.kept()
    assert kept["typed"] == ["swordfish"]
    again = Recording.again(json.loads(json.dumps(kept)))
    saved = anonymous({**again.kept(), "file": FILE}, ["a1b2c"])
    text = json.dumps(saved)
    assert "Free download" in text and "Hello, " in text and "Get My" not in text
    assert "swordfish" not in text.lower() and "holiday" not in text and not saved["typed"]


WAYS = {"a server": functools.partial(quote, safe=""), "a script": encoded, "whole": encode_uri}


@pytest.mark.parametrize("write", WAYS.values(), ids=WAYS)
@pytest.mark.parametrize("deep", [0, 1, 2, 4])
@pytest.mark.parametrize("signed_in", ["me:p", "a", "me:p%40ss", "me:it's!", "someone:Swordfish"])
def test_who_signs_in_at_an_address_in_another(write, deep, signed_in):
    """However it's written there, short or not; and what else is in there, with signs that are
    written otherwise at each."""
    link = f"https://{signed_in}@vault.example/get/Kd8/Rt%2BPqW%3D%3D"
    for _ in range(deep):
        link = f"https://go.example/?to={write(link)}&op=download2"
    told = Told("https://vault.example/a1b2c")
    told.page(told.recording.link, free="Free download")
    told.page(link, free="Free download")
    text = json.dumps(anonymous({**told.recording.kept(), "file": FILE}, ["a1b2c"]))
    for _ in range(deep):
        text = unquote(text)
    assert f"//{signed_in}@" not in text and "Rt%2BPqW" not in text, text
    assert text.count("@vault.example/get/Kd8/") == text.count("%2B") > 0, text


def test_addresses_in_one_another():
    """However many: a page can make up any."""
    told = Told("https://vault.example/a1b2c")
    told.page("https://vault.example/" + "?x=/" * 1500 + "Kd8RtPqW", free="Free download")
    kept = anonymous({**told.recording.kept(), "file": FILE}, ["a1b2c"])
    assert "Kd8RtPqW" not in json.dumps(kept) and "Free download" in json.dumps(kept)


@pytest.mark.parametrize(
    "said", ["At 12:34:56, 3 of a1b2cd", "a::before", "/get?type=video/mp4&op=download2#top", "Ⅷ"]
)
def test_what_is_nobodys_stays(said):
    told = Told("https://vault.example/a1b2c")
    told.page(told.recording.link, free=said)
    kept = anonymous({**told.recording.kept(), "file": FILE}, ["a1b2c", "Ⅷ Ⅷ Ⅷ"])
    assert said in json.dumps(kept, ensure_ascii=False)
