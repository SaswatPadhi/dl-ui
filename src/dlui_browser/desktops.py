"""The desktop a run's Firefox is on: a real one, drawn by how common it is (``desktops.json``),
so that two runs look like two people. Everything a page can see of it is so, not said to be:
its fonts, its colors, its screen, its panel, its processors, its voices. The one thing said is
whose build of Firefox it is (``Ubuntu;`` in its name).

What stays the same in every run (software graphics, the version, x86's arithmetic) is said as
it is: a made-up one is easier to tell than the truth is to follow.
"""

from __future__ import annotations

import json
import random
from dataclasses import dataclass
from pathlib import Path

TABLE = Path(__file__).with_name("desktops.json")
FONTS = Path("/opt/fonts")  # each set's fontconfig file, <set>.conf (../fonts.sh)


@dataclass(frozen=True)
class Desktop:
    kind: str
    fonts: str  # the set
    font: str  # its interface's, as GTK names it: buttons are as big as it makes them
    accent: str
    text: str  # on the accent
    dark: bool
    ubuntu: bool  # Ubuntu's build of Firefox, by its name
    screen: tuple[int, int]
    left: int  # what its panels take of the screen (a page finds it by the window's size alone)
    top: int
    right: int
    bottom: int
    x11: bool  # a program knows where its windows are (on Wayland, each is at 0, 0 for it)
    processors: int
    voices: bool

    @property
    def window(self) -> tuple[int, int, int, int]:
        """Firefox's, maximized: where, and how big."""
        width, height = self.screen
        x, y = (self.left, self.top) if self.x11 else (0, 0)
        return x, y, width - self.left - self.right, height - self.top - self.bottom

    def settings(self, version: str) -> dict[str, str | int | bool]:
        """What Firefox (``version``: 162.0.2) is told of it (its profile's settings)."""
        told: dict[str, str | int | bool] = {
            "dom.maxHardwareConcurrency": self.processors,
            "ui.systemUsesDarkTheme": int(self.dark),
            "layout.css.prefers-color-scheme.content-override": int(not self.dark),
            "media.webspeech.synth.enabled": True,
        }
        for name in ("accentcolor", "highlight", "selecteditem"):
            told |= {f"ui.{name}": self.accent, f"ui.{name}text": self.text}
        if self.ubuntu:
            major = version.split(".")[0]
            told["general.useragent.override"] = (
                f"Mozilla/5.0 (X11; Ubuntu; Linux x86_64; rv:{major}.0) "
                f"Gecko/20100101 Firefox/{major}.0"
            )
            told["general.appversion.override"] = "5.0 (X11; Ubuntu)"
        return told

    @property
    def gtk(self) -> str:
        """Its GTK settings (settings.ini)."""
        return (
            f"[Settings]\ngtk-font-name={self.font}\ngtk-xft-antialias=1\ngtk-xft-hinting=1\n"
            "gtk-xft-hintstyle=hintslight\ngtk-xft-rgba=none\n"
        )


def draw(processors: int, chance: random.Random | None = None) -> Desktop:
    """One, as they come. ``processors``: how many there are here, as it can't have more."""
    chance = chance or random.SystemRandom()
    table = json.loads(TABLE.read_text())

    def one(of: list, share) -> list | dict:
        return chance.choices(of, weights=[share(x) for x in of])[0]

    fonts = one(table["sets"], lambda s: s["share"])
    kind, accent, _ = one(fonts["looks"], lambda look: look[-1])
    colors = table["accents"][accent]
    older = f"{kind} 22.04"  # (its panels were another size then)
    panels = table["panels"]
    panel = panels[older if fonts["fonts"].startswith("jammy") and older in panels else kind]
    width, height, _ = one(table["screens"], lambda screen: screen[-1])
    enough = [p for p in table["processors"] if p[0] <= processors] or [[max(1, processors), 1]]
    return Desktop(
        kind=kind,
        fonts=fonts["fonts"],
        font=fonts["font"],
        accent=accent,
        text=colors["text"],
        dark=chance.random() < colors["dark"],
        ubuntu=chance.random() < colors["ubuntu"],
        screen=(width, height),
        **{side: panel.get(side, 0) for side in ("left", "top", "right", "bottom")},
        x11=panel.get("x11", False),
        processors=one(enough, lambda p: p[-1])[0],
        # 24.04's list of voices is the image's: 22.04's is another, so there it's none
        voices=fonts["fonts"].startswith("noble") and chance.random() < table["voices"],
    )
