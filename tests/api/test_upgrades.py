"""What an older dl-ui left (in its database and on disk), once this one starts."""

from __future__ import annotations

import json
import re
import sqlite3

import pytest
from fastapi.testclient import TestClient

from dlui.app import create_app
from dlui.db import MIGRATIONS
from dlui.media import previews
from dlui.queue import pictures
from dlui.store import now
from tests.api.common import _serving, add, names
from tests.conftest import wait_job, wait_listed
from tests.support.dummy import Dummy


def before(migration: str) -> int:
    """The database's version before the migration that has ``migration`` in it."""
    return next(n for n, script in enumerate(MIGRATIONS) if migration in script)


def rewind(db: sqlite3.Connection, version: int) -> None:
    """The database as at ``version``, as far as the migrations after it go: what they add
    (columns, tables, indexes) taken away where it's there, and its version; its data as it is.
    Then dl-ui migrates it again as it starts."""
    for script in reversed(MIGRATIONS[version:]):
        for table, column in re.findall(r"ALTER TABLE (\w+) ADD COLUMN (\w+)", script):
            if column in {row[1] for row in db.execute(f"PRAGMA table_info({table})")}:
                db.execute(f"ALTER TABLE {table} DROP COLUMN {column}")
        for index in re.findall(r"CREATE INDEX (\w+)", script):
            db.execute(f"DROP INDEX IF EXISTS {index}")
        for table in reversed(re.findall(r"CREATE TABLE (\w+)", script)):
            db.execute(f"DROP TABLE IF EXISTS {table}")
    db.execute(f"PRAGMA user_version = {version}")
    db.commit()


def test_jobs_name_their_site(settings, registry):
    with TestClient(create_app(settings, registry)) as c:
        assert add(c, "https://youtu.be/dQw4w9WgXcQ")["site"] == "YouTube"
        assert add(c, "https://www.example.org/a.zip")["site"] == "example.org"
    db = sqlite3.connect(settings.db_path)
    rewind(db, 5)  # as before schema 6, with a gallery-dl job titled by its folder's path
    db.execute(
        "UPDATE jobs SET tool = 'gallerydl', title = 'flickr/someone' WHERE url LIKE '%.org%'"
    )
    db.commit()
    db.close()
    with TestClient(create_app(settings, registry)) as c:
        jobs = c.get("/api/jobs").json()
        assert {job["site"] for job in jobs} == {"YouTube", "example.org"}
        assert [job["title"] for job in jobs if job["tool"] == "gallerydl"] == ["someone"]
        assert not any(job["refresh_hours"] for job in jobs)  # (all were listed again, before)


def test_socks5_profiles_become_socks5h(settings, registry, caplog):
    """socks5:// is turned down (the tools would look up names here, around the proxy), and
    those an older dl-ui saved are socks5h:// once it starts, saying so."""
    with TestClient(create_app(settings, registry)) as c:
        body = {"name": "Old", "url": "socks5://u:p@10.0.0.2:9050"}
        res = c.post("/api/proxies", json=body)
        assert res.status_code == 422 and "use socks5h://" in res.json()["detail"]
        assert c.post(
            "/api/proxies", json={**body, "url": "socks5h://u:p@10.0.0.2:9050"}
        ).is_success
        c.post("/api/proxies", json={"name": "Web", "url": "http://10.0.0.3:3128"})
    db = sqlite3.connect(settings.db_path)
    db.execute("UPDATE proxies SET url = 'socks5://u:p@10.0.0.2:9050' WHERE name = 'Old'")
    db.commit()
    db.close()
    with TestClient(create_app(settings, registry)) as c:
        profiles = c.get("/api/proxies").json()["profiles"]
    urls = {p["name"]: p["url"] for p in profiles if p["id"] != "direct"}
    assert urls == {"Old": "socks5h://u:••••@10.0.0.2:9050", "Web": "http://10.0.0.3:3128"}
    assert "'Old' changed to socks5h://" in caplog.text


def test_profiles_colors_saved_by_their_old_names_are_renamed(settings, registry):
    """Colors renamed in 4.0 (blue, violet and green) are saved under their new names once dl-ui
    starts; the others stay as they were."""
    old = {"A": "blue", "B": "violet", "C": "green", "D": "teal"}
    with TestClient(create_app(settings, registry)) as c:
        for n, name in enumerate(old):
            body = {"name": name, "url": f"http://10.0.0.{n + 2}:3128", "color": "slate"}
            assert c.post("/api/proxies", json=body).is_success
    db = sqlite3.connect(settings.db_path)
    db.executemany("UPDATE proxies SET color = ? WHERE name = ?", [(c, n) for n, c in old.items()])
    db.commit()
    rewind(db, before("WHEN 'blue' THEN 'cyan'"))
    db.close()
    with TestClient(create_app(settings, registry)) as c:
        profiles = c.get("/api/proxies").json()["profiles"]
    colors = {p["name"]: p["color"] for p in profiles if p["id"] != "direct"}
    assert colors == {"A": "cyan", "B": "brown", "C": "olive", "D": "teal"}


def test_sites_named_by_yt_dlp_are_named_again(settings, registry):
    """Before 2.1, yt-dlp's sites were named after its extractors ("Rumblechannel"): by their
    domains now."""
    with TestClient(create_app(settings, registry)) as c:
        job = add(c, "https://rumble.com/c/Styxhexenhammer666")
    db = sqlite3.connect(settings.db_path)
    db.execute("UPDATE jobs SET site = 'Rumblechannel' WHERE id = ?", (job["id"],))
    rewind(db, before("UPDATE jobs SET site = NULL"))
    db.close()
    with TestClient(create_app(settings, registry)) as c:
        assert c.get(f"/api/jobs/{job['id']}").json()["site"] == "Rumble"


def test_megas_links_are_named_again(settings, registry):
    """MEGA's links were named "MEGA" at first, then "Mega" (2.x to 3.0): "MEGA" now, as MEGA
    writes it. Other sites are as they were."""
    with TestClient(create_app(settings, registry)) as c:
        mega = add(c, "https://mega.nz/file/AbCdEfGh#0123456789abcdefghijklmnopqrstuvwxyzABCDEFG")
        other = add(c, "https://www.example.org/a.zip")
    db = sqlite3.connect(settings.db_path)
    db.execute("UPDATE jobs SET site = 'Mega' WHERE id = ?", (mega["id"],))
    db.execute("UPDATE jobs SET site = 'Example' WHERE id = ?", (other["id"],))
    rewind(db, before("WHERE site = 'Mega'"))
    db.close()
    with TestClient(create_app(settings, registry)) as c:
        sites = {job["id"]: job["site"] for job in c.get("/api/jobs").json()}
        assert (sites[mega["id"]], sites[other["id"]]) == ("MEGA", "Example")


def test_sites_named_by_their_hosts_are_named_by_their_domains(settings, registry):
    """Before 4.0, cyberdrop-dl's sites named by their hosts were shown so ("cloud.mail.ru",
    "Archive.org"): by their domains now, as those the tools have no name for are, whichever
    tool has the job since. Other sites are as they were, a file host's as its plugin names it."""
    named = ["cloud.mail.ru", "Archive.org", "Kick", "Files.Example"]
    with TestClient(create_app(settings, registry)) as c:
        jobs = [add(c, f"https://www.example.org/{n}.zip") for n in range(len(named))]
        for job in jobs:
            wait_job(c, job["id"])
    db = sqlite3.connect(settings.db_path)
    for job, site in zip(jobs, named, strict=True):
        db.execute("UPDATE jobs SET site = ? WHERE id = ?", (site, job["id"]))
    db.execute("UPDATE jobs SET tool = 'filehost' WHERE id = ?", (jobs[3]["id"],))
    db.commit()
    db.close()
    with TestClient(create_app(settings, registry)) as c:
        sites = {job["id"]: job["site"] for job in c.get("/api/jobs").json()}
    assert [sites[job["id"]] for job in jobs] == ["mail.ru", "archive.org", "Kick", "Files.Example"]


def test_videos_named_by_their_links_are_named_again(settings, registry):
    """Before 2.1, yt-dlp's videos listed by their links alone (no titles or ids) were named
    by them: by what follows the links' last "/" now."""
    with TestClient(create_app(settings, registry)) as c:
        job = add(c, "https://s.test/someone")
    db = sqlite3.connect(settings.db_path)
    db.execute("UPDATE jobs SET tool = 'ytdlp' WHERE id = ?", (job["id"],))
    links = ["https://s.test/videos/first/", "https://s.test/view.php?key=a%20b", "https://s.test"]
    names = [*links, "v4", "A title"]
    rows = [*links, "v4", "https://s.test/titled"]
    db.executemany(
        "INSERT INTO items (job_id, idx, key, name) VALUES (?, ?, ?, ?)",
        [(job["id"], n, key, name) for n, (key, name) in enumerate(zip(rows, names, strict=True))],
    )
    rewind(db, before("named by them: by"))
    db.close()
    with TestClient(create_app(settings, registry)):
        pass
    db = sqlite3.connect(settings.db_path)
    found = db.execute("SELECT name FROM items WHERE job_id = ? ORDER BY idx", (job["id"],))
    assert [name for (name,) in found] == ["first", "view.php?key=a%20b", "s.test", "v4", "A title"]
    db.close()


def test_listings_counted_before_38_are_counted_again(settings, registry):
    """An older dl-ui didn't count which of a job's chosen files its site no longer has (nor, 3.0,
    the size of all of them, chosen or not): counted as it starts."""
    with TestClient(create_app(settings, registry)) as c:
        body = {
            "url": "https://a.b/g",
            "tool": "dummy",
            "paused": True,
            "options": {"files": "a,b"},
        }
        job = wait_listed(c, c.post("/api/jobs", json=body).json()[0]["id"])
    db = sqlite3.connect(settings.db_path)
    since = ("size_all", "unsized_all", "missing")
    listing = {k: v for k, v in job["listing"].items() if k not in since}
    db.execute("UPDATE jobs SET listing = ? WHERE id = ?", (json.dumps(listing), job["id"]))
    db.commit()
    db.close()
    with TestClient(create_app(settings, registry)) as c:
        again = c.get(f"/api/jobs/{job['id']}").json()["listing"]
        assert [again[key] for key in since] == [300, 0, 0]
        assert again | listing == again  # (the rest as it was)


def test_files_listed_before_38_are_their_jobs_profiles(settings, registry):
    """Whom their links were given to: the profile their job has as dl-ui is updated, at its
    address (``RunContext.via``), so that they aren't used through another."""
    with TestClient(create_app(settings, registry)) as c:
        body = {"url": "https://a.b/g", "tool": "dummy", "paused": True, "options": {"files": "a"}}
        one = {"name": "One", "url": "http://127.0.0.1:9001"}
        for way in (c.post("/api/proxies", json=one).json()["id"], "direct"):
            wait_listed(c, c.post("/api/jobs", json={**body, "proxy": way}).json()[0]["id"])
            body["url"] += "g"
    db = sqlite3.connect(settings.db_path)
    db.execute("UPDATE jobs SET tool = 'ytdlp'")
    rewind(db, before("items ADD COLUMN via"))
    db.close()
    with TestClient(create_app(settings, registry)):
        pass
    db = sqlite3.connect(settings.db_path)
    caches = sorted(path.name for path in (settings.config_dir / "cache" / "profiles").iterdir())
    assert sorted(via for (via,) in db.execute("SELECT via FROM items")) == caches
    assert caches[0] == "direct" and caches[1].startswith("one-")
    db.close()


def test_downloads_completed_with_failed_files_before_are_failed(settings, registry):
    """Those that completed with files that failed, before (3.4), are failed as dl-ui starts:
    a listed one by its chosen files', counted; one not listed, by its run's."""
    with TestClient(create_app(settings, registry)) as c:
        listed, unlisted, fine = (
            add(c, f"https://a.b/{n}") for n in ("listed", "unlisted", "fine")
        )
        for job in (listed, unlisted, fine):
            wait_job(c, job["id"])
    db = sqlite3.connect(settings.db_path)
    rewind(db, before("SET status = 'failed'"))
    ready = json.dumps({"state": "ready", "failed": 2, "total": 5})
    db.execute("UPDATE jobs SET listing = ? WHERE id = ?", (ready, listed["id"]))
    stats = json.dumps({"files_failed": 1})
    db.execute("UPDATE jobs SET listing = 'null', stats = ? WHERE id = ?", (stats, unlisted["id"]))
    db.commit()
    db.close()
    with TestClient(create_app(settings, registry)) as c:
        status = {j["id"]: j["status"] for j in c.get("/api/jobs").json()}
    assert [status[j["id"]] for j in (listed, unlisted, fine)] == ["failed", "failed", "completed"]


def test_downloads_completed_without_some_files_before_are_failed(settings, registry):
    """Those that completed though their site no longer had some of their files, before (3.8), are
    failed as dl-ui starts, for those chosen; one not listed, for those its run found so. One that
    was failed while files of it were to be tried again waits for that."""
    names = ("listed", "left-out", "un", "fine", "waits")
    with TestClient(create_app(settings, registry)) as c:
        added = [add(c, f"https://a.b/{name}", files="a,b") for name in names]
        for job in added:
            assert wait_job(c, job["id"])["listing"]["done"] == 2
    listed, left_out, unlisted, _, waits = added
    db = sqlite3.connect(settings.db_path)
    rewind(db, before("site no longer had some of its files"))
    gone = "UPDATE items SET gone = '404', done = 0, selected = ? WHERE job_id = ? AND key = 'b'"
    db.execute(gone, (1, listed["id"]))
    db.execute(gone, (0, left_out["id"]))
    stats = json.dumps({"files_gone": 1})
    db.execute("UPDATE jobs SET listing = json_remove(listing, '$.missing')")  # (not counted then)
    again = "UPDATE jobs SET status = 'failed', retry_at = ? WHERE id = ?"
    db.execute(again, (now(3600), waits["id"]))
    db.execute("UPDATE jobs SET listing = 'null', stats = ? WHERE id = ?", (stats, unlisted["id"]))
    db.commit()
    db.close()
    with TestClient(create_app(settings, registry)) as c:
        jobs = {j["id"]: j for j in c.get("/api/jobs").json()}
    status = [jobs[job["id"]]["status"] for job in added]
    assert status == ["failed", "completed", "failed", "completed", "queued"]
    assert jobs[listed["id"]]["listing"]["missing"] == 1
    assert jobs[waits["id"]]["retry_at"] and jobs[waits["id"]]["finished_at"] is None


def test_files_downloaded_by_an_older_dl_ui_count_as_big_as_they_are(client, monkeypatch):
    """dl-ui 1.3 didn't keep the sizes of the files it downloaded: re-opened, a job measures
    them on disk, so that it says how much all of its files take."""
    monkeypatch.setattr(Dummy, "sizes", lambda self, ctx, items: {i.key: 1000 for i in items})
    body = {"url": "https://a.b/o", "tool": "dummy", "paused": True, "options": {"files": "a,b"}}
    job = wait_listed(client, client.post("/api/jobs", json=body).json()[0]["id"])
    db = client.app.state.services.store.db
    sql = "UPDATE items SET done = 1, size = NULL WHERE job_id = ? AND key = 'a'"  # as 1.3 left it
    client.portal.call(db.execute, sql, (job["id"],))
    client.post(f"/api/jobs/{job['id']}/resume")
    assert wait_job(client, job["id"], timeout=10)["stats"]["saved"] == 2000


def test_jobs_that_looked_for_new_files_do_so_every_6_hours(settings, registry):
    """Turned on before each job had its own interval (on main, never released): every 6 hours,
    as DLUI_REFRESH_HOURS said by default."""
    with TestClient(create_app(settings, registry)) as c:
        on, off = add(c, "https://a.b/on"), add(c, "https://a.b/off")
    db = sqlite3.connect(settings.db_path)
    rewind(db, before("ADD COLUMN refresh_hours"))
    db.executescript(
        f"""
        ALTER TABLE jobs ADD COLUMN auto_refresh INTEGER NOT NULL DEFAULT 0;
        UPDATE jobs SET auto_refresh = 1 WHERE id = '{on["id"]}';
        """
    )
    db.close()
    with TestClient(create_app(settings, registry)) as c:
        assert c.get(f"/api/jobs/{on['id']}").json()["refresh_hours"] == 6
        assert c.get(f"/api/jobs/{off['id']}").json()["refresh_hours"] == 0


def test_clips_an_older_dl_ui_gave_up_on_are_asked_again(client, settings, monkeypatch):
    """A video an older dl-ui gave its clips up on (``.none``), maybe for a failure for now, is
    listed with them, and asked again; one given up on now (``.noclips``) is listed without."""
    asked = []

    async def source(self, item, options, ctx, run):
        asked.append(item.key)
        return previews.Media(f"http://127.0.0.1:9/{item.key}.mp4", duration=30.0)

    async def cut(url, start, path, root):
        path.write_bytes(b"clip")
        return True

    monkeypatch.setattr(Dummy, "previews", lambda self, item: True)
    monkeypatch.setattr(Dummy, "preview_source", source)
    monkeypatch.setattr(previews.Relay, "serving", _serving)
    monkeypatch.setattr(pictures, "cut", cut)
    monkeypatch.setattr(pictures, "firsts", lambda items, count=None: [])  # none ahead of time
    client.post("/api/queue/pause")
    job = add(client, files="a,b", look_up=True)
    client.post(f"/api/jobs/{job['id']}/pause")
    wait_listed(client, job["id"])
    items = f"/api/jobs/{job['id']}/items"
    kept = settings.previews_dir / job["id"] / "previews"
    kept.mkdir(parents=True, exist_ok=True)
    for i, marker in zip(client.get(items).json(), (".none", ".noclips"), strict=True):
        (kept / f"{i['preview']}{marker}").touch()
    assert [bool(i["preview"]) for i in client.get(items).json()] == [True, False]
    assert client.get(f"{items}/0/preview/0").status_code == 200 and asked == ["a"]
    assert client.get(f"{items}/1/preview/0").status_code == 404 and asked == ["a"]


def test_downloads_from_before_names_had_ids_keep_theirs(settings, registry):
    """What they have downloaded, and listed, goes by the names it had."""
    with TestClient(create_app(settings, registry)) as c:
        old = add(c, "https://gofile.io/d/AbCd12")
    db = sqlite3.connect(settings.db_path)
    rewind(db, before("ADD COLUMN ids"))
    db.close()
    with TestClient(create_app(settings, registry)) as c:
        new, services = add(c, "https://gofile.io/d/EfGh34"), c.app.state.services
        jobs = [c.portal.call(services.store.get_job, job["id"]) for job in (old, new)]
        assert [job.ids for job in jobs] == [False, True]
        commands = services.manager.commands
        for job, its in zip(jobs, (None, "EfGh34"), strict=True):
            _, run = c.portal.call(commands.context, job)
            assert run.its_id == commands.on_disk(job).its_id == its
        assert not any("ids" in job for job in c.get("/api/jobs").json())


def test_queue_order_survives_restarts_and_upgrades(settings, registry):
    with TestClient(create_app(settings, registry)) as c:
        for name in ("a", "b"):
            wait_job(c, add(c, f"https://a.b/{name}")["id"])
        c.post("/api/jobs", json={"url": "https://a.b/c", "tool": "dummy", "paused": True})
        c.post("/api/jobs", json={"url": "https://a.b/d", "tool": "dummy"})
        assert names(c) == ["d", "c", "b", "a"]
        wait_job(c, c.get("/api/jobs").json()[0]["id"])
    with TestClient(create_app(settings, registry)) as c:
        assert names(c) == ["d", "c", "b", "a"]
    db = sqlite3.connect(settings.db_path)  # as before positions: jobs are shown as they were
    rewind(db, 8)
    db.execute(
        "UPDATE jobs SET finished_at = '2026-11-30T00:00:0' || (instr('abd', substr(url, -1)))"
        " WHERE status = 'completed'"
    )
    db.commit()
    db.close()
    with TestClient(create_app(settings, registry)) as c:
        assert names(c) == ["c", "d", "b", "a"]  # paused, then finished (newest first)


def test_downloads_options_from_before_as_they_are_now(settings, registry):
    """Saved by an older dl-ui, a download's options (and its next tool's) are as its tool has
    them now, once dl-ui starts: those it no longer has as those that took their place, new
    ones as by default; a value it doesn't take now, as it was."""
    with TestClient(create_app(settings, registry)) as c:
        job = wait_job(c, add(c)["id"])
    older = {"quality": "720", "embed": False, "playlist": True, "archive": True}
    older |= {"sponsorblock": True, "rate_limit": "99999999999999G"}  # (as 3.3 took it)
    fallback = {"tool": "gallerydl", "options": {"range": "1-5", "images_only": True}}
    db = sqlite3.connect(settings.db_path)
    db.execute(
        "UPDATE jobs SET tool = 'ytdlp', options = ?, fallback = ? WHERE id = ?",
        (json.dumps(older), json.dumps(fallback), job["id"]),
    )
    db.commit()
    db.close()
    with TestClient(create_app(settings, registry)) as c:
        options = c.get(f"/api/jobs/{job['id']}").json()["options"]
    db = sqlite3.connect(settings.db_path)
    saved, next_tool = db.execute(
        "SELECT options, fallback FROM jobs WHERE id = ?", (job["id"],)
    ).fetchone()
    db.close()
    assert json.loads(saved) == options
    assert {k: options[k] for k in ("quality", "embed_metadata", "embed_thumbnail")} == {
        "quality": "720",
        "embed_metadata": False,
        "embed_thumbnail": False,
    }
    assert (options["cut_sponsor"], options["cut_selfpromo"], options["subtitles"]) == (
        True,
        False,
        False,
    )
    assert options["rate_limit"] == "99999999999999G"  # (its runs: no limit, as before)
    assert not {"embed", "playlist", "archive", "sponsorblock"} & set(options)
    gallery = registry.get("gallerydl").validate({})
    assert json.loads(next_tool) == {"tool": "gallerydl", "options": gallery}


@pytest.mark.parametrize(
    ("prefer", "added", "away", "priority", "exceptions"),
    [
        (None, None, None, "gallerydl", {}),  # (never changed)
        ("gallerydl", [], [], "gallerydl", {}),
        ("ytdlp", None, None, "ytdlp", {}),
        # Sites added had the tool that wasn't preferred; those taken away, the one that was: said
        # so where it would be another now
        ("gallerydl", ["reddit.com"], [], "gallerydl", {"reddit.com": "ytdlp"}),
        ("ytdlp", ["pixiv.net"], ["ted.com"], "ytdlp", {"pixiv.net": "gallerydl"}),
        ("gallerydl", [], ["tiktok.com", "ted.com"], "gallerydl", {"tiktok.com": "gallerydl"}),
    ],
)
def test_autos_old_lists_are_carried_over(
    settings, registry, prefer, added, away, priority, exceptions
):
    """What an older dl-ui's Auto was set to: the one of yt-dlp and gallery-dl preferred, and the
    sites where it picked the other (yt-dlp's video sites, unless changed)."""
    with TestClient(create_app(settings, registry)):
        pass
    db = sqlite3.connect(settings.db_path)
    version = before("'auto_exceptions'")
    old = re.findall(r"'([a-z]+\.[a-z]+)'", MIGRATIONS[version].partition("NOT IN (")[2])
    sites = None if added is None else [site for site in old if site not in away] + added
    if prefer:
        kept = [("auto_prefer", prefer), ("auto_except", json.dumps(sites))]
        db.executemany("INSERT INTO settings VALUES (?, ?)", kept)
    rewind(db, version)
    db.close()
    with TestClient(create_app(settings, registry)) as client:
        auto = client.get("/api/state").json()["auto"]
        assert (auto["priority"][0], auto["exceptions"]) == (priority, exceptions)


def test_pictures_kept_by_an_older_dl_ui_move_to_the_downloads(settings, registry):
    """Pictures and clips kept in /config, with a job's scratch files, as before, move to the
    downloads, rather than be fetched again."""
    settings.ensure_dirs()
    with TestClient(create_app(settings, registry)) as c:
        job = add(c)
        wait_job(c, job["id"])
    old, new = settings.jobs_dir / job["id"], settings.previews_dir / job["id"]
    kept = ["previews/0123456789abcdef-0.mp4", "thumbs/0123456789abcdef.webp", "thumbs/f0.none"]
    for name in [*kept, "thumbs/0123456789abcdef-1a2b3c4d.part", "playlist.json"]:
        (old / name).parent.mkdir(exist_ok=True)  # (a picture cut short, and the tool's own)
        (old / name).write_text(name)
    with TestClient(create_app(settings, registry)):
        pass
    assert sorted(str(p.relative_to(new)) for p in new.rglob("*") if p.is_file()) == kept
    assert all((new / name).read_text() == name for name in kept)
    assert not (old / "thumbs").exists() and not (old / "previews").exists()
    assert (old / "playlist.json").exists()  # what the tool keeps stays
