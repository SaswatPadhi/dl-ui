"""The trash (``dlui.disk.trash``): files and folders of the downloads deleted into their
``.trash``, put back, purged (by hand, or after 30 days); jobs' files in it not downloaded, nor
chosen, and put back as they're chosen again, deleted once purged; any download's; never
anything out of the downloads, hidden in them, through a link, or on another drive."""

from __future__ import annotations

import errno
import os
import time
from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from dlui import safefs
from dlui.disk import storage, trash, trash_fs
from dlui.queue import runs
from dlui.store import now
from tests.conftest import wait_job, wait_listed
from tests.support.dummy import Dummy
from tests.support.servers import picture


def add_paused(client: TestClient, url: str = "https://a.b/g", **options) -> dict:
    body = {"url": url, "tool": "dummy", "paused": True, "options": options}
    return client.post("/api/jobs", json=body).json()[0]


def counted(client: TestClient, size: int) -> dict:
    """The trash, once its entries are counted (in the background) to ``size``."""
    for _ in range(100):
        listed = client.get("/api/trash").json()
        if listed["size"] == size:
            return listed
        time.sleep(0.05)
    raise AssertionError(f"the trash was never {size} bytes: {listed}")


def names(client: TestClient, folder: str = "") -> list[str]:
    return [e["name"] for e in client.get(f"/api/files?path={folder}").json()["entries"]]


def test_a_file_goes_to_the_trash_and_back(client, settings):
    root = settings.download_dir
    (root / "site").mkdir(parents=True)
    (root / "site" / "a.jpg").write_bytes(b"0123456789")
    entry = client.delete("/api/files/site/a.jpg").json()
    shown = {"name": "a.jpg", "path": "site/a.jpg", "folder": False, "kind": "image"}
    assert {key: entry[key] for key in shown} == shown
    assert entry["deleted_at"] <= now() < entry["expires_at"]
    assert not (root / "site" / "a.jpg").exists()
    assert (root / ".trash" / entry["id"] / "a.jpg").read_bytes() == b"0123456789"
    assert names(client, "site") == [] and names(client) == ["site"]  # (.trash: hidden)
    listed = counted(client, 10)
    assert (listed["count"], listed["entries"][0]["files"]) == (1, 1)
    assert client.get("/api/state").json()["trash"] == {"count": 1, "size": 10}
    assert client.get(f"/api/files/.trash/{entry['id']}/a.jpg").status_code == 404

    back = client.post(f"/api/trash/{entry['id']}/restore")
    assert back.json() == {"path": "site/a.jpg"}
    assert (root / "site" / "a.jpg").read_bytes() == b"0123456789"
    assert client.get("/api/trash").json() == {"entries": [], "count": 0, "size": 0}
    assert not (root / ".trash" / entry["id"]).exists()
    assert client.post(f"/api/trash/{entry['id']}/restore").status_code == 404
    assert client.delete(f"/api/trash/{entry['id']}").status_code == 404
    assert client.post("/api/trash/not-an-id/restore").status_code == 422


def test_an_archives_id_goes_to_the_trash_with_it_and_back(client, settings):
    """The file beside an archive that has its ID (``ids.beside``) goes where the archive goes, and
    by the name it has there. The page asks for both, where it shows hidden items."""
    root, bin_ = settings.download_dir / "mega", settings.download_dir / ".trash"
    root.mkdir(parents=True)
    for name in ("a.part1.rar", "a.part1.rar_Ab12.id", "a.part2.rar_Cd34.id"):
        (root / name).write_text(name)
    both = {"paths": ["mega/a.part1.rar", "mega/a.part1.rar_Ab12.id"]}
    answer = client.post("/api/files/delete", json=both).json()
    assert (len(answer["moved"]), answer["failed"]) == (1, [])
    assert os.listdir(root) == ["a.part2.rar_Cd34.id"]  # (another's)
    (root / "a.part1.rar").write_text("another")
    [entry] = answer["moved"]
    back = client.post(f"/api/trash/{entry['id']}/restore").json()
    assert back == {"path": "mega/a.part1 (2).rar"}
    assert (root / "a.part1 (2).rar_Ab12.id").exists()
    assert os.listdir(bin_) == []

    # Deleted with their folder: it isn't shown there; put back, or purged, as the archive is
    entry = client.delete("/api/files/mega").json()
    shown = client.get(f"/api/trash/{entry['id']}/files").json()["entries"]
    assert [e["name"] for e in shown] == ["a.part1 (2).rar", "a.part1.rar"]
    assert counted(client, 18)["entries"][0]["files"] == 2
    parts = f"/api/trash/{entry['id']}/parts"
    client.post(f"{parts}/restore", json={"paths": ["a.part1 (2).rar"]})
    assert sorted(os.listdir(root)) == ["a.part1 (2).rar", "a.part1 (2).rar_Ab12.id"]
    held = bin_ / entry["id"] / "mega"
    (held / "a.part1.rar_Ef56.id").touch()
    client.post(f"{parts}/purge", json={"paths": ["a.part1.rar"]})
    assert os.listdir(held) == ["a.part2.rar_Cd34.id"]


def test_an_archives_id_comes_back_as_its_job_chooses_it_again(tmp_path):
    (tmp_path / "mega").mkdir()
    for name in ("a.zip", "a.zip_Ab12.id"):
        (tmp_path / "mega" / name).touch()
    trash_fs.move_in(tmp_path, tmp_path / "mega", "a.zip", "entry")
    assert os.listdir(tmp_path / "mega") == []
    assert trash_fs.put_one_back(tmp_path, "entry", "mega/a.zip", "mega/a.zip")
    assert sorted(os.listdir(tmp_path / "mega")) == ["a.zip", "a.zip_Ab12.id"]
    assert os.listdir(tmp_path / ".trash") == []


def test_a_folder_goes_whole_and_comes_back_beside_whats_there(client, settings):
    root = settings.download_dir
    gallery = root / "site" / "gallery"
    (gallery / "sub").mkdir(parents=True)
    (gallery / "1.jpg").write_text("one")
    (gallery / "sub" / "2.jpg").write_text("two")
    entry = client.delete("/api/files/site/gallery").json()
    assert (entry["name"], entry["path"], entry["folder"], entry["kind"]) == (
        "gallery",
        "site/gallery",
        True,
        None,
    )
    assert not gallery.exists() and counted(client, 6)["entries"][0]["files"] == 2
    gallery.mkdir()  # made again meanwhile, with a file of the same name
    (gallery / "1.jpg").write_text("new")
    assert client.post(f"/api/trash/{entry['id']}/restore").json() == {"path": "site/gallery"}
    assert (gallery / "1.jpg").read_text() == "new"
    assert (gallery / "1 (2).jpg").read_text() == "one"  # beside it
    assert (gallery / "sub" / "2.jpg").read_text() == "two"

    # A file put back where its folder is gone (in the trash too): its folders made again
    file = client.delete("/api/files/site/gallery/sub/2.jpg").json()
    folder = client.delete("/api/files/site/gallery").json()
    assert [e["id"] for e in client.get("/api/trash").json()["entries"]] == [
        folder["id"],
        file["id"],
    ]  # (the last first)
    assert client.post(f"/api/trash/{file['id']}/restore").json() == {
        "path": "site/gallery/sub/2.jpg"
    }
    assert os.listdir(gallery) == ["sub"]
    client.post(f"/api/trash/{folder['id']}/restore")
    assert sorted(os.listdir(gallery)) == ["1 (2).jpg", "1.jpg", "sub"]
    assert os.listdir(gallery / "sub") == ["2.jpg"]

    # Purged: one, then all (what dl-ui didn't put there too)
    one = client.delete("/api/files/site/gallery/sub").json()
    assert client.delete(f"/api/trash/{one['id']}").status_code == 204
    assert not (root / ".trash" / one["id"]).exists() and not (gallery / "sub").exists()
    client.delete("/api/files/site/gallery")
    (root / ".trash" / "stray").mkdir()
    assert client.delete("/api/trash").status_code == 204
    assert os.listdir(root / ".trash") == [] and names(client, "site") == []
    assert client.get("/api/trash").json()["count"] == 0


def test_a_folder_in_the_trash_is_looked_through_and_comes_back_in_parts(client, settings):
    """A folder in the trash, looked through as the download folder is (its hidden files left
    out, nothing through a link); parts of it put back where they were, the folders on their way
    made again, the rest staying; or purged. It goes once nothing's left of it."""
    root, outside = settings.download_dir, settings.config_dir / "elsewhere"
    gallery = root / "site" / "gallery"
    (gallery / "sub").mkdir(parents=True)
    (gallery / "1.jpg").write_text("one")
    (gallery / "sub" / "2.jpg").write_text("two!")
    (gallery / "sub" / "3.jpg").write_text("three")
    (gallery / ".hidden").write_text("x")
    outside.mkdir()
    (gallery / "out").symlink_to(outside)
    entry = client.delete("/api/files/site/gallery").json()
    files = f"/api/trash/{entry['id']}/files"
    top = client.get(files).json()
    assert (top["path"], top["was"]) == ("", "site/gallery")
    assert (top["deleted_at"], top["expires_at"]) == (entry["deleted_at"], entry["expires_at"])
    shown = [(e["name"], e["folder"], e["size"], e.get("files")) for e in top["entries"]]
    assert shown == [("sub", True, 9, 2), ("1.jpg", False, 3, None), ("out", False, 0, None)]
    assert [e["kind"] for e in top["entries"][1:]] == ["image", None]  # (a link: as it is)
    sub = client.get(f"{files}?path=sub").json()
    assert (sub["was"], [e["name"] for e in sub["entries"]]) == (
        "site/gallery/sub",
        ["2.jpg", "3.jpg"],
    )
    assert (sub["deleted_at"], sub["expires_at"]) == (entry["deleted_at"], entry["expires_at"])
    for none in ("nope", "1.jpg", "out", "../gallery", ".hidden", "sub/../.."):
        assert client.get(f"{files}?path={none}").status_code == 404, none
    (root / "loose.txt").write_text("loose")
    file = client.delete("/api/files/loose.txt").json()  # (a file's entry: nothing in it)
    assert client.get(f"/api/trash/{file['id']}/files").status_code == 404
    client.post(f"/api/trash/{file['id']}/restore")

    # A part put back: its folders made again; another, into the folder there now
    parts = f"/api/trash/{entry['id']}/parts"
    back = client.post(f"{parts}/restore", json={"paths": ["sub/2.jpg", "nope"]}).json()
    assert back["restored"] == [{"path": "site/gallery/sub/2.jpg"}]
    assert [(f["path"], f["status"]) for f in back["failed"]] == [("nope", 404)]
    assert (gallery / "sub" / "2.jpg").read_text() == "two!" and not (gallery / "1.jpg").exists()
    assert counted(client, 9)["entries"][0]["files"] == 3  # (1.jpg, 3.jpg, .hidden)
    back = client.post(f"{parts}/restore", json={"paths": ["sub"]}).json()
    assert back == {"restored": [{"path": "site/gallery/sub"}], "failed": []}
    assert sorted(os.listdir(gallery / "sub")) == ["2.jpg", "3.jpg"]
    held = root / ".trash" / entry["id"] / "gallery"
    assert sorted(os.listdir(held)) == [".hidden", "1.jpg", "out"]  # (sub: emptied, gone)
    assert (held / "out").is_symlink()  # (a link, as it is)

    # Purged in parts: once nothing's left of it, it goes
    answer = client.post(f"{parts}/purge", json={"paths": ["1.jpg", "out"]}).json()
    assert answer == {"purged": 2, "failed": []} and outside.is_dir()  # (the link alone)
    assert os.listdir(held) == [".hidden"] and client.get("/api/trash").json()["count"] == 1
    (held / ".hidden").unlink()  # (as it would be, had it been purged too)
    assert client.post(f"{parts}/purge", json={"paths": ["gone"]}).json()["purged"] == 0
    held.rmdir()
    assert client.get(files).status_code == 404


def test_opened_file_in_the_trash(tmp_path):
    """``trash_fs.opened_file`` opens regular files in the trash (never folders, links, or
    missing)."""
    base = tmp_path / "downloads"
    outside = tmp_path / "outside.txt"
    outside.write_text("secret")
    (base / ".trash" / "e1" / "g" / "sub").mkdir(parents=True)
    (base / ".trash" / "e1" / "g" / "sub" / "a.txt").write_text("hello")
    (base / ".trash" / "e1" / "g" / "link.txt").symlink_to(outside)
    (base / ".trash" / "e2").mkdir(parents=True)
    (base / ".trash" / "e2" / "top.txt").write_text("top")

    found = trash_fs.opened_file(base, "e2", "top.txt", ())
    assert found is not None
    fd, info = found
    try:
        assert info.st_size == 3 and os.pread(fd, 10, 0) == b"top"
    finally:
        os.close(fd)

    nested = trash_fs.opened_file(base, "e1", "g", ("sub", "a.txt"))
    assert nested is not None
    fd, info = nested
    try:
        assert info.st_size == 5 and os.pread(fd, 10, 0) == b"hello"
    finally:
        os.close(fd)

    assert trash_fs.opened_file(base, "e1", "g", ()) is None  # (a folder)
    assert trash_fs.opened_file(base, "e1", "g", ("sub",)) is None  # (a subfolder)
    assert trash_fs.opened_file(base, "e1", "g", ("link.txt",)) is None  # (a link)
    assert trash_fs.opened_file(base, "e1", "g", ("nope.txt",)) is None


def test_pictures_in_the_trash(client, settings):
    """A picture (or a video) in the trash has its picture, the one it had in the download
    folder if it was made there, else made from it in the trash; a folder's too."""
    root = settings.download_dir
    (root / "site" / "g").mkdir(parents=True)
    (root / "site" / "red.png").write_bytes(picture("red"))
    (root / "site" / "g" / "blue.png").write_bytes(picture("blue"))
    (root / "site" / "g" / "notes.txt").write_text("notes")
    listed = {e["name"]: e for e in client.get("/api/files?path=site").json()["entries"]}
    assert client.get(f"/api/thumbs/site/red.png?v={listed['red.png']['thumb']}").status_code == 200
    made = set(os.listdir(settings.cache_dir / "files"))
    red = client.delete("/api/files/site/red.png").json()
    entries = {e["id"]: e for e in client.get("/api/trash").json()["entries"]}
    assert entries[red["id"]]["thumb"] == listed["red.png"]["thumb"]  # (its own, from there)
    res = client.get(f"/api/trash/{red['id']}/thumb?v={listed['red.png']['thumb']}")
    assert res.status_code == 200 and res.headers["content-type"] == "image/webp"
    assert set(os.listdir(settings.cache_dir / "files")) == made  # (none made again)
    folder = client.delete("/api/files/site/g").json()
    assert client.get("/api/trash").json()["entries"][0]["thumb"] is None  # (a folder)
    inside = {
        e["name"]: e for e in client.get(f"/api/trash/{folder['id']}/files").json()["entries"]
    }
    assert inside["blue.png"]["thumb"] and inside["notes.txt"]["thumb"] is None
    blue = client.get(f"/api/trash/{folder['id']}/thumb?path=blue.png")
    assert blue.status_code == 200 and blue.headers["content-type"] == "image/webp"
    for none in ("notes.txt", "nope.png", "../red.png"):
        assert client.get(f"/api/trash/{folder['id']}/thumb?path={none}").status_code == 404


def test_files_in_the_trash_can_be_viewed(client, settings, tmp_path):
    """Files in the trash (alone or in a folder) can be opened in the viewer (HEAD and GET),
    never folders, links, or unsupported binary files (415)."""
    root = settings.download_dir
    outside = tmp_path / "secret.txt"
    outside.write_text("secret")
    (root / "site" / "g" / "sub").mkdir(parents=True)
    png = picture("red")
    (root / "site" / "red.png").write_bytes(png)
    (root / "site" / "raw.bin").write_bytes(b"\x00\x01\x02\x03")
    (root / "site" / "g" / "sub" / "note.txt").write_text("hello")
    (root / "site" / "g" / "link.txt").symlink_to(outside)

    red = client.delete("/api/files/site/red.png").json()
    raw = client.delete("/api/files/site/raw.bin").json()
    folder = client.delete("/api/files/site/g").json()

    head = client.head(f"/api/trash/{red['id']}/file")
    assert head.status_code == 200 and head.headers["content-type"] == "image/png"
    got = client.get(f"/api/trash/{red['id']}/file")
    assert got.status_code == 200 and got.content == png

    assert client.head(f"/api/trash/{raw['id']}/file").status_code == 415

    note = client.get(f"/api/trash/{folder['id']}/file?path=sub/note.txt")
    assert note.status_code == 200 and note.text == "hello"

    for bad in ("", "sub", "link.txt", "nope.txt", "../red.png"):
        q = f"?path={bad}" if bad else ""
        assert client.get(f"/api/trash/{folder['id']}/file{q}").status_code == 404, bad


def test_only_whats_shown_in_the_downloads_goes(client, settings, tmp_path):
    """Not their top, nor what's hidden in them (dl-ui's own, the trash), nor anything out of
    them, by ".." or through a link; a link in them goes itself, never what it points to."""
    root = settings.download_dir
    (root / "site").mkdir(parents=True)
    (root / "site" / "a.txt").write_text("a")
    (root / ".dl-ui").mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "keep.txt").write_text("keep")
    (root / "out").symlink_to(outside)
    (root / "out-file").symlink_to(outside / "keep.txt")
    (root / "hidden").symlink_to(root / ".dl-ui")
    (root / "site" / "link.txt").symlink_to(root / "site" / "a.txt")
    (root / "site" / "nowhere").symlink_to(root / "site" / "nothing")
    for path in (
        "",
        ".dl-ui",
        ".trash",
        "site/%2E%2E/site/a.txt",  # (as sent: a client would take ".." out first)
        "%2E%2E/config",
        "out",
        "out/keep.txt",
        "out-file",
        "hidden",
        "site/nowhere",
        "nothing",
        "site/nothing",
    ):
        assert client.delete(f"/api/files/{path}").status_code == 404, path
    assert (outside / "keep.txt").read_text() == "keep"
    entry = client.delete("/api/files/site/link.txt").json()
    assert (root / ".trash" / entry["id"] / "link.txt").is_symlink()
    assert (root / "site" / "a.txt").read_text() == "a"
    # A link a tool put where the trash is: taken away (the link alone), never gone through
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    client.delete("/api/trash")
    os.rmdir(root / ".trash")
    (root / ".trash").symlink_to(elsewhere)
    entry = client.delete("/api/files/site/a.txt").json()
    assert not (root / ".trash").is_symlink() and os.listdir(elsewhere) == []
    assert (root / ".trash" / entry["id"] / "a.txt").read_text() == "a"
    # and in it: purged, the link alone
    (elsewhere / "precious").write_text("p")
    os.rename(root / ".trash" / entry["id"], tmp_path / "moved")
    (root / ".trash" / entry["id"]).symlink_to(elsewhere)
    assert client.delete(f"/api/trash/{entry['id']}").status_code == 204
    assert (elsewhere / "precious").read_text() == "p"
    assert not os.path.lexists(root / ".trash" / entry["id"])


def held(folder: Path) -> list[str]:
    """What's in a folder, all the way down: its files' paths in it."""
    return sorted(
        os.path.relpath(os.path.join(at, name), folder)
        for at, _, files in os.walk(folder)
        for name in files
    )


def test_the_download_folders_delete_takes_whats_downloaded_alone(client, settings):
    """What the tools are still writing, or working on (their partial files, which listings
    hide), stays where it is, with the folders on its way, its folder hidden then (nothing in it
    finished); the rest goes, each as it was in it (one entry); put back, beside it again. All
    of it unfinished, or a partial file by itself: 409, nothing moved."""
    root = settings.download_dir
    gallery = root / "site" / "gallery"
    (gallery / "sub" / "deep").mkdir(parents=True)
    (gallery / "done" / "empty").mkdir(parents=True)
    going = ["1.jpg", ".hidden", "sub/3.jpg", "done/5.jpg"]
    staying = [
        "2.jpg.part",  # (gallery-dl's, yt-dlp's)
        "v [x1].f137.mp4",  # (yt-dlp's streams, to be merged)
        "v [x1].f140.m4a",
        "sub/deep/4.mp4.part",
        "sub/deep/.megatmp.AbCd",  # (megatools')
    ]
    for name in going + staying:
        (gallery / name).write_text(name)
    entry = client.delete("/api/files/site/gallery").json()
    assert (entry["path"], entry["folder"]) == ("site/gallery", True)
    moved = root / ".trash" / entry["id"] / "gallery"
    assert held(moved) == sorted(going) and (moved / "done" / "empty").is_dir()
    assert held(gallery) == sorted(staying)
    assert not (gallery / "done").exists() and (gallery / "sub" / "deep").is_dir()
    assert names(client, "site") == []  # (what's left in it: unfinished)
    assert counted(client, sum(len(n) for n in going))["count"] == 1
    # Put back: beside what stayed
    assert client.post(f"/api/trash/{entry['id']}/restore").json()["path"] == "site/gallery"
    assert held(gallery) == sorted(going + staying) and not (root / ".trash" / entry["id"]).exists()
    assert names(client, "site") == ["gallery"]

    # All of it unfinished, or a partial file by itself: nothing to take
    for name in going:
        os.remove(gallery / name)
    for path in ("site/gallery", "site/gallery/2.jpg.part", "site/gallery/sub"):
        res = client.delete(f"/api/files/{path}")
        assert (res.status_code, res.json()["detail"]) == (409, "Still downloading"), path
    assert held(gallery) == sorted(staying) and client.get("/api/trash").json()["count"] == 0
    # (several at once: the same, each)
    res = client.post("/api/files/delete", json={"paths": ["site/gallery", "site"]}).json()
    assert [f["status"] for f in res["failed"]] == [409, 409] and res["moved"] == []


def test_a_folder_that_couldnt_all_go_is_as_it_was(client, settings, monkeypatch):
    """Something of it that couldn't be moved as the rest of it was (its permissions, say): what
    was moved, put back; nothing in the trash, and why."""
    gallery = settings.download_dir / "site" / "gallery"
    (gallery / "sub").mkdir(parents=True)
    names_ = ["1.jpg", "2.jpg", "3.jpg.part", "sub/4.jpg"]
    for name in names_:
        (gallery / name).write_text(name)
    rename, calls = safefs.rename_new, []

    def refused(*args):
        calls.append(args)
        if len(calls) == 2:
            raise PermissionError(errno.EACCES, "Permission denied", args[1])
        return rename(*args)

    monkeypatch.setattr(safefs, "rename_new", refused)
    res = client.delete("/api/files/site/gallery")
    assert (res.status_code, "permissions" in res.json()["detail"]) == (403, True)
    assert len(calls) > 2 and held(gallery) == sorted(names_)
    assert os.listdir(settings.download_dir / ".trash") == []
    assert client.get("/api/trash").json()["count"] == 0


def test_a_drive_mounted_in_the_downloads_stays(client, settings, monkeypatch):
    root = settings.download_dir
    (root / "site" / "nas").mkdir(parents=True)
    (root / "site" / "nas" / "a.txt").write_text("a")
    monkeypatch.setattr(
        storage, "mount_points", lambda: [Path("/"), root.resolve() / "site" / "nas"]
    )
    for path in ("site", "site/nas"):
        res = client.delete(f"/api/files/{path}")
        assert (res.status_code, "drive" in res.json()["detail"]) == (409, True), path
    assert (root / "site" / "nas" / "a.txt").exists()
    assert os.listdir(root / ".trash") == []  # (nothing left of the try)
    assert client.delete("/api/files/site/nas/a.txt").status_code == 200  # (on its drive)


def test_a_file_on_overlayfs_goes_to_the_trash(client, settings, monkeypatch):
    """overlayfs (a container's own file system, the downloads' if no volume is mounted there)
    says a file is on another device than its folder (where it keeps it): it goes all the
    same, its folder on the trash's."""
    root = settings.download_dir
    (root / "sub").mkdir(parents=True)
    (root / "sub" / "video.mp4").write_bytes(b"x")
    real = os.stat

    def overlay(path, *args, **kwargs):
        info = real(path, *args, **kwargs)
        if path == "video.mp4":
            return os.stat_result((info.st_mode, info.st_ino, info.st_dev + 1, *info[3:10]))
        return info

    monkeypatch.setattr(os, "stat", overlay)
    assert client.delete("/api/files/sub/video.mp4").status_code == 200
    assert not (root / "sub" / "video.mp4").exists()


@pytest.fixture
def on_disk(settings, monkeypatch) -> Path:
    """Dummy's downloaded files on disk: site/g/<key>.jpg (made by the tests)."""
    folder = settings.download_dir / "site" / "g"

    def where(self, ctx, items):
        found = {item.key: folder / f"{item.key}.jpg" for item in items}
        return {key: str(path) for key, path in found.items() if path.is_file()}

    monkeypatch.setattr(Dummy, "paths", where)
    return folder


def downloaded(client: TestClient, folder: Path, files: str) -> tuple[dict, dict[str, int]]:
    """A completed job's files, each there (as its tool saves them: there as it ends, else
    they'd be taken for moved away, never looked for)."""
    job = add_paused(client, files=files)
    wait_listed(client, job["id"])
    folder.mkdir(parents=True, exist_ok=True)
    for key in files.split(","):
        (folder / f"{key}.jpg").write_text(key)
    client.post(f"/api/jobs/{job['id']}/resume")
    assert wait_job(client, job["id"])["status"] == "completed"
    items = client.get(f"/api/jobs/{job['id']}/items").json()
    return job, {item["key"]: item["idx"] for item in items}


def states(client: TestClient, job_id: str) -> dict[str, tuple[bool, bool, bool]]:
    """Each file's (downloaded, chosen, in the trash)."""
    items = client.get(f"/api/jobs/{job_id}/items").json()
    return {i["key"]: (i["done"], i["selected"], i["trashed"]) for i in items}


def deleted(client: TestClient, job_id: str) -> set[str]:
    """The files deleted (other than to the trash, or purged from it)."""
    return {i["key"] for i in client.get(f"/api/jobs/{job_id}/items").json() if i["deleted"]}


def test_an_unfinished_downloads_files_go_too(client, settings, on_disk):
    """Nothing is kept from being deleted for a download: one paused, its folder; one waiting
    to be retried, the file it downloaded, which is in the trash for it then, not chosen."""
    root = settings.download_dir
    job = add_paused(client, files="a,b")  # (to be saved in dummy/: Dummy.destination)
    wait_listed(client, job["id"])
    (root / "dummy").mkdir()
    (root / "dummy" / "old.txt").write_text("old")
    assert client.delete("/api/files/dummy/old.txt").status_code == 200
    assert client.delete("/api/files/dummy").status_code == 200
    # Failed, and waiting to be retried: the file it has (site/g/c.jpg)
    job = add_paused(client, "https://a.b/h", files="c", fail="boom")
    wait_listed(client, job["id"])
    on_disk.mkdir(parents=True)
    (on_disk / "c.jpg").write_text("c")
    client.post(f"/api/jobs/{job['id']}/resume")
    for _ in range(200):
        if (retrying := client.get(f"/api/jobs/{job['id']}").json())["retry_at"]:
            break
        time.sleep(0.05)
    assert retrying["status"] == "queued" and retrying["error"]
    assert states(client, job["id"])["c"] == (True, True, False)
    assert client.delete("/api/files/site/g/c.jpg").status_code == 200
    assert states(client, job["id"]) == {"c": (False, False, True)}
    assert client.delete("/api/files/site").status_code == 200


def test_a_jobs_files_in_the_trash_and_chosen_again(client, settings, on_disk):
    job, idx = downloaded(client, on_disk, "a,b,c")
    jobs = f"/api/jobs/{job['id']}"
    entry = client.delete(f"{jobs}/items/{idx['a']}/file").json()
    assert entry["path"] == "site/g/a.jpg" and not (on_disk / "a.jpg").exists()
    assert states(client, job["id"]) == {
        "a": (False, False, True),
        "b": (True, True, False),
        "c": (True, True, False),
    }
    listing = client.get(jobs).json()["listing"]
    assert (listing["done"], listing["selected"]) == (2, 2)
    # Chosen again: put back, downloaded as it was (nothing re-opens)
    chose = client.put(f"{jobs}/items", json={"selected": [idx["a"]]}).json()
    assert chose["status"] == "completed" and (
        chose["listing"]["done"],
        chose["listing"]["selected"],
    ) == (3, 3)
    assert (on_disk / "a.jpg").read_text() == "a"
    assert states(client, job["id"])["a"] == (True, True, False)
    assert client.get("/api/trash").json()["count"] == 0  # (it held that file alone)

    # The folder, all of them; one chosen again, the others stay in the trash
    folder = client.delete("/api/files/site/g").json()
    assert all(s == (False, False, True) for s in states(client, job["id"]).values())
    client.put(f"{jobs}/items", json={"selected": [idx["b"]]})
    assert (on_disk / "b.jpg").read_text() == "b" and not (on_disk / "a.jpg").exists()
    assert states(client, job["id"]) == {
        "a": (False, False, True),
        "b": (True, True, False),
        "c": (False, False, True),
    }
    assert counted(client, 2)["count"] == 1  # (a and c: 1 byte each)
    # The folder put back: they're downloaded again
    client.post(f"/api/trash/{folder['id']}/restore")
    assert all(s == (True, True, False) for s in states(client, job["id"]).values())
    assert sorted(os.listdir(on_disk)) == ["a.jpg", "b.jpg", "c.jpg"]

    # Purged: deleted, and downloaded again once chosen
    entry = client.delete(f"{jobs}/items/{idx['c']}/file").json()
    client.delete(f"/api/trash/{entry['id']}")
    assert states(client, job["id"])["c"] == (False, False, False)
    assert deleted(client, job["id"]) == {"c"}
    assert client.put(f"{jobs}/items", json={"selected": [idx["c"]]}).json()["status"] == "paused"
    assert deleted(client, job["id"]) == set()  # (to be downloaded again)


def test_a_file_in_the_trash_asked_for_now_is_put_back(client, settings, on_disk):
    """A job's file in the trash asked for now (⚡) is put back, as when it's chosen again:
    nothing fetched, its job as it was."""
    job, idx = downloaded(client, on_disk, "a,b")
    jobs = f"/api/jobs/{job['id']}"
    entry = client.delete(f"{jobs}/items/{idx['a']}/file").json()
    res = client.post(f"{jobs}/items/{idx['a']}/now")
    assert (res.status_code, res.json()["status"]) == (200, "completed")
    assert states(client, job["id"])["a"] == (True, True, False)
    assert (on_disk / "a.jpg").read_text() == "a"
    assert entry["id"] not in [e["id"] for e in client.get("/api/trash").json()["entries"]]


def test_a_file_two_jobs_downloaded_goes_from_both(client, settings, on_disk):
    """Deleted from one job's files, it's the other's too that downloaded it (as from the
    downloads): in the trash for both, and back for both."""
    first, idx = downloaded(client, on_disk, "a,b")
    other = add_paused(client, "https://a.b/h", files="a")
    wait_listed(client, other["id"])
    client.post(f"/api/jobs/{other['id']}/resume")
    assert wait_job(client, other["id"])["status"] == "completed"
    entry = client.delete(f"/api/jobs/{first['id']}/items/{idx['a']}/file").json()
    assert (
        states(client, first["id"])["a"] == states(client, other["id"])["a"] == (False, False, True)
    )
    client.post(f"/api/trash/{entry['id']}/restore")
    assert (
        states(client, first["id"])["a"] == states(client, other["id"])["a"] == (True, True, False)
    )


def test_a_file_whose_job_is_removed_as_it_goes_goes(client, settings, on_disk, monkeypatch):
    """A file two jobs downloaded, one removed as it goes to the trash: it goes all the same,
    in the trash for the other."""
    first, _ = downloaded(client, on_disk, "a,b")
    other = add_paused(client, "https://a.b/h", files="a")
    wait_listed(client, other["id"])
    client.post(f"/api/jobs/{other['id']}/resume")
    assert wait_job(client, other["id"])["status"] == "completed"
    services = client.app.state.services
    taken = services.trash._taken

    async def removed_meanwhile(*args: Any) -> list:
        found = await taken(*args)
        await services.store.delete_job(first["id"])
        return found

    monkeypatch.setattr(services.trash, "_taken", removed_meanwhile)
    assert client.delete("/api/files/site/g/a.jpg").status_code == 200
    assert states(client, other["id"])["a"] == (False, False, True)


def test_an_unfinished_jobs_files_go_from_its_file_picker(client, settings, on_disk):
    job, idx = downloaded(client, on_disk, "a,b")
    jobs = f"/api/jobs/{job['id']}"
    client.post(f"{jobs}/pause")  # (re-opened: to download more of its files)
    assert client.delete(f"{jobs}/items/{idx['a']}/file").status_code == 200
    assert states(client, job["id"])["a"] == (False, False, True)
    assert client.delete(f"{jobs}/items/{idx['a']}/file").status_code == 404  # (gone)
    assert client.delete(f"{jobs}/items/99/file").status_code == 404


@pytest.fixture
def in_folders(settings, monkeypatch) -> Path:
    """Dummy's downloaded files on disk as its listing names them, in its folders:
    site/g/<name> ("A/a.bin"), made by the tests."""
    folder = settings.download_dir / "site" / "g"

    def where(self, ctx, items):
        found = {item.key: folder / item.name for item in items}
        return {key: str(path) for key, path in found.items() if path.is_file()}

    monkeypatch.setattr(Dummy, "paths", where)
    return folder


def folder_job(client: TestClient, folder: Path) -> tuple[dict, dict[str, int]]:
    """A job with folders, A (a and b downloaded, c chosen, its partial file there, and e not
    chosen) and B (d downloaded): paused, to download c."""
    job = add_paused(client, files="A/a,A/b,A/c,B/d,A/e")
    jobs = f"/api/jobs/{job['id']}"
    wait_listed(client, job["id"])
    idx = {i["key"]: i["idx"] for i in client.get(f"{jobs}/items").json()}
    client.put(f"{jobs}/items", json={"selected": [idx["A/a"], idx["A/b"], idx["B/d"]]})
    for name in ("A/a.bin", "A/b.bin", "B/d.bin"):
        (folder / name).parent.mkdir(parents=True, exist_ok=True)
        (folder / name).write_text(name)
    client.post(f"{jobs}/resume")
    assert wait_job(client, job["id"])["status"] == "completed"
    reopened = client.put(f"{jobs}/items", json={"selected": [idx["A/c"]]}).json()
    assert reopened["status"] == "paused"  # (c: chosen, to be downloaded)
    (folder / "A" / "c.bin.part").write_text("c, half")
    return job, idx


def test_a_jobs_folder_goes_to_the_trash_and_back(client, settings, in_folders):
    """A job's folder, from its file picker: as the downloads' Delete moves the folder (its
    partial files too), one entry; none of its files chosen; the job as it was (paused). Undo:
    put back, its files chosen as they were."""
    job, idx = folder_job(client, in_folders)
    jobs = f"/api/jobs/{job['id']}"
    answer = client.delete(f"{jobs}/folders/A").json()
    (entry,) = answer["entries"]
    assert (entry["path"], entry["folder"], answer["failed"]) == ("site/g/A", True, [])
    assert answer["unchosen"] == [idx["A/c"]]  # (chosen, not downloaded: to choose again)
    assert sorted(os.listdir(settings.download_dir / ".trash" / entry["id"] / "A")) == [
        "a.bin",
        "b.bin",
        "c.bin.part",
    ]
    assert not (in_folders / "A").exists() and (in_folders / "B" / "d.bin").is_file()
    assert states(client, job["id"]) == {
        "A/a": (False, False, True),
        "A/b": (False, False, True),
        "A/c": (False, False, False),
        "B/d": (True, True, False),
        "A/e": (False, False, False),
    }
    assert client.get(jobs).json()["status"] == "paused"  # (nothing else of it changed)
    # Undo: the folder put back, and what was chosen of it chosen again
    assert client.post("/api/trash/restore", json={"ids": [entry["id"]]}).json()["failed"] == []
    back = client.post(f"{jobs}/items/choose", json={"items": answer["unchosen"]}).json()
    assert back["status"] == "paused" and back["listing"]["selected"] == 4
    assert states(client, job["id"]) == {
        "A/a": (True, True, False),
        "A/b": (True, True, False),
        "A/c": (False, True, False),
        "B/d": (True, True, False),
        "A/e": (False, False, False),
    }
    assert sorted(os.listdir(in_folders / "A")) == ["a.bin", "b.bin", "c.bin.part"]


def in_folders_downloaded(client: TestClient, folder: Path, files: str) -> tuple[dict, dict]:
    """A completed job's files, in folders ("A/a,A/sub/b"), each there (as ``downloaded``)."""
    job = add_paused(client, files=files)
    wait_listed(client, job["id"])
    for key in files.split(","):
        (folder / f"{key}.bin").parent.mkdir(parents=True, exist_ok=True)
        (folder / f"{key}.bin").write_text(f"{key}.bin")
    client.post(f"/api/jobs/{job['id']}/resume")
    assert wait_job(client, job["id"])["status"] == "completed"
    items = client.get(f"/api/jobs/{job['id']}/items").json()
    return job, {item["key"]: item["idx"] for item in items}


def test_a_jobs_folder_in_the_trash_chosen_again_goes_from_it(client, settings, in_folders):
    """A job's folder in the trash, its files chosen again: each put back, its folders' sizes
    as they are then; all of them, nothing's left of it (not an empty folder)."""
    job, idx = in_folders_downloaded(client, in_folders, "A/a,A/sub/b,A/sub/c")
    jobs = f"/api/jobs/{job['id']}"
    entry = client.delete(f"{jobs}/folders/A").json()["entries"][0]
    files = f"/api/trash/{entry['id']}/files"

    def sub() -> tuple[int, int]:
        (found,) = [e for e in client.get(files).json()["entries"] if e["name"] == "sub"]
        return found["size"], found["files"]

    assert sub() == (22, 2)
    client.put(f"{jobs}/items", json={"selected": [idx["A/sub/b"]]})
    assert sub() == (11, 1)
    client.put(f"{jobs}/items", json={"selected": list(idx.values())})
    assert entry["id"] not in [e["id"] for e in client.get("/api/trash").json()["entries"]]
    assert not (settings.download_dir / ".trash" / entry["id"]).exists()
    assert sorted(p.name for p in (in_folders / "A").rglob("*.bin")) == ["a.bin", "b.bin", "c.bin"]


def test_a_jobs_files_in_parts_named_otherwise_come_back_or_go(client, settings, in_folders):
    """Parts of a job's folder in the trash named otherwise ("sub//b.bin", "sub/c.bin/"): its
    files in them put back (downloaded again), or purged (deleted), as named the usual way."""
    job, _ = in_folders_downloaded(client, in_folders, "A/a,A/sub/b,A/sub/c")
    entry = client.delete(f"/api/jobs/{job['id']}/folders/A").json()["entries"][0]
    parts = f"/api/trash/{entry['id']}/parts"
    assert client.post(f"{parts}/restore", json={"paths": ["sub//b.bin"]}).json()["failed"] == []
    assert client.post(f"{parts}/purge", json={"paths": ["sub/c.bin/"]}).json()["purged"] == 1
    assert [states(client, job["id"])[key] for key in ("A/sub/b", "A/sub/c")] == [
        (True, True, False),
        (False, False, False),
    ]
    assert deleted(client, job["id"]) == {"A/sub/c"}


def test_a_jobs_files_in_a_folder_in_the_trash_come_back_in_parts(client, settings, in_folders):
    """A job's folder in the trash, a file of it put back: downloaded again, and chosen; another
    purged: deleted; the rest still in the trash."""
    job, _ = folder_job(client, in_folders)
    entry = client.delete(f"/api/jobs/{job['id']}/folders/A").json()["entries"][0]
    parts = f"/api/trash/{entry['id']}/parts"
    back = client.post(f"{parts}/restore", json={"paths": ["a.bin"]}).json()
    assert back == {"restored": [{"path": "site/g/A/a.bin"}], "failed": []}
    assert client.post(f"{parts}/purge", json={"paths": ["b.bin"]}).json()["purged"] == 1
    assert {k: v for k, v in states(client, job["id"]).items() if k in ("A/a", "A/b")} == {
        "A/a": (True, True, False),
        "A/b": (False, False, False),
    }
    assert deleted(client, job["id"]) == {"A/b"}
    assert os.listdir(in_folders / "A") == ["a.bin"]
    assert os.listdir(settings.download_dir / ".trash" / entry["id"] / "A") == ["c.bin.part"]


def test_a_failed_files_folder_in_the_trash_leaves_its_job_completed(
    client, settings, in_folders, monkeypatch
):
    """A download failed for its files alone, the folder of the last of them put in the trash:
    none of them chosen anymore, it's completed, with the rest."""
    monkeypatch.setattr(runs, "RETRIES", (0, 0))  # (tried again by hand alone)
    job = add_paused(client, files="A/a,A/b,C/c", broken="A/b")
    jobs = f"/api/jobs/{job['id']}"
    wait_listed(client, job["id"])
    for name in ("A/a.bin", "C/c.bin"):
        (in_folders / name).parent.mkdir(parents=True, exist_ok=True)
        (in_folders / name).write_text(name)
    client.post(f"{jobs}/resume")
    assert wait_job(client, job["id"])["status"] == "failed"
    assert client.delete(f"{jobs}/folders/A").status_code == 200
    done = client.get(jobs).json()
    assert (done["status"], done["listing"]["failed"]) == ("completed", 0)


def test_a_finished_jobs_folder_stays_finished(client, settings, in_folders):
    """A cancelled job's folder to the trash and back: cancelled all along (choosing its files
    by hand would re-open it)."""
    job, idx = folder_job(client, in_folders)
    jobs = f"/api/jobs/{job['id']}"
    client.post(f"{jobs}/cancel")
    answer = client.delete(f"{jobs}/folders/A").json()
    assert answer["unchosen"] == [idx["A/c"]] and client.get(jobs).json()["status"] == "cancelled"
    client.post("/api/trash/restore", json={"ids": [e["id"] for e in answer["entries"]]})
    back = client.post(f"{jobs}/items/choose", json={"items": answer["unchosen"]}).json()
    assert back["status"] == "cancelled" and states(client, job["id"])["A/c"] == (
        False,
        True,
        False,
    )


def test_a_jobs_folder_its_tool_doesnt_keep(client, settings, monkeypatch):
    """Its downloaded files not in a folder of their own (their tool keeps none of the listing's
    folders): each goes, as from the file picker; the rest as for a folder."""
    flat = settings.download_dir / "site" / "g"

    def where(self, ctx, items):  # site/g/<its name>, without its folders
        found = {item.key: flat / item.name.rsplit("/", 1)[-1] for item in items}
        return {key: str(path) for key, path in found.items() if path.is_file()}

    monkeypatch.setattr(Dummy, "paths", where)
    job = add_paused(client, files="A/a,A/b,B/d")
    jobs = f"/api/jobs/{job['id']}"
    wait_listed(client, job["id"])
    flat.mkdir(parents=True)
    for name in ("a.bin", "b.bin", "d.bin"):
        (flat / name).write_text(name)
    client.post(f"{jobs}/resume")
    assert wait_job(client, job["id"])["status"] == "completed"
    answer = client.delete(f"{jobs}/folders/A").json()
    assert sorted(e["path"] for e in answer["entries"]) == ["site/g/a.bin", "site/g/b.bin"]
    assert (answer["unchosen"], answer["failed"]) == ([], [])
    assert sorted(os.listdir(flat)) == ["d.bin"]
    assert states(client, job["id"]) == {
        "A/a": (False, False, True),
        "A/b": (False, False, True),
        "B/d": (True, True, False),
    }


def test_a_jobs_folder_that_isnt_or_has_nothing_downloaded(client, settings, in_folders):
    job, _ = folder_job(client, in_folders)
    jobs = f"/api/jobs/{job['id']}"
    assert client.delete(f"{jobs}/folders/Z").status_code == 404
    assert client.delete(f"{jobs}/folders/A/a.bin").status_code == 404  # (a file: no folder)
    (in_folders / "B" / "d.bin").unlink()  # (deleted by hand: nothing of it downloaded)
    res = client.delete(f"{jobs}/folders/B")
    assert res.status_code == 404 and states(client, job["id"])["A/c"] == (False, True, False)
    assert client.delete("/api/jobs/nope/folders/A").status_code == 404
    assert client.post(f"{jobs}/items/choose", json={"items": []}).status_code == 422


def test_the_trash_empties_itself_after_30_days(client, settings, on_disk):
    root = settings.download_dir
    svc = client.app.state.services
    job, _ = downloaded(client, on_disk, "a,b")
    old = client.delete("/api/files/site/g/a.jpg").json()
    new = client.delete("/api/files/site/g/b.jpg").json()
    long_ago = (trash.datetime.now(trash.UTC) - timedelta(days=31)).isoformat(timespec="seconds")
    client.portal.call(
        svc.store.db.execute, "UPDATE trash SET deleted_at = ? WHERE id = ?", (long_ago, old["id"])
    )
    (root / ".trash" / "stray-old").mkdir()
    os.utime(root / ".trash" / "stray-old", (0, 0))
    (root / ".trash" / "stray-new").mkdir()
    client.portal.call(svc.trash.purge)
    assert sorted(os.listdir(root / ".trash")) == sorted([new["id"], "stray-new"])
    assert [e["id"] for e in client.get("/api/trash").json()["entries"]] == [new["id"]]
    assert states(client, job["id"]) == {"a": (False, False, False), "b": (False, False, True)}
    assert deleted(client, job["id"]) == {"a"}
    # Not while the trash isn't there (its drive not mounted, say): nothing's forgotten
    os.rename(root / ".trash", root.parent / "away")
    client.portal.call(svc.trash.purge)
    assert client.get("/api/trash").json()["count"] == 1
    os.rename(root.parent / "away", root / ".trash")
    # What was taken out of it by hand: forgotten
    os.rename(root / ".trash" / new["id"], root.parent / "taken")
    client.portal.call(svc.trash.purge)
    assert client.get("/api/trash").json()["count"] == 0
    assert states(client, job["id"])["b"] == (False, False, False)
    assert deleted(client, job["id"]) == {"a", "b"}
