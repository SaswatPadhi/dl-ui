"""The Config Editor's API (api/configs.py): the tools' config files, GLOBAL and each proxy
profile's, saved once their tools take them; and what they make of downloads (``dlui.configs``)."""

from __future__ import annotations

import os
import re
import sqlite3
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from dlui.app import create_app
from dlui.downloaders import base, default_registry
from tests.api.common import add
from tests.conftest import enabled, wait_until

FIRSTS = {tool.id: tool.config.first for tool in default_registry().all() if tool.config}
FIRST = FIRSTS["ytdlp"]


def listed(client, tool: str) -> dict[str, Any]:
    answer = client.get(f"/api/tools/{tool}/configs")
    assert answer.status_code == 200, answer.text
    return answer.json()


def put(client, tool: str, text: str, profile: str = "", **more: Any):
    path = f"/api/tools/{tool}/config" + (f"?profile={profile}" if profile else "")
    return client.put(path, json={"text": text, **more})


def tool(client, tool_id: str) -> dict[str, Any]:
    return next(t for t in client.get("/api/tools").json() if t["id"] == tool_id)


def profile(client, name: str) -> str:
    made = client.post("/api/proxies", json={"name": name, "url": "socks5h://10.0.0.9:1080"})
    return made.json()["id"]


def test_a_config_is_written_read_and_deleted(client, settings):
    """GLOBAL and a profile's, each in its own place; the tools are republished, as their options'
    defaults come from there."""
    away = profile(client, "Away")
    was = listed(client, "gallerydl")
    first = FIRSTS["gallerydl"]
    assert (was["file"], was["language"], was["first"]) == ("gallery-dl/config.json", "json", first)
    none = {"text": "", "exists": False, "locked": None, "use_global": True, "problem": None}
    none |= {"beaten": [], "unknown": []}
    there = none | {"text": first, "exists": True}
    assert was["configs"] == {"": there, "direct": none, away: none}
    text = '{"extractor": {\n "proxy": "x",\n "refferer": 1,\n "referer": "https://a.example/"}}\n'
    answer = put(client, "gallerydl", text)
    assert answer.status_code == 200, answer.text
    assert answer.json()["configs"][""] == there | {
        "text": text,
        "beaten": [' "proxy": "x",'],
        "unknown": [' "refferer": 1,'],
    }
    assert (settings.config_dir / "gallery-dl/config.json").read_text() == text
    assert tool(client, "gallerydl")["defaults"][""]["referer"] == "https://a.example/"
    # A profile's goes over it; or goes without it
    its = text.replace("a.example", "b.example")
    assert put(client, "gallerydl", its, away).status_code == 200
    folder = settings.config_dir / "profiles" / away
    assert (folder / "gallery-dl/config.json").read_text() == its
    defaults = tool(client, "gallerydl")["defaults"]
    assert {who: said["referer"] for who, said in defaults.items()} == {
        "": "https://a.example/",
        away: "https://b.example/",
    }
    alone = put(client, "gallerydl", "{}", away, use_global=False).json()["configs"][away]
    assert alone["use_global"] is False
    assert tool(client, "gallerydl")["defaults"][away]["referer"] == ""
    # Without one of its own again, it goes by GLOBAL again
    answer = client.delete(f"/api/tools/gallerydl/config?profile={away}")
    assert answer.json()["configs"][away] == none
    assert list(tool(client, "gallerydl")["defaults"]) == [""]
    path = f"/api/tools/gallerydl/config?profile={away}"
    assert client.delete(path).status_code == 404
    assert client.delete("/api/tools/gallerydl/config?profile=nobody").status_code == 404
    assert client.get("/api/tools/dummy/configs").status_code == 404


@pytest.mark.parametrize(
    ("tool_id", "text", "why"),
    [
        ("ytdlp", "--no-mtime\n--embed-thumnail\n", r"^yt-dlp: no such option: .*\(line 2\)$"),
        ("ytdlp", "--no-mtime\n--retries many\n", r"^yt-dlp: invalid .*retry.*\(line 2\)$"),
        ("gallerydl", '{"extractor": {\n  "x": }}', r"^gallery-dl: .*\(line 2\)$"),
        # (some curls, 8.18 for one, don't say which: "option -K: is unknown")
        (
            "curl",
            "retry = 3\nretri-delay = 2\n",
            r"^curl: .*(retri-delay.*\(line 2\)|-K.* unknown)$",
        ),
        ("filehost", "\nwait-if-stuck = 7m\n", r"^file-host: wait-if-stuck must be .*\(line 2\)$"),
        ("opendir", "depth = deep\n", r"^open-dir: depth must be .*\(line 1\)$"),
    ],
)
def test_a_config_that_its_tool_doesnt_take_isnt_saved(client, settings, tool_id, text, why):
    """It's run on it, and says so itself, and where."""
    was = listed(client, tool_id)["configs"][""]
    answer = put(client, tool_id, text)
    assert answer.status_code == 422, answer.text
    assert re.search(why, answer.json()["detail"]), answer.json()
    assert listed(client, tool_id)["configs"][""] == was
    assert tool(client, tool_id)["config_problems"] == {}


def test_a_curlrc_asks_for_nothing_by_itself(client, settings):
    """A link in it would be asked for with each download's; before a "next", not through its proxy.
    In a file that it names too."""
    theirs = 'url = "http://a.example/"\n'
    (settings.config_dir / "curl" / "more").write_text(f"{theirs}--next\n")
    for text, why in (
        (f"retry = 3\n{theirs}", "url (line 2)"),
        (f"{theirs}next\nretry = 3\n", "next (line 2)"),
        (f"{theirs}-:\n", "next"),
        (f'config = "{settings.config_dir}/curl/more"\n', "next"),
    ):
        answer = put(client, "curl", text)
        assert answer.status_code == 422, answer.text
        said = answer.json()["detail"]
        assert said == f"curl: option not supported in a config file: {why}"
    assert put(client, "curl", 'url-query = "a=1"\nretry = 3\n').status_code == 200


@pytest.mark.parametrize("tool_id", ["ytdlp", "gallerydl", "curl", "filehost", "opendir"])
def test_a_first_config_is_taken_as_it_is_and_with_all_of_it_on(client, tool_id):
    for text in (FIRSTS[tool_id], enabled(FIRSTS[tool_id])):
        answer = put(client, tool_id, text)
        assert answer.status_code == 200, answer.text


def test_the_lines_that_do_nothing_as_a_config_is_typed(client):
    """Even in one that its tool wouldn't take yet."""
    text = "--proxy socks5://10.9.9.9:1\n--no-such-option\n--no-mtime"
    answer = client.post("/api/tools/ytdlp/configs/check", json={"text": text})
    assert answer.json() == {"beaten": ["--proxy socks5://10.9.9.9:1"], "unknown": []}
    text = '{\n "extarctor": {},\n "proxy": "x"\n'
    answers = [
        client.post("/api/tools/gallerydl/configs/check", json={"text": said}).json()
        for said in (text, text + "}")
    ]
    assert [said["beaten"] for said in answers] == [[' "proxy": "x"']] * 2
    assert [said["unknown"] for said in answers] == [None, [' "extarctor": {},']]
    answer = client.post("/api/tools/curl/configs/check", json={"text": "#" * (1 << 20) + "\n"})
    assert (answer.status_code, answer.json()["detail"]) == (422, "File exceeds 1 MB")


def test_a_tool_that_doesnt_say_in_time_whether_it_takes_a_config(client, settings, monkeypatch):
    """It isn't saved then. Of one edited on disk nothing's said, and it's asked again as Settings
    is opened."""
    monkeypatch.setattr(base, "CHECKED", 0)
    answer = put(client, "ytdlp", "--no-such-option\n")
    assert answer.status_code == 422, answer.text
    assert answer.json()["detail"] == "yt-dlp: timed out while checking the config"
    path = settings.config_dir / "yt-dlp" / "config"
    assert path.read_text() == FIRST
    path.write_text("--no-such-option\n")
    assert tool(client, "ytdlp")["config_problems"] == {}
    wait_until(client.app.state.services.manager.configs._looking.done)
    monkeypatch.undo()
    wait_until(lambda: "no such" in tool(client, "ytdlp")["config_problems"].get("", ""))


def test_a_config_edited_on_disk_is_checked(client, settings):
    """As Settings is opened: it says what's wrong with it, until it's right again."""
    path = settings.config_dir / "yt-dlp" / "config"
    assert tool(client, "ytdlp")["config_problems"] == {}
    path.write_text("--no-such-option\n")

    def problems() -> dict[str, str]:
        return tool(client, "ytdlp")["config_problems"]

    wait_until(problems)
    assert problems()[""].startswith("yt-dlp: no such option")
    assert listed(client, "ytdlp")["configs"][""]["problem"] == problems()[""]
    path.write_text("--no-mtime\n")
    wait_until(lambda: not problems())


def test_downloads_wait_while_their_tool_rejects_a_config(client, settings, file_server, caplog):
    """GLOBAL or their profile's, as it is on disk (it may have been fine for the last version):
    it's no try of theirs, and their cards, Settings and dl-ui's log say so. Those of other profiles
    go on; and they do, at once, as it's saved so that its tool takes it."""
    away = profile(client, "Away")
    at = settings.config_dir / "profiles" / away / "curl" / "curlrc"
    at.parent.mkdir(parents=True)
    at.write_text("retri = 3\n")
    link = file_server.url("/files/a.bin?size=1000")
    here = add(client, link, "curl")
    body = {"url": f"{link}&b", "tool": "curl", "proxy": away}
    there = client.post("/api/jobs", json=body).json()[0]

    def job(added: dict[str, Any]) -> dict[str, Any]:
        return client.get(f"/api/jobs/{added['id']}").json()

    wait_until(lambda: job(here)["status"] == "completed" and job(there)["error"])
    waits = job(there)
    assert re.fullmatch(r"Away config rejected by curl: .*\bunknown\b.*", waits["error"])
    assert (waits["why"], waits["status"]) == ("Config rejected", "queued")
    assert waits["retry_at"] and waits["attempts"] == 0
    assert list(tool(client, "curl")["config_problems"]) == [away]
    assert f"Config {at} rejected by curl: " in caplog.text
    # (before, no option of its could be told)
    assert put(client, "curl", "retry = 3\n", away).status_code == 200
    wait_until(lambda: "config rejected" not in (job(there)["error"] or ""))
    assert tool(client, "curl")["config_problems"] == {}
    # An open directory's files are curl's to get: by its config
    (settings.config_dir / "curl" / "curlrc").write_text("retri = 3\n")
    listed_by_curl = add(client, file_server.url("/files/"), "opendir")
    wait_until(lambda: job(listed_by_curl)["error"])
    assert job(listed_by_curl)["error"].startswith("GLOBAL config rejected by curl: ")


def test_a_config_saved_after_one_that_couldnt_be_read(client, settings):
    """With downloads that wait: what they are by it now is told from what they were."""
    client.post("/api/queue/pause")
    job = add(client, "https://video.example/a", "ytdlp")
    (settings.config_dir / "yt-dlp" / "config").write_text("--no-such-option\n")
    answer = put(client, "ytdlp", "--format-sort res:480\n")
    assert answer.status_code == 200, answer.text
    manager = client.app.state.services.manager
    assert client.portal.call(_options, manager, job["id"])["quality"] == "480"


@pytest.mark.parametrize(
    ("tool_id", "text", "other"),
    [
        ("gallerydl", '{{"subconfigs": ["{}"]}}', "{}"),
        ("curl", 'config = "{}"\n', "retry = 3\n"),
    ],
)
def test_a_config_that_names_another_file(client, settings, tool_id, text, other):
    """In its folder, or in GLOBAL's, as its runs read those too: not in another profile's. (yt-dlp
    says nothing of one that it can't read.)"""
    near, far = profile(client, "Near"), profile(client, "Far")
    folder = Path(listed(client, tool_id)["file"]).parent
    for whose, taken in (("", True), (f"profiles/{near}", True), (f"profiles/{far}", False)):
        file = settings.config_dir / whose / folder / "more"
        file.parent.mkdir(parents=True, exist_ok=True)
        file.write_text(other)
        answer = put(client, tool_id, text.format(file), near)
        assert answer.status_code == (200 if taken else 422), answer.text
        # (without GLOBAL, what's beside that isn't its runs' to read either)
        answer = put(client, tool_id, text.format(file), near, use_global=False)
        assert answer.status_code == (200 if taken and whose else 422), answer.text


@pytest.mark.parametrize("what", ["curl/curlrc", "curl"])
def test_a_config_is_never_written_through_a_link(client, settings, tmp_path, what):
    """It's another's, wherever it is, or its folder: read alone."""
    path = settings.config_dir / what
    elsewhere = path.rename(tmp_path / "elsewhere")
    path.symlink_to(elsewhere)
    file = settings.config_dir / "curl" / "curlrc"
    file.write_text("retry = 3\n")
    assert "symbolic link" in listed(client, "curl")["configs"][""]["locked"]
    assert put(client, "curl", "retry = 9\n").status_code == 409
    assert client.delete("/api/tools/curl/config").status_code == 409
    assert file.read_text() == "retry = 3\n" and path.is_symlink()


@pytest.mark.parametrize("text", ['{"extractor": 5}', "[" * 200_000], ids=["a number", "deep"])
def test_dl_ui_goes_on_whatever_a_config_says(client, settings, text):
    """gallery-dl takes a number for its sites' settings; and one put there on disk may be
    anything."""
    (settings.config_dir / "gallery-dl" / "config.json").write_text(text)
    assert listed(client, "gallerydl")["configs"][""]["text"] == text
    assert tool(client, "gallerydl")["defaults"][""]["referer"] == ""
    assert client.get("/api/state").status_code == 200


def test_a_profiles_folder_thats_a_link_or_no_folder(client, settings, tmp_path):
    """There's no file in it to say so, and none can be put there."""
    near, far = profile(client, "Near"), profile(client, "Far")
    (settings.config_dir / "profiles").mkdir(exist_ok=True)
    (settings.config_dir / "profiles" / near).symlink_to(tmp_path / "nowhere")
    (settings.config_dir / "profiles" / far).write_text("")
    configs = listed(client, "curl")["configs"]
    assert "symbolic link" in configs[near]["locked"] and not configs[near]["exists"]
    assert put(client, "curl", "retry = 9\n", near).status_code == 409
    answer = put(client, "curl", "retry = 9\n", far)
    assert (answer.status_code, answer.json()["detail"]) == (
        403,
        "Cannot write to config folder: Not a directory",
    )


@pytest.mark.parametrize("make", [os.mkdir, os.mkfifo])
def test_what_isnt_a_file_in_a_configs_place(client, settings, make):
    """It's said so, and nothing waits for what a named pipe would have."""
    path = settings.config_dir / "curl" / "curlrc"
    path.unlink()
    make(path)
    there = listed(client, "curl")["configs"][""]
    assert (there["text"], there["locked"]) == ("", "Read-only: not a file")
    assert tool(client, "curl")["defaults"][""]["referer"] == ""


def test_a_profiles_configs_go_with_it(client, settings):
    """And the pages are told: a new profile of its name would have what this one's said, there."""
    away = profile(client, "Away")
    put(client, "ytdlp", "--no-mtime\n", away, use_global=False)
    folder = settings.config_dir / "profiles" / away
    assert (folder / "yt-dlp" / "config").is_file()
    events = client.portal.call(client.app.state.services.bus.subscribe)
    assert client.delete(f"/api/proxies/{away}").status_code == 204
    assert not folder.exists()
    assert list(tool(client, "ytdlp")["defaults"]) == [""]
    told = [events.get_nowait() for _ in range(events.qsize())]
    (tools,) = [said for name, said in told if name == "tools"]
    assert [list(one["defaults"]) for one in tools if one["id"] == "ytdlp"] == [[""]]


def test_what_a_config_said_before_goes_over_dl_uis_defaults(settings, registry, tmp_path):
    """dl-ui's options' defaults are a config's from now on: where yt-dlp had a config already,
    they're written above it (its byte order mark, if any, is no part of it), once; not over a
    link. Another tool's stays as it was."""
    path, host = settings.config_dir / "yt-dlp/config", settings.config_dir / "file-host/config"
    rc = settings.config_dir / "curl/curlrc"
    for one in (path, host, rc):
        one.parent.mkdir(parents=True)
    path.write_text("\ufeff--format-sort res:720\n")
    host.symlink_to(tmp_path / "nowhere")
    rc.write_text("retry = 3\n")
    with TestClient(create_app(settings, registry)) as c:
        assert tool(c, "ytdlp")["defaults"][""]["quality"] == "720"
    assert rc.read_text() == "retry = 3\n"
    text = path.read_text()
    assert text.startswith(FIRST) and text.endswith("\n--format-sort res:720\n")
    assert host.is_symlink() and not (tmp_path / "nowhere").exists()
    path.write_text("--no-mtime\n")  # (without dl-ui's defaults: as the user has it)
    with TestClient(create_app(settings, registry)):
        assert path.read_text() == "--no-mtime\n"
    for one in (path, host, rc):  # (none at all: dl-ui's again)
        one.unlink()
    with TestClient(create_app(settings, registry)):
        assert [one.read_text() for one in (path, host, rc)] == [
            *(FIRST, FIRSTS["filehost"], FIRSTS["curl"]),
        ]


def test_a_waiting_job_goes_by_a_config_as_it_is_when_it_runs(client, settings):
    """A job has its own options alone; the rest are its config's, also those changed since."""
    client.post("/api/queue/pause")
    job = add(client, "https://video.example/a", "ytdlp", container="mkv")
    assert job["options"] == {"container": "mkv"}
    db = sqlite3.connect(settings.db_path)
    saved = db.execute("SELECT options FROM jobs WHERE id = ?", (job["id"],)).fetchone()[0]
    db.close()
    assert saved == '{"container": "mkv"}'
    manager = client.app.state.services.manager
    assert put(client, "ytdlp", "--format-sort res:480\n--embed-metadata\n").status_code == 200
    options = client.portal.call(_options, manager, job["id"])
    assert (options["container"], options["quality"]) == ("mkv", "480")
    assert (options["embed_metadata"], options["embed_thumbnail"]) == (True, False)


async def _options(manager, job_id: str) -> dict[str, Any]:
    return manager.options(await manager.get_job(job_id))


@pytest.mark.skipif(os.geteuid() == 0, reason="root can write anywhere")
def test_a_folder_that_cant_be_written_to(client, settings):
    folder = settings.config_dir / "yt-dlp"
    folder.chmod(0o500)
    try:
        assert listed(client, "ytdlp")["writable"] is False
        answer = put(client, "ytdlp", "--no-mtime\n")
        assert answer.status_code == 403, answer.text
    finally:
        folder.chmod(0o700)
