"""Settings' Storage: what dl-ui keeps besides the downloads, by kind: how much that takes, for how
long it's kept, and all of a kind purged."""

from __future__ import annotations

from datetime import datetime, timedelta
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from dlui.app import create_app
from dlui.queue import ends as queue_ends
from dlui.store import now
from tests.api.common import add, add_paused
from tests.conftest import wait_job, wait_until
from tests.support.servers import video
from tests.test_ends import kept, queued

KB = 1024


def write(path: Path, size: int) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"x" * size)
    return path


def purge(client: TestClient, kind: str) -> int:
    return client.delete(f"/api/storage/{kind}").status_code


def test_each_kind_is_measured_and_purged_apart(client, settings):
    """Its size, then none once it's purged, the others' as they were. Never the user's cookies, as
    sites changed them, nor fingerprints, which would only be made again."""
    downloads, config = settings.download_dir, settings.config_dir
    hidden, caches = downloads / ".dl-ui" / add_paused(client)["id"], config / "cache" / "profiles"
    write(downloads / "gone.bin", 4 * KB)
    client.delete("/api/files/gone.bin")
    held = write(downloads / "a" / ".dl-ui-held-0a1b2c", 8 * KB)
    row = str(downloads / "a" / "b.part"), str(held), "curl", "x"
    client.portal.call(client.app.state.services.store.hold, [row])
    write(downloads / ".dl-ui" / "files" / "a.webp", 4 * KB)
    write(downloads / ".dl-ui" / "files" / "a-0.mp4", 4 * KB)
    write(hidden / "thumbs" / "a.webp", 8 * KB)
    write(hidden / "previews" / "a-0.mp4", 12 * KB)
    write(hidden / "ends" / "a", 20 * KB)
    looks = [write(hidden / folder / "a.phash", 4 * KB) for folder in ("thumbs", "previews")]
    write(config / "logs" / "0123456789ab.log", 24 * KB)
    write(config / "file-host" / "recordings" / "vault" / "a.json.gz", 28 * KB)
    write(caches / "direct" / "yt-dlp" / "a", 32 * KB)
    cookies = write(caches / "direct" / "cookies" / "a.txt", 4 * KB)

    def sizes() -> dict[str, int]:
        return client.get("/api/storage").json()["sizes"]

    expected = {"trash": 4, "partials": 8, "thumbnails": 12, "clips": 16, "ends": 20}
    expected |= {"fingerprints": 8, "logs": 24, "recordings": 28, "caches": 32}
    wait_until(lambda: sizes() == {kind: n * KB for kind, n in expected.items()})  # (it's counted)
    assert purge(client, "fingerprints") == purge(client, "cookies") == 422
    for kind in expected.keys() - {"fingerprints"}:
        assert purge(client, kind) == 204
        expected[kind] = 0
        assert sizes() == {kind: n * KB for kind, n in expected.items()}
    assert cookies.exists() and all(file.exists() for file in looks)
    assert client.get("/api/trash").json()["count"] == 0
    assert client.portal.call(client.app.state.services.store.held) == []


def test_what_a_running_download_writes_is_spared(client, settings):
    """Its log, and its tool's cache: that's said, as it's asked to go. Other profiles' go."""
    job = add(client, files="a", slow="a")
    log = settings.logs_dir / f"{job['id']}.log"
    wait_until(log.exists)
    old = write(settings.logs_dir / "0123456789ab.log", KB)
    caches = settings.config_dir / "cache" / "profiles"
    used, other = write(caches / "direct" / "a", KB), write(caches / "other-0a1b" / "a", KB)
    assert purge(client, "logs") == 204
    assert log.exists() and not old.exists()
    refused = client.delete("/api/storage/caches")
    assert refused.status_code == 409 and " of Direct: " in refused.json()["detail"]
    assert used.exists() and not other.exists()
    client.post(f"/api/jobs/{job['id']}/cancel")
    wait_until(lambda: purge(client, "caches") == 204)
    assert not used.exists()


def test_how_long_things_are_kept_is_settings(settings, registry):
    def keep(client: TestClient) -> dict[str, int | None]:
        return client.get("/api/storage").json()["keep"]

    with TestClient(create_app(settings, registry)) as client:
        assert keep(client) == {"trash": 30, "partials": 7, "recordings": 20}
        for wrong in ({"trash": 8}, {"partials": None}, {"recordings": 0}):
            assert client.put("/api/settings", json={"keep": wrong}).status_code == 422
        for given in ({"trash": None}, {"partials": 1, "recordings": 5}):
            assert client.put("/api/settings", json={"keep": given}).status_code == 200
        assert keep(client) == {"trash": None, "partials": 1, "recordings": 5}
    with TestClient(create_app(settings, registry)) as client:  # (started again)
        assert keep(client) == {"trash": None, "partials": 1, "recordings": 5}


@pytest.mark.parametrize(
    ("days", "age", "stays"), [(7, 8, False), (90, 89, True), (None, 9999, True)]
)
def test_the_trash_is_kept_as_long_as_settings_says(client, settings, days, age, stays):
    svc = client.app.state.services
    client.put("/api/settings", json={"keep": {"trash": days}})
    write(settings.download_dir / "a.bin", KB)
    entry = client.delete("/api/files/a.bin").json()
    deleted = datetime.fromisoformat(now(-age * 86400))
    client.portal.call(svc.store.db.execute, "UPDATE trash SET deleted_at = ?", (str(deleted),))
    [entry] = client.get("/api/trash").json()["entries"]
    until = entry["expires_at"] and datetime.fromisoformat(entry["expires_at"]) - deleted
    assert until == (timedelta(days=days) if days else None)
    client.portal.call(svc.trash.purge)
    assert client.get("/api/trash").json()["count"] == stays


def test_removed_downloads_partial_files_are_held_as_long_as_settings_says(client, settings):
    svc = client.app.state.services
    held = write(settings.download_dir / "a" / ".dl-ui-held-0a1b2c", KB)
    row = str(settings.download_dir / "a" / "b.part"), str(held), "curl", "x"
    client.portal.call(svc.store.hold, [row])
    client.portal.call(svc.store.db.execute, "UPDATE held SET held_at = ?", (now(-2 * 86400),))
    for days in (3, 1):
        client.put("/api/settings", json={"keep": {"partials": days}})
        client.portal.call(svc.manager.partials.purge)
        assert held.exists() == (days == 3)


def test_fewer_recordings_kept_leave_each_host_its_newest(client, settings):
    folder = settings.config_dir / "file-host" / "recordings"
    for host in ("vault", "depot"):
        for n in range(7):
            write(folder / host / f"2026123{n}.json.gz", KB)
    client.put("/api/settings", json={"keep": {"recordings": 5}})
    left = {
        host: sorted(p.name[:8] for p in (folder / host).iterdir()) for host in ("vault", "depot")
    }
    assert left == {host: [f"2026123{n}" for n in range(2, 7)] for host in ("vault", "depot")}


@pytest.mark.integration
def test_a_purged_file_end_is_fetched_again_only_as_its_file_is_opened(
    client, settings, file_server, monkeypatch
):
    monkeypatch.setattr(queue_ends, "AFTER", 0)
    file_server.given["/given/clip.mp4"] = data = video(20, index_last=True)
    job = queued(client, file_server.url("/given/clip.mp4?pause=200000"))
    wait_until(lambda: kept(settings, job["id"]))
    was = kept(settings, job["id"])
    assert purge(client, "ends") == 204 and not kept(settings, job["id"])
    ends = client.app.state.services.manager.active[job["id"]].ends

    async def fetching() -> bool:
        ends.look()  # (as it is each second or so)
        return bool(ends._fetching)

    assert not client.portal.call(fetching)
    opened = client.head("/api/files/127.0.0.1/clip.mp4")
    assert opened.headers["x-whole"] == str(len(data)) and kept(settings, job["id"]) == was
    file_server.held.set()
    assert wait_job(client, job["id"])["status"] == "completed"
