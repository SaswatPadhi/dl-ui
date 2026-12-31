"""Settings: proxy profiles, previews, duplicates, Auto, cookie files."""

from __future__ import annotations

import httpx2
from fastapi.testclient import TestClient

from dlui import alike
from dlui.app import create_app
from dlui.downloaders.auto import Preference
from dlui.media import previews
from dlui.proxies import ProxyProfile
from dlui.store import now
from tests.api.common import _dupes, _pictured, add, add_paused
from tests.conftest import wait_listed, wait_until


def test_a_profiles_mega_quota_is_kept_across_restarts(settings, registry):
    """Until when MEGA's transfer quota is used up on each profile: kept, as long as it's to come;
    in the queue's state; forgotten as it's checked again and isn't, or its profile is deleted."""
    later = now(3600)
    with TestClient(create_app(settings, registry)) as c:
        manager = c.app.state.services.manager
        c.portal.call(manager.quotas.note, "direct", later)
        c.portal.call(manager.quotas.note, "gone-by", now(-60))
        assert c.get("/api/state").json()["queue"]["mega_quota"] == {"direct": later}
    with TestClient(create_app(settings, registry)) as c:
        assert c.get("/api/state").json()["queue"]["mega_quota"] == {"direct": later}
        # Checked again with none of its MEGA files to ask about: nothing waits for it
        assert c.post("/api/proxies/direct/mega-quota/check").json() == {"until": None}
        assert c.get("/api/state").json()["queue"]["mega_quota"] == {}
    with TestClient(create_app(settings, registry)) as c:
        assert c.get("/api/state").json()["queue"]["mega_quota"] == {}


def test_a_profile_that_goes_to_another_proxy_waits_for_no_quota_of_the_old_ones(client):
    """MEGA's is its exit address's: forgotten with the old proxy (not for a new name alone). One
    used up at the new one too is kept, whatever the old one's exit was."""
    body = {"name": "Away", "url": "socks5h://127.0.0.1:1"}
    assert client.post("/api/proxies", json=body).status_code == 201
    quotas, call = client.app.state.services.manager.quotas, client.portal.call
    held = lambda: {*client.get("/api/state").json()["queue"]["mega_quota"]}  # noqa: E731
    call(quotas.exit_seen, "away", "203.0.113.7")
    for profile in ("away", "direct"):
        call(quotas.note, profile, now(3600))
    body["name"] = "Far"
    assert client.put("/api/proxies/away", json=body).status_code == 200
    assert held() == {"away", "direct"}
    body["url"] = "socks5h://127.0.0.1:2"
    assert client.put("/api/proxies/away", json=body).status_code == 200
    assert held() == {"direct"}
    call(quotas.note, "away", now(3600))
    call(quotas.exit_seen, "away", "203.0.113.8")
    assert held() == {"away", "direct"}


def test_proxy_profiles_crud(client):
    res = client.post(
        "/api/proxies", json={"name": "Home SSH", "url": "socks5h://me:secret@host:1080"}
    )
    assert res.status_code == 201
    assert res.json() == {
        "id": "home-ssh",
        "name": "Home SSH",
        "url": "socks5h://me:••••@host:1080",
        "color": "cyan",  # the first color not in use
        "icon": "shield-lock",
        "max_active": None,
        "lookups": 4,  # (as by default)
    }
    assert "secret" not in client.get("/api/proxies").text
    second = {"name": "VPS", "url": "http://p.lan:3128", "icon": "cloud"}
    assert client.post("/api/proxies", json=second).json()["color"] == "brown"

    assert (
        client.post("/api/proxies", json={"name": "home ssh", "url": "socks5h://h:1"}).status_code
        == 409
    )
    assert (
        client.post("/api/proxies", json={"name": "X", "url": "socks5h://nohost"}).status_code
        == 422
    )
    assert (
        client.post("/api/proxies", json={**second, "name": "Y", "color": "beige"}).status_code
        == 422
    )
    # an old color name (from before 4.0) is accepted and saved under its new name
    renamed = client.post("/api/proxies", json={**second, "name": "Z", "color": "green"})
    assert (renamed.status_code, renamed.json()["color"]) == (201, "olive")
    assert client.delete(f"/api/proxies/{renamed.json()['id']}").is_success
    blank = client.post("/api/proxies", json={"name": "   ", "url": "socks5h://h:1"})
    assert blank.status_code == 422  # spaces alone are no name
    padded = client.post("/api/proxies", json={"name": "  Padded ", "url": "socks5h://h:2"})
    assert padded.json()["name"] == "Padded"
    # 8 characters at most, that it fits a queue tab: one named longer before is kept, but
    # it's saved again only with a name as short
    long = client.post("/api/proxies", json={"name": "Frankfurt", "url": "socks5h://h:3"})
    assert long.status_code == 422 and "8 characters" in long.text
    store = client.app.state.services.store
    older = client.portal.call(
        store.add_proxy, ProxyProfile("", "VPS (Frankfurt)", "socks5h://h:4")
    )
    assert client.get("/api/proxies").json()["profiles"][-1]["name"] == "VPS (Frankfurt)"
    again = {"name": "VPS (Frankfurt)", "url": "socks5h://h:4"}
    assert client.put(f"/api/proxies/{older.id}", json=again).status_code == 422
    renamed = client.put(f"/api/proxies/{older.id}", json={**again, "name": "VPS FRA"})
    assert (renamed.status_code, renamed.json()["name"]) == (200, "VPS FRA")

    # editing with the masked URL keeps the stored password, for the same proxy and user
    edit = {"name": "Home", "url": "socks5h://me:••••@host:1080", "color": "teal"}
    res = client.put("/api/proxies/home-ssh", json={**edit, "make_default": True})
    assert (res.status_code, res.json()["color"]) == (200, "teal")
    assert client.get("/api/proxies").json()["default"] == "home-ssh"
    stored = client.portal.call(client.app.state.services.store.get_proxy, "home-ssh")
    assert stored.url == "socks5h://me:secret@host:1080"
    # but it never goes to another proxy, port or user
    for elsewhere in (
        "socks5h://me:••••@evil:1080",
        "socks5h://me:••••@host:1081",
        "socks5h://you:••••@host:1080",
    ):
        for res in (
            client.put("/api/proxies/home-ssh", json={**edit, "url": elsewhere}),
            client.post("/api/proxies/test", json={"id": "home-ssh", "url": elsewhere}),
        ):
            assert res.status_code == 422 and "password again" in res.text, (elsewhere, res.text)
    res = client.put("/api/proxies/home-ssh", json={**edit, "url": "socks5h://me:new@host:1081"})
    assert res.status_code == 200
    stored = client.portal.call(client.app.state.services.store.get_proxy, "home-ssh")
    assert stored.url == "socks5h://me:new@host:1081"

    # jobs pick up the default profile; in-use profiles, and the default, can't be deleted
    client.post("/api/queue/pause")
    job = add(client)
    assert job["proxy"] == "home-ssh"
    res = client.delete("/api/proxies/home-ssh")
    assert res.status_code == 409 and "default" in res.text  # new jobs would go Direct
    client.put("/api/settings", json={"default_proxy": "direct"})
    res = client.delete("/api/proxies/home-ssh")
    assert (res.status_code, res.json()["detail"]) == (
        409,
        "1 unfinished job uses this profile: cancel or remove it first",
    )
    client.post(f"/api/jobs/{job['id']}/cancel")
    assert client.delete("/api/proxies/home-ssh").status_code == 204
    assert client.get("/api/proxies").json()["default"] == "direct"


def test_previews_settings(settings, registry):
    """How previews are fetched, as Settings has it: changed one by one, refused if it isn't one
    Settings offers, kept across restarts; the clips a video has, as many as it says."""
    with TestClient(create_app(settings, registry)) as client:

        def put(**changes):
            return client.put("/api/settings", json={"previews": changes})

        assert put(clip_count=3).json()["previews"]["clip_places"] == [0.167, 0.5, 0.833]
        res = put(
            prefetch=0, pictures_at_once=1, prefetch_quota=True, clips_quota=False, sleep=0.25
        )
        assert res.status_code == 200, res.text
        assert put(ends_most=20, ends_archives=False, ends_quota=True).status_code == 200
        assert (
            res.json()["previews"] | {"ends_most": 20, "ends_archives": False, "ends_quota": True}
            == client.get("/api/state").json()["queue"]["previews"]
            == previews.Choice(
                prefetch=0,
                pictures_at_once=1,
                prefetch_quota=True,
                clips_quota=False,
                sleep=0.25,
                clip_places=(0.167, 0.5, 0.833),
                ends_most=20,
                ends_archives=False,
                ends_quota=True,
            ).public()
        )
        for wrong in (
            {"clip_places": [0.9, 0.1]},
            {"clips_at_once": 0},
            {"sleep": "x"},
            {"ends_most": 51},
        ):
            res = client.put("/api/settings", json={"previews": wrong})
            assert res.status_code == 422, (wrong, res.text)
        job = add_paused(client, files="a")
        wait_listed(client, job["id"])
        items = f"/api/jobs/{job['id']}/items"
        assert client.get(f"{items}/0/preview/3").status_code == 422  # (three clips: 0 to 2)
    previews.choose(previews.Choice())  # (as a new dl-ui's would be)
    with TestClient(create_app(settings, registry)) as again:  # (a restart)
        choice = again.put("/api/settings", json={}).json()["previews"]
        assert choice["sleep"] == 0.25 and len(choice["clip_places"]) == 3
        assert choice["clips_quota"] is False
        assert [choice[f"ends_{n}"] for n in ("most", "archives", "quota")] == [20, False, True]


def test_duplicates_settings(settings, registry, file_server, monkeypatch):
    """When files are copies, as Settings has it: changed one by one (or all as by default first:
    reset), files compared anew as it changes, refused if it isn't one Settings offers (nothing
    else of the same request changed then), kept across restarts."""
    with TestClient(create_app(settings, registry)) as client:
        jobs = _pictured(client, file_server, monkeypatch)

        def put(**changes):
            return client.put("/api/settings", json={"duplicates": changes})

        wait_until(lambda: _dupes(client, jobs["a"]) == [[2, 0], [2, 0], None])
        res = put(weight=0.5)  # (the cat and the dog look alike, by unlike names: 75%, then 50%)
        assert res.json()["duplicates"] == alike.Rules(weight=0.5).public()
        assert client.get("/api/state").json()["queue"]["duplicates"] == res.json()["duplicates"]
        wait_until(lambda: _dupes(client, jobs["a"]) == [[2, 0], None, None])
        assert put(picture_apart=10, visual=0.95).status_code == 200  # (looked for further)
        asked = client.get(f"/api/dupes?job={jobs['a']}&idx=0").json()
        assert asked["thresholds"] == {"overall": 0.7, "visual": 0.95, "named": 0.85}
        assert _dupes(client, jobs["a"]) == [[2, 0], None, None]
        sleep = previews.chosen.sleep
        for wrong in ({"overall": 0.4}, {"fingerprints": 0}, {"shapes": None}):
            body = {"duplicates": wrong, "previews": {"sleep": sleep + 1}}
            res = client.put("/api/settings", json=body)
            assert res.status_code == 422, (wrong, res.text)
        assert previews.chosen.sleep == sleep
    with TestClient(create_app(settings, registry)) as again:  # (a restart)
        rules = alike.Rules(weight=0.5, picture_apart=10, visual=0.95)
        assert again.put("/api/settings", json={}).json()["duplicates"] == rules.public()
        wait_until(lambda: _dupes(again, jobs["a"]) == [[2, 0], None, None])
        res = again.put("/api/settings", json={"duplicates": {"reset": True, "checksums": 2}})
        assert res.json()["duplicates"] == alike.Rules(checksums=2).public()
        wait_until(lambda: _dupes(again, jobs["a"]) == [[2, 0], [2, 0], None])


def test_settings_default_proxy(client):
    assert client.put("/api/settings", json={"default_proxy": "nope"}).status_code == 422
    client.post("/api/proxies", json={"name": "A", "url": "http://p.lan:3128"})
    assert client.put("/api/settings", json={"default_proxy": "a"}).json() == {
        "default_proxy": "a",
        "speed_limit": None,
        "max_active": 2,
        "profile_max_active": {},
        "profile_lookups": {},
        "auto": Preference().public(),
        "previews": previews.Choice().public(),
        "duplicates": alike.Rules().public(),
        "retries": {"max": 3, "every": 300},
        "keep": {"trash": 30, "partials": 7, "recordings": 20},
        "restarting": 0,  # (no new speed limit)
    }


def test_auto_picks_as_set(settings, registry):
    """Where more than one tool knows a site: the first in the order set, but a site's own tool, as
    set (either alone; null: its default), told to every page, kept."""
    x, reddit = "https://x.com/u/status/1", "https://www.reddit.com/r/pics/comments/ab1/t/"

    def picks(client: TestClient) -> list[str]:
        res = client.post("/api/resolve", json={"urls": [x, reddit]})
        return [found["tool"] for found in res.json()]

    def auto(client: TestClient, **body) -> httpx2.Response:
        return client.put("/api/settings", json={"auto": body})

    defaults = {"priority": ["gallerydl", "ytdlp", "cyberdl"], "exceptions": {}}
    with TestClient(create_app(settings, registry)) as client:
        state = client.get("/api/state").json()
        assert state["auto"] == state["auto_defaults"] == defaults
        assert picks(client) == ["gallerydl", "gallerydl"]
        bus = client.app.state.services.bus
        events = bus.subscribe()
        first = {**defaults, "priority": ["ytdlp", "gallerydl", "cyberdl"]}
        assert auto(client, priority=["ytdlp"]).json()["auto"] == first
        assert picks(client) == ["ytdlp", "ytdlp"]
        res = auto(client, exceptions={" https://www.X.com/someone ": "gallerydl"})
        mine = {**first, "exceptions": {"x.com": "gallerydl"}}
        assert res.json()["auto"] == mine
        assert picks(client) == ["gallerydl", "ytdlp"]
        sent = [events.get_nowait() for _ in range(events.qsize())]
        bus.unsubscribe(events)
        assert [data for name, data in sent if name == "auto"] == [first, mine]
        client.post("/api/queue/pause")  # (as queued: Auto's pick, for each)
        jobs = client.post("/api/jobs", json={"url": f"{x}\n{reddit}", "tool": "auto"}).json()
        assert [job["tool"] for job in jobs] == ["gallerydl", "ytdlp"]
        for body, why in (
            ({"priority": ["curl"]}, "Input should be"),
            ({"priority": "ytdlp"}, "valid list"),
            ({"exceptions": {"x.com": "auto"}}, "Input should be"),
            (
                {"exceptions": {"x.com": "curl", "nowhere": "curl"}},
                "Not a domain: 'nowhere'",
            ),
            ({"exceptions": {f"{n}.com": "curl" for n in range(1001)}}, "at most 1000"),
            ({"exceptions": ["x.com"]}, "valid dictionary"),
            ({"exceptions": {"x" * 301: "curl"}}, "at most 300"),
        ):
            res = auto(client, **body)
            assert res.status_code == 422 and why in res.text, (body, res.text)
        assert client.get("/api/state").json()["auto"] == mine
    with TestClient(create_app(settings, registry)) as client:  # kept
        assert client.get("/api/state").json()["auto"] == mine
        assert auto(client, exceptions=None).json()["auto"] == first
        assert auto(client, priority=None, exceptions=None).json()["auto"] == defaults
    with TestClient(create_app(settings, registry)) as client:
        assert client.get("/api/state").json()["auto"] == defaults


def test_cookie_files_added_since_are_listed(client, settings):
    assert client.get("/api/cookies").json() == []
    (settings.cookies_dir / "site.txt").write_text("# Netscape HTTP Cookie File\n")
    (settings.cookies_dir / ".hidden.txt").write_text("")
    (settings.cookies_dir / "notes.md").write_text("")
    assert client.get("/api/cookies").json() == ["site.txt"]
