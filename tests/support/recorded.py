"""What a browser tells of a run (docs/BROWSER.md, ``seen``), made up: a second between things."""

from __future__ import annotations

from typing import Any

from dlui.filehosts.learning import Learned, learn
from dlui.filehosts.recording import Recording

LINK = "https://vault.example/f/9k2m7x4t1q/Night.Sky.mkv.html"
FILE = "https://fs12.vault.example/x/Night.Sky.mkv"


class Told:
    def __init__(self, link: str = LINK) -> None:
        self.recording = Recording(link)
        self.t, self.asked, self.url, self.doc, self.tab = 0, 0, "", "", 1
        self.there: dict[int, dict[str, Any]] = {}  # the page's buttons, by their numbers
        self.last = 1  # of those (1: its body)

    def say(self, k: str, after: int = 1000, **more: Any) -> None:
        self.t += after
        more = {"doc": self.doc} | more if k not in ("ask", "tab", "ad") else more
        assert self.recording.add({"k": k, "t": self.t, **more}) is not None, (k, more)

    def ask(self, url: str, type_: str = "main_frame", method: str = "GET") -> None:
        self.asked += 1
        origin = {"from": self.url} if self.url else {}
        about = {"id": f"{self.asked}", "tab": self.tab, "type": type_, "method": method}
        self.say("ask", 10, **about, url=url, **origin)

    def page(self, url: str, method: str = "GET", **buttons: str) -> None:
        """A page comes, asked for by the one there was; with these buttons, by their ids."""
        self.ask(url, method=method)
        self.url, self.doc, self.there, self.last = url, f"d{self.asked}", {}, 1
        self.say("page", 100, url=url, tab=self.tab)
        self.shows(**buttons)

    def shows(self, after: int = 100, gone: str = "", **buttons: str) -> None:
        """More buttons are there now; one's gone."""
        if gone:
            del self.there[self.number(gone)]
        fresh, nodes = {}, {}
        for name, says in buttons.items():
            self.last = n = self.last + 1
            fresh[n] = {"tag": "button", "says": says, "names": [f"#{name}"]}
            nodes[n] = [1, "button", {"id": name}]
            self.there[n] = fresh[n]
        self.say("look", after, on=[*self.there], fresh=fresh, nodes={1: [0, "body", {}], **nodes})

    def number(self, name: str) -> int:
        return next(n for n, el in self.there.items() if el["names"] == [f"#{name}"])

    def press(self, name: str, leads: str | None = None, **more: Any) -> int:
        """One's pressed: its place in the recording."""
        n = self.number(name)
        el = self.there[n] | ({"leads": leads} if leads else {})
        own = {"n": n, "size": [90, 30], "over": False, "by": f"#{name}"}
        up = [own, *more.pop("within", ())]
        press = {"button": True, "picture": False, "by": [{"press": f"#{name}"}], "up": up}
        self.say("press", n=n, el=el, **press | more)
        return len(self.recording.events) - 1

    def ad(self, name: str) -> int:
        """One's pressed, and all it does is open an ad."""
        at = self.press(name, leads="https://ads.example/win")
        self.say("ad", 100, url="https://ads.example/pop")
        return at

    def closes(self, name: str, box: int = 90) -> int:
        """One's pressed that takes what it's in off the page."""
        n = self.number(name)
        at = self.press(name, within=[{"n": box, "size": [500, 300], "over": True}])
        self.say("after", 700, n=n, gone=[n, box])
        return at

    def counts(self, seconds: int, by: str | None = "#left", **more: Any) -> int:
        """The page counts down from now on, in an element: it's told of a little later."""
        about = {"line": f"Please wait {seconds} seconds", "by": by, "says": f"{seconds - 2}"}
        about |= {"from": seconds, "at": self.t + 100, **more}
        self.say("count", 500, **about)
        return len(self.recording.events) - 1

    def learned(self, file: str = FILE, tags: dict[int, str] | None = None) -> Learned:
        """What's made of it, once it has led to that file."""
        if not any(request.asked.url == file for request in self.recording.requests):
            self.ask(file)
        return learn(self.recording, file, tags)
