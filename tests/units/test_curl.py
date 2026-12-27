"""curl: its command lines, its one file, what its output says, and links it has on a hunch."""

from __future__ import annotations

import json
from dataclasses import replace
from pathlib import Path

import pytest

from dlui.downloaders import Item, opendir
from dlui.downloaders.base import JobState, Probed, Unsuited, url_basename
from dlui.downloaders.options import OptionError, validate_options
from dlui.jail.sandbox import Secret
from dlui.media import previews
from tests.units.common import CURL, SOCKS, YT, ctx, flag, left, secret, sent, values


def test_curl_command_names_and_resume(tmp_path):
    opts = validate_options(CURL.options, {})
    argv = CURL.build_command("https://ex.com/a/file.zip", opts, ctx(tmp_path))
    assert argv[1] == "-q"
    assert flag(argv, "-o") == "file.zip"
    assert flag(argv, "-C") == "-"
    assert flag(argv, "--output-dir") == str(tmp_path / "dl" / "ex.com")
    assert secret(argv, "-K") == 'noproxy = "*"\n'
    assert flag(argv, "--proto") == "=http,https"
    assert (flag(argv, "--speed-limit"), flag(argv, "--speed-time")) == ("1", "60")  # stalls
    assert flag(argv, "-D") == "-"  # the response headers: whether the server can resume
    # A server that can't send part of a file: the download starts over
    no_ranges = replace(ctx(tmp_path), last={"ranges": False})
    argv = CURL.build_command("https://ex.com/a/file.zip", opts, no_ranges)
    assert flag(argv, "-o") == "file.zip"
    assert "-C" not in argv
    # no file-like name: let the server name it (no resume possible)
    argv = CURL.build_command("https://ex.com/download?id=3", opts, ctx(tmp_path, SOCKS))
    assert "-J" in argv
    assert "-C" not in argv
    assert secret(argv, "-K") == f'proxy = "{SOCKS.url}"\nnoproxy = ""\n'
    assert CURL.resumable("https://ex.com/download?id=3", opts, {"ranges": True}) is False
    # Starting over, what the last run left keeps its own name: the file gets the server's.
    left = tmp_path / "dl" / "ex.com" / "served.zip"
    left.parent.mkdir(parents=True, exist_ok=True)
    left.write_bytes(b"part")
    CURL.build_command(
        "https://ex.com/download?id=3", opts, replace(ctx(tmp_path), last={"partial": str(left)})
    )
    assert not left.exists()
    kept = [p.name.rsplit(".", 1)[0] for p in left.parent.glob("served*")]
    assert kept == ["served.zip.partial"]
    assert CURL.resumable("https://ex.com/a/file.zip", opts, {}) is None  # not known yet


def test_curl_keeps_a_links_credentials_off_its_command_line(tmp_path):
    """``user:password@``: in a file of curl's own (a command line is anyone's to read), the link
    going without them, as it's downloaded and as its server is asked what it is."""
    url = "https://me:s3cret@ex.com/a/file.zip"
    c, options = ctx(tmp_path, url=url), CURL.validate({})
    for argv in (CURL.build_command(url, options, c), CURL._probe_command(url, options, c, True)):
        assert "s3cret" not in " ".join(argv) and argv[-1] == "https://ex.com/a/file.zip"
        configs = [value.text for value in values(argv, "-K") if isinstance(value, Secret)]
        assert 'user = "me:s3cret"\n' in configs


async def test_curl_lists_its_one_file_as_its_written_and_once_saved(tmp_path):
    """curl's listing is the one file a job's runs write (nothing is run): as one writes it, by its
    name then, to play as far as it's there (the file its run is on, as far as it is); then as it
    was saved, found there, and a video's clips cut from it."""
    url, context = "https://ex.com/a/clip.mp4", ctx(tmp_path, url="https://ex.com/a/clip.mp4")
    options = validate_options(CURL.options, {})
    assert CURL.can_list and CURL.one_file
    assert await CURL.list_items(url, options, context, run=None) is None  # nothing there yet
    assert CURL.done_keys(context) == set()
    saved = tmp_path / "dl" / "ex.com" / "clip (1).mp4"  # (its name was taken)
    saved.parent.mkdir()
    saved.write_bytes(b"x" * 4)
    state = JobState()
    state.update(partial=str(saved), bytes_done=4, bytes_total=10)  # (as its run writes it)
    context.last = dict(state.stats)  # (its job's, as its listing has them)
    [item] = await CURL.list_items(url, options, context, run=None)
    assert (item.key, item.name, item.url, item.done) == (url, "clip (1).mp4", url, False)
    CURL.poll(state, context)
    assert [state.stats[k] for k in ("downloading", "file_bytes", "file_size")] == [[url], 4, 10]
    assert CURL.partial(context, item, state) == str(saved) and CURL.done_keys(context) == set()
    assert CURL.partial(context, replace(item, key="other"), state) is None
    saved.write_bytes(b"x" * 10)
    state.update(partial=None)  # (saved)
    CURL.poll(state, context)
    assert state.stats["downloading"] == [] and CURL.partial(context, item, state) is None
    context.files = [str(saved)]
    [item] = await CURL.list_items(url, options, context, run=None)
    assert (item.key, item.name, item.url) == (url, "clip (1).mp4", url)
    assert CURL.done_keys(context) == {url}
    assert CURL.paths(context, [item]) == {url: str(saved)}
    assert CURL.sizes(context, [item]) == {url: 10}
    done = replace(item, done=True)  # (as the listing marks it: done_keys)
    assert CURL.previews(done) and not CURL.previews(replace(done, name="a.iso"))
    assert not CURL.previews(item)  # (not downloaded: in the trash, say)
    saved.unlink()
    assert CURL.paths(context, [item]) == {}  # deleted: not there


def test_curl_writes_only_its_own_file(tmp_path):
    """A job's file is one no other file had when it first ran: another job's, or one
    already there, is never resumed as if it were its own."""
    opts = validate_options(CURL.options, {})
    folder = tmp_path / "dl" / "ex.com"
    first = ctx(tmp_path)
    argv = CURL.build_command("https://ex.com/v1/setup.exe", opts, first)
    assert flag(argv, "-o") == "setup.exe"
    assert first.last["output"] == "setup.exe"  # kept for its next runs (stats.output)
    assert (folder / "setup.exe").read_bytes() == b""  # claimed: nothing else takes it
    (folder / "setup.exe").write_bytes(b"first job's")
    # Another link with the same name, and a third: names of their own
    second = ctx(tmp_path)
    assert flag(CURL.build_command("https://ex.com/v2/setup.exe", opts, second), "-o") == (
        "setup (1).exe"
    )
    assert flag(CURL.build_command("https://ex.com/v3/setup.exe", opts, ctx(tmp_path)), "-o") == (
        "setup (2).exe"
    )
    # The first job's next run resumes its own file
    again = replace(ctx(tmp_path), last={"output": "setup.exe", "ranges": True})
    argv = CURL.build_command("https://ex.com/v1/setup.exe", opts, again)
    assert (flag(argv, "-o"), flag(argv, "-C")) == ("setup.exe", "-")
    assert (folder / "setup.exe").read_bytes() == b"first job's"
    # One that wrote its file before dl-ui kept names (it knows whether its server resumes)
    old = replace(ctx(tmp_path), last={"ranges": True})
    assert flag(CURL.build_command("https://ex.com/v1/setup.exe", opts, old), "-o") == "setup.exe"
    # Numbered names keep their extension, a double one too
    for name, numbered in [
        ("a.tar.gz", "a (1).tar.gz"),
        ("notes", "notes (1)"),
        (".bashrc", ".bashrc (1)"),
        ("x.y.zip", "x.y (1).zip"),
    ]:
        (folder / name).write_bytes(b"there")
        argv = CURL.build_command(
            "https://ex.com/f", validate_options(CURL.options, {"filename": name}), ctx(tmp_path)
        )
        assert flag(argv, "-o") == numbered
    # Retried with another name: that one, claimed; the old one goes if none of it came
    (folder / "setup (2).exe").write_bytes(b"")
    renamed = replace(ctx(tmp_path), last={"output": "setup (2).exe", "ranges": True})
    opts = validate_options(CURL.options, {"filename": "tool.exe"})
    assert flag(CURL.build_command("https://ex.com/v3/setup.exe", opts, renamed), "-o") == (
        "tool.exe"
    )
    assert renamed.last["output"] == "tool.exe" and not (folder / "setup (2).exe").exists()
    # The same name again (numbered, as claimed): kept
    kept = replace(ctx(tmp_path), last={"output": "tool (1).exe", "ranges": True})
    assert flag(CURL.build_command("https://ex.com/x", opts, kept), "-o") == "tool (1).exe"


def test_curl_gives_up_an_empty_file_it_claimed(tmp_path):
    """A download that fails for good before any of the file came, or a job removed before
    it did, leaves no empty file behind; one with some of the file keeps it."""
    opts = validate_options(CURL.options, {})
    c, state = ctx(tmp_path, url="https://ex.com/gone.zip"), JobState()
    CURL.build_command(c.url, opts, c)
    state.update(**c.last)  # as the queue keeps it
    claimed = tmp_path / "dl" / "ex.com" / "gone.zip"
    assert claimed.exists()
    CURL.parse_line("curl: (22) The requested URL returned error: 503", "err", state, c)
    assert not CURL.finish(22, state, c).permanent  # retried: the name stays its own
    assert claimed.exists()
    CURL.parse_line("curl: (22) The requested URL returned error: 404", "err", state, c)
    assert CURL.finish(22, state, c).permanent
    assert not claimed.exists()
    assert state.stats["output"] is None  # a retry by hand claims a name again
    # Removed from the list
    c = ctx(tmp_path, url="https://ex.com/later.zip")
    CURL.build_command(c.url, opts, c)
    claimed = tmp_path / "dl" / "ex.com" / "later.zip"
    CURL.removed(c.url, {"output": "later.zip"}, tmp_path / "dl")
    assert not claimed.exists()
    c = ctx(tmp_path, url="https://ex.com/half.zip")
    CURL.build_command(c.url, opts, c)
    (tmp_path / "dl" / "ex.com" / "half.zip").write_bytes(b"half")
    CURL.removed(c.url, {"output": "half.zip"}, tmp_path / "dl")
    assert (tmp_path / "dl" / "ex.com" / "half.zip").read_bytes() == b"half"  # never a download


@pytest.mark.parametrize(
    ("url", "name"),
    [
        ("https://ex.com/..%2F..%2Fescaped.txt", "escaped.txt"),
        ("https://ex.com/a%5C..%5Cb.zip", "b.zip"),
        ("https://ex.com/..%2F..%2Fconfig%2Fgallery-dl%2Fconfig.json", "config.json"),
        ("https://ex.com/%2e%2e", ""),
        ("https://ex.com/nul%00l.zip", "null.zip"),
        ("https://ex.com/dir/", ""),
    ],
)
def test_curl_names_never_leave_the_folder(tmp_path, url, name):
    """A name a link decodes to is a name, not a path: a download never lands outside its
    folder."""
    assert url_basename(url) == name
    argv = CURL.build_command(url, validate_options(CURL.options, {}), ctx(tmp_path, url=url))
    out = flag(argv, "-o")
    assert out is None or ("/" not in out and "\\" not in out and out not in (".", ".."))
    with pytest.raises(OptionError):
        validate_options(CURL.options, {"filename": "-"})  # curl's standard output


def test_curl_shows_no_error_page_as_the_file(tmp_path):
    """While curl tries again (a busy server), the card says so, not the size of the
    server's error page."""
    c, state = ctx(tmp_path, url="https://ex.com/busy.zip"), JobState()
    CURL.parse_line("HTTP/1.1 503 Service Unavailable", "out", state, c)
    meter = "100   367  100   367    0     0   1000      0 --:--:-- --:--:-- --:--:--  1000"
    assert CURL.parse_line(meter, "err", state, c) is True
    assert "bytes_total" not in state.stats and state.progress is None
    retry = "Warning: Problem : HTTP error. Will retry in 2 seconds. 3 retries left."
    assert CURL.parse_line(retry, "err", state, c) is None  # logged
    assert state.stats["stage"] == "Server busy; retrying"
    assert 1 < left(state.stats["until"]) <= 2
    CURL.parse_line("HTTP/1.1 200 OK", "out", state, c)
    meter = " 10  1000   10   100    0     0   287k      0  0:00:02  0:00:01  0:00:01  287k"
    CURL.parse_line(meter, "err", state, c)
    assert (state.stats["stage"], state.stats["bytes_total"]) == ("downloading", 1000)


def test_curls_meter_is_read_as_a_newer_libcurl_draws_it(tmp_path):
    """curl's meter as a newer libcurl draws it (curl-firefox's), each time 7 letters wide and
    blank where it isn't known, is read as an older one's: what's come, of how much, and the time
    left, if known. Its file is coming as soon as some of it has, while nothing more comes for a
    while (the time left blank meanwhile): curl's download knows which one it's writing. And
    open-dir's downloads, by curl too, are read so."""

    def line(pct, total, recv, times, speed):  # (as libcurl 8.23 prints it)
        t_total, t_spent, t_left = (f"{t:>7}" for t in times)
        return (
            f"{pct:3} {total:>6} {pct:3} {recv:>6} {0:3} {0:>6} {speed:>6} {0:>6} "
            f"{t_total} {t_spent} {t_left} {speed:>6}"
        )

    c, state = ctx(tmp_path, url="https://ex.com/clip.mp4"), JobState()
    coming = c.download_dir / "ex.com" / "clip.mp4"
    coming.parent.mkdir()
    coming.write_bytes(b"x" * 65536)
    for head in ("HTTP/1.1 200 OK", "Accept-Ranges: bytes"):
        CURL.parse_line(head, "out", state, c)
    stalled = line(78, "83480", "65536", ("00:01", "00:01", ""), "65392")
    assert CURL.parse_line(stalled, "err", state, c) is True
    assert (state.stats["bytes_done"], state.stats["bytes_total"]) == (65536, 83480)
    assert (state.stats.get("eta"), state.stats["partial"]) == (None, str(coming))
    for said, seconds in (("00:08", 8), ("1:00:05", 3605), ("12h 05m", 43500), (" 3d 05h", 277200)):
        CURL.parse_line(
            line(10, "97.65k", "9.76k", (said, "00:01", said), "1.22k"), "err", state, c
        )
        assert (state.stats["bytes_done"], state.stats["eta"]) == (9994, seconds)
    files = JobState()
    files.update(downloading=["https://a.b/1.jpg"])
    assert opendir.OpenDirectory().parse_line(stalled, "out", files, None) is True
    assert (files.stats["file_bytes"], files.stats["file_size"]) == (65536, 83480)


def test_curl_leaves_out_a_config_files_pre_proxy(tmp_path):
    """A pre-proxy would lead to the profile's proxy through another, and curl can't
    clear it on the command line: it reads a copy of its config file without it."""
    rc = tmp_path / "cfg" / "curl" / "curlrc"
    rc.parent.mkdir(parents=True)
    rc.write_text("retry = 5\npreproxy = socks5h://elsewhere:1080\n  --preproxy x:1\n")
    opts = validate_options(CURL.options, {})
    argv = CURL.build_command("https://ex.com/a.zip", opts, ctx(tmp_path, SOCKS))
    assert Path(values(argv, "-K")[1]).read_text() == "retry = 5\n"  # (then the profile's)
    argv = CURL.build_command("https://ex.com/a.zip", opts, ctx(tmp_path))  # no proxy at all
    assert values(argv, "-K") == ["<headers.curlrc>", str(rc), "<proxy.curlrc>"]


def test_curl_carries_on_its_own_file_put_back():
    """Of a removed download's files put back for its run, curl's own (a name it would have,
    numbered or not, where it saves): carried on, unless it has its own already. None where it
    has no name up front (the server's: it can't resume), nor a file set aside."""
    url, opts, folder = (
        "https://ex.com/files/a.zip",
        validate_options(CURL.options, {}),
        "/d/ex.com",
    )
    own = {"output": "a.zip", "partial": f"{folder}/a.zip"}
    assert (
        CURL.adopt(url, opts, [f"{folder}/a.zip.partial.20261216-120000", own["partial"]], {})
        == own
    )
    assert CURL.adopt(url, opts, [f"{folder}/a (2).zip"], {})["output"] == "a (2).zip"
    assert CURL.adopt(url, opts, ["/d/other.com/a.zip"], {}) == {}
    assert CURL.adopt(url, opts, [f"{folder}/a.zip"], {"output": "a (1).zip"}) == {}
    assert CURL.adopt("https://ex.com/page", opts, [f"{folder}/page"], {}) == {}
    assert CURL.saved_stats(f"{folder}/a.zip") == {"output": "a.zip", "partial": None}
    assert CURL.remembers_saved and not YT.remembers_saved and YT.adopt(url, {}, [], {}) == {}


def test_curl_parsing(tmp_path):
    c, state = ctx(tmp_path, url="https://ex.com/f"), JobState()
    meter = " 65  585k   65  384k    0     0   287k      0  0:00:02  0:00:01  0:00:01  287k"
    assert CURL.parse_line(meter, "err", state, c) is True
    assert state.progress == 65.6  # 384k of 585k
    assert state.stats["bytes_total"] == 585 * 1024
    assert state.stats["eta"] == 1
    result = '{"http_code": 200, "filename_effective": "served.pdf", "exitcode": 0}'
    CURL.parse_line(f"[dlui-result {c.token}] {result}", "out", state, c)
    assert state.files == [str(tmp_path / "dl" / "ex.com" / "served.pdf")]
    CURL.parse_line("curl: (22) The requested URL returned error: 404", "err", state, c)
    assert CURL.finish(22, state, c).error == "The requested URL returned error: 404"
    glued = "  0     0    0     0    0     0      0      0 --:--:-- --:--:-- --:--:--     0"
    CURL.parse_line(glued + "curl: (6) Could not resolve host: x.invalid", "err", state, c)
    assert CURL.finish(6, state, c).error == "Could not resolve host: x.invalid"


def test_curl_s_result_is_its_own(tmp_path):
    """Its result can't come from its server, among the headers it passes on (as curl passes on
    any line: one without the run's token), and names a file in its folder, or none."""
    c, state = ctx(tmp_path, url="https://ex.com/f.zip"), JobState()
    victim = str(tmp_path / "dl" / "other.com" / "victim.mp4")
    posed = json.dumps({"http_code": 200, "filename_effective": victim, "exitcode": 0})
    assert CURL.parse_line(f"[dlui-result] {posed}", "out", state, c) is True  # (a header)
    for elsewhere in (victim, "../other.com/victim.mp4", str(tmp_path / "dl" / "ex.com")):
        said = json.dumps({"http_code": 200, "filename_effective": elsewhere, "exitcode": 0})
        CURL.parse_line(f"[dlui-result {c.token}] {said}", "out", state, c)
    assert state.files == []
    assert ctx(tmp_path).token != c.token  # (each run's own)


def test_curl_counts_what_a_resumed_file_had(tmp_path):
    """The meter is of the part sent; the bar and bytes are of the whole file."""
    c, state = ctx(tmp_path, url="https://ex.com/f.zip"), JobState()
    for line in ("HTTP/1.1 206 Partial Content", "Content-Range: bytes 600-999/1000"):
        CURL.parse_line(line, "out", state, c)
    meter = " 25   400   25   100    0     0    100      0  0:00:04  0:00:01  0:00:03    100"
    CURL.parse_line(meter, "err", state, c)
    stats = state.stats
    assert (state.progress, stats["bytes_done"], stats["bytes_total"]) == (70, 700, 1000)


def test_curl_s_file_once_saved_isnt_the_one_it_writes(tmp_path):
    """Its result (out) may come before the meter's last line (err), as they're read apart: the
    file it saved isn't taken for the one it's writing then (which a removal would hold, as
    unfinished, and hide)."""
    c, state = ctx(tmp_path, url="https://ex.com/f.zip"), JobState()
    (tmp_path / "dl" / "ex.com").mkdir(parents=True)
    (tmp_path / "dl" / "ex.com" / "f.zip").write_bytes(b"x" * 1000)
    for line in ("HTTP/1.1 200 OK", "Accept-Ranges: bytes"):
        CURL.parse_line(line, "out", state, c)
    result = '{"http_code": 200, "filename_effective": "f.zip", "exitcode": 0}'
    CURL.parse_line(f"[dlui-result {c.token}] {result}", "out", state, c)
    meter = "100  1000  100  1000    0     0   287k      0 --:--:-- --:--:-- --:--:--  287k"
    CURL.parse_line(meter, "err", state, c)
    assert state.stats.get("partial") is None and state.stats["ranges"] is True
    saved = str(tmp_path / "dl" / "ex.com" / "f.zip")
    assert CURL.leftovers(replace(c, files=[saved]), [], {"partial": saved}) == {}


@pytest.mark.parametrize(
    ("headers", "ranges"),
    [
        (["HTTP/1.1 200 OK", "Accept-Ranges: bytes"], True),
        (["HTTP/2 206", "content-range: bytes 100-999/1000"], True),  # a part, as asked
        (["HTTP/1.1 200 OK", "Content-Length: 1000"], False),  # says nothing: can't
        (["HTTP/1.1 302 Found", "Accept-Ranges: bytes", "HTTP/1.1 200 OK"], False),  # the file's
    ],
)
def test_curl_finds_whether_the_server_can_resume(tmp_path, headers, ranges):
    c, state = ctx(tmp_path, url="https://ex.com/f.zip"), JobState()
    for line in headers:
        assert CURL.parse_line(line, "out", state, c) is True  # kept out of the log
    assert "ranges" not in state.stats  # until the file comes
    meter = " 10  1000   10   100    0     0   287k      0  0:00:02  0:00:01  0:00:01  287k"
    CURL.parse_line(meter, "err", state, c)
    assert state.stats["ranges"] is ranges
    # One that said it could, yet sent the whole file when asked for the rest
    CURL.parse_line("curl: (33) HTTP server doesn't seem to support byte ranges", "err", state, c)
    assert state.stats["ranges"] is False


def _said(code: int, kind: str = "", disposition: str = "", at: str = "") -> str:
    """What curl's probe prints of its server's answer (``Curl.probe``)."""
    info = {
        "http_code": code,
        "content_type": kind or None,
        "url_effective": at or "https://ex.com/d",
    }
    return f"[dlui-result] {json.dumps(info)}\n[dlui-result] {disposition}\n"


@pytest.mark.parametrize(
    ("answers", "found"),
    [
        (
            [_said(200, "application/zip", 'attachment; filename="report 2026.zip"')],
            "report 2026.zip",
        ),
        ([_said(200, "application/octet-stream")], None),
        ([_said(200, "text/plain; charset=utf-8")], None),
        # One to save, whatever it is; named as -J names it (its folders left out)
        ([_said(200, "text/html", "attachment")], None),
        ([_said(200, "text/html", "inline; filename=../../etc/notes.html")], "notes.html"),
        # HEAD turned down: a GET of its first byte
        ([_said(405), _said(206, "video/mp4")], None),
        ([_said(403), _said(200, "application/pdf", "attachment; filename=a.pdf")], "a.pdf"),
    ],
)
async def test_curl_asks_whether_a_link_on_a_hunch_is_a_file(tmp_path, answers, found):
    asked = []

    async def run(argv: list[str]) -> str:
        asked.append(argv)
        return answers[len(asked) - 1]

    options = CURL.validate({"referer": "https://ex.com/"})
    context = ctx(tmp_path, url="https://ex.com/d", cookies=tmp_path / "cookies.txt")
    assert await CURL.probe("https://ex.com/d", options, context, run) == Probed(found)
    assert len(asked) == len(answers)
    head = asked[0]
    assert (
        "--head" in head
        and flag(head, "-o") == "/dev/null"
        and head[-2:] == ["--", "https://ex.com/d"]
    )
    assert sent(head)["Referer"] == "https://ex.com/"
    assert flag(head, "--cookie") == str(context.cookies)
    assert flag(head, "--proto-redir") == "=http,https" and "--location" in head
    assert "--globoff" in head  # (the link as it is, its brackets too)
    if len(asked) > 1:  # (cut short at the headers: curl's exit 63)
        assert "--head" not in asked[1] and flag(asked[1], "--range") == "0-0"
        assert flag(asked[1], "--max-filesize") == "1"


@pytest.mark.parametrize(
    ("answers", "why", "kind"),
    [
        ([_said(200, "text/html; charset=utf-8")], "A web page, not a file", ""),
        ([_said(200, "application/xhtml+xml")], "A web page, not a file", ""),
        (
            [_said(200, "text/html", at="https://ex.com/pub/")],
            "A web page at a folder's link",
            "folder",
        ),
        ([_said(200, "application/rss+xml")], "A feed or a manifest", ""),
        ([_said(200, "text/xml")], "A feed or a manifest", ""),
        ([_said(200, "application/dash+xml")], "A feed or a manifest", ""),
        ([_said(200, "application/vnd.apple.mpegurl")], "A stream's playlist", ""),
        ([_said(405), _said(200, "text/html")], "A web page, not a file", ""),
    ],
)
async def test_curl_finds_a_link_on_a_hunch_isnt_a_file(tmp_path, answers, why, kind):
    async def run(argv: list[str]) -> str:
        return answers.pop(0)

    with pytest.raises(Unsuited, match=why) as raised:
        await CURL.probe("https://ex.com/d", CURL.validate({}), ctx(tmp_path), run)
    assert raised.value.kind == kind


@pytest.mark.parametrize(
    "answers",
    [
        [_said(0)],  # no answer: nor would a GET have one
        ["curl: (6) Could not resolve host: ex.com\n"],
        [_said(404), _said(404)],
        [_said(503), _said(503)],
        [_said(302)],  # (more redirects than it follows)
    ],
)
async def test_curl_cant_tell_what_a_link_on_a_hunch_is(tmp_path, answers):
    """Its server didn't say: it stays as it is (asked again as it runs)."""
    asked = []

    async def run(argv: list[str]) -> str:
        asked.append(argv)
        return answers[len(asked) - 1]

    assert await CURL.probe("https://ex.com/d", CURL.validate({}), ctx(tmp_path), run) is None
    assert len(asked) == len(answers)


def test_curls_errors_never_say_a_proxys_password():
    """Kept in logs and shown: a proxy's address in one, its password masked."""
    said = b"curl: (97) Can't complete SOCKS5 connection to socks5h://u:p4ss@10.0.0.2:1080\n"
    assert "p4ss" not in str(previews._why(97, said))
    assert "socks5h://u:" in str(previews._why(97, said))


def test_curls_clips_are_its_downloaded_files_alone():
    """Cut from its file: one not downloaded (in the trash, say) has none, rather than none
    for good (its clips taken for none, they stayed none once it was back)."""
    video = Item("https://a.b/v.mp4", "v.mp4")
    assert not CURL.previews(video) and CURL.previews(replace(video, done=True))
