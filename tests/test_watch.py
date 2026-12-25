"""The downloads, watched (``dlui.disk.watch``): a job's file deleted on disk, by anything, is
deleted for the job at once (not downloaded, nor chosen); put back as it was, it's downloaded
again; a folder of them moved away takes them along; nothing while the downloads are away; and
what inotify can't see is swept for. A file a running download is writing, deleted under its
tool, or from its file picker, is no longer chosen, its tool running again without it; the
download folder's Delete leaves it (and takes what's downloaded beside it), its download going
on."""

from __future__ import annotations

import os
import sys
import time
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from dlui.app import create_app
from dlui.disk import watch
from tests.conftest import wait_job, wait_listed
from tests.support.dummy import Dummy, _names
from tests.test_trash import add_paused, deleted, downloaded, held, on_disk, states

__all__ = ["on_disk"]  # (a fixture, for the tests here)


def until(check: Callable[[], Any], timeout: float = 5.0) -> Any:
    deadline = time.monotonic() + timeout
    while not (found := check()):
        if time.monotonic() > deadline:
            raise AssertionError(f"never so: {check}")
        time.sleep(0.05)
    return found


def watched(client: TestClient, path: str) -> None:
    """Once the watcher knows of a file (as the downloads name it), and then watches its folder."""
    watcher = client.app.state.services.watcher
    until(lambda: path in watcher._at and os.path.dirname(path) in watcher._wd_of)


def test_a_file_deleted_on_disk_is_deleted_for_its_job(client, settings, on_disk):
    job, _ = downloaded(client, on_disk, "a,b")
    watched(client, "site/g/a.jpg")
    os.remove(on_disk / "a.jpg")
    until(lambda: deleted(client, job["id"]) == {"a"})
    assert states(client, job["id"]) == {"a": (False, False, False), "b": (True, True, False)}
    listing = client.get(f"/api/jobs/{job['id']}").json()["listing"]
    assert (listing["done"], listing["selected"]) == (1, 1)
    # Put back as it was: downloaded again; another file there, not
    (on_disk / "a.jpg").write_text("a")
    until(lambda: deleted(client, job["id"]) == set())
    assert states(client, job["id"])["a"] == (True, True, False)
    os.remove(on_disk / "a.jpg")
    until(lambda: deleted(client, job["id"]) == {"a"})
    (on_disk / "a.jpg").write_text("not a")
    time.sleep(1)
    assert deleted(client, job["id"]) == {"a"}


def test_a_folder_moved_away_takes_its_files_along(client, settings, on_disk):
    root = settings.download_dir
    job, _ = downloaded(client, on_disk, "a,b")
    watched(client, "site/g/b.jpg")
    os.rename(root / "site", root / "moved")  # (the folder theirs is in)
    until(lambda: deleted(client, job["id"]) == {"a", "b"})
    os.rename(root / "moved", root / "site")
    until(lambda: deleted(client, job["id"]) == set())
    # Watched where they are again (not where the folder was moved to)
    os.remove(on_disk / "b.jpg")
    until(lambda: deleted(client, job["id"]) == {"b"})


@pytest.mark.parametrize("gone", ["to the trash", "by hand"])
def test_a_file_gone_stays_so_as_its_job_runs_again(client, settings, on_disk, gone):
    """A job's file deleted (to the trash, or by hand) stays so as the job runs again for
    another one: its tool's record of it, from before, doesn't make it downloaded again."""
    job = add_paused(client, files="a,b,c")
    wait_listed(client, job["id"])
    jobs = f"/api/jobs/{job['id']}"
    idx = {i["key"]: i["idx"] for i in client.get(f"{jobs}/items").json()}
    client.put(f"{jobs}/items", json={"selected": [idx["a"], idx["b"]]})
    on_disk.mkdir(parents=True, exist_ok=True)
    for key in "abc":
        (on_disk / f"{key}.jpg").write_text(key)
    client.post(f"{jobs}/resume")
    assert wait_job(client, job["id"])["status"] == "completed"
    if gone == "to the trash":
        client.delete(f"{jobs}/items/{idx['a']}/file")
    else:
        watched(client, "site/g/a.jpg")
        os.remove(on_disk / "a.jpg")
        until(lambda: deleted(client, job["id"]) == {"a"})
    was = states(client, job["id"])["a"]
    client.post(f"{jobs}/items/{idx['c']}/now")
    assert wait_job(client, job["id"])["status"] == "completed"
    assert [states(client, job["id"])[key] for key in "ac"] == [was, (True, True, False)]
    assert not was[0]


def test_nothing_is_deleted_while_the_downloads_are_away(client, settings, on_disk):
    """The downloads missing or empty (a share that isn't mounted): every file would seem
    deleted, and none is."""
    root = settings.download_dir
    job, _ = downloaded(client, on_disk, "a,b")
    watched(client, "site/g/a.jpg")
    os.rename(root, root.parent / "away")
    root.mkdir()
    time.sleep(1)  # (checked by now)
    assert deleted(client, job["id"]) == set()
    root.rmdir()
    os.rename(root.parent / "away", root)
    assert deleted(client, job["id"]) == set()


@pytest.fixture
def swept(monkeypatch, settings, registry) -> Iterator[TestClient]:
    """dl-ui with its downloads on a network share: what another machine changes there goes
    unseen (no watches), so the files are looked at every SWEEP s (0.2 here)."""
    monkeypatch.setattr(watch, "_remote", lambda root: "nfs")
    monkeypatch.setattr(watch, "SWEEP", 0.2)
    monkeypatch.setattr(watch.Watcher, "_watch", lambda self, folders: None)
    with TestClient(create_app(settings, registry)) as c:
        yield c


def test_whats_unseen_is_swept_for(swept, on_disk):
    job, _ = downloaded(swept, on_disk, "a,b")
    assert swept.app.state.services.watcher.blind
    os.remove(on_disk / "a.jpg")
    until(lambda: deleted(swept, job["id"]) == {"a"})


# A tool that writes its files where Dummy saves them (dummy/<name>.bin), each as a partial file
# first (<name>.bin.part; or, with no suffix, under its own name, as curl does), held open as
# it's written: "a" for 15 s, unless it's stopped; the others at once. It may take a moment to stop
# ("lingers"), writing on by the file's name meanwhile.
_WRITER = """
import os, signal, sys, time
done, folder, suffix, lingers, *files = sys.argv[1:]
def stopped(*_):
    time.sleep(0.5)
    with open(part, "ab") as out:
        out.write(b"x")
    sys.exit(1)
if lingers:
    signal.signal(signal.SIGTERM, stopped)
os.makedirs(folder, exist_ok=True)
for name in files:
    print(f"FILE {name}", flush=True)
    part = os.path.join(folder, name + ".bin" + suffix)
    with open(part, "ab") as out:
        for n in range(150 if name == "a" else 1):
            out.write(b"x" * 100)
            out.flush()
            print(f"BYTES {100 * (n + 1)}", flush=True)
            time.sleep(0.1)
    if suffix:
        os.rename(part, os.path.join(folder, name + ".bin"))
    with open(done, "a") as record:
        record.write(name + "\\n")
print("DONE", flush=True)
"""


def writes(monkeypatch, suffix: str = ".part", lingers: bool = False) -> None:
    """Dummy, as that tool (``_WRITER``), its files' partial files named with ``suffix``."""

    def build_command(self, url: str, options: dict[str, Any], ctx: Any) -> list[str]:
        files = [i.key for i in ctx.selection] if ctx.selection is not None else _names(options)
        folder = str(ctx.download_dir / "dummy")
        done = str(ctx.job_dir / "done.txt")
        lingering = "lingers" if lingers else ""
        return [sys.executable, "-c", _WRITER, done, folder, suffix, lingering, *files]

    def partial(self, ctx: Any, item: Any, state: Any) -> str | None:
        part = ctx.download_dir / "dummy" / f"{item.key}.bin{suffix}"
        return str(part) if part.is_file() else None

    def paths(self, ctx: Any, items: list) -> dict[str, str]:
        found = {item.key: ctx.download_dir / "dummy" / f"{item.key}.bin" for item in items}
        return {key: str(path) for key, path in found.items() if path.is_file()}

    monkeypatch.setattr(Dummy, "build_command", build_command)
    monkeypatch.setattr(Dummy, "partial", partial)
    monkeypatch.setattr(Dummy, "paths", paths)


@pytest.fixture
def writer(monkeypatch) -> None:
    writes(monkeypatch)


def writing(client: TestClient, settings) -> tuple[dict, Path]:
    """A job whose tool is writing "a" now (then "b"), as dl-ui has noted (a file deleted
    before it's noted, in its first half second, is left to its tool)."""
    job = add_paused(client, files="a,b")
    wait_listed(client, job["id"])
    client.post(f"/api/jobs/{job['id']}/resume")
    part = settings.download_dir / "dummy" / "a.bin.part"
    active = client.app.state.services.manager.active
    until(lambda: job["id"] in active and active[job["id"]].writing.noted)
    assert part.is_file()
    return job, part


@pytest.mark.parametrize("suffix", [".part", ""], ids=["partial-file", "own-name"])
def test_a_file_being_downloaded_stays_as_the_downloads_go(client, settings, monkeypatch, suffix):
    """The download folder's Delete takes what's downloaded alone: the file a running download
    is writing (a partial file, as most tools write it; or under its own name, as curl does),
    by itself, not at all (409); its folder, what's downloaded in it (b), that file staying
    where it is, its tool writing on, nothing of it unchosen. Put back, beside it again."""
    writes(monkeypatch, suffix)
    root = settings.download_dir
    job = add_paused(client, files="b,a")
    wait_listed(client, job["id"])
    client.post(f"/api/jobs/{job['id']}/resume")
    being = root / "dummy" / f"a.bin{suffix}"
    active = client.app.state.services.manager.active
    until(lambda: job["id"] in active and active[job["id"]].writing.noted and being.is_file())
    until(lambda: states(client, job["id"])["b"] == (True, True, False))
    res = client.delete(f"/api/files/dummy/{being.name}")
    assert (res.status_code, res.json()["detail"]) == (409, "It's still being downloaded")
    entry = client.delete("/api/files/dummy").json()
    assert held(root / ".trash" / entry["id"] / "dummy") == ["b.bin"]
    assert os.listdir(root / "dummy") == [being.name]
    assert states(client, job["id"]) == {"a": (False, True, False), "b": (False, False, True)}
    size = being.stat().st_size
    until(lambda: being.stat().st_size > size)  # (written on, as it was)
    assert client.get(f"/api/jobs/{job['id']}").json()["status"] == "running"
    assert "deleted" not in (settings.logs_dir / f"{job['id']}.log").read_text()
    # Put back: beside it, downloaded again
    client.post(f"/api/trash/{entry['id']}/restore")
    assert sorted(os.listdir(root / "dummy")) == sorted([being.name, "b.bin"])
    assert states(client, job["id"]) == {"a": (False, True, False), "b": (True, True, False)}
    client.post(f"/api/jobs/{job['id']}/pause")  # (rather than wait for a: 15 s)
    assert wait_job(client, job["id"], until={"paused"})["status"] == "paused"


def test_a_file_deleted_under_its_tool_isnt_chosen(client, settings, writer):
    """Deleted by anything else (a shell, here) as it's written: as from the downloads, found
    as its tool has it open, deleted."""
    job, part = writing(client, settings)
    os.remove(part)
    assert wait_job(client, job["id"])["status"] == "completed"
    assert states(client, job["id"]) == {"a": (False, False, False), "b": (True, True, False)}
    log = (settings.logs_dir / f"{job['id']}.log").read_text()
    assert "a.bin.part: deleted as it was being downloaded: no longer chosen" in log


def test_a_file_in_the_trash_deleted_as_its_written_isnt_chosen(client, settings, writer):
    """A file in the trash that's downloaded again (however: Download now did so before 3.6),
    deleted as it's written: no longer chosen, its job goes on (it isn't cancelled)."""
    job = add_paused(client, files="a,b")
    wait_listed(client, job["id"])
    store = client.app.state.services.manager.store
    client.portal.call(store.add_trash, "t1", "dummy/a.bin", False)
    sql = "INSERT INTO trashed_items (job_id, idx, trash_id, path) VALUES (?, 0, 't1', ?)"
    client.portal.call(store.db.execute, sql, (job["id"], "dummy/a.bin"))
    client.post(f"/api/jobs/{job['id']}/resume")
    part = settings.download_dir / "dummy" / "a.bin.part"
    active = client.app.state.services.manager.active
    until(lambda: job["id"] in active and active[job["id"]].writing.noted)
    os.remove(part)
    assert wait_job(client, job["id"])["status"] == "completed"
    assert states(client, job["id"])["b"] == (True, True, False)


def test_a_file_being_downloaded_deleted_from_its_file_picker(client, settings, monkeypatch):
    """As from the downloads: what there is of it, to the trash, no longer chosen; once its tool,
    which takes a moment to stop, has: else it would write it there again."""
    writes(monkeypatch, lingers=True)
    job, part = writing(client, settings)
    idx = {i["key"]: i["idx"] for i in client.get(f"/api/jobs/{job['id']}/items").json()}
    res = client.delete(f"/api/jobs/{job['id']}/items/{idx['a']}/file")
    assert res.status_code == 200 and res.json()["path"] == "dummy/a.bin.part"
    assert not part.exists()
    assert wait_job(client, job["id"])["status"] == "completed"
    assert states(client, job["id"]) == {"a": (False, False, False), "b": (True, True, False)}
    assert not part.exists()
