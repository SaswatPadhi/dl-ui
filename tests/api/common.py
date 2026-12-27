"""What the API's tests share: downloads added, found again and read; files to compare."""

from __future__ import annotations

import contextlib
import threading
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from dlui.downloaders import Item
from dlui.jail import sandbox
from dlui.media import previews
from dlui.queue.dupes import folder as dupes_folder
from tests.conftest import wait_listed
from tests.support.dummy import Dummy

JSON = {"content-type": "application/json"}


def add(client: TestClient, url: str = "https://a.b/c", tool: str = "dummy", **options) -> dict:
    res = client.post("/api/jobs", json={"url": url, "tool": tool, "options": options})
    assert res.status_code == 201, res.text
    return res.json()[0]


def finished(client, job_id: str, **expect) -> dict:
    """The job once it's finished as expected (completed, say, with nothing more to retry)."""
    for _ in range(400):
        job = client.get(f"/api/jobs/{job_id}").json()
        if all(job.get(key) == value for key, value in expect.items()):
            return job
        time.sleep(0.05)
    raise AssertionError(f"not {expect}: {job}")


def add_paused(client: TestClient, **options) -> dict:
    body = {"url": "https://a.b/g", "tool": "dummy", "paused": True, "options": options}
    return client.post("/api/jobs", json=body).json()[0]


def held_last(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    """Where a listing that comes a file at a time (``list_last``) has its last file once it's
    there: till then, it's under way."""
    monkeypatch.setattr(sandbox, "EXTRA_READ", [*sandbox.EXTRA_READ, tmp_path])
    return tmp_path / "last"


# Files of two jobs, and the pictures each has (``/scenes/``): a picture and its copy, of
# another name; the same picture, other names; the same name, other pictures
_LISTED = {
    "a": [("sunset.jpg", 1), ("cat.jpg", 2), ("beach.jpg", 4)],
    "b": [("Sunset (1).jpg", 1), ("dog.jpg", 2), ("beach.jpg", 5)],
}


def _pictured(
    client, file_server, monkeypatch, paths: bool = False, fetched: bool = True
) -> dict[str, str]:
    """Two jobs whose files are _LISTED, waiting, their pictures fetched (or not): their ids.
    ``paths``: their tool says where their files are, downloaded (for the trash)."""
    monkeypatch.setattr(dupes_folder, "AGAIN_AFTER", 0.02)
    monkeypatch.setattr(previews, "chosen", previews.Choice(prefetch=0))  # (asked for alone)

    async def list_items(self, url, options, ctx, run, found=None):
        return [
            Item(
                f"k{n}",
                name,
                url=f"http://127.0.0.1:9/{name}",
                thumb=file_server.url(f"/scenes/{seed}.png"),
            )
            for n, (name, seed) in enumerate(_LISTED[url.rpartition("/")[2]])
        ]

    def found(self, ctx, items):
        return {item.key: str(ctx.download_dir / item.path) for item in items if item.path}

    monkeypatch.setattr(Dummy, "list_items", list_items)
    if paths:
        monkeypatch.setattr(Dummy, "paths", found)
    jobs = {}
    for name in _LISTED:
        body = {"url": f"https://a.b/{name}", "tool": "dummy", "paused": True}
        jobs[name] = client.post("/api/jobs", json=body).json()[0]["id"]
        wait_listed(client, jobs[name])
        for idx in range(len(_LISTED[name]) if fetched else 0):
            assert client.get(f"/api/jobs/{jobs[name]}/items/{idx}/thumb").status_code == 200
    return jobs


def _dupes(client, job_id: str) -> list:
    """How many copies each of a job's files has (and how many are downloaded)."""
    return [item["dupes"] for item in client.get(f"/api/jobs/{job_id}/items").json()]


def _counted(client, path: str) -> dict:
    """How many copies each file of a folder of the download folder has (by its name)."""
    entries = client.get("/api/files", params={"path": path}).json()["entries"]
    return {e["name"]: e.get("dupes") for e in entries if not e.get("folder")}


@contextlib.asynccontextmanager
async def _serving(self, media, ctx):
    """The relay's URL of a video: here, the video's own."""
    yield media.url


def _meanwhile(call):
    """``call`` in a thread of its own: its answer, once it's done."""
    done: list = []
    thread = threading.Thread(target=lambda: done.append(call()), daemon=True)
    thread.start()
    return thread, done


def names(client) -> list[str]:
    """The queue's jobs, top first, by the last part of their link."""
    return [job["url"].rsplit("/", 1)[1] for job in client.get("/api/jobs").json()]
