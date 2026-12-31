"""What sites are told: a link's user name and password, its own server alone; the page a file is
on, its site alone."""

from __future__ import annotations

import base64
import json
import sys
from pathlib import Path
from typing import Any
from urllib.parse import quote

import pytest

from dlui.downloaders import Item, cyberdl, gallerydl, opendir, ytdlp
from dlui.downloaders.base import fetch_args, same_server
from dlui.errors import UserError
from dlui.jail.sandbox import Secret
from tests.units.common import GDL, REG, YT, ctx, secret, sent


async def test_ytdlp_and_gallerydl_keep_a_links_credentials_off_their_command_lines(tmp_path):
    """``user:password@``, as it's listed and named (and gallery-dl's downloaded): yt-dlp's link
    in a file of their own (a command line is anyone's to read), which it keeps to the link's
    server; gallery-dl's without them (its direct link's Referer would send them on), and they go
    apart, in its config, for a direct link's request alone. (yt-dlp's downloads and clips go
    from its listing: ``test_ytdlp_downloads_…``.)"""
    url = "https://me:s3cret@ex.com/a/pic.jpg"
    c, asked = ctx(tmp_path, url=url), []

    async def run(argv: list[str], **_: Any) -> str:
        asked.append(argv)
        found = {"id": "a", "title": "A", "path": "x/a.jpg", "url": None, "size": None}
        return json.dumps(found | {"date": None, "duration": None, "image": True, "video": False})

    for tool in (YT, GDL):
        options = tool.validate({})
        asked.clear()
        if tool is GDL:
            asked.append(tool.build_command(url, options, c))
        await tool.list_items(url, options, c, run)
        await tool.find_title(url, options, c, run)
        assert len(asked) == (3 if tool is GDL else 2)
        for argv in asked:
            assert "s3cret" not in " ".join(argv), argv
            if tool is YT:
                assert secret(argv, "--batch-file") == f"{url}\n", argv
            else:
                assert argv[-2:] == ["--", "https://ex.com/a/pic.jpg"], argv
    told = json.loads(secret(GDL.build_command(url, GDL.validate({}), c), "-c"))
    auth = "Basic " + base64.b64encode(b"me:s3cret").decode()
    assert told["extractor"]["directlink"] == {"headers": {"Authorization": auth}}
    plain = ctx(tmp_path, url="https://ex.com/a/pic.jpg")  # (none: as it is, named as it was)
    for tool in (YT, GDL):
        argv = tool.build_command(plain.url, tool.validate({}), plain)
        assert argv[-2:] == ["--", "https://ex.com/a/pic.jpg"]
    told = json.loads(secret(GDL.build_command(plain.url, GDL.validate({}), plain), "-c"))
    assert "directlink" not in told["extractor"]


def test_what_cyberdrop_dl_says_of_a_file_is_a_web_link_and_headers(tmp_path):
    """curl is told of a file by what cyberdrop-dl says of it, in a config file: nothing else gets
    there (a line of its own, a local file, headers read from one)."""

    c = ctx(tmp_path, url="https://a.b/s/1")

    def said(**more):
        return cyberdl._item({"key": "k", "path": "Trip/a.jpg", **more}, c)

    item = said(
        url="https://a.b/a.jpg", headers={"Referer": "https://a.b/", "@/etc/x": "", "X": "1\n"}
    )
    assert (item.url, item.thumb) == ("https://a.b/a.jpg", "https://a.b/a.jpg")
    assert item.data == {"path": "a.b/Trip/a.jpg", "headers": {"Referer": "https://a.b/"}}
    for wrong in (
        'https://a.b/"\nproxy = ""',
        "file:///etc/x",
        "https:///x",
        "https://a.b/ x",
        None,
    ):
        assert said(url=wrong) is None, wrong
    assert said(url="https://a.b/a.jpg", thumb="file:///etc/x").thumb is None


def test_no_referer_carries_whats_after_a_links_hash(tmp_path):
    """A browser never sends what's after a page's "#" (MEGA's key, say), nor does dl-ui."""
    argv = fetch_args(ctx(tmp_path, url="https://mega.nz/folder/AbCdEfGh#SeCrEtKeY"))
    assert sent(argv)["Referer"] == "https://mega.nz/"
    assert not any("SeCrEtKeY" in str(arg) for arg in argv)


def test_no_referer_carries_a_links_credentials(tmp_path):
    """Nor its credentials (``user:password@``), which a browser never sends either."""
    argv = fetch_args(ctx(tmp_path, url="https://me:s3cret@h/a/?x=1#key"))
    assert sent(argv)["Referer"] == "https://h/"
    assert not any("s3cret" in str(arg) for arg in argv)


def test_a_links_credentials_are_its_servers_alone_whichever_tool_has_it(tmp_path, monkeypatch):
    """Told apart from the link (in a file of their own), for its server: an open directory's
    files are on it, so its curl has them; cyberdrop-dl's are on other servers, so neither it nor
    its curl has them. gallery-dl's link goes without them, its direct link's request with them;
    dl-ui's own requests for what's on that server have them too (yt-dlp's files' too, and an open
    directory's pictures), but none for another one's."""
    link = "https://me:s3cret@files.test/share/x.jpg#k"
    c = ctx(tmp_path, url=link)

    def told(argv) -> str:
        return " ".join(arg.text if isinstance(arg, Secret) else str(arg) for arg in argv)

    assert 'user = "me:s3cret"' in told(opendir.OpenDirectory()._curl({}, c))
    tool = cyberdl.Cyberdl()
    monkeypatch.setattr(cyberdl.Cyberdl, "_python", lambda self: Path(sys.executable))
    spec: dict = {"mode": "download"}
    said = told(tool._run({"password": None}, c, spec))
    assert "s3cret" not in said and "https://files.test/share/x.jpg#k" in said
    gdl = gallerydl.GalleryDl()
    argv = gdl._shared({}, c) + gallerydl._link(link)
    assert "s3cret" not in " ".join(map(str, argv))
    auth = "Basic " + base64.b64encode(b"me:s3cret").decode()
    assert f'"Authorization": "{auth}"' in told(argv)
    # (yt-dlp keeps them to the link's server itself, but for dl-ui's)
    for tool in (gdl, YT, opendir.OpenDirectory()):
        on = told(tool.asks_with(Item("x", "x.jpg"), "https://files.test/x.jpg", c)[0])
        assert 'user = "me:s3cret"' in on
        assert tool.asks_with(Item("x", "x.jpg"), "https://cdn.files.test/x.jpg", c) == ((), {})


async def test_ytdlps_links_on_a_links_server_dont_say_its_credentials(tmp_path):
    """yt-dlp keeps a link's ``user:password@`` in its videos' links on that server: a video's
    clip and picture are fetched by those links without them (a command line is anyone's to
    read), with them apart for that server alone (nor in the page's link that it says they need),
    as the page's listing has them; and its videos, without the listed playlist, are handed to
    yt-dlp in a file of their own."""
    c = ctx(tmp_path, url="https://me:s3cret@files.test/page")
    (c.job_dir / "listed.json").write_text("{}")

    def printing(line: str):  # (yt-dlp, printing a video's link and the rest)
        async def run(argv: list[str], **_: Any) -> str:
            assert argv[-2:] == ["--load-info-json", str(c.job_dir / "listed.json")]
            assert "--batch-file" not in argv  # (its page never asked for again)
            return line

        return run

    needs = json.dumps({"Referer": "https://me:s3cret@files.test/page"})
    for at, kept in (("files.test", True), ("cdn.test", False)):
        found = printing(f"https://me:s3cret@{at}/v.mp4\t20\thttps\tavc1\t{needs}\n")
        media = await YT.preview_source(Item("v", "v.mp4"), YT.validate({}), c, found)
        assert media.url == f"https://{at}/v.mp4"
        assert media.headers == {"Referer": "https://files.test/page"}
        told = " ".join(arg.text for arg in media.args if isinstance(arg, Secret))
        assert ('user = "me:s3cret"' in told) is kept
    item = ytdlp._item({"id": "v", "thumbnail": "https://me:s3cret@files.test/v.jpg"})
    assert item.thumb == "https://files.test/v.jpg"
    videos = [Item("v", "v.mp4", data={"url": "https://me:s3cret@files.test/v.mp4"})]
    argv = ytdlp._playlist_of(videos, c, "some.json")  # (no listed playlist)
    assert "s3cret" not in " ".join(map(str, argv))
    assert secret(argv, "--batch-file") == "https://me:s3cret@files.test/v.mp4\n"


async def test_ytdlp_downloads_a_password_links_videos_from_its_listing_without_it(tmp_path):
    """yt-dlp keeps a link's ``user:password@`` in all it finds there, its videos' Referer too
    (the page's link), which it would send with them: such a link's listing is kept without it
    but in the links yt-dlp fetches, a page there that it would extract anew listed in full (a
    page further down extracted without it), and its downloads go from that, never from the
    link (nor, listed before, from none)."""
    link, on = "https://me:s3cret@files.test/page", "https://me:s3cret@files.test"
    c = ctx(tmp_path, url=link)

    def video(n: int) -> dict:
        own = {"url": f"{on}/v{n}.mp4", "http_headers": {"Referer": f"{on}/page"}}
        return {"id": f"v{n}", "title": f"V{n}", "webpage_url": f"{on}/page", **own} | {
            "webpage_url_domain": "me:s3cret@files.test",
            "formats": [own],
            "thumbnails": [{"url": f"{on}/v{n}.jpg"}],
        }

    def page(*entries: dict) -> dict:
        return {"_type": "playlist", "id": "page", "webpage_url": f"{on}/page"} | {
            "extractor_key": "Generic",
            "entries": list(entries),
        }

    def there(at: str) -> dict:  # (a link to a page there, of another site's: not a playlist)
        return {"_type": "url", "url": f"{on}/{at}", "ie_key": "Elsewhere"}

    listed = {
        link: page(video(1), there("sub"), there("v3")),
        f"{on}/sub": page(video(2), there("deeper")),
        f"{on}/v3": video(3),
    }

    async def run(argv: list[str], **_: Any) -> str:
        return json.dumps(listed[secret(argv, "--batch-file").strip()])

    def said(value: Any, key: str | None = None) -> list[str | None]:
        """Where the password is in what's handed to yt-dlp: its fields' names."""
        if isinstance(value, dict):
            return [name for key, each in value.items() for name in said(each, key)]
        if isinstance(value, list):
            return [name for each in value for name in said(each, key)]
        return [key] if "s3cret" in str(value) else []

    items = await YT.list_items(link, YT.validate({}), c, run)
    deeper = "https://files.test/deeper"
    assert [item.key for item in items] == ["v1", "v2", deeper, "v3"]
    kept = json.loads((c.job_dir / "listed.json").read_text())
    assert [entry.get("id") or entry["url"] for entry in kept["entries"]] == [
        "v1",
        "v2",
        deeper,
        "v3",
    ]
    assert set(said(kept)) == set(said([item.data for item in items])) == {"url"}
    assert kept["entries"][0]["formats"][0]["http_headers"] == {
        "Referer": "https://files.test/page"
    }
    assert kept["entries"][0]["webpage_url_domain"] == "files.test"
    argv = YT.build_command(link, YT.validate({}), c)
    assert argv[-3:] == ["--no-clean-info-json", "--load-info-json", str(c.job_dir / "listed.json")]
    assert "--batch-file" not in argv and "s3cret" not in " ".join(argv)
    assert YT.lists_first(link) and not YT.lists_first("https://files.test/page")
    single = Item("v", "v.mp4")  # (a single video: its listing's too, through its profile, and
    for by in (YT.listed_link, YT.listed_source, YT.downloads_listed):  # listed again once old)
        assert by(single, link) and not by(single, "https://files.test/page")
    before = [Item("v4", "v4.mp4", data=video(4)), Item("on", "on", data=there("on"))]
    assert ytdlp._playlist_of(before, c, "chosen.json")[-1] == str(c.job_dir / "chosen.json")
    chosen = json.loads((c.job_dir / "chosen.json").read_text())  # (listed by an older dl-ui)
    assert set(said(chosen)) == {"url"} and chosen["entries"][1]["url"] == "https://files.test/on"
    (c.job_dir / "listed.json").unlink()
    with pytest.raises(UserError, match="were not listed"):
        YT.build_command(link, YT.validate({}), c)


@pytest.mark.parametrize("times", [0, 1, 2])
async def test_a_player_in_a_page_behind_a_password_is_asked_for_without_it(tmp_path, times):
    """yt-dlp tells another site's player in a page that page's link, password and all, as it asks
    for it: so it's to say what's in a page behind a password, not to follow it. What that is, or
    where its page leads on (once), is asked for without it, but to sign in to its own server:
    however many times over it's encoded in there."""
    login, clean = "me:p%40s3cret@", "https://files.test/page"
    link = f"https://{login}files.test/page"
    c, given = ctx(tmp_path, url=link), []

    def saying(link: str, page: str) -> str:  # (which page it's in)
        for _ in range(times):
            page = quote(page, safe="")
        return f"{link}?in={page}&x=1#page={page}"

    next_ = f"https://{login}files.test/next"
    leads = {
        link: saying(next_, link),
        saying(next_, clean): saying("https://player.test/1", next_),
        (round_ := f"https://{login}files.test/round"): round_,
    }

    async def run(argv: list[str], **_: Any) -> str:
        if "--batch-file" in argv:
            assert Path(argv[2]).name == "ytdlp_run.py"
            return json.dumps({"_type": "url", "url": leads[secret(argv, "--batch-file").strip()]})
        assert Path(argv[0]).name == "yt-dlp"
        given.append(json.loads(secret(argv, "--load-info-json"))["url"])
        return json.dumps({"id": "1", "title": "Lecture"})

    items = await YT.list_items(link, YT.validate({}), c, run)
    assert [item.key for item in items] == ["1"]
    await YT.list_items(round_, YT.validate({}), c, run)
    player = saying("https://player.test/1", "https://files.test/next")
    assert given == [player, "https://files.test/round"]


async def test_ytdlp_follows_nothing_from_a_page_behind_a_password_for_its_title(tmp_path):
    """Its title's looked up as it waits: a player in the page would be told the password too."""
    ran = []

    async def run(argv: list[str], **_: Any) -> str:
        ran.append(Path(argv[2]).name == "ytdlp_run.py")
        return '{"title": "Page"}'

    for link in ("https://me:s3cret@files.test/page", "https://files.test/page"):
        assert await YT.find_title(link, YT.validate({}), ctx(tmp_path, url=link), run) == "Page"
    assert ran == [True, False]


@pytest.mark.parametrize(
    ("url", "other", "same"),
    [
        ("https://me:s3cret@h.test/a", "https://h.test/b", True),
        ("https://h.test/a", "https://H.TEST/b", True),
        ("https://h.test/a", "http://h.test/a", False),
        ("https://h.test/a", "https://h.test:8443/a", False),
        ("https://h.test/a", "https://cdn.h.test/a", False),
        ("https://h.test:99999/a", "https://h.test/a", False),
    ],
)
def test_links_on_one_server(url, other, same):
    assert same_server(url, other) is same


@pytest.mark.parametrize(
    ("page", "links", "told"),
    [
        ("https://h.test/g?key=1", [], "https://h.test/"),
        ("https://h.test/g?key=1", ["https://h.test/1.jpg"], "https://h.test/"),
        ("https://h.test/g?key=1", ["https://cdn.h.test/1.jpg"], "https://h.test/"),
        ("https://h.test/g?key=1", ["https://h.test:8443/1.jpg"], "https://h.test/"),
        ("https://h.test/g?key=1", ["https://h.test/1.jpg", "http://h.test/2.jpg"], None),
        ("http://h.test:81/g?key=1", ["http://h.test/1.jpg"], "http://h.test:81/"),
        ("http://h.test/g?key=1", ["https://h.test/1.jpg"], "http://h.test/"),
        # (however it's written: curl takes any case, and what has no scheme for http://)
        ("HTTPS://h.test/g?key=1", ["HTTPS://h.test/1.jpg"], "https://h.test/"),
        ("https://h.test/g?key=1", ["HTTP://h.test/1.jpg"], None),
        ("https://h.test/g?key=1", ["h.test/1.jpg"], None),
    ],
)
def test_a_site_is_told_a_pages_site_alone(tmp_path, page, links, told):
    """Which page a picture's asked for from (a key in its link, say) no site is told, not the
    page's own, which may send it on to another: curl says the same there. In the clear, to
    http:// from https://, nothing's said, as browsers have it."""
    argv = fetch_args(ctx(tmp_path, url=page), *links)
    assert (sent(argv).get("Referer") if "-K" in argv else None) == told


@pytest.mark.parametrize("tool", [GDL, REG.get("opendir")], ids=lambda tool: tool.id)
def test_nor_is_it_as_sizes_are_looked_up_in_the_clear(tmp_path, tool):
    """Their links are in a file of their own, not on the command line. (An open directory's are
    by http://, say, where its https:// link leads there.)"""
    c, told = ctx(tmp_path, url="https://h.test/od/"), {}
    for scheme in ("https", "http"):
        item = Item("a", "a.bin", url=f"{scheme}://h.test/od/a.bin", idx=0)
        argv, _ = tool.details_command(tool.validate({}), c, [item])
        told[scheme] = sent(argv).get("Referer")
    assert told == {"https": "https://h.test/", "http": None}


@pytest.mark.parametrize(
    ("link", "told"),
    [
        ("https://cdn.test/1.mp4", "https://embed.test/"),
        ("https://embed.test/1.mp4", "https://embed.test/"),
        ("http://cdn.test/1.mp4", None),
    ],
)
def test_nor_is_it_where_a_tool_says_which_page_a_file_is_on(tmp_path, link, told):
    """yt-dlp gives a video's link with its page's whole address (a Referer), for dl-ui's clips."""
    own = {"referer": "https://embed.test/v?key=1", "X-Its-Own": "said"}
    said = sent(fetch_args(ctx(tmp_path, url="https://h.test/g"), link, kind="video", own=own))
    assert (said.get("Referer"), said["X-Its-Own"]) == (told, "said")
