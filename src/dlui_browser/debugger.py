"""Putting the extension in: through Firefox's debugging socket, as a developer would, since
Mozilla's build takes no unsigned one from a folder. A page can't tell that the socket is there
(``navigator.webdriver`` stays false), and nothing in the run's jail can connect to it. In a
profile's browser, where its address bar is is read through it too, as its toolbox would; and a link
that's said to come from a page is opened through it. So is what a page says in a box over itself
seen to, as no extension can.
"""

from __future__ import annotations

import asyncio
import json
import time
from pathlib import Path


class Debugger:
    """One conversation of Firefox's remote debugging protocol: JSON, each with its length."""

    def __init__(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        self.reader, self.writer = reader, writer

    async def heard(self) -> dict:
        size = await self.reader.readuntil(b":")
        return json.loads(await self.reader.readexactly(int(size[:-1])))

    async def ask(self, actor: str, what: str, **more) -> dict:
        said = json.dumps({"to": actor, "type": what, **more}).encode()
        self.writer.write(b"%d:%s" % (len(said), said))
        while True:
            answer = await self.heard()
            if answer.get("from") == actor and "type" not in answer:  # (else: news of its own)
                return answer


# Where its address bar is, on its window (whose top left its own window's is): x, y, width, height
BAR = """(() => {
  const window = Services.wm.getMostRecentWindow("navigator:browser");
  const box = window.document.getElementById("urlbar").getBoundingClientRect();
  const sides = [box.x, box.y, box.width, box.height];
  return JSON.stringify(sides.map((side) => Math.round(side * window.devicePixelRatio)));
})()"""


async def bar(socket: str) -> list[int]:
    """Where Firefox's address bar is, on its window: x, y, width and height."""
    sides = await evaluated(socket, BAR)
    if not (isinstance(sides, list) and len(sides) == 4 and all(type(s) is int for s in sides)):
        raise RuntimeError(f"Firefox's address bar was not found: {str(sides)[:100]}")
    return sides


# A link, opened as one that was clicked on a page is: its first request has that page as its
# Referer, and so has document.referrer (whole, whatever site it's for; but a page of https:// isn't
# told to a site of http://, as in any browser)
FROM = """((link, page) => {
  const window = Services.wm.getMostRecentWindow("navigator:browser");
  const from = Services.io.newURI(page);
  const referrerInfo = Cc["@mozilla.org/referrer-info;1"].createInstance(Ci.nsIReferrerInfo);
  referrerInfo.init(Ci.nsIReferrerInfo.NO_REFERRER_WHEN_DOWNGRADE, true, from);
  const triggeringPrincipal = Services.scriptSecurityManager.createContentPrincipal(from, {});
  const how = { referrerInfo, triggeringPrincipal, hasValidUserGestureActivation: true };
  window.gBrowser.loadURI(Services.io.newURI(link), how);
  return "true";
})"""


async def follow(socket: str, link: str, page: str) -> None:
    """Open a link as if it were clicked on the page at that address, which isn't asked for."""
    await evaluated(socket, f"{FROM}({json.dumps(link)}, {json.dumps(page)})")


# What a page says or asks in a box over itself (alert, confirm, prompt) is answered with OK, after
# as long as a person takes to read it: the page stands still till then, page.js too. (Not a site's
# question for a password, which is another kind of box.)
AGREE = """(() => {
  const { setTimeout } = ChromeUtils.importESModule("resource://gre/modules/Timer.sys.mjs");
  Services.obs.addObserver((box) => {
    if (!/^(alert|confirm|prompt)(Check)?$/.test(box.args?.promptType)) return;
    setTimeout(() => box.closed || box.Dialog.ui.button0.click(), 2000 + 1000 * Math.random());
  }, "common-dialog-loaded");
  return "true";
})()"""


async def agree(socket: str) -> None:
    """Have pages' own boxes answered with OK from now on."""
    await evaluated(socket, AGREE)


async def evaluated(socket: str, script: str) -> object:
    """What a script comes to in Firefox's main process, where its own windows are (JSON, as the
    script gives it), once Firefox listens on that socket."""
    reader, writer = await asyncio.open_unix_connection(socket)
    try:
        firefox = Debugger(reader, writer)
        await firefox.heard()  # (its greeting)
        main = await firefox.ask("root", "getProcess", id=0)
        if "error" in main:
            raise RuntimeError(f"Firefox did not open its main process: {str(main)[:300]}")
        target = await firefox.ask(main["processDescriptor"]["actor"], "getTarget")
        console = target["process"]["consoleActor"]
        asked = await firefox.ask(console, "evaluateJSAsync", text=script)
        while (said := await firefox.heard()).get("resultID") != asked["resultID"]:
            pass  # (news of its own)
        if said.get("exception") or not isinstance(said.get("result"), str):
            raise RuntimeError(f"Script failed in Firefox's main process: {str(said)[:300]}")
        return json.loads(said["result"])
    finally:
        writer.close()


async def install(socket: str, extension: Path, wait: float) -> None:
    """Put the extension in this folder in, once Firefox listens on that socket."""
    until = time.monotonic() + wait
    while True:
        try:
            reader, writer = await asyncio.open_unix_connection(socket)
            break
        except OSError:
            if time.monotonic() > until:
                raise TimeoutError("Firefox did not open a debugging socket") from None
            await asyncio.sleep(0.05)
    try:
        firefox = Debugger(reader, writer)
        await firefox.heard()  # (its greeting)
        root = await firefox.ask("root", "getRoot")
        answer = await firefox.ask(
            root["addonsActor"],
            "installTemporaryAddon",
            addonPath=str(extension),
            openDevTools=False,
        )
        if "error" in answer:
            raise RuntimeError(f"Firefox rejected the extension: {str(answer)[:300]}")
    finally:
        writer.close()
