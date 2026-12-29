"""Plugins' upstream bugs (dlui.downloaders.upstream): a plugin names the issue it works
around; once the tool installed has it fixed, the plugin isn't loaded, and Settings strikes it
through."""

from __future__ import annotations

import json
import threading
import time
import zipfile
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from dlui.downloaders import RunContext, default_registry, upstream
from dlui.downloaders.base import given_plugins, skipped_plugins
from dlui.downloaders.gallerydl import GalleryDl, plugin_modules
from dlui.downloaders.ytdlp import plugin_entries
from dlui.jail import sandbox
from tests.conftest import wait_job
from tests.test_integration import YTDLP_PLUGIN, queue

ISSUE = "https://github.com/yt-dlp/yt-dlp/issues/17631"


class _Api(BaseHTTPRequestHandler):
    """GitHub's API, as the test has it say (``routes``: path -> status, JSON)."""

    def do_GET(self) -> None:
        self.server.asked.append(self.path)
        status, body = self.server.routes.get(self.path, (404, {"message": "Not Found"}))
        data = json.dumps(body).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def log_message(self, *args) -> None:
        pass


@pytest.fixture
def api(monkeypatch) -> Iterator[ThreadingHTTPServer]:
    server = ThreadingHTTPServer(("127.0.0.1", 0), _Api)
    server.routes, server.asked = {}, []
    threading.Thread(target=server.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{server.server_address[1]}"
    monkeypatch.setattr(upstream, "API", {"github.com": base, "codeberg.org": f"{base}/cb"})
    yield server
    server.shutdown()
    server.server_close()


def test_the_issues_a_plugin_names(tmp_path):
    """A line of a plugin's source, ``# dl-ui: until <issue>`` (GitHub's or Codeberg's), in any
    of its files: a folder's, an archive's, or the file it is. Each once, as they come."""
    package = tmp_path / "pkg" / "yt_dlp_plugins" / "extractor"
    package.mkdir(parents=True)
    (package / "a.py").write_text(f"# dl-ui: until {ISSUE}\nx = 1  # dl-ui: until {ISSUE}0\n")
    (package / "b.py").write_text(
        "  #dl-ui:  until https://codeberg.org/mikf/gallery-dl/issues/12\n"
        f"# dl-ui: until {ISSUE}\n"
        "# dl-ui: until https://example.com/a/b/issues/1\n"
        f"# dl-ui: until {ISSUE}/comments\n"
    )
    assert upstream.issues_in(tmp_path / "pkg") == [
        ISSUE,
        "https://codeberg.org/mikf/gallery-dl/issues/12",
    ]
    with zipfile.ZipFile(tmp_path / "packed.zip", "w") as packed:
        packed.writestr("yt_dlp_plugins/extractor/c.py", f"# dl-ui: until {ISSUE}\n")
    assert upstream.issues_in(tmp_path / "packed.zip") == [ISSUE]
    (tmp_path / "plain.py").write_text("# nothing to say\n")
    assert upstream.issues_in(tmp_path / "plain.py") == []


def test_a_plugin_is_left_out_while_its_bugs_are_all_fixed(tmp_path):
    """Fixed: its issues all closed as completed by the date of the commit that the installed
    release is tagged on ("<version>" or "v<version>"). Not otherwise: one of them open, closed
    as not planned (no date it's fixed), or after; a release not tagged there, or not known."""
    reg = default_registry()
    reg.versions = {"ytdlp": "2026.12.12", "gallerydl": "1.32.22"}
    config = tmp_path / "config"
    for name, issues in (("one", [ISSUE]), ("two", [ISSUE, f"{ISSUE}0"]), ("none", [])):
        found = config / "yt-dlp" / "plugins" / name / "yt_dlp_plugins" / "extractor"
        found.mkdir(parents=True)
        (found / "x.py").write_text("".join(f"# dl-ui: until {issue}\n" for issue in issues))
    (config / "gallery-dl" / "plugins").mkdir(parents=True)
    cb = "https://codeberg.org/mikf/gallery-dl/issues/9"
    (config / "gallery-dl" / "plugins" / "mod.py").write_text(f"# dl-ui: until {cb}\n")
    watch = upstream.Upstream(reg, None, config)
    found = watch.plugins()
    assert found == {
        "ytdlp": {"one": [ISSUE], "two": [ISSUE, f"{ISSUE}0"]},
        "gallerydl": {"mod": [cb]},
    }
    assert watch.skipped(found) == {}  # (nothing known yet)
    watch.issues = {
        ISSUE: {"fixed_at": "2026-12-10T00:00:00+00:00"},
        f"{ISSUE}0": {"fixed_at": None},  # (open, or closed as not planned)
        cb: {"fixed_at": "2026-12-01T00:00:00+00:00"},
    }
    assert watch.skipped(found) == {}  # (the releases' dates not known)
    watch.releases = {
        "github.com/yt-dlp/yt-dlp@2026.12.12": "2026-12-12T22:00:00+00:00",
        "codeberg.org/mikf/gallery-dl@1.32.22": None,  # (no such tag: "v1.32.22")
        "codeberg.org/mikf/gallery-dl@v1.32.22": "2026-12-04T09:00:00+00:00",
    }
    assert watch.skipped(found) == {"ytdlp": ["one"], "gallerydl": ["mod"]}
    notes = watch.notes(found)
    assert notes["ytdlp"]["one"] == {
        "issues": [{"url": ISSUE, "number": "17631"}],
        "fixed_in": "2026.12.12",
    }
    assert notes["ytdlp"]["two"]["fixed_in"] is None
    watch.issues[ISSUE]["fixed_at"] = "2026-12-13T00:00:00+00:00"  # (after the release)
    assert watch.skipped(found) == {"gallerydl": ["mod"]}
    reg.versions["gallerydl"] = None  # (not installed)
    assert watch.skipped(found) == {}


def test_the_plugins_given_leave_out_those_skipped(tmp_path):
    """The tools' runs load their user's plugins folder; with some skipped, a folder of links to
    the others, made by dl-ui where the tools can't write (once for each set of them). gallery-dl's
    yt-dlp gets a home of its own then: yt-dlp's plugins (those given), and its config."""
    config = tmp_path / "config"
    plugins = config / "yt-dlp" / "plugins"
    for name in ("keep", "skip"):
        (plugins / name / "yt_dlp_plugins" / "extractor").mkdir(parents=True)
    with zipfile.ZipFile(plugins / "packed.zip", "w") as packed:
        packed.writestr("yt_dlp_plugins/extractor/p.py", "")
    (config / "yt-dlp" / "config").write_text("--no-mtime\n")
    assert given_plugins("ytdlp", plugins, plugin_entries, config) == plugins
    ctx = RunContext(
        url="https://x",
        download_dir=tmp_path / "d",
        config_dir=config,
        job_dir=tmp_path,
        proxy=None,
    )
    assert GalleryDl().environment(ctx) == {"XDG_CONFIG_HOME": str(config)}
    (config / "cache" / "plugins").mkdir(parents=True)
    (config / "cache" / "plugins" / "skipped.json").write_text('{"ytdlp": ["skip", "gone"]}')
    assert skipped_plugins(config, "ytdlp") == {"skip", "gone"} and not skipped_plugins(config, "x")
    given = given_plugins("ytdlp", plugins, plugin_entries, config)
    assert given.parent == config / "cache" / "plugins" and given.name.startswith("ytdlp-")
    assert sorted(p.name for p in given.iterdir()) == ["keep", "packed.zip"]
    assert (given / "keep").resolve() == (plugins / "keep").resolve()
    assert plugin_entries(given).keys() == {"keep", "packed"}  # (as yt-dlp finds them there)
    assert given_plugins("ytdlp", plugins, plugin_entries, config) == given  # (made once)
    home = Path(GalleryDl().environment(ctx)["XDG_CONFIG_HOME"])
    assert (home / "yt-dlp" / "plugins").resolve() == given.resolve()
    assert (home / "yt-dlp" / "config").read_text() == "--no-mtime\n"
    modules = config / "gallery-dl" / "plugins"
    modules.mkdir(parents=True)
    (modules / "a.py").write_text("")
    (modules / "b.py").write_text("")
    (config / "cache" / "plugins" / "skipped.json").write_text('{"gallerydl": ["a"]}')
    given = given_plugins("gallerydl", modules, plugin_modules, config)
    assert [p.name for p in given.iterdir()] == ["b.py"]
    assert given_plugins("ytdlp", plugins, plugin_entries, config) == plugins
    for tool, reads in (("ytdlp", True), ("gallerydl", True), ("curl", False)):
        ctx.tool = tool
        read = sandbox.tools_jail(ctx, "a test").read
        assert (config / "cache" / "plugins" in read) == reads


def test_the_tools_asked_for_look_at_issues_not_asked_about(client, settings, monkeypatch):
    """As Settings opens (``GET /api/tools``), the issues that plugins name are looked at if any
    wasn't asked about yet (a plugin just added, say); not again once they all were."""
    svc = client.app.state.services
    looked: list[bool] = []
    monkeypatch.setattr(svc.upstream, "look", lambda: looked.append(True))
    client.get("/api/tools")
    assert looked == []  # (none named)
    plugins = settings.config_dir / "gallery-dl" / "plugins"
    plugins.mkdir(parents=True)
    (plugins / "mine.py").write_text(f"# dl-ui: until {ISSUE}\n")
    client.get("/api/tools")
    assert looked == [True]
    svc.upstream.issues[ISSUE] = {"state": "open", "checked": "2026-12-29T00:00:00+00:00"}
    client.get("/api/tools")
    assert looked == [True]


def test_a_plugin_fixed_upstream_isnt_loaded(client, settings, file_server, api):
    """A plugin of the user's names its issue: while that's open, yt-dlp loads it; fixed in the
    yt-dlp installed (closed as completed before its release's commit), it doesn't, and Settings
    doesn't list it among those loaded; reopened, it does again. dl-ui asks GitHub (here, a
    stand-in) by curl, Direct."""
    svc = client.app.state.services
    found = settings.config_dir / "yt-dlp" / "plugins" / "mine" / "yt_dlp_plugins" / "extractor"
    found.mkdir(parents=True)
    (found / "plugged_video.py").write_text(f"# dl-ui: until {ISSUE}\n{YTDLP_PLUGIN}")
    for _ in range(300):
        if version := svc.registry.versions.get("ytdlp"):
            break
        time.sleep(0.1)
    issue = "/repos/yt-dlp/yt-dlp/issues/17631"
    api.routes[issue] = (200, {"state": "open", "state_reason": None, "closed_at": None})
    loaded = {t["id"]: t["loaded_plugins"] for t in client.get("/api/tools").json()}
    assert loaded["ytdlp"] == ["mine"]  # (asks, as it isn't known)
    client.portal.call(svc.upstream.check)
    assert issue in api.asked
    loaded = {t["id"]: t["loaded_plugins"] for t in client.get("/api/tools").json()}
    assert loaded["ytdlp"] == ["mine"]
    job = wait_job(
        client, queue(client, file_server.url("/plugged-video/one"), "ytdlp")["id"], timeout=60
    )
    assert job["status"] == "completed" and job["title"] == "Plugged in"
    # Fixed: closed as completed, before the commit its release is tagged on
    api.routes[issue] = (
        200,
        {"state": "closed", "state_reason": "completed", "closed_at": "2026-01-01T00:00:00Z"},
    )
    commit = {"commit": {"committer": {"date": "2026-01-02T00:00:00Z"}}}
    api.routes[f"/repos/yt-dlp/yt-dlp/commits/{version}"] = (200, commit)
    client.portal.call(svc.upstream.check, True)
    tools = {t["id"]: t for t in client.get("/api/tools").json()}
    assert (tools["ytdlp"]["plugins"], tools["ytdlp"]["loaded_plugins"]) == (["mine"], [])
    assert skipped_plugins(settings.config_dir, "ytdlp") == {"mine"}
    job = wait_job(
        client, queue(client, file_server.url("/plugged-video/two"), "ytdlp")["id"], timeout=60
    )
    log = client.get(f"/api/jobs/{job['id']}/log").text
    assert job["status"] == "failed" and "Plugged in" not in log, log
    assert "/cache/plugins/ytdlp-" in log  # (its plugins: the others)
    # Reopened: loaded again (the release's date is known: not asked again)
    api.routes[issue] = (200, {"state": "open", "state_reason": "reopened", "closed_at": None})
    asked = len(api.asked)
    client.portal.call(svc.upstream.check, True)
    assert api.asked[asked:] == [issue]
    assert skipped_plugins(settings.config_dir, "ytdlp") == frozenset()
    loaded = {t["id"]: t["loaded_plugins"] for t in client.get("/api/tools").json()}
    assert loaded["ytdlp"] == ["mine"]
    job = wait_job(
        client, queue(client, file_server.url("/plugged-video/six"), "ytdlp")["id"], timeout=60
    )
    assert job["status"] == "completed", client.get(f"/api/jobs/{job['id']}/log").text
