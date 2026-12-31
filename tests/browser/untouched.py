"""Run in the browser's image: an untouched Firefox opens a link, for the image's own way of it to
be compared with (test_leaks.py). It has the same display, sound and voices, and the link is typed
as ever; but none of the policies (they're covered up), no extension, and no more settings than it
takes to have no greeting and to find its proxy, the relay.

    untouched.py RELAY LINK DESKTOP FINGERPRINT

DESKTOP: the other's, as JSON; FINGERPRINT: of the certificate that the tests' hosts have, which
the image's own trusts by a policy.
"""

import asyncio
import json
import sys

from dlui_browser import browser, debugger, desktops, protocol, settings

RELAY, LINK, DESKTOP, FINGERPRINT = sys.argv[1:]


async def install(*_: object) -> None:
    """No extension: as if it had said its first word."""
    firefox.heard.put_nowait({"ready": True})


async def agree(*_: object) -> None:
    """Nothing's done about pages' own boxes."""


async def main() -> None:
    await firefox.start()
    await firefox.screen.open(LINK)
    await asyncio.sleep(3600)


fonts = "security.sandbox.content.read_path_whitelist"  # (where the image has them)
settings.EVERY = {
    **settings.PLAIN,
    fonts: settings.USUAL[fonts],
    "network.manage-offline-status": False,
    "network.proxy.type": 1,
    "network.proxy.socks": f"file://{RELAY}",
    "network.proxy.socks_remote_dns": True,
}
# (The processors alone are the desktop's: the machine may have more of them)
desktops.Desktop.settings = lambda desktop, _: {"dom.maxHardwareConcurrency": desktop.processors}
settings.UNASKED, settings.CHROME = {}, ""
debugger.install, debugger.agree = install, agree
order = protocol.Order("untouched", LINK, RELAY, plugin={}, timezone="Europe/Amsterdam")
firefox = browser.Browser(order, slot=1)
firefox.desktop = desktops.Desktop(**json.loads(DESKTOP))
write = firefox._write


def trusting() -> None:
    write()
    known = f"media.test:443:\tOID.2.16.840.1.101.3.4.2.1\t{FINGERPRINT}\t\n"
    (firefox.folder / "home/profile/cert_override.txt").write_text(known)


firefox._write = trusting
asyncio.run(main())
