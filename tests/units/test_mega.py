"""MEGA's links and megatools: its command lines, the files it lists, what its output says, and
MEGA's transfer quota."""

from __future__ import annotations

import asyncio
import json
import os
import re
import shlex
import struct
import subprocess
import sys
import time
from dataclasses import replace
from datetime import datetime
from pathlib import Path

import pytest

from dlui.downloaders import Item, Media, RunContext, mega, megatools, megatools_run
from dlui.downloaders.base import JobState
from dlui.downloaders.megatools_run import (
    NO_COLLECTIONS,
    agree,
    certain,
    handling_order,
    link_id,
    link_kind,
    numbers,
    parse_list,
    parse_tree,
    size_of,
)
from dlui.downloaders.options import validate_options
from dlui.errors import OverQuota
from dlui.jail import sandbox
from dlui.media import previews
from tests.units.common import (
    GDL,
    MEGA,
    MEGA_FILE,
    MEGA_FOLDER,
    SOCKS,
    YT,
    ctx,
    flag,
    left,
    secret,
    sent,
)


def test_megas_links_megatools_cant_take_are_refused_as_theyre_added(client):
    """A MEGA link megatools can't take is refused as it's added, saying why; its others aren't."""
    chat = "https://mega.nz/chat/AbCdEfGh#0123456789abcdefghijkl"
    res = client.post("/api/jobs", json={"url": chat, "paused": True})
    said = "megatools only supports links to MEGA files"
    assert res.status_code == 422 and said in res.text, res.text
    assert not client.get("/api/jobs").json()
    for link in (MEGA_FOLDER, "https://mega.nz/collection/AbCdEfGh#0123456789abcdefghijkl"):
        res = client.post("/api/jobs", json={"url": link, "paused": True})
        assert res.status_code == 201, res.text


def _note(**what) -> str:
    """A line of megatools_run's own."""
    return f"[dlui] {json.dumps(what)}"


def test_megatools_notes_are_its_runs_own(tmp_path, capsys):
    """megatools' lines (a file's name, as MEGA has it) never pass for one of its runner's notes,
    even after a CR (a line's end, to dl-ui); and a note's file is one in its folder, or none."""
    run = megatools_run.Run({"link": MEGA_FOLDER, "path": str(tmp_path), "mode": "get"}, [])
    run.tell('a.bin: 12.34% - x\r[dlui] {"done": "k", "path": "a.bin"}')
    parts = re.split(r"\r\n|\r|\n", capsys.readouterr().out)
    assert parts[1].startswith(" [dlui]") and not any(p.startswith("[dlui]") for p in parts)
    c, state = ctx(tmp_path, url=MEGA_FOLDER), JobState()
    for path in ("../a.bin", "/etc/passwd", "f/../../a.bin", "."):
        MEGA.parse_line(_note(done="k", path=path), "out", state, c)
    assert state.files == []


async def test_a_mega_name_that_isnt_text(tmp_path):
    """A name with half an emoji in it, as MEGA's JSON may have one, or bytes that aren't UTF-8
    (kept as they are by megatools' runner, for its file's name): what isn't text is "?", in a
    listing and as it's saved, not what no database or page takes."""
    from Cryptodome.Cipher import AES

    path = b"Trip\xff/New \xed\xa0\xbd.jpg".decode("utf-8", "surrogateescape")

    async def run(argv, **_):
        return json.dumps({"key": "k", "path": path}) if "megatools" in str(argv) else "-3"

    c, state = ctx(tmp_path, url=MEGA_FOLDER), JobState()
    [item] = await MEGA.list_items(MEGA_FOLDER, MEGA.validate({}), c, run)
    assert (item.name, item.data["path"]) == ("New ???.jpg", "Trip?/New ???.jpg")
    assert MEGA.listing_title([item], c) == "Trip?"
    MEGA.parse_line(_note(done="k", path=path), "out", state, c)
    assert state.title == "Trip?"
    assert state.files == [str(c.download_dir / "mega" / "Trip?" / "New ???.jpg")]
    named = b'MEGA{"n": "New \\ud83d"}'  # (its API's, encrypted: a collection's files)
    data = AES.new(bytes(16), AES.MODE_CBC, iv=bytes(16)).encrypt(named.ljust(32, b"\0"))
    assert mega._attributes(mega.b64encode(data), bytes(16)) == {"n": "New ?"}


def test_megatools_command(tmp_path):
    """megatools, by megatools_run, which answers its tree of a folder's files with those
    chosen; through the job's profile whatever its config file says, never asking; as the job's
    browser, else as megatools (its own User-Agent, as dl-ui's requests to MEGA send it)."""
    c = ctx(tmp_path, SOCKS, url=MEGA_FOLDER)
    argv = MEGA.build_command(
        MEGA_FOLDER, validate_options(MEGA.options, {"rate_limit": "409.6K"}), c
    )
    assert argv[1:3] == ["-I", str(Path(megatools.__file__).with_name("megatools_run.py"))]
    assert json.loads(Path(argv[3]).read_text()) == {
        "mode": "get",
        "link": MEGA_FOLDER,
        "path": str(c.download_dir / "mega"),  # (made)
        "keys": None,  # all of them
        "done": str(c.job_dir / "done.jsonl"),
        "ids": True,
    }
    assert (c.download_dir / "mega").is_dir() and argv[5] == "dl"
    assert "--no-ask-password" in argv and "--proxy" not in argv
    # (no file of the user's)
    assert secret(argv, "--config") == f"[Network]\nProxy={SOCKS.url}\n"
    assert flag(argv, "--limit-speed") == "410"  # KiB/s
    # The files chosen, by their keys; Direct: no proxy (the environment has none)
    rc = c.config_dir / "megatools" / "megarc"
    rc.parent.mkdir(parents=True)
    rc.write_text("[Login]\nUsername = me\n[Network]\nProxy = socks5h://elsewhere:1080\n")
    chosen = replace(c, proxy=None, selection=[Item("hhhhhhhn", "a.txt"), Item("hhhhhhhx", "b")])
    argv = MEGA.build_command(MEGA_FOLDER, validate_options(MEGA.options, {}), chosen)
    assert json.loads(Path(argv[3]).read_text())["keys"] == ["hhhhhhhn", "hhhhhhhx"]
    assert secret(argv, "--config") == "[Login]\nUsername = me\n[Network]\n\n"
    assert "--proxy" not in argv and "--limit-speed" not in argv
    assert MEGA.parse_version("megatools 1.12.3 - command line tools for Mega.nz") == "1.12.3"
    assert MEGA.version_args == ("dl", "--version")  # (megatools --version: its usage)


@pytest.mark.parametrize(("megatools", "asked"), [("true", ["--ids"]), ("false", [])])
def test_a_megatools_is_asked_for_ids_in_names_if_it_knows_how(tmp_path, megatools, asked):
    """One without dl-ui's change to it (a distro's) names what it downloads as it does."""
    spec = {"link": MEGA_FOLDER, "path": str(tmp_path), "mode": "get", "ids": True}
    assert megatools_run.Run(spec, [megatools]).megatools == [megatools, *asked]


def test_megatools_config_file_gets_the_profiles_proxy(tmp_path):
    """megatools reads one config file: the user's, with the profile's proxy in place of
    any it names in [Network] (as GLib reads it: other groups', comments and translations
    are no proxy of megatools'), and none for Direct."""
    rc = tmp_path / "megarc"
    assert megatools.megarc(rc, None) == "\n"  # (none of the user's)
    assert megatools.megarc(rc, "http://u:p@h:1") == "[Network]\nProxy=http://u:p@h:1\n"
    rc.write_text(
        "# mine\n[Login]\nUsername = me\nProxy = kept\n"
        "  [Network]  \r\n  Proxy\t= a\r\nProxy[de]=kept\n#Proxy=kept\nSpeedLimit=5\n"
        "[network]\nProxy=kept\n[Network]\nProxy=b\nProxyX=kept\n"
    )
    kept = (
        "# mine\n[Login]\nUsername = me\nProxy = kept\n"
        "  [Network]  \r\n{}Proxy[de]=kept\n#Proxy=kept\nSpeedLimit=5\n"
        "[network]\nProxy=kept\n[Network]\nProxyX=kept\n\n"
    )
    assert megatools.megarc(rc, None) == kept.format("")
    proxied = megatools.megarc(rc, "socks5h://u:p\\q@h:1")
    assert proxied == kept.format("Proxy=socks5h://u:p\\\\q@h:1\n")  # (GLib's escapes)


def test_megatools_reads_its_output():
    """megatools_run's readers of megatools' listing and tree: the tree's numbers are the
    listing's when they agree, file by file (by name: its levels can be wrong)."""
    links = "https://mega.nz/folder/hhhhhhhz#ms1HLf-D_9R3CoIFHwPJ3g"
    listed = parse_list(
        f"{links} Trip/\n"
        f"{links}/file/aaaaaaaa Trip/a (1).txt\n"
        f"{links}/file/bbbbbbbb Trip/dup.txt\n"
        f"{links}/file/cccccccc Trip/dup.txt\n"
        f"{links}/folder/dddddddd Trip/x (1 byte)/\n"
        f"{links}/file/eeeeeeee Trip/x (1 byte)/b.jpg\n"
        "WARNING: something else\n"
    )
    assert [(e.path, e.folder, e.handle) for e in listed] == [
        ("Trip", True, None),
        ("Trip/a (1).txt", False, "aaaaaaaa"),
        ("Trip/dup.txt", False, "bbbbbbbb"),
        ("Trip/dup.txt", False, "cccccccc"),
        ("Trip/x (1 byte)", True, "dddddddd"),
        ("Trip/x (1 byte)/b.jpg", False, "eeeeeeee"),
    ]
    tree = parse_tree(
        [
            "1. Trip/",
            "|--2. a (1).txt (6 bytes)",
            "|--3. dup.txt (4 bytes)",
            "|--4. dup.txt (1.5\xa0KiB)",
            "|--5. x (1 byte)/",
            "   |--6. b.jpg (8.0\xa0MiB)",
            "Enter numbers of files or folders to download separated by spaces (or type 'all' …",
            "|--7. not.this (1 byte)",
        ]
    )
    assert [(e.path, e.folder, e.size) for e in tree] == [
        ("Trip", True, None),
        ("a (1).txt", False, 6),
        ("dup.txt", False, 4),
        ("dup.txt", False, 1536),  # (about: as MEGA's apps show sizes)
        ("x (1 byte)", True, None),
        ("b.jpg", False, 8 << 20),
    ]
    assert agree(listed, tree)
    assert not agree(listed[:-1], tree)  # a file more, or one other than listed: changed
    assert not agree(listed, [tree[0], tree[2], tree[1], *tree[3:]])
    # Two folders of the same name: megatools' tree puts their files a level too high
    twins = parse_list(
        f"{links} Top/\n{links}/folder/aaaaaaaa Top/x/\n{links}/folder/bbbbbbbb Top/x/\n"
        f"{links}/file/cccccccc Top/x/a.jpg\n{links}/file/dddddddd Top/x/b.jpg\n"
    )
    tree = parse_tree(
        ["1. Top/", "|--2. x/", "|--3. x/", "   |--4. a.jpg (1 byte)", "|--5. b.jpg (1 byte)"]
    )
    assert agree(twins, tree)
    # Saved where their paths say: not files of the same name, nor those in folders of one
    assert certain(listed) == [True, True, False, False, True, True]
    assert certain(twins) == [True, False, False, False, False]
    # Files of the same path come the other way round, as megatools handles them
    assert handling_order(listed, [2, 3, 4, 6]) == [2, 4, 3, 6]
    assert handling_order(twins, [4, 5]) == [4, 5]  # (paths of their own)
    assert numbers([1, 2, 3, 5, 7, 8]) == "1-3 5 7-8"
    assert numbers(list(range(1, 12002))) == "1-4999 5000-9998 9999-12001"  # (5000 at most)
    assert numbers([]) == ""
    sizes = ("512 bytes", "1 byte", "1.0\xa0KiB", "2.5 MiB", "1,5 GiB", "3 kB", "about 3")
    assert [size_of(text) for text in sizes] == [512, 1, 1024, 5 << 19, 3 << 29, 3000, None]
    assert link_kind(MEGA_FILE) == ("file", "AbCdEfGh")
    assert link_kind(f"{MEGA_FOLDER}/file/hhhhhhhn") == ("folder", "hhhhhhhz")
    assert link_id(MEGA_FILE) == "file AbCdEfGh" and link_id(MEGA_FOLDER) == "folder hhhhhhhz"
    assert link_id(f"{MEGA_FOLDER}/folder/hhhhhhhn") == "folder hhhhhhhz hhhhhhhn"
    assert link_id("https://example.com/a#b") is None
    assert link_kind(MEGA_FILE.replace("/file/", "/embed/")) is None  # (megatools' links only)
    assert link_kind("https://mega.nz/") is None and link_kind("https://mega.nz.evil.com/x") is None
    collection = "https://mega.nz/collection/AbCdEfGh#0123456789abcdefghijkl"
    assert link_kind(collection) == ("collection", "AbCdEfGh")
    assert link_kind(f"{collection}/file/IjKlMnOp") is None  # (dl-ui's, for megatools: not one)


def test_a_megatools_without_dl_uis_change_says_so(tmp_path):
    """A megatools that can't take a collection's file (a distro's: without dl-ui's change to
    it) is said to be so, plainly, and the run ends there."""
    fake = tmp_path / "megatools"
    said = 'echo "ERROR: Skipping invalid Mega download link: $last"'
    fake.write_text(f"#!/bin/sh\nfor a; do last=$a; done\n{said}\nexit 1\n")
    fake.chmod(0o755)
    collection = "https://mega.nz/collection/AbCdEfGh#0123456789abcdefghijkl"
    files = [
        {
            "key": f"hhhhhhh{n}",
            "link": f"https://mega.nz/collection/AbCdEfGh/file/hhhhhhh{n}#{'k' * 43}",
            "path": f"A/{n}.jpg",
        }
        for n in range(2)
    ]
    spec = tmp_path / "spec.json"
    spec.write_text(
        json.dumps({"mode": "get", "link": collection, "path": str(tmp_path), "files": files})
    )
    run = subprocess.run(
        [
            sys.executable,
            "-I",
            str(Path(megatools.__file__).with_name("megatools_run.py")),
            str(spec),
            str(fake),
            "dl",
        ],
        capture_output=True,
        text=True,
    )
    assert run.returncode == 1
    assert run.stdout.strip().endswith(NO_COLLECTIONS), run.stdout
    assert run.stdout.count("Skipping invalid Mega download link") == 1  # (the first: then no more)


def test_a_megatools_without_dl_uis_change_is_stopped_over_the_quota(tmp_path):
    """A megatools without dl-ui's change to it tries again by itself over MEGA's transfer quota,
    for hours: it's stopped at once, and its file failed with it, how long MEGA said to wait not
    known (dl-ui waits an hour then, as MEGA's apps do)."""
    fake = tmp_path / "megatools"
    again = "WARNING: chunk download failed (Server returned 509 (over quota)), re-trying after 2"
    fake.write_text(f'#!/bin/sh\necho "{again}"\nexec sleep 60\n')
    fake.chmod(0o755)
    link = f"https://mega.nz/file/AbCdEfGh#{'k' * 43}"
    spec = tmp_path / "spec.json"
    spec.write_text(json.dumps({"mode": "get", "link": link, "path": str(tmp_path)}))
    runner = str(Path(megatools.__file__).with_name("megatools_run.py"))
    started = time.monotonic()
    run = subprocess.run(
        [sys.executable, "-I", runner, str(spec), str(fake), "dl"],
        capture_output=True,
        text=True,
        timeout=50,
    )
    assert time.monotonic() - started < 20, run.stdout
    notes = [json.loads(line[7:]) for line in run.stdout.splitlines() if line.startswith("[dlui] ")]
    assert run.returncode == 1 and {"quota": None} in notes, run.stdout
    assert {"failed": "AbCdEfGh", "why": "MEGA transfer quota exceeded"} in notes


def test_over_megas_transfer_quota_the_files_are_tried_again_when_it_said(tmp_path):
    """The runner's word that the quota's used up: its files are tried again when MEGA said, and
    a little after (an hour, MEGA saying nothing), not as tries of theirs."""
    c, state = ctx(tmp_path), JobState()
    assert MEGA.parse_line(_note(quota=100), "out", state, c)
    wait = datetime.fromisoformat(state.stats["wait_until"]).timestamp() - time.time()
    assert 100 < wait <= 100 + mega.QUOTA_MARGIN
    MEGA.parse_line(_note(quota=None), "out", state, c)
    wait = datetime.fromisoformat(state.stats["wait_until"]).timestamp() - time.time()
    assert mega.QUOTA_WAIT - 5 < wait <= mega.QUOTA_WAIT
    MEGA.parse_line(_note(failed="aaaaaaaa", why="MEGA transfer quota exceeded"), "out", state, c)
    MEGA.parse_line(_note(failed="bbbbbbbb", why="MAC mismatch"), "out", state, c)
    assert MEGA.failed_keys(c) == {
        "aaaaaaaa": (0, "MEGA transfer quota exceeded"),
        "bbbbbbbb": (1, "MAC mismatch"),
    }


def test_a_mega_file_damaged_twice_isnt_tried_again(tmp_path):
    """A file that isn't what its link's checksum says may have been damaged on its way: it's
    tried again. The same again, it was uploaded so, and it's given up, as one that's gone."""
    c, damaged = ctx(tmp_path), _note(failed="aaaaaaaa", why="MAC mismatch")
    for why in ("size mismatch", "MAC mismatch"):  # (another error before it doesn't count)
        MEGA.parse_line(_note(failed="aaaaaaaa", why=why), "out", JobState(), c)
        assert MEGA.failed_keys(c)["aaaaaaaa"][1] == why and not MEGA.gone_keys(c)
    MEGA.parse_line(damaged, "out", state := JobState(), c)
    assert MEGA.gone_keys(c) == {"aaaaaaaa": "Damaged"}
    assert MEGA.finish(1, state, c).permanent


def test_megas_answers_over_the_transfer_quota():
    """MEGA's word that its transfer quota is used up, and how long to wait where it says: its
    API's (EOVERQUOTA, "tl"), and its storage's (509, X-MEGA-Time-Left, as curl says it)."""
    with pytest.raises(OverQuota) as over:
        mega.answer("[-17]")
    assert over.value.wait is None
    with pytest.raises(OverQuota) as over:
        mega.media({"e": -17, "tl": 99}, b"k" * 32)
    assert over.value.wait == 99
    said = b"curl: (22) The requested URL returned error: 509\nx-mega-time-left: 77\n"
    why = previews._why(22, said)
    assert isinstance(why, OverQuota) and why.wait == 77
    unsaid = previews._why(
        22, b"curl: (22) The requested URL returned error: 509\nx-mega-time-left: \n"
    )
    assert isinstance(unsaid, OverQuota) and unsaid.wait is None
    other = previews._why(
        22, b"curl: (22) The requested URL returned error: 503\nx-mega-time-left: \n"
    )
    assert str(other) == "the video server returned 503 Service Unavailable"
    assert isinstance(other, previews.Refused) and other.status == 503 and not other.stale


def test_mega_links_answers_and_pictures(tmp_path):
    """MEGA's links' keys, its API's commands (which never send the link's key) and answers,
    the pictures it keeps of a file and one in its reply (each: its handle, its length, it,
    encrypted with its file's key)."""
    from Cryptodome.Cipher import AES

    key, folder = os.urandom(32), os.urandom(16)
    assert mega.link(f"https://mega.nz/file/AbCdEfGh#{mega.b64encode(key)}") == mega.Link(
        "file", "AbCdEfGh", key
    )
    shared = f"https://mega.nz/folder/AbCdEfGh#{mega.b64encode(folder)}/file/IjKlMnOp"
    assert mega.link(shared) == mega.Link("folder", "AbCdEfGh", folder)
    command = mega.argv(
        ctx(tmp_path, url=shared), mega.link(shared), mega.listing(mega.link(shared))
    )
    assert command[-1].endswith("&n=AbCdEfGh") and json.loads(flag(command, "--data-binary")) == [
        {"a": "f", "c": 1, "r": 1}
    ]
    assert not any(mega.b64encode(folder) in str(arg) for arg in command)
    assert mega.link("https://mega.nz/file/AbCdEfGh#tooshort") is None
    assert mega.link("https://example.com/file/AbCdEfGh") is None
    assert mega.answer('[{"p": "https://x"}]') == {"p": "https://x"}
    with pytest.raises(mega.Gone):
        mega.answer("[-9]")
    with pytest.raises(OSError, match="-3"):
        mega.answer("-3")  # (try again later)
    with pytest.raises(OSError):
        mega.answer("<html>")
    assert mega.picture("924:0*AAAAAAAAAAA/924:1*BBBBBBBBBBB") == "1*BBBBBBBBBBB"
    assert mega.picture("924:0*AAAAAAAAAAA/9:8*CCCCCCCCCCC") == "0*AAAAAAAAAAA"
    assert mega.picture("9:8*CCCCCCCCCCC") is None and mega.picture("") is None
    aes = mega.file_key(key)[0]
    data = AES.new(aes, AES.MODE_CBC, iv=bytes(16)).encrypt(b"JPEG".ljust(32, b"\0"))
    reply = b"another!" + struct.pack("<I", 16) + bytes(16)
    reply += b"wanted!!" + struct.pack("<I", len(data)) + data
    assert mega.picture_in(reply, b"wanted!!", aes) == b"JPEG".ljust(32, b"\0")
    assert mega.picture_in(reply[:-1], b"wanted!!", aes) is None  # (cut short)
    assert mega.picture_in(reply, b"neither!", aes) is None


def test_a_part_of_a_megas_file_decrypted_from_anywhere():
    """MEGA's files are AES-CTR'd: a part from any byte decrypts, fetched from its block."""
    from Cryptodome.Cipher import AES

    key, nonce, data = os.urandom(16), os.urandom(8), os.urandom(1000)
    encrypted = AES.new(key, AES.MODE_CTR, nonce=nonce, initial_value=0).encrypt(data)
    for start in (0, 5, 16, 333, 999):
        plain = previews._Decrypted((key, nonce), start)
        assert plain.first == start - start % 16
        pieces = [encrypted[at : at + 7] for at in range(plain.first, len(encrypted), 7)]
        assert b"".join(plain(piece) for piece in pieces) == data[start:]


def test_megatools_parsing(tmp_path):
    c = ctx(tmp_path, url=MEGA_FOLDER)
    c.selection = [Item("aaaaaaaa", "a.bin", size=3 << 20), Item("bbbbbbbb", "sub/b.txt", size=3)]
    state = JobState()
    run = ["megatools", "dl", "--list", MEGA_FOLDER]
    assert MEGA.parse_line(_note(run=run), "out", state, c) == f"$ {shlex.join(run)}"
    assert MEGA.parse_line(_note(files=2), "out", state, c) is True
    # The file it's on, which a run before got a third of
    assert MEGA.parse_line(_note(file="aaaaaaaa", path="Trip/a.bin", had=1 << 20), "out", state, c)
    assert state.title == "Trip" and state.stats["downloading"] == ["aaaaaaaa"]
    assert (state.stats["file_bytes"], state.stats["file_size"]) == (1 << 20, 3 << 20)
    line = "a.bin: 50.00% - 1.0\xa0MiB (1048576 bytes) of 2.0\xa0MiB (512.0\xa0KiB/s)"  # (its rest)
    assert MEGA.parse_line(line, "out", state, c) is True
    assert (state.stats["file_bytes"], state.stats["file_size"]) == (2 << 20, 3 << 20)
    assert state.stats["speed"] == 512 << 10 and state.progress == pytest.approx(33.3)
    # It tries again by itself, a while later: the card says so until more comes
    again = "WARNING: chunk download failed (Server returned 509 (over quota)), re-trying after 64"
    assert MEGA.parse_line(again, "out", state, c) is None  # (logged)
    stage = "Over quota; retrying"
    assert state.stats["stage"] == stage and 63 < left(state.stats["until"]) <= 64
    line = "a.bin: 50.00% - 1.0\xa0MiB (1048576 bytes) of 2.0\xa0MiB (0 bytes/s)"
    MEGA.parse_line(line, "out", state, c)
    assert state.stats["stage"] == stage
    MEGA.parse_line("a.bin: 100.00% - done 2.0\xa0MiB (avg. 1.0\xa0MiB/s)", "out", state, c)
    assert (state.stats["stage"], state.stats["file_bytes"]) == ("downloading", 3 << 20)
    again = "WARNING: chunk download failed (CURL error: Partial file), re-trying after 2 seconds"
    MEGA.parse_line(again, "out", state, c)
    assert state.stats["stage"] == "Connection lost; retrying"
    saved = c.download_dir / "mega" / "Trip" / "a.bin"
    saved.parent.mkdir(parents=True)
    saved.write_bytes(b"x" * 100)
    (c.job_dir / "done.jsonl").write_text('{"key": "aaaaaaaa", "path": "Trip/a.bin"}\n')  # (its)
    assert MEGA.parse_line(_note(done="aaaaaaaa", path="Trip/a.bin"), "out", state, c) == (
        f"[megatools] saved {saved}"
    )
    assert state.files == [str(saved)] and state.stats["files_done"] == 1
    assert state.stats["downloading"] == [] and state.progress == 50
    assert state.stats["bytes_done"] == 100  # (as big as it is)
    # One taken down: noted so (its error follows), and one no longer in the folder
    why = "API call 'g' failed: Server returned error EBLOCKED"
    assert MEGA.parse_line(_note(failed="bbbbbbbb", why=why), "out", state, c) is True
    error = f"ERROR: Download failed for /Trip/sub/b.txt: {why}"
    assert MEGA.parse_line(error, "out", state, c) is None
    assert state.errors[-1] == f"Download failed for /Trip/sub/b.txt: {why} (taken down by MEGA)"
    assert MEGA.parse_line(_note(gone="cccccccc"), "out", state, c) == (
        "[megatools] cccccccc: no longer in the folder"
    )
    assert MEGA.gone_keys(c) == {"bbbbbbbb": "Taken down", "cccccccc": "Removed"}
    assert (state.failed, state.progress) == (2, 100)
    assert MEGA.finish(1, state, c).ok  # only files that are gone failed, and it has others
    # One MEGA can't send just now: failed this time, tried again
    busy = "API call 'g' failed: Server returned error ETEMPUNAVAIL"
    assert MEGA.parse_line(_note(failed="eeeeeeee", why=busy), "out", state, c) is True
    assert MEGA.failed_keys(c) == {"eeeeeeee": (1, f"{busy} (MEGA cannot send it right now)")}
    assert MEGA.finish(1, state, c).ok  # (the job has others: done, but that one)
    # One there already: skipped
    assert MEGA.parse_line(_note(present="dddddddd", path="Trip/d.txt"), "out", state, c)
    assert state.stats["files_skipped"] == 1 and state.files[-1] == str(saved.with_name("d.txt"))
    assert MEGA.parse_line("WARNING: Nothing was selected", "out", state, c) is True


@pytest.mark.parametrize(
    ("link", "path", "title"),
    [(MEGA_FOLDER, "Trip [{}]/a.bin", "Trip"), (MEGA_FILE, "a [{}].bin", "a.bin")],
)
def test_a_megas_downloads_id_is_in_its_name_on_disk_alone(tmp_path, link, path, title):
    """What a job is called as it runs, the file it's on, and those it has, are as MEGA calls
    them."""
    c, state = ctx(tmp_path, url=link), JobState()
    path = path.format(c.its_id)
    # (a file link's own is named by the first line of its progress)
    MEGA.parse_line(_note(file="k", path=path if "/" in path else None, had=0), "out", state, c)
    MEGA.parse_line(f"{os.path.basename(path)}: 50.00% - 1 bytes of 2 bytes", "out", state, c)
    assert (state.title, state.stats["current"]) == (title, "a.bin")
    saved = c.download_dir / "mega" / path
    saved.parent.mkdir(parents=True)
    saved.write_bytes(b"ab")
    (c.job_dir / "done.jsonl").write_text(json.dumps({"key": "k", "path": path}) + "\n")
    assert [item.name for item in MEGA.downloaded_items(c)] == ["a.bin"]


def test_megatools_lists_and_finds_its_files(tmp_path):
    """A folder's files, named from the folder they share, with their sizes (about, but of
    those downloaded); those that are in the downloads folder already are downloaded, but
    for files of the same name as another: megatools numbers them (by age, not listed)."""
    c = ctx(tmp_path, url=MEGA_FOLDER)
    listed = [
        {"key": "aaaaaaaa", "path": "Trip/photos/1.jpg", "size": 49971, "local": True},
        {"key": "bbbbbbbb", "path": "Trip/photos/2.jpg", "size": 60006, "local": True},
        {"key": "cccccccc", "path": "Trip/dup.txt", "size": 4, "local": False},
        {"key": "dddddddd", "path": "Trip/dup.txt", "size": 3, "local": False},
    ]
    seen = []

    async def run(argv: list[str], lines=None) -> str:
        seen.append(argv)
        return "".join(f"{json.dumps(info)}\n" for info in listed)

    folder = c.download_dir / "mega" / "Trip"
    (folder / "photos").mkdir(parents=True)
    (folder / "photos" / "2.jpg").write_bytes(b"x" * 60000)
    (folder / "dup.txt").write_bytes(b"one")
    options = validate_options(MEGA.options, {})
    items = asyncio.run(MEGA.list_items(MEGA_FOLDER, options, c, run))
    assert [(i.key, i.name, i.size, i.done) for i in items] == [
        ("aaaaaaaa", "photos/1.jpg", 49971, False),
        ("bbbbbbbb", "photos/2.jpg", 60000, True),
        ("cccccccc", "dup.txt", 4, False),
        ("dddddddd", "dup.txt", 3, False),
    ]
    spec = {"mode": "list", "link": MEGA_FOLDER, "path": str(c.job_dir), "ids": True}
    assert json.loads(Path(seen[0][3]).read_text()) == spec
    assert MEGA.listing_title(items, c) == "Trip"
    assert MEGA.paths(c, items) == {"bbbbbbbb": str(folder / "photos" / "2.jpg")}
    # Its record of the files it saved: where they are, as big as they are
    (c.job_dir / "done.jsonl").write_text('{"key": "dddddddd", "path": "Trip/dup (1).txt"}\n')
    (folder / "dup (1).txt").write_bytes(b"two")
    assert MEGA.done_keys(c) == {"dddddddd"}
    assert MEGA.paths(c, items)["dddddddd"] == str(folder / "dup (1).txt")
    found = MEGA.downloaded_items(c)
    assert [(i.key, i.name, i.size, i.done) for i in found] == [
        ("dddddddd", "dup (1).txt", 3, True)
    ]
    assert MEGA.listing_title(found, c) == "Trip"
    (folder / "dup (1).txt").unlink()  # (deleted since)
    assert MEGA.downloaded_items(c) is None and "dddddddd" not in MEGA.paths(c, items)

    # No title looked up apart: that would ask MEGA what its listing does, which names it
    assert not MEGA.quick_title and YT.quick_title and GDL.quick_title


@pytest.mark.asyncio
async def test_mega_preview_curl_strips_cookies_and_job_referer(tmp_path, monkeypatch):
    """MEGA media fetches (media.ctr set) must not pass ctx.cookies or job URL to curl."""
    captured: dict = {}

    async def fake_spawn(argv, jail, **kwargs):
        captured["argv"] = argv
        captured["jail"] = jail
        return object()

    monkeypatch.setattr(sandbox, "spawn", fake_spawn)
    cache = tmp_path / "cache"
    cache.mkdir()
    cookies = cache / "cookies.txt"
    cookies.write_text("# Netscape HTTP Cookie File\n")
    ctx = RunContext(
        url="https://mega.nz/file/abc#secretkey",
        download_dir=tmp_path / "dl",
        config_dir=tmp_path / "cfg",
        job_dir=tmp_path / "job",
        proxy=None,
        cookies=cookies,
        cache_dir=cache,
    )
    media = Media(
        url="https://gfs.mega.co.nz/dl/xyz",
        headers={"User-Agent": "TestUA", "Referer": "https://mega.nz/"},
        size=1024,
        ctr=(b"\x00" * 16, b"\x00" * 8),
    )
    await previews._curl(media, ctx, url=f"{media.url}/0-15")
    assert "--cookie" not in captured["argv"]
    assert captured["jail"].read == ()
    assert sent(captured["argv"]) == media.headers
