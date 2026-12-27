"""Links a tool could put in the folders it writes (the downloads and dl-ui's ``.dl-ui`` there, its
job's folder, its profile's cache), to dl-ui's database or the user's files: dl-ui never writes,
reads, deletes, serves or jails anything through them."""

from __future__ import annotations

import json
import os
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from dlui.app import create_app
from dlui.downloaders import RunContext, default_registry
from dlui.downloaders.options import validate_options
from dlui.proxies import ProxyProfile
from tests.conftest import wait_listed

REG = default_registry()
YT, GDL, CURL, MEGA = (REG.get(t) for t in ("ytdlp", "gallerydl", "curl", "megatools"))
PROXY = ProxyProfile("home", "Home", "http://proxy.lan:3128")
DB = b"SQLite format 3\0 dl-ui's database"


@pytest.fixture
def db(tmp_path: Path) -> Path:
    """dl-ui's database (as far as a tool can tell), where a tool's link would lead."""
    (tmp_path / "secret").mkdir()
    path = tmp_path / "secret" / "dlui.db"
    path.write_bytes(DB)
    return path


def context(tmp_path: Path, **kwargs) -> RunContext:
    for name in ("job", "dl", "cache"):
        (tmp_path / name).mkdir(exist_ok=True)
    return RunContext(
        url="https://example.com/x",
        download_dir=tmp_path / "dl",
        config_dir=tmp_path / "config",
        job_dir=tmp_path / "job",
        proxy=None,
        cache_dir=tmp_path / "cache",
        **kwargs,
    )


def item(key: str, **kwargs) -> SimpleNamespace:
    return SimpleNamespace(
        key=key, idx=0, url=f"https://example.com/{key}.jpg", data=None, **kwargs
    )


def test_a_jobs_files_written_over_a_link_never_through_it(tmp_path, db):
    """What dl-ui writes in a job's folder (the files chosen, a lookup's links, a playlist cut
    down, megatools' orders, curl's config) replaces a link there: never written through."""
    c = context(tmp_path)
    links = {}
    for name in (
        "selection.json", "sizes-0.curlrc", "playlist.json", "megatools-get.json", "curlrc",
        "done.txt",
    ):  # fmt: skip
        (c.job_dir / name).symlink_to(db)
        links[name] = c.job_dir / name
    c.selection = [item("dl/a")]
    GDL.build_command("https://x.com/u", validate_options(GDL.options, {}), c)
    GDL.details_command(validate_options(GDL.options, {}), c, [item("a")])
    MEGA.build_command("https://mega.nz/folder/hhhhhhhz#k", validate_options(MEGA.options, {}), c)
    (c.config_dir / "curl").mkdir(parents=True)
    (c.config_dir / "curl" / "curlrc").write_text("--retry 2\n--preproxy socks5h://x:1\n")
    c.proxy = PROXY
    CURL.build_command("https://ex.com/a.zip", validate_options(CURL.options, {}), c)
    assert db.read_bytes() == DB
    for name in ("selection.json", "sizes-0.curlrc", "megatools-get.json", "curlrc"):
        assert not links[name].is_symlink() and links[name].stat().st_size, name
    # yt-dlp's playlist, cut down to the files chosen: its listing's (a link is no listing)
    (c.job_dir / "selection.json").unlink()
    (c.job_dir / "selection.json").symlink_to(db)
    c.selection = [SimpleNamespace(key="v1", data={"id": "v1", "url": "https://y.t/v1"})]
    argv = YT.build_command("https://y.t/p", validate_options(YT.options, {}), c)
    assert argv[-2:] == ["--", "https://y.t/v1"] and db.read_bytes() == DB
    (c.job_dir / "playlist.json").unlink()
    (c.job_dir / "playlist.json").write_text(json.dumps({"id": "p", "title": "P"}))
    argv = YT.build_command("https://y.t/p", validate_options(YT.options, {}), c)
    assert "--load-info-json" in argv and db.read_bytes() == DB
    assert json.loads((c.job_dir / "selection.json").read_text())["entries"] == [
        c.selection[0].data
    ]


def test_a_jobs_records_never_read_or_added_to_through_a_link(tmp_path, db):
    """What a tool records in its job's folder (its files, those gone) is read where it's a
    regular file alone: a link there (to dl-ui's database, to an endless device) is no record;
    a file gone or downloaded is never added to it either."""
    c = context(tmp_path)
    (c.job_dir / "keys").write_text("dl/a\ndl/b\n")
    for name in ("done.txt", "files.tsv", "playlist.json"):
        (c.job_dir / name).symlink_to(c.job_dir / "keys")
    (c.job_dir / "gone.tsv").symlink_to("/dev/zero")
    assert GDL.done_keys(c) == set() and GDL.gone_keys(c) == {}
    assert YT.listing_title([], c) is None and YT.done_keys(c) == set()
    state = SimpleNamespace(gone={})
    GDL.note_gone(state, c, "dl/a", "404 Not Found")
    with pytest.raises(OSError):
        GDL.note_done(c, ["dl/a"])  # (the queue says so, and goes on)
    assert (c.job_dir / "keys").read_text() == "dl/a\ndl/b\n"
    assert state.gone == {"dl/a": "404 Not Found"}  # (as the run found it)


def test_a_profiles_cookies_copied_over_links_never_through_them(settings, registry, tmp_path, db):
    """A job's cookies file goes to its profile's cache (the tools' to write) as a copy of its
    own: links there, to dl-ui's database or the user's files, are replaced, never written
    through, however they're put."""
    with TestClient(create_app(settings, registry)) as client:
        manager = client.app.state.services.manager
        (settings.cookies_dir / "site.txt").write_text("# Netscape HTTP Cookie File\n")
        job = SimpleNamespace(cookies="site.txt")
        cache = tmp_path / "profile-cache"
        cache.mkdir()
        (cache / "cookies").symlink_to(db.parent, target_is_directory=True)  # the folder
        copy = manager.commands.cookies(job, cache)
        assert db.read_bytes() == DB and sorted(os.listdir(db.parent)) == ["dlui.db"]
        assert copy.read_text().startswith("# Netscape") and not copy.is_symlink()
        assert not (cache / "cookies").is_symlink()
        for name in ("site.txt", "site.txt.from"):  # the copy, or its version
            copy.unlink()
            (cache / "cookies" / name).unlink(missing_ok=True)
            (cache / "cookies" / name).symlink_to(db)
            copy = manager.commands.cookies(job, cache)
            assert db.read_bytes() == DB, name
            assert copy.read_text().startswith("# Netscape") and not copy.is_symlink()


def test_dl_uis_own_folder_a_link_and_nothing_deleted_through_it(settings, registry):
    """dl-ui deletes what's left of jobs that are gone from its own folder in the downloads
    (.dl-ui) as it starts. A tool can make that folder a link, to the user's config or their
    downloads: nothing there is taken for a job's, nor deleted."""
    settings.ensure_dirs()
    config = settings.config_dir
    (config / "yt-dlp").mkdir()
    (config / "yt-dlp" / "config").write_text("--no-mtime\n")
    (settings.download_dir / "youtube" / "Someone").mkdir(parents=True)
    (settings.download_dir / "youtube" / "Someone" / "video.mp4").write_bytes(b"mine")
    for target in (config, settings.download_dir):
        (settings.download_dir / ".dl-ui").symlink_to(target, target_is_directory=True)
        with TestClient(create_app(settings, registry)):
            pass
        (settings.download_dir / ".dl-ui").unlink()
        assert (config / "yt-dlp" / "config").read_text() == "--no-mtime\n", target
        assert {p.name for p in config.iterdir()} >= {"yt-dlp", "cookies", "jobs", "logs"}
        assert (settings.download_dir / "youtube" / "Someone" / "video.mp4").read_bytes() == b"mine"


def test_pictures_never_made_served_or_kept_through_a_link(
    client, settings, file_server, db, monkeypatch
):
    """A job's pictures are kept in dl-ui's own folder in the downloads: a link where one is to
    go (a tool's) is taken away; one put in a picture's place is never served; and a whole
    picture's download is never put through a link out of the downloads."""
    client.put("/api/settings", json={"previews": {"prefetch": 0, "full_images": True}})
    options = {"files": "a,b", "thumb": file_server.url("/pics/red/{name}.png"), "whole": True}
    body = {"url": "https://a.b/w", "tool": "dummy", "paused": True, "options": options}
    job = client.post("/api/jobs", json=body).json()[0]
    wait_listed(client, job["id"])
    url = f"/api/jobs/{job['id']}"
    idx = {i["key"]: i["idx"] for i in client.get(f"{url}/items").json()}
    client.put(f"{url}/items", json={"selected": list(idx.values())})
    elsewhere = db.parent / "elsewhere"
    elsewhere.mkdir()
    (settings.download_dir / "dummy").symlink_to(elsewhere, target_is_directory=True)
    kept = settings.previews_dir / job["id"]
    kept.mkdir(parents=True, exist_ok=True)
    (kept / "thumbs").symlink_to(elsewhere, target_is_directory=True)
    assert client.get(f"{url}/items/{idx['a']}/thumb").status_code == 404  # (no way to its file)
    assert not list(elsewhere.iterdir()) and client.get(url).json()["listing"]["done"] == 0
    (settings.download_dir / "dummy").unlink()
    res = client.get(f"{url}/items/{idx['a']}/thumb")
    assert res.status_code == 200 and (settings.download_dir / "dummy" / "a.bin").is_file()
    assert not (kept / "thumbs").is_symlink() and not list(elsewhere.iterdir())
    # A link put in a picture's place: dl-ui makes it again rather than read it, and a link there
    # as it's served (put meanwhile) is never served
    (picture,) = (kept / "thumbs").glob("*.webp")
    picture.unlink()
    picture.symlink_to(db)
    res = client.get(f"{url}/items/{idx['a']}/thumb")
    assert res.status_code == 200 and DB not in res.content and db.read_bytes() == DB
    for clip in (picture, kept / "previews" / "c-0.mp4"):
        clip.parent.mkdir(exist_ok=True)
        clip.unlink(missing_ok=True)
        clip.symlink_to(db)

    async def found(*args) -> Path:
        return clip

    manager = client.app.state.services.manager
    for name in ("thumbnail", "preview"):
        monkeypatch.setattr(manager.pictures, name, found)
    for res in (
        client.get(f"{url}/items/{idx['a']}/thumb"),
        client.get(f"{url}/items/0/preview/0"),
    ):
        assert res.status_code == 404 and DB not in res.content


def test_a_downloaded_file_never_served_through_a_link(client, settings, monkeypatch, db):
    """A downloaded file is served from what dl-ui opened in the downloads: a folder on its way
    swapped for a link out of them meanwhile (after it was found) leads nowhere."""
    job = client.post("/api/jobs", json={"url": "https://a.b/one", "tool": "dummy"}).json()[0]
    out = settings.download_dir / "swapped"
    out.symlink_to(db.parent, target_is_directory=True)

    async def found(job_id: str, idx: int) -> Path:
        return out / "dlui.db"  # (as found, before the swap)

    monkeypatch.setattr(client.app.state.services.manager.files, "downloaded", found)
    res = client.get(f"/api/jobs/{job['id']}/items/0/file")
    assert res.status_code == 404 and DB not in res.content
