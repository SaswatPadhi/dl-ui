"""The Downloads window's folder looked through, and downloaded files played."""

from __future__ import annotations

import io
import os
import time

import httpx2
from PIL import Image

from dlui.disk import browse
from tests.api.common import add_paused
from tests.conftest import wait_job, wait_listed
from tests.support.dummy import Dummy


def test_downloaded_files_play_as_they_are(client, settings, monkeypatch):
    """A downloaded file plays (or shows) as it is: a picture, a video or music, text, with its
    type, in parts as they're asked for (seeking), and opened by itself, a page of no site's (a
    script in it can't run as dl-ui). Files browsers don't show aren't (415), nor one not
    downloaded or no longer on disk, nor one its tool says is outside the download folder
    (404)."""
    data = bytes(range(256)) * 4
    folder = settings.download_dir / "site"
    folder.mkdir(parents=True)
    names = {"pic": "pic.png", "clip": "clip.mp4", "song": "song.m4a", "notes": "notes.txt"}
    names["blob"] = "blob.bin"
    paths = {key: folder / name for key, name in names.items()}
    paths["away"] = settings.config_dir / "away.png"  # (outside the download folder)
    for path in paths.values():
        path.write_bytes(data)

    def where(self, ctx, items):
        return {item.key: str(paths[item.key]) for item in items if item.key in paths}

    monkeypatch.setattr(Dummy, "paths", where)
    job = add_paused(client, files="pic,clip,song,notes,blob,away,later")
    wait_listed(client, job["id"])
    idx = {i["key"]: i["idx"] for i in client.get(f"/api/jobs/{job['id']}/items").json()}
    chosen = [n for key, n in idx.items() if key != "later"]
    client.put(f"/api/jobs/{job['id']}/items", json={"selected": chosen})
    client.post(f"/api/jobs/{job['id']}/resume")
    assert wait_job(client, job["id"])["status"] == "completed"

    def file(key: str) -> str:
        return f"/api/jobs/{job['id']}/items/{idx[key]}/file"

    res = client.get(file("pic"))
    assert (res.status_code, res.content, res.headers["content-type"]) == (200, data, "image/png")
    assert res.headers["content-disposition"] == 'inline; filename="pic.png"'
    assert res.headers["content-security-policy"].startswith("sandbox;")
    assert res.headers["x-content-type-options"] == "nosniff"
    part = client.get(file("clip"), headers={"Range": "bytes=100-199"})
    assert (part.status_code, part.content) == (206, data[100:200])
    assert (part.headers["content-range"], part.headers["content-type"]) == (
        "bytes 100-199/1024",
        "video/mp4",
    )
    head = client.head(file("song"))
    assert (head.status_code, head.content, head.headers["content-type"]) == (200, b"", "audio/mp4")
    assert head.headers["content-length"] == "1024"
    notes = client.get(file("notes"))  # text by its name (its bytes aren't UTF-8)
    assert notes.headers["content-type"] == "text/plain; charset=windows-1252"
    assert client.get(file("blob")).status_code == 415  # nothing browsers show
    assert client.get(file("away")).status_code == 404  # where dl-ui doesn't serve from
    assert client.get(file("later")).status_code == 404  # not downloaded
    paths["pic"].unlink()
    assert client.get(file("pic")).status_code == 404  # no longer on disk


def test_the_file_being_downloaded_plays_as_far_as_it_has_it(client, settings, monkeypatch):
    """The file a running job is on plays from its file picker: its tool's partial file, as far
    as it has it, as what it's to be (its name says), never kept; no other file not downloaded.
    A player asks for it a part at a time, and gives up if it's another size from one to the next:
    asked for by its size, it's as it was with so many bytes, however many have come since.
    In the download folder too, a partial file is what the name before ``.part`` says."""
    part = settings.download_dir / "dummy" / "a.bin.part"
    monkeypatch.setattr(Dummy, "partial", lambda self, ctx, item, state: str(part))
    job = add_paused(client, files="a,b", delay="30")  # (on the first till it's cancelled)
    wait_listed(client, job["id"])
    client.post(f"/api/jobs/{job['id']}/resume")
    for _ in range(200):
        on = client.get(f"/api/jobs/{job['id']}").json()
        if on["status"] == "running" and on["stats"].get("downloading") == ["a"]:
            break
        time.sleep(0.05)

    def file(idx: int, **kwargs) -> httpx2.Response:
        return client.get(f"/api/jobs/{job['id']}/items/{idx}/file", **kwargs)

    assert file(0).status_code == 404  # (nothing of it yet)
    part.parent.mkdir(parents=True)
    part.write_text("half of a")
    res = file(0)
    assert (res.status_code, res.text) == (200, "half of a")
    assert res.headers["cache-control"] == "no-store"  # (it grows)
    assert res.headers["content-type"] == "text/plain; charset=utf-8"  # (by its start: a.bin's)
    assert file(0, params={"size": 10}).status_code == 409  # (never that big)
    tags = set()
    for more in ("", " and", " the rest"):
        part.write_text(part.read_text() + more)
        a_part = file(0, params={"size": 9}, headers={"Range": "bytes=5-"})
        assert (a_part.status_code, a_part.text) == (206, "of a")
        assert a_part.headers["content-range"] == "bytes 5-8/9"
        half = file(0, params={"size": 9})
        assert (half.status_code, half.text) == (200, "half of a")
        assert half.headers["content-length"] == "9" and "content-range" not in half.headers
        tags |= {a_part.headers["etag"], half.headers["etag"]}
    assert len(tags) == 1  # (the same file, to a player)
    assert file(1).status_code == 404  # not the one it's on
    client.post(f"/api/jobs/{job['id']}/cancel")
    assert browse.kind("A video [a].f137.mp4.part") == "video" and browse.kind("x.part") is None
    assert browse.media_type("1.jpg.part", -1) == "image/jpeg"
    assert browse.media_type("1.jpg.0123456789.part", -1) == "image/jpeg"  # (open-dir's, say)


def test_the_download_folder_looked_through(client, settings):
    """The download folder is listed a folder at a time: its folders, then its files, by name,
    each file with its size, when it changed and what it is; and each file is shown as browsers
    show it (as a job's files are). Nothing hidden is listed but when asked for (a hidden file's
    shown all the same), nor dl-ui's own folder ever, nor reached, nor anything out of the
    download folder, by ".." or by a link."""
    root = settings.download_dir
    site, gallery = root / "site", root / "site" / "gallery"
    gallery.mkdir(parents=True)
    picture = io.BytesIO()
    Image.new("RGB", (4, 4), "red").save(picture, "PNG")
    (gallery / "b.png").write_bytes(picture.getvalue())
    (gallery / "A.mp4").write_bytes(bytes(range(256)) * 4)
    (site / "notes").write_text("h\u00e9llo\n", encoding="utf-8")  # text by what's in it
    (site / "old.srt").write_bytes("caf\u00e9\n".encode("cp1252"))
    (site / "blob").write_bytes(bytes(range(256)))
    (site / "page.html").write_text("<script>alert(1)</script><p>Hi")
    (site / "pic.svg").write_text('<svg xmlns="http://www.w3.org/2000/svg"/>')
    (site / "doc.pdf").write_bytes(b"%PDF-1.7\n%%EOF\n")
    (site / ".hidden.txt").write_text("hidden")
    (root / ".dl-ui").mkdir(exist_ok=True)
    (root / ".dl-ui" / "own.txt").write_text("dl-ui's own")
    outside = settings.config_dir / "outside.txt"
    outside.write_text("outside")
    (site / "out.txt").symlink_to(outside)  # a link out of the download folder
    (site / "own").symlink_to(root / ".dl-ui")  # into a hidden folder
    (site / "same.txt").symlink_to(site / "notes")  # within it: as any file
    os.mkfifo(site / "pipe")

    top = client.get("/api/files").json()
    assert top == {
        "path": "", "entries": [top["entries"][0]], "counts": {"all": 1, "hidden": 0, "partial": 0}
    }  # fmt: skip
    assert (top["entries"][0]["name"], top["entries"][0]["folder"]) == ("site", True)
    listing = client.get("/api/files", params={"path": "site"}).json()
    assert listing["path"] == "site"
    entries = {entry["name"]: entry for entry in listing["entries"]}
    assert list(entries) == [
        "gallery", "blob", "doc.pdf", "notes", "old.srt", "page.html", "pic.svg", "same.txt"
    ]  # fmt: skip
    assert {name: entry.get("kind") for name, entry in entries.items()} == {
        "gallery": None, "blob": None, "doc.pdf": "pdf", "notes": None, "old.srt": "text",
        "page.html": "page", "pic.svg": "image", "same.txt": "text",
    }  # fmt: skip
    assert entries["notes"]["size"] == 7 and {"size", "files"} <= entries["gallery"].keys()
    assert entries["notes"]["modified"].endswith("+00:00")
    inner = client.get("/api/files", params={"path": "site//gallery/"}).json()
    assert inner["path"] == "site/gallery"
    kinds = [(entry["name"], entry["kind"]) for entry in inner["entries"]]
    assert kinds == [("A.mp4", "video"), ("b.png", "image")]
    for path in (".dl-ui", "site/own", "site/notes", "nope", "site/..", "..", "/etc"):
        assert client.get("/api/files", params={"path": path}).status_code == 404, path
    base = root.resolve()
    assert browse.resolve(base, "site/notes") == base / "site" / "notes"
    for rel in ("site/../site/notes", "../config/outside.txt", "/etc/hostname", "site/\0"):
        assert browse.resolve(base, rel) is None, rel

    def shown(path: str, **kwargs) -> httpx2.Response:
        return client.get(f"/api/files/{path}", **kwargs)

    res = shown("site/gallery/b.png")
    assert (res.status_code, res.content) == (200, picture.getvalue())
    assert res.headers["content-type"] == "image/png"
    assert res.headers["cache-control"] == "private, no-cache"  # (as it is now)
    assert res.headers["content-security-policy"].startswith("sandbox;")
    assert res.headers["x-content-type-options"] == "nosniff"
    part = shown("site/gallery/A.mp4", headers={"Range": "bytes=10-19"})
    assert (part.status_code, part.content) == (206, bytes(range(10, 20)))
    # One that was partial as the page listed it, and is whole by now (it may be playing)
    part = shown("site/gallery/A.mp4.part", headers={"Range": "bytes=10-19"})
    assert (part.status_code, part.content) == (206, bytes(range(10, 20)))
    (root / "site" / "empty.txt").write_bytes(b"")  # a part of it asked for: all of it (none)
    part = shown("site/empty.txt", headers={"Range": "bytes=0-1048575"})
    assert (part.status_code, part.content) == (200, b"")
    head = client.head("/api/files/site/gallery/A.mp4")
    assert (head.headers["content-type"], head.headers["content-length"]) == ("video/mp4", "1024")
    assert shown("site/notes").headers["content-type"] == "text/plain; charset=utf-8"
    assert shown("site/same.txt").text == "h\u00e9llo\n"
    assert shown("site/old.srt").headers["content-type"] == "text/plain; charset=windows-1252"
    # A page, as its text: never a page (Chrome would fetch what its links name to prerender,
    # whatever its policy says); nor is an SVG, but where it's a picture alone (an <img>'s)
    page = shown("site/page.html", headers={"Sec-Fetch-Dest": "document"})
    assert page.headers["content-type"] == "text/plain; charset=utf-8"
    assert page.headers["content-security-policy"].startswith("sandbox;")  # (no scripts)
    assert page.headers["x-page"] == "1" and "x-page" not in shown("site/notes").headers
    for dest, svg in (("image", "image/svg+xml"), ("empty", "image/svg+xml"), ("iframe", None)):
        res = shown("site/pic.svg", headers={"Sec-Fetch-Dest": dest})
        assert res.headers["content-type"] == (svg or "text/plain; charset=utf-8"), dest
        assert res.headers["vary"] == "Sec-Fetch-Dest"
    for opened in ({"Sec-Fetch-Dest": "document"}, {}):  # (in a tab; a browser that doesn't say)
        assert shown("site/pic.svg", headers=opened).headers["content-type"].startswith("text/")
    head = client.head("/api/files/site/pic.svg", headers={"Sec-Fetch-Dest": "empty"})
    assert head.headers["content-type"] == "image/svg+xml"  # (the viewer, asking: an <img>)
    pdf = shown("site/doc.pdf")  # (Safari shows no PDF that's sandboxed)
    assert pdf.headers["content-type"] == "application/pdf"
    assert pdf.headers["content-security-policy"] == browse.INERT
    assert shown("site/blob").status_code == 415
    assert shown("site/.hidden.txt").text == "hidden"
    for path in (
        ".dl-ui/own.txt", "site/own/own.txt", "site/out.txt", "site/pipe", "site/gallery",
        "site/%2e%2e/site/notes", "site/nope.txt", "%2fetc/hostname",
    ):  # fmt: skip
        assert shown(path).status_code == 404, path
