"""Firefox's settings for a run's profile (its ``user.js``), beside the policies (../policies.json)
and the run's desktop (``desktops``). A rule for both: what a page can't see is switched off, what
it can see stays as Mozilla ships it. The image's tests compare all a page can read
(``tests/browser/test_leaks.py``).
"""

from __future__ import annotations

import json

from dlui_browser.desktops import FONTS

Setting = str | int | bool

NOBODY = "https://off.invalid/"

# Its requests go where the extension says, the run's relay (extension/background.js). Firefox
# itself is told of no proxy, as it would then look up no name at all, not even an address
# server's for WebRTC, which a page can see. So any that the extension doesn't send on goes to
# this machine, where the jail refuses it.
WAY_OUT: dict[str, Setting] = {
    "network.proxy.type": 0,
    "network.dns.forceResolve": "localhost",  # (looked up without a network, as 127.0.0.1 isn't)
    "network.manage-offline-status": False,  # (without a network, pages would be told of it)
    "media.peerconnection.ice.loopback": True,  # the container's only address
}

# Nothing of its own goes to Mozilla, nor to anyone else (the policies turn the rest off)
QUIET: dict[str, Setting] = {
    "app.normandy.enabled": False,
    "browser.discovery.enabled": False,
    "browser.ml.enable": False,
    "browser.newtabpage.activity-stream.asrouter.providers.cfr": "",
    "browser.newtabpage.activity-stream.asrouter.providers.message-groups": "",
    "browser.newtabpage.activity-stream.asrouter.providers.messaging-experiments": "",
    "browser.newtabpage.activity-stream.feeds.system.topstories": False,
    "browser.newtabpage.activity-stream.feeds.telemetry": False,
    "browser.newtabpage.activity-stream.telemetry": False,
    "browser.region.network.url": "",
    "browser.region.update.enabled": False,
    "browser.safebrowsing.blockedURIs.enabled": False,
    "browser.safebrowsing.downloads.enabled": False,
    "browser.safebrowsing.downloads.remote.enabled": False,
    "browser.safebrowsing.malware.enabled": False,
    "browser.safebrowsing.phishing.enabled": False,
    "browser.safebrowsing.provider.google.updateURL": "",
    "browser.safebrowsing.provider.google4.updateURL": "",
    "browser.safebrowsing.provider.mozilla.updateURL": "",
    "browser.search.serpEventTelemetryCategorization.enabled": False,
    "browser.search.update": False,
    "browser.topsites.contile.enabled": False,
    "datareporting.healthreport.uploadEnabled": False,
    "datareporting.usage.uploadEnabled": False,
    "dom.push.connection.enabled": False,
    "extensions.blocklist.enabled": False,
    "extensions.getAddons.cache.enabled": False,
    "extensions.systemAddon.update.enabled": False,
    "media.gmp-gmpopenh264.autoupdate": False,
    "media.gmp-manager.updateEnabled": False,
    "media.gmp-manager.url": "",
    "media.gmp-manager.url.override": "data:,",
    "media.gmp-widevinecdm.autoupdate": False,
    "network.captive-portal-service.enabled": False,
    "network.connectivity-service.enabled": False,
    "network.dns.disablePrefetch": True,
    "network.http.speculative-parallel-limit": 0,
    "network.predictor.enabled": False,
    "network.prefetch-next": False,
    "privacy.annotate_channels.strict_list.enabled": False,
    "privacy.trackingprotection.annotate_channels": False,
    "privacy.trackingprotection.pbmode.enabled": False,
    "security.OCSP.enabled": 0,
    "security.pki.crlite_mode": 0,
    "security.remote_settings.crlite_filters.enabled": False,
    "security.remote_settings.intermediates.enabled": False,
    # Asked for once a profile whatever the policies say (the second one is what's asked)
    "services.settings.base_attachments_url": (
        f"https://firefox.settings.services.mozilla.com/v2|{NOBODY}"
    ),
    "toolkit.telemetry.archive.enabled": False,
    "toolkit.telemetry.enabled": False,
    "toolkit.telemetry.server": "data:,",
    "toolkit.telemetry.unified": False,
}

# A window with the page in it and nothing else: no greeting, no question, no bar on top
PLAIN: dict[str, Setting] = {
    "browser.aboutwelcome.enabled": False,
    "browser.newtabpage.enabled": False,
    "browser.privatebrowsing.autostart": False,  # (a private window says so in every request)
    "browser.sessionstore.resume_from_crash": False,
    "browser.shell.checkDefaultBrowser": False,
    "browser.startup.homepage_override.mstone": "ignore",
    "browser.startup.page": 0,
    "browser.toolbars.bookmarks.visibility": "never",
    "datareporting.policy.dataSubmissionEnabled": False,
    "security.sandbox.warn_unprivileged_namespaces": False,  # (a bar, 48 pixels of the page's)
    "termsofuse.bypassNotification": True,
    # A page's window with a size of its own would be one more on the display, over the page
    "browser.link.open_newwindow.restriction": 0,
}

# What Firefox would ask over a page, where nothing can be pressed then, isn't asked in a run's
# browser: whether to leave a page that would rather not be left (it's told that it's left, as
# ever), and whether it may send notifications, say, or know the location. That's hidden, by the
# style of Firefox's own window (userChrome.css), so for the page nobody has answered yet: a policy
# that turns it down would be told to every page.
UNASKED: dict[str, Setting] = {
    "dom.disable_beforeunload": True,
    "toolkit.legacyUserProfileCustomizations.stylesheets": True,
}
CHROME = "#notification-popup { display: none !important; }\n"

# As most have it, where this machine or the policies would show
USUAL: dict[str, Setting] = {
    "dom.quotaManager.temporaryStorage.fixedLimit": 50 << 20,  # KiB: 10 GiB a site, any disk's
    "media.eme.enabled": False,  # (its module comes from Google: 91% of Linux's have none)
    # Software graphics (Mesa / llvmpipe) isn't named to pages: Firefox's own hardening hides it
    "privacy.baselineFingerprintingProtection.overrides": "+WebGLRenderInfo",
    "privacy.globalprivacycontrol.enabled": False,
    # Fonts out of the usual folders, which its page processes couldn't read
    "security.sandbox.content.read_path_whitelist": f"{FONTS}/",
}

# Fewer processes, less memory: one page is open, once
SMALL: dict[str, Setting] = {
    "browser.newtab.preload": False,
    "browser.sessionhistory.max_total_viewers": 0,
    "dom.ipc.processCount": 1,
    "dom.ipc.processCount.webIsolated": 1,
    "dom.ipc.processPrelaunch.enabled": False,
    "network.process.enabled": False,
}

# The socket that the extension is put in by (``debugger``), in the run's own folder
DEBUGGER: dict[str, Setting] = {
    "devtools.chrome.enabled": True,
    "devtools.debugger.prompt-connection": False,
    "devtools.debugger.remote-enabled": True,
}

EVERY = {**WAY_OUT, **QUIET, **PLAIN, **USUAL, **SMALL, **DEBUGGER}


def user_js(desktop: dict[str, Setting]) -> str:
    """Every run's, and its desktop's."""
    told = {**EVERY, **desktop}
    return "".join(f"user_pref({json.dumps(k)}, {json.dumps(v)});\n" for k, v in told.items())
