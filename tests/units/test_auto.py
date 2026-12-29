"""Auto: which tool a link goes to, and sites' names."""

from __future__ import annotations

import pytest
from yt_dlp.extractor import gen_extractor_classes

from dlui.downloaders import default_registry
from dlui.downloaders.auto import BEST, TOOLS, Preference, domain
from dlui.downloaders.base import Downloader
from dlui.downloaders.filehost import FileHost
from dlui.downloaders.matchers import site_label
from dlui.downloaders.registry import Registry, given_after
from dlui.downloaders.ytdlp import YtDlp
from tests.units.common import CURL, MEGA_FILE, MEGA_FOLDER, REG, YT


@pytest.mark.parametrize(
    ("url", "tool"),
    [
        ("https://www.youtube.com/watch?v=dQw4w9WgXcQ", "ytdlp"),
        ("https://youtu.be/dQw4w9WgXcQ", "ytdlp"),
        ("https://vimeo.com/123456", "ytdlp"),
        ("https://www.tiktok.com/@user/video/123", "ytdlp"),
        ("https://x.com/user/status/123456789", "gallerydl"),
        ("https://www.instagram.com/p/abc123/", "gallerydl"),
        ("https://www.pixiv.net/en/artworks/12345", "gallerydl"),
        ("https://danbooru.donmai.us/posts/123", "gallerydl"),
        ("https://example.com/files/archive.zip", "curl"),
        ("https://i.imgur.com/abc.jpg", "curl"),
        # No site's, nor a file's or a folder's by its name: curl's on a hunch, as its server
        # says (a feed's: yt-dlp's, for its episodes, not the feed)
        ("https://example.com/some/page", "curl"),
        ("https://example.com/podcast/feed.xml", "curl"),
        (MEGA_FILE, "megatools"),
        (MEGA_FOLDER, "megatools"),
        (f"{MEGA_FOLDER}/file/hhhhhhhn", "megatools"),  # a folder's file
        ("https://mega.co.nz/#!AbCdEfGh!0123456789abcdefghijklmnopqrstuvwxyzABCDEFG", "megatools"),
        ("https://www.mega.nz/#F!hhhhhhhz!ms1HLf-D_9R3CoIFHwPJ3g!hhhhhhhn", "megatools"),
        ("https://mega.app/folder/hhhhhhhz?ref=x#ms1HLf-D_9R3CoIFHwPJ3g", "megatools"),
        ("https://mega.nz/?_escaped_fragment_=F!hhhhhhhz!ms1HLf-D_9R3CoIFHwPJ3g", "megatools"),
        ("https://mega.nz/folder/hhhhhhhz%23ms1HLf-D_9R3CoIFHwPJ3g", "megatools"),  # (%23: #)
        # MEGA's links megatools can't take are its all the same, to say so (never yt-dlp's)
        ("https://mega.nz/chat/AbCdEfGh#0123456789abcdefghijkl", "megatools"),
        (
            "https://mega.nz/collection/AbCdEfGh#0123456789abcdefghijkl",
            "megatools",
        ),  # (dl-ui lists)
        ("https://www.mega.app/", "megatools"),
        ("https://mega.nz.example.com/folder/x", "curl"),  # (not MEGA's: on a hunch)
    ],
)
def test_auto_resolution(url, tool):
    assert REG.resolve(url).id == tool


def test_auto_has_curl_on_a_hunch_for_a_link_no_site_claims():
    """A web link no site's tool claims, nor a file's or a folder's by its name: curl's, on a
    hunch, taken over by yt-dlp if its server says it's a web page (by open-dir, a page at a
    folder's link), with the options given for them. Open-dir's hunch goes to yt-dlp, not to
    curl (on a hunch too). No hunch where a tool knows the link."""
    reg = default_registry()
    given = {
        "ytdlp": {"embed_metadata": False},
        "opendir": {"depth": "5"},
        "curl": {"filename": "x"},
    }
    page = "https://example.com/download?id=7"
    assert reg.resolve(page).id == "curl" and CURL.on_a_hunch(page)
    fallback = reg.fallback(page, CURL, given)
    assert (fallback["tool"], fallback["options"]["embed_metadata"]) == ("ytdlp", False)
    assert (fallback["folder"]["tool"], fallback["folder"]["options"]["depth"]) == ("opendir", "5")
    folder = "https://example.com/pub/"
    assert reg.resolve(folder).id == "opendir"
    fallback = reg.fallback(folder, reg.get("opendir"), given)
    assert fallback["tool"] == "ytdlp" and "folder" not in fallback
    for sure in ("https://example.com/a.zip", "https://www.youtube.com/watch?v=x", MEGA_FILE):
        assert reg.fallback(sure, reg.resolve(sure)) is None, sure
    assert not CURL.on_a_hunch("https://example.com/a.zip")
    assert not CURL.on_a_hunch("sftp://example.com/x") and CURL.score("sftp://example.com/x") == 1


def with_cyberdrop_dl(*parts: str) -> Registry:
    """The tools, cyberdrop-dl installed, which knows sites by these parts of their hosts' names."""
    reg = default_registry()
    reg.versions["cyberdl"] = "10.18.0"
    reg.get("cyberdl").sites = dict.fromkeys(parts, "Its name")
    return reg


def chain(reg: Registry, url: str) -> list[str]:
    """The tool that Auto picks for a link, and those to take it over from it, one after another."""
    tools, after = [(picked := reg.resolve(url)).id], reg.fallback(url, picked)
    while after:
        tools.append(after["tool"])
        after = after.get("next")
    return tools


@pytest.mark.parametrize("priority", [TOOLS, TOOLS[::-1]])
def test_auto_gives_each_site_to_the_tool_thats_best_there(priority):
    """Whatever the settings' order: videos' and sound's sites to yt-dlp, but for what it doesn't
    have there (a set of photos); those that files are shared on to cyberdrop-dl, a link named as a
    file is too (that's the file's page), where it's installed; to who else knows them, if not."""
    reg = with_cyberdrop_dl("vk.com", "soundcloud", "gofile.io", "dropbox")
    reg.preference = Preference.made(priority, None)
    best = {
        "https://www.facebook.com/radio/videos/3676516585958356/": "ytdlp",
        "https://www.facebook.com/media/set/?set=a.123": "gallerydl",
        "https://www.bbc.co.uk/programmes/b039g8p7": "ytdlp",
        "https://www.tiktok.com/@user/video/123": "ytdlp",
        "https://vm.tiktok.com/ZTR45GpSF/": "ytdlp",
        "https://vk.com/video-1_2": "ytdlp",
        "https://soundcloud.com/someone/a-song": "ytdlp",
        "https://gofile.io/d/abc123": "cyberdl",
        "https://www.dropbox.com/scl/fo/key/hash?rlkey=k&dl=0": "cyberdl",
        "https://www.dropbox.com/scl/fi/abc/report.pdf?rlkey=k&dl=0": "cyberdl",
        "https://www.mediafire.com/file/abc/a.zip": "cyberdl",
    }
    assert {url: reg.resolve(url).id for url in best} == best
    reg.versions["cyberdl"] = None
    assert [reg.resolve(url).id for url in list(best)[-4:]] == [
        "gallerydl",
        "ytdlp",
        "curl",
        "curl",
    ]
    assert "cyberdl" not in chain(reg, "https://gofile.io/d/abc123")


def test_auto_goes_by_the_order_where_none_is_best(monkeypatch):
    """Of the tools that know a link, the first in the settings' order, but one whose extractor for
    it doesn't work after the others. Cyberdrop-dl knows a site by a whole part of its host's name,
    not by some letters of it. Any other link, the tool that fits it best, whatever the order; one
    that a tool knows better than all of them, its."""
    reg = with_cyberdrop_dl("bsky.app", "kick")
    broken = "https://www.reddit.com/r/pics/comments/ab1/t/"
    monkeypatch.setattr(YtDlp, "works", lambda self, url: url != broken)
    others = {
        "https://www.kickstarter.com/projects/1/a": "ytdlp",
        "https://www.pixiv.net/en/artworks/12345": "gallerydl",
        "https://i.bsky.app/a.jpg": "curl",
        "https://example.com/some/page": "curl",
        MEGA_FILE: "megatools",
    }
    post = "https://bsky.app/profile/someone.bsky.social/post/3l4omssdl632g"
    for order in (TOOLS, ("ytdlp", "gallerydl", "cyberdl"), ("cyberdl", "ytdlp", "gallerydl")):
        reg.preference = Preference.made(order, None)
        assert [reg.resolve(url).id for url in (post, broken)] == [order[0], "gallerydl"], order
        assert {url: reg.resolve(url).id for url in others} == others, order

    class Better(Downloader):
        id = "better"

        def score(self, url: str) -> int:
            return 95 if "bsky.app" in url else 0

    reg.add(Better())
    assert reg.resolve(post).id == "better"


def test_yt_dlp_says_which_of_its_extractors_dont_work():
    """Those it has marked as broken, and those that only say why it won't have their site."""
    broken = (ie for ie in gen_extractor_classes() if not ie.working())
    tests = (test["url"] for ie in broken for test in ie.get_testcases(include_onlymatching=True))
    for url in (next(filter(YT.knows_site, tests)), "https://dood.to/e/5s1wmbdacezb"):
        assert YT.knows_site(url) and not YT.works(url), url
    for url in ("https://www.youtube.com/watch?v=dQw4w9WgXcQ", "https://example.com/some/page"):
        assert YT.works(url), url


def test_a_site_thats_an_exception_has_its_tool(monkeypatch):
    """Before all else, the user's plugin for a file host too: with its subdomains, unless one is an
    exception of its own; whatever its links look like, but one that its tool doesn't know and
    another does. It's their word: none takes such a link over."""
    reg = with_cyberdrop_dl()
    monkeypatch.setattr(FileHost, "score", lambda self, url: 120 if "crate" in url else 0)
    sites = {"x.com": "ytdlp", "tiktok.com": "gallerydl", "vm.tiktok.com": "curl"}
    sites |= {"a.example": "curl", "b.example": "ytdlp", "c.example": "opendir"}
    reg.preference = Preference.made(None, sites | {"crate.example": "cyberdl"})
    picks = {
        "https://x.com/user/status/123456789": "ytdlp",
        "https://x.com/user/media": "gallerydl",  # (not yt-dlp's)
        "https://www.tiktok.com/@user/video/123": "gallerydl",
        "https://vm.tiktok.com/ZTR45GpSF/": "curl",
        "https://www.a.example/some/page": "curl",
        "https://a.example/pub/": "curl",
        "https://b.example/some/page": "ytdlp",
        "https://b.example/a.zip": "curl",
        "https://c.example/some/page": "opendir",
        "https://c.example/a.zip": "curl",
        "https://dl.crate.example/f/a.zip": "cyberdl",
        "https://crate.example.org/f/1": "filehost",
        "ftp://x.com/pub/": "opendir",
    }
    assert {url: reg.resolve(url).id for url in picks} == picks
    for url in ("https://x.com/user/status/1", "https://a.example/page", "https://c.example/pub/"):
        assert len(chain(reg, url)) == 1, url
    assert reg.for_page("https://b.example/a.zip", CURL)["tool"] == "ytdlp"


def test_what_takes_a_link_over_from_autos_pick():
    """The next tools that know its site, in order, each with the options given for it; after
    cyberdrop-dl alone, which knows a link by its host only, those that ask what it is."""
    reg = with_cyberdrop_dl("bsky.app", "bunkr", "gofile.io")
    post = "https://bsky.app/profile/someone.bsky.social/post/3l4omssdl632g"
    chains = {
        post: ["gallerydl", "ytdlp", "cyberdl"],
        "https://gofile.io/d/abc123": ["cyberdl", "gallerydl", "ytdlp"],
        "https://bunkr.cr/a/abc123": ["gallerydl", "cyberdl"],
        "https://www.pixiv.net/en/artworks/12345": ["gallerydl"],
        "https://www.mediafire.com/folder/abc/x": ["cyberdl", "curl", "ytdlp"],
        "https://1fichier.com/?abcdefghij": ["cyberdl", "opendir", "ytdlp"],
        "https://www.dropbox.com/scl/fi/abc/report.pdf?rlkey=k&dl=0": ["cyberdl", "curl"],
    }
    assert {url: chain(reg, url) for url in chains} == chains
    given = {"ytdlp": {"quality": "720"}, "cyberdl": {"password": "secret"}}
    after = reg.fallback(post, reg.resolve(post), given)
    assert after["options"]["quality"] == "720" and after["next"]["options"]["password"] == "secret"
    assert given_after(after).keys() == {"ytdlp", "cyberdl"}
    # A link named as a file, which led to a page: whoever has an extractor for it, but one that has
    # had it already
    assert reg.for_page("https://i.imgur.com/AbCdEfG.jpg", CURL)["tool"] == "gallerydl"
    share = "https://www.dropbox.com/scl/fi/abc/report.pdf?rlkey=k&dl=0"
    assert reg.for_page(share, CURL)["tool"] == "ytdlp"


def test_auto_gives_cyberdrop_dl_no_link_that_it_asks_others_about():
    """X's, TikTok's and Reddit's: it asks another service about them, which is told the link so.
    Not as Auto's pick, nor after it, even first in the order; but as an exception, the user's."""
    reg = with_cyberdrop_dl("x.com", "twitter.com", "tiktok", "reddit.com")
    reg.preference = Preference.made(["cyberdl"], None)
    links = {
        "https://x.com/user/status/123456789": ["gallerydl", "ytdlp"],
        "https://www.reddit.com/r/pics/comments/ab1/t/": ["gallerydl", "ytdlp"],
        "https://www.tiktok.com/@user/video/123": ["ytdlp", "gallerydl"],
        "https://www.tiktok.com/some/page": ["curl", "ytdlp"],
    }
    assert {url: chain(reg, url) for url in links} == links
    reg.preference = Preference.made(None, {"x.com": "cyberdl"})
    assert reg.resolve("https://x.com/user/status/123456789").id == "cyberdl"


@pytest.mark.parametrize(
    ("text", "written"),
    [
        ("tiktok.com", "tiktok.com"),
        ("  TikTok.COM ", "tiktok.com"),
        ("https://www.TikTok.com/@someone?lang=en", "tiktok.com"),
        ("www.x.com", "x.com"),
        ("*.reddit.com", "reddit.com"),
        (".reddit.com.", "reddit.com"),
        ("vm.tiktok.com:443", "vm.tiktok.com"),
        ("x.com/someone", "x.com"),
        ("bbc.co.uk", "bbc.co.uk"),
        ("bücher.de", "xn--bcher-kva.de"),
        ("xn--bcher-kva.de", "xn--bcher-kva.de"),
    ],
)
def test_sites_as_auto_keeps_them(text, written):
    assert domain(text) == written


@pytest.mark.parametrize(
    "text",
    [
        "",
        "   ",
        "localhost",
        "not a domain",
        "1.2.3.4",
        "http://[::1]/",
        "a..b",
        "-x.com",
        f"{'x' * 64}.com",
        "x.com:port:",
        "https://",
        "*",
        "tiktok,com",
    ],
)
def test_lines_that_arent_sites(text):
    with pytest.raises(ValueError, match="Not a site's domain"):
        domain(text)


def test_autos_preference_made_and_kept():
    """Sites as their domains, each once (the last said is its tool); the tools that an order leaves
    out after it; None: the defaults. One kept wrong is the default (and says so)."""
    given = {"https://www.X.com/a": "curl", "reddit.com": "ytdlp", "x.com": "ytdlp"}
    made = Preference.made(["ytdlp"], given)
    assert made == Preference(
        ("ytdlp", "gallerydl", "cyberdl"), {"x.com": "ytdlp", "reddit.com": "ytdlp"}
    )
    assert Preference.made(None, None) == Preference() == Preference(TOOLS, {})
    for order, sites, why in (
        (["curl"], None, "not 'curl'"),
        (None, {"x.com": "megatools"}, "not 'megatools'"),
        (None, {"nowhere": "curl"}, "Not a site's domain"),
        (None, {f"{n}.com": "curl" for n in range(1001)}, "At most 1000"),
    ):
        with pytest.raises(ValueError, match=why):
            Preference.made(order, sites)
    for order, sites in (('["nope"]', None), ("{bad json", None), (None, "[1, 2]"), (None, '"x"')):
        assert Preference.loaded(order, sites) == Preference(), (order, sites)
    for mine in (made, Preference(), Preference.made(["cyberdl"], None)):  # kept, and back
        assert Preference.loaded(*mine.kept().values()) == mine
    # An order that's the default as that, to be a newer dl-ui's then
    assert Preference().kept() == {"auto_priority": "null", "auto_exceptions": "{}"}
    # A link's host as its domains are written: its case, IDNA, a dot at its end
    bucher = Preference.made(None, {"bücher.de": "curl"})
    for url, tool in (
        ("https://WWW.Bücher.de./x", "curl"),
        ("http://bücher.de", "curl"),
        ("https://notbücher.de/x", None),
        ("nonsense", None),
    ):
        assert bucher.exception(url) == tool, url


def test_the_sites_a_tool_is_best_at_are_domains_each_ones_alone():
    """As links are looked up by them: a domain written otherwise would have no effect, and one of
    two tools', or part of another, only the first's."""
    sites = [site for theirs in BEST.values() for site in theirs]
    assert [domain(site) for site in sites] == sites and len(set(sites)) == len(sites)
    assert not [site for site in sites if any(site.endswith(f".{other}") for other in sites)]


def test_site_labels():
    assert site_label("https://youtu.be/dQw4w9WgXcQ") == "YouTube"
    assert site_label("https://www.flickr.com/photos/someone/albums/72157720123456789") == "Flickr"
    assert site_label("https://x.com/user/status/123456789") == "X"
    assert site_label("https://edition.cnn.com/2026/11/30/world/video/x") == "CNN"
    # yt-dlp's: by their domains, as its extractors are named for what they get there too
    assert site_label("https://rumble.com/c/Styxhexenhammer666") == "Rumble"
    assert site_label("https://space.bilibili.com/3985676/video") == "Bilibili"
    assert site_label("https://tv.nrk.no/serie/groenn-glede") == "NRK"
    assert site_label("http://espn.go.com/video/clip?id=10365079") == "ESPN"  # (its own host)
    assert site_label("https://t.me/europa_press/613") == "Telegram"
    # ... or by their domains themselves, where their names say no more
    assert site_label("https://vid.ly/2i3o9j/embed") == "vid.ly"  # (VidLy)
    assert site_label("https://music.163.com/#/song?id=550136151") == "163.com"
    assert site_label("http://www.bbc.co.uk/iplayer/episodes/b05rcz9v") == "bbc.co.uk"
    # Hosts: the domain they are part of
    assert site_label("https://cdimage.debian.org/debian-cd/current/a.iso") == "debian.org"
    assert site_label("https://download.example.co.uk/a.zip") == "example.co.uk"
    assert site_label("http://127.0.0.1:8080/a.zip") == "127.0.0.1"
    # Sites the tools have no name for: Mega (megatools')
    assert site_label(MEGA_FILE) == site_label("https://mega.co.nz/#!x!y") == "MEGA"
    assert site_label("https://www.mega.app/folder/x#y") == "MEGA"


def test_cyberdrop_dls_sites_named_by_their_hosts_are_shown_by_their_domains():
    """As sites the tools have no name for are: "mail.ru" of "cloud.mail.ru"; a site of more than
    one host by the domain of the one it's named by. Its other names are as it writes them."""
    tool = default_registry().get("cyberdl")
    tool.sites = {
        "cloud.mail.ru": "cloud.mail.ru",
        "archive.org": "Archive.org",
        "videos.example": "Videos.example",
        "mirror.test": "Videos.example",
        "kick.com": "Kick",
    }
    shown = {
        "https://cloud.mail.ru/public/abc/def": "mail.ru",
        "https://ia800.us.archive.org/1/items/x/y.mp4": "archive.org",
        "https://www.mirror.test/e/abc": "videos.example",
        "https://kick.com/someone": "Kick",
    }
    assert {url: tool.site(url) for url in shown} == shown
