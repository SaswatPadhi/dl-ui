"""Recordings that are saved for good (filehosts/anonymous.py): nothing tells what they're of, or
whose; and a plugin does on them as it did."""

from __future__ import annotations

import json

import pytest

from dlui.filehosts.anonymous import anonymous
from dlui.filehosts.checking import check
from dlui.filehosts.proposals import new
from dlui.filehosts.recording import Recording
from tests.support.recorded import Told

ID, NAME = "9k2m7x4t1q", "Night.Sky.Timelapse.mkv"
LINK = f"https://vault.example/f/{ID}/{NAME}.html"
FILE = f"https://fs12.vault.example/get/1fA9bC27/{NAME}?token=6b86b273ff34&op=download2"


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
