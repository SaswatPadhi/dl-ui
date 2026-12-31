"""What's kept of the download folder's files (their pictures, a video's clips, what's known of
each: ``.dl-ui/files``) goes with them: as a walk of the folder finds them gone or changed, as
they're purged from the trash, and, what nothing explains, once it's a day old."""

from __future__ import annotations

import os
import shutil
import time

from fastapi.testclient import TestClient

from dlui import safefs
from dlui.app import create_app
from dlui.disk import browse, peeks
from dlui.media import previews
from dlui.queue.dupes import folder as dupes_folder
from tests.conftest import wait_until
from tests.support.archives import pack
from tests.support.servers import picture, scene, video


def _kept(settings) -> set[str]:
    """The names of what's kept."""
    return safefs.names(settings.previews_dir / peeks.FILES, settings.download_dir)


def _of(settings, *names: str) -> set[str]:
    """What's kept under these names: of a file (``peeks.key_of``'s), or as a video's clips."""
    return {
        kept
        for kept in _kept(settings)
        if (stem := kept.partition(".")[0]) in names or stem.rpartition("-")[0] in names
    }


def _key(settings, path: str) -> str:
    """What's kept of a file of the download folder is named, as it is now."""
    info = (settings.download_dir / path).stat()
    return peeks.key_of(path, info.st_size, browse.stamp(info))


def test_whats_kept_of_a_file_goes_as_the_folders_walked(settings, registry, monkeypatch):
    """What's kept of a file that something else deleted, or changed (as it was), goes as the
    download folder's walked next, with what it was said not to be a copy of; a file in the
    trash keeps its own till it's purged."""
    monkeypatch.setattr(dupes_folder, "FIRST_WALK", 0)
    monkeypatch.setattr(previews, "chosen", previews.Choice(clip_places=(0.25, 0.75)))
    (folder := settings.download_dir / "x").mkdir(parents=True)
    for n, name in enumerate(("stays.png", "gone.png", "changed.png", "trashed.png"), 1):
        scene(n).save(folder / name)
    (folder / "clip.mp4").write_bytes(video(20))
    keys = {name: _key(settings, f"x/{name}") for name in os.listdir(folder)}
    clips = previews.clips_id(keys["clip.mp4"])
    with TestClient(create_app(settings, registry)) as client:
        services = client.app.state.services

        def made() -> bool:
            kept = _kept(settings)
            return {f"{key}.webp" for key in keys.values()} | {f"{clips}-1.mp4"} <= kept

        wait_until(made, timeout=60)
        pair = {"file": {"path": "x/stays.png"}, "copies": [{"path": "x/gone.png"}]}
        assert client.post("/api/dupes/ignore", json=pair).json() == {"ignored": 1}
        trashed = client.delete("/api/files/x/trashed.png").json()
        (folder / "gone.png").unlink()
        (folder / "clip.mp4").unlink()
        scene(9).save(folder / "changed.png")
        os.utime(folder / "changed.png", (time.time() + 5,) * 2)
        client.portal.call(services.manager.copies.folder.walk_soon)
        went = (keys["gone.png"], keys["clip.mp4"], clips, keys["changed.png"])
        wait_until(lambda: not _of(settings, *went))
        assert _of(settings, keys["stays.png"]) and _of(settings, keys["trashed.png"])
        assert client.portal.call(services.store.ignored) == set()
        assert services.manager.copies.ignored == set()
        assert client.delete(f"/api/trash/{trashed['id']}").status_code == 204
        assert not _of(settings, keys["trashed.png"])
        assert _of(settings, keys["stays.png"])


def test_whats_kept_of_a_file_just_downloaded_goes_with_it_too(settings, registry, monkeypatch):
    """A file downloaded since the folder was last walked (its picture made as it came): what's
    kept of it goes as it's walked next, if it's gone by then."""
    monkeypatch.setattr(dupes_folder, "FIRST_WALK", 0)
    (folder := settings.download_dir / "x").mkdir(parents=True)
    scene(1).save(folder / "there.png")
    with TestClient(create_app(settings, registry)) as client:
        walked = client.app.state.services.manager.copies.folder
        wait_until(lambda: walked.seen is not None)
        scene(2).save(folder / "new.png")
        key = _key(settings, "x/new.png")
        client.portal.call(walked.came, [str(folder / "new.png")])  # (as its run says)
        wait_until(lambda: f"{key}.webp" in _kept(settings))
        (folder / "new.png").unlink()
        client.portal.call(walked.walk_soon)
        wait_until(lambda: not _of(settings, key))


def test_whats_kept_of_files_purged_goes_with_them(client, settings):
    """What's kept of the files purged from the trash goes with them: an entry's, a part of
    one's, and all of the trash's; that of those left stays."""
    root = settings.download_dir
    (root / "site" / "g").mkdir(parents=True)
    paths = ("site/a.png", "site/g/b.png", "site/g/c.png", "site/d.png")
    for n, path in enumerate(paths, 1):
        scene(n).save(root / path)
        assert client.get(f"/api/thumbs/{path}").status_code == 200
    keys = {path: _key(settings, path) for path in paths}
    a, g, _ = (
        client.delete(f"/api/files/{path}").json()
        for path in ("site/a.png", "site/g", "site/d.png")
    )
    assert all(_of(settings, key) for key in keys.values())  # (in the trash: kept)
    purged = client.post(f"/api/trash/{g['id']}/parts/purge", json={"paths": ["b.png"]})
    assert purged.json()["purged"] == 1
    assert not _of(settings, keys["site/g/b.png"]) and _of(settings, keys["site/g/c.png"])
    assert client.delete(f"/api/trash/{a['id']}").status_code == 204
    assert not _of(settings, keys["site/a.png"]) and _of(settings, keys["site/d.png"])
    assert client.delete("/api/trash").status_code == 204
    assert not _of(settings, *keys.values())


def test_whats_purged_is_made_again_only_as_its_looked_at(settings, registry, monkeypatch):
    """Files' thumbnails and clips, purged in Settings: not made ahead of time again, as those of
    a file that's new are, but as a window shows them. Their fingerprints stay."""
    monkeypatch.setattr(dupes_folder, "FIRST_WALK", 0)
    monkeypatch.setattr(previews, "chosen", previews.Choice(clip_places=(0.25, 0.75)))
    (folder := settings.download_dir / "x").mkdir(parents=True)
    scene(1).save(folder / "a.png")
    (folder / "clip.mp4").write_bytes(video(20))
    with TestClient(create_app(settings, registry)) as client:
        its = client.app.state.services.manager.copies.folder

        def ends(*exts: str) -> list[str]:
            return [name for name in _kept(settings) if name.rpartition(".")[2] in exts]

        def cut() -> list[int]:
            entries = client.get("/api/files?path=x").json()["entries"]
            return next(entry["clips"] for entry in entries if entry["name"] == "clip.mp4")

        async def lacking() -> set[str]:
            await its.read(dict(its.files))
            return {*its.unmade} | its.making

        wait_until(lambda: len(ends("webp", "mp4")) == 4 and len(ends("phash")) == 4, timeout=60)
        assert cut() == [0, 1]
        for kind in ("thumbnails", "clips"):
            assert client.delete(f"/api/storage/{kind}").status_code == 204
        assert not ends("webp", "mp4") and len(ends("phash")) == 4 and cut() == []
        assert client.portal.call(lacking) == set()
        for path in ("thumbs/x/a.png", "thumbs/x/clip.mp4", "clips/1/x/clip.mp4"):
            assert client.get(f"/api/{path}").status_code == 200
        assert len(ends("webp")) == 2 and cut() == [1]


def test_whats_kept_of_an_archives_files_goes_with_it(settings, registry, monkeypatch):
    """What's kept of the files in an archive (their pictures) goes with it, as the folder's walked
    next: deleted, or another archive in its place; that of another archive's files stays."""
    monkeypatch.setattr(dupes_folder, "FIRST_WALK", 0)
    (folder := settings.download_dir / "x").mkdir(parents=True)
    files = {"a.png": picture("red"), "b.png": picture("blue")}
    for name in ("one.zip", "two.zip"):
        pack(folder / name, files)
    with TestClient(create_app(settings, registry)) as client:
        walked = client.app.state.services.manager.copies.folder
        wait_until(lambda: walked.seen is not None and "x/two.zip" in walked.seen)

        def pictured(name: str) -> set[str]:
            for inner in files:
                assert client.get(f"/api/thumbs/x/{name}/{inner}").status_code == 200
            listed = client.get(f"/api/files?path=x/{name}").json()["entries"]
            return {entry["thumb"] for entry in listed}

        one, two = pictured("one.zip"), pictured("two.zip")
        listed = f"{_key(settings, 'x/one.zip')}.{peeks.INSIDE}"
        assert {f"{key}.webp" for key in one | two} | {listed} <= _kept(settings)
        (folder / "one.zip").unlink()
        client.portal.call(walked.walk_soon)
        wait_until(lambda: not _of(settings, *one) and listed not in _kept(settings))
        assert {f"{key}.webp" for key in two} <= _kept(settings)
        pack(settings.download_dir / "other.zip", {"c.png": picture("green")})
        os.replace(settings.download_dir / "other.zip", folder / "two.zip")  # (where it was)
        client.portal.call(walked.walk_soon)
        wait_until(lambda: not _of(settings, *two))


def test_whats_kept_that_nothing_explains_goes_once_a_day_old(settings, registry, monkeypatch):
    """What's kept that nothing explains as dl-ui starts (of files that went as it was stopped,
    left half made) goes once it's a day old; that of a file there (hidden, or through a link
    too), in the trash, or in an archive there stays, as does what's newer."""
    monkeypatch.setattr(dupes_folder, "FIRST_WALK", 0)
    (folder := settings.download_dir / "x").mkdir(parents=True)
    for n, name in enumerate(("shown.png", ".hidden.png", "trashed.png", "gone.png"), 1):
        scene(n).save(folder / name)
    os.symlink("shown.png", folder / "link.png")
    for name in ("in.zip", "gone.zip"):
        pack(folder / name, {"in.png": picture("red")})
    paths = ["x/shown.png", "x/.hidden.png", "x/link.png", "x/trashed.png", "x/gone.png"]
    paths += ["x/in.zip/in.png", "x/gone.zip/in.png"]
    with TestClient(create_app(settings, registry)) as client:
        walked = client.app.state.services.manager.copies.folder
        for path in paths:
            assert client.get(f"/api/thumbs/{path}").status_code == 200
        listed = {
            f"{name}/{entry['name']}": entry["thumb"]
            for name in ("x", "x/in.zip", "x/gone.zip")
            for entry in client.get(f"/api/files?path={name}").json()["entries"]
            if entry.get("thumb")
        } | {"x/.hidden.png": _key(settings, "x/.hidden.png")}
        assert sorted(listed) == sorted(paths)
        client.delete("/api/files/x/trashed.png")
        wait_until(lambda: walked.walked and not walked._makes)
    kept_dir = settings.previews_dir / peeks.FILES
    gone = {listed["x/gone.png"], listed["x/gone.zip/in.png"], _key(settings, "x/gone.zip")}
    stays = set(listed.values()) - gone
    (folder / "gone.png").unlink()
    (folder / "gone.zip").unlink()
    (kept_dir / f"{'0' * 24}.webp").touch()  # (of nothing)
    (kept_dir / f"{listed['x/shown.png']}-0123abcd.part").touch()  # (half made)
    day_ago = time.time() - dupes_folder.PRUNE_EVERY - 60
    for path in kept_dir.iterdir():
        os.utime(path, (day_ago, day_ago))
    (kept_dir / f"{'1' * 24}.webp").touch()  # (newer)
    with TestClient(create_app(settings, registry)) as client:
        wait_until(lambda: f"{'0' * 24}.webp" not in _kept(settings))
        kept = _kept(settings)
        assert not _of(settings, *gone) and not [n for n in kept if n.endswith(".part")]
        assert {f"{key}.webp" for key in stays} | {f"{'1' * 24}.webp"} <= kept
        assert f"{_key(settings, 'x/in.zip')}.{peeks.INSIDE}" in kept


def test_whats_kept_of_files_in_a_folder_that_couldnt_be_read_stays(
    settings, registry, monkeypatch
):
    """A folder the walk couldn't read (a share gone for a moment, say): what's kept of the files
    in it stays, as they were, till it's read again."""
    monkeypatch.setattr(dupes_folder, "FIRST_WALK", 0)
    (folder := settings.download_dir / "x").mkdir(parents=True)
    scene(1).save(folder / "a.png")
    key = _key(settings, "x/a.png")
    dropped, drop = [], dupes_folder.Folder._drop

    async def dropping(self, stale):
        await drop(self, stale)
        dropped.append(dict(stale))

    monkeypatch.setattr(dupes_folder.Folder, "_drop", dropping)
    with TestClient(create_app(settings, registry)) as client:
        walked = client.app.state.services.manager.copies.folder
        wait_until(lambda: f"{key}.webp" in _kept(settings) and dropped)
        totals = browse.totals

        def unreadable(base, keep=None):
            found = totals(base, keep)
            found.files.pop("x/a.png", None)
            found.unread.add("x")
            return found

        monkeypatch.setattr(browse, "totals", unreadable)
        dropped.clear()
        client.portal.call(walked.walk_soon)
        wait_until(lambda: dropped)
        assert dropped == [{}] and f"{key}.webp" in _kept(settings)
        monkeypatch.setattr(browse, "totals", totals)
        shutil.rmtree(folder)
        client.portal.call(walked.walk_soon)
        wait_until(lambda: f"{key}.webp" not in _kept(settings))
