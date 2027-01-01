"""Plugin editor API (api/plugins.py): listing, reading, validated writes and deletes, limited to
the tool's own plugin files and never through a symlink."""

from __future__ import annotations

import contextlib
import json
import os
import re
import shutil
import subprocess
import zipfile
from collections.abc import Iterator
from pathlib import Path

import pytest

MODULE = '"""attic.example\'s albums."""\n\nVALUE = 1\n'
PLUGIN = {
    "name": "Crate",
    "links": "^https?://crate\\.example/",
    "pages": "^https?://crate\\.example/",
}
LINE = re.compile(r"\(line (\d+)\)$")  # The line number the editor marks (NAMED_LINE, plugins.js)


def line_of(message: str) -> int | None:
    found = LINE.search(message)
    return int(found[1]) if found else None


def listed(client, tool: str) -> dict:
    answer = client.get(f"/api/tools/{tool}/plugins")
    assert answer.status_code == 200, answer.text
    return answer.json()


def test_a_tools_plugins_are_written_read_and_deleted(client, settings):
    """A plugin is created (along with its folder), read back, replaced and deleted; the tools are
    republished each time, so Settings' list follows."""
    folder = settings.config_dir / "gallery-dl" / "plugins"
    assert listed(client, "gallerydl") == {
        "folder": "gallery-dl/plugins",
        "writable": True,
        "language": "python",
        "files": [],
    }
    answer = client.put("/api/tools/gallerydl/plugins/attic.py", json={"text": MODULE})
    assert answer.status_code == 200, answer.text
    one = {"path": "attic.py", "plugin": "attic", "editable": True, "locked": None, "why": None}
    assert answer.json()["files"] == [one]
    assert (folder / "attic.py").read_text() == MODULE
    assert [f for f in os.listdir(folder) if f != "attic.py"] == []  # No temporary file left
    tools = {tool["id"]: tool for tool in client.get("/api/tools").json()}
    assert tools["gallerydl"]["plugins"] == ["attic"]
    assert client.get("/api/tools/gallerydl/plugins/attic.py").json() == {"text": MODULE}
    client.put("/api/tools/gallerydl/plugins/attic.py", json={"text": "VALUE = 2\n"})
    assert (folder / "attic.py").read_text() == "VALUE = 2\n"
    answer = client.delete("/api/tools/gallerydl/plugins/attic.py")
    assert answer.status_code == 200 and answer.json()["files"] == []
    assert not (folder / "attic.py").exists()
    assert client.delete("/api/tools/gallerydl/plugins/attic.py").status_code == 404
    assert client.get("/api/tools/gallerydl/plugins/attic.py").status_code == 404


def test_what_each_tool_takes(client):
    """Each tool's plugin kind; a tool without plugins has no plugin API."""
    kinds = {tool["id"]: tool["plugin_kind"] for tool in client.get("/api/tools").json()}
    assert kinds | {"dummy": None} == {
        "dummy": None,
        "curl": None,
        "cyberdl": "modules",
        "filehost": "hosts",
        "gallerydl": "modules",
        "megatools": None,
        "opendir": None,
        "ytdlp": "packages",
    }
    assert client.get("/api/tools/curl/plugins").status_code == 404
    assert client.get("/api/tools/nothing/plugins").status_code == 404


def test_what_isnt_one_isnt_written(client, settings):
    """Invalid plugins are rejected with 422, leaving the file as it was: Python that doesn't
    compile, invalid JSON, a plugin that isn't an object, a file over 1 MB. An error with a line
    number names it the way the editor reads it."""
    plugins = settings.config_dir / "cyberdrop-dl" / "plugins"
    client.put("/api/tools/cyberdl/plugins/shares.py", json={"text": MODULE})
    deep = "x = " + "(" * 2000 + ")" * 2000
    for text, line in (("VALUE = 1\ndef broken(:\n", 2), ("VALUE = 1\0\n", None), (deep, None)):
        answer = client.put("/api/tools/cyberdl/plugins/shares.py", json={"text": text})
        assert answer.status_code == 422, text
        assert line is None or line_of(answer.json()["detail"]) == line, answer.text
    assert (plugins / "shares.py").read_text() == MODULE
    plugins = settings.config_dir / "file-host" / "plugins"
    bad_step = json.dumps({**PLUGIN, "steps": [{"wait": r"\d+", "seconds": 30}]}, indent=2)
    unknown_key = json.dumps({**PLUGIN, "extra": True}, indent=2)
    for text, line in (
        ('{\n  "name": "Crate",\n  "links": \n}', 4),
        ("[]", None),
        ("{}", None),
        (unknown_key, 5),
        (bad_step, 8),
        (json.dumps({**PLUGIN, "notes": "x" * (1 << 20)}), None),
    ):
        answer = client.put("/api/tools/filehost/plugins/crate.example.json", json={"text": text})
        assert answer.status_code == 422, answer.text
        assert line is None or line_of(answer.json()["detail"]) == line, answer.text
    assert not (plugins / "crate.example.json").exists()
    # Live Python check endpoint: max size before compile, 204 when valid, 404 for hosts/no-plugin
    assert client.post("/api/tools/cyberdl/plugins/check", json={"text": MODULE}).status_code == 204
    bad_py = client.post("/api/tools/cyberdl/plugins/check", json={"text": "x = 1\ndef broken(:\n"})
    assert bad_py.status_code == 422 and line_of(bad_py.json()["detail"]) == 2
    huge_py = client.post(
        "/api/tools/cyberdl/plugins/check", json={"text": "def broken(:\n" + "#" * (1 << 20)}
    )
    assert huge_py.status_code == 422 and "exceeds" in huge_py.json()["detail"].lower()
    assert client.post("/api/tools/filehost/plugins/check", json={"text": "{}"}).status_code == 404
    assert client.post("/api/tools/curl/plugins/check", json={"text": ""}).status_code == 404


def test_only_its_own_files_by_their_names(client, settings):
    """Paths that aren't the tool's plugin files are refused, whatever exists there: another
    folder, a hidden file, another file type, an invalid module name. A new yt-dlp plugin must use
    the package layout, and its folders are created; a plugin is named by its host."""
    secret = settings.config_dir / "secret.py"
    secret.parent.mkdir(parents=True, exist_ok=True)
    secret.write_text("KEY = 1\n")
    # A client may resolve the dots itself; the request then goes to another route, which refuses it
    names = ("%2E%2E%2Fsecret.py", "..%2F..%2Fsecret.py", "../secret.py", "a/b.py", ".hidden.py")
    for name in (*names, "x.txt", "1x.py", "x.py/"):
        put = client.put(f"/api/tools/gallerydl/plugins/{name}", json={"text": MODULE})
        assert put.status_code in (405, 422), name
        assert client.get(f"/api/tools/gallerydl/plugins/{name}").status_code in (404, 405)
        assert client.delete(f"/api/tools/gallerydl/plugins/{name}").status_code in (404, 405)
    assert secret.read_text() == "KEY = 1\n"
    (settings.config_dir / "gallery-dl" / "plugins" / "dir.py").mkdir(parents=True)
    assert client.get("/api/tools/gallerydl/plugins/dir.py").status_code == 404  # Not a file
    assert (
        client.put("/api/tools/ytdlp/plugins/mine/x.py", json={"text": MODULE}).status_code == 422
    )
    path = "mine/yt_dlp_plugins/extractor/mine.py"
    folder = settings.config_dir / "yt-dlp" / "plugins"
    folder.mkdir(parents=True)
    (folder / "mine").write_text("")  # Where the package's folder goes
    assert client.put(f"/api/tools/ytdlp/plugins/{path}", json={"text": MODULE}).status_code == 403
    (folder / "mine").unlink()
    assert client.put(f"/api/tools/ytdlp/plugins/{path}", json={"text": MODULE}).status_code == 200
    assert (settings.config_dir / "yt-dlp" / "plugins" / path).read_text() == MODULE
    put = client.put(
        "/api/tools/filehost/plugins/crate.example.json", json={"text": json.dumps(PLUGIN)}
    )
    assert put.status_code == 200


def test_a_link_is_shown_but_neither_read_nor_written(client, settings, tmp_path):
    """A plugin that is a symlink, or inside a symlinked folder, is listed (the tool loads it) but
    read-only: reads, writes and deletes return 409, and the link's target stays as it was."""
    elsewhere = tmp_path / "elsewhere.py"
    elsewhere.write_text(MODULE)
    folder = settings.config_dir / "gallery-dl" / "plugins"
    folder.mkdir(parents=True)
    (folder / "linked.py").symlink_to(elsewhere)
    [linked] = listed(client, "gallerydl")["files"]
    assert (linked["path"], linked["editable"], linked["why"]) == ("linked.py", False, None)
    assert linked["locked"]  # With a reason
    assert client.get("/api/tools/gallerydl/plugins/linked.py").status_code == 409
    assert (
        client.put("/api/tools/gallerydl/plugins/linked.py", json={"text": "X = 1\n"}).status_code
        == 409
    )
    assert client.delete("/api/tools/gallerydl/plugins/linked.py").status_code == 409
    packages = settings.config_dir / "yt-dlp" / "plugins"
    (tmp_path / "pkg" / "yt_dlp_plugins" / "extractor").mkdir(parents=True)
    packages.mkdir(parents=True)
    (packages / "pkg").symlink_to(tmp_path / "pkg")
    path = "pkg/yt_dlp_plugins/extractor/new.py"
    assert client.put(f"/api/tools/ytdlp/plugins/{path}", json={"text": MODULE}).status_code == 409
    assert elsewhere.read_text() == MODULE
    assert not (tmp_path / "pkg" / "yt_dlp_plugins" / "extractor" / "new.py").exists()


def test_yt_dlps_packages(client, settings):
    """Each module in a yt-dlp package folder is an editable file; a packaged plugin (.zip) is
    listed but can't be read; deleting a package's last module removes its folders."""
    folder = settings.config_dir / "yt-dlp" / "plugins"
    within = folder / "mine" / "yt_dlp_plugins" / "extractor"
    within.mkdir(parents=True)
    (within / "a.py").write_text(MODULE)
    with zipfile.ZipFile(folder / "packed.zip", "w") as packed:
        packed.writestr("yt_dlp_plugins/extractor/b.py", MODULE)
    assert [(f["path"], f["plugin"], f["editable"]) for f in listed(client, "ytdlp")["files"]] == [
        ("mine/yt_dlp_plugins/extractor/a.py", "mine", True),
        ("packed.zip", "packed", False),
    ]
    assert client.get("/api/tools/ytdlp/plugins/packed.zip").status_code == 422
    assert (
        client.delete("/api/tools/ytdlp/plugins/mine/yt_dlp_plugins/extractor/a.py").status_code
        == 200
    )
    assert os.listdir(folder) == ["packed.zip"]


def test_each_as_the_tool_finds_it(client, settings):
    """The editor lists every plugin the tool loads, matching Settings' count, whatever its name: a
    yt-dlp package folder or archive not named like a module (its modules editable, the archive
    listed read-only), and a module or plugin with a hyphen, a space or a # in its name (requested
    URL-encoded)."""
    packages = settings.config_dir / "yt-dlp" / "plugins"
    within = packages / "vimeo-player" / "yt_dlp_plugins" / "extractor"
    within.mkdir(parents=True)
    (within / "vimeo_player.py").write_text(MODULE)
    with zipfile.ZipFile(packages / "crate-cookies.zip", "w") as packed:
        packed.writestr("yt_dlp_plugins/extractor/crate.py", MODULE)
    modules = settings.config_dir / "gallery-dl" / "plugins"
    modules.mkdir(parents=True)
    (modules / "attic-example.py").write_text(MODULE)
    (modules / "crate #2.py").write_text(MODULE)
    plugins = settings.config_dir / "file-host" / "plugins"
    plugins.mkdir(parents=True)
    (plugins / "crate example.json").write_text(json.dumps(PLUGIN))
    tools = {tool["id"]: tool for tool in client.get("/api/tools").json()}
    for tool in ("ytdlp", "gallerydl", "filehost"):
        files = listed(client, tool)["files"]
        assert sorted({f["plugin"] for f in files}) == sorted(tools[tool]["plugins"]), tool
        assert tools[tool]["plugins"], tool
    editable = {f["path"]: f["editable"] for f in listed(client, "ytdlp")["files"]}
    assert editable == {
        "crate-cookies.zip": False,
        "vimeo-player/yt_dlp_plugins/extractor/vimeo_player.py": True,
    }
    assert client.get("/api/tools/ytdlp/plugins/crate-cookies.zip").status_code == 422
    for tool, name in (("gallerydl", "crate%20%232.py"), ("filehost", "crate%20example.json")):
        text = client.get(f"/api/tools/{tool}/plugins/{name}").json()["text"]
        put = client.put(f"/api/tools/{tool}/plugins/{name}", json={"text": text})
        assert put.status_code == 200, (tool, put.text)
    path = "vimeo-player/yt_dlp_plugins/extractor/vimeo_player.py"
    put = client.put(f"/api/tools/ytdlp/plugins/{path}", json={"text": f"{MODULE}MORE = 2\n"})
    assert put.status_code == 200, put.text
    assert (packages / path).read_text() == f"{MODULE}MORE = 2\n"


def test_why_one_isnt_loaded(client, settings, monkeypatch):
    """Each file says why the tool doesn't load it: Python that doesn't compile (written outside
    the editor), an invalid plugin, or upstream bugs fixed in the installed version. The tools'
    loaded_plugins has only the plugins that load (a yt-dlp package loads only if all its modules
    compile)."""
    modules = settings.config_dir / "gallery-dl" / "plugins"
    modules.mkdir(parents=True)
    (modules / "broken.py").write_text("VALUE = 1\ndef broken(:\n")
    (modules / "fixed.py").write_text(MODULE)
    (modules / "loaded.py").write_text(MODULE)
    svc = client.app.state.services
    notes = {"gallerydl": {"fixed": {"issues": [], "fixed_in": "1.33.0"}}}
    monkeypatch.setattr(svc.upstream, "notes", lambda found: notes)
    why = {f["path"]: f["why"] for f in listed(client, "gallerydl")["files"]}
    assert line_of(why["broken.py"]) == 2
    assert "1.33.0" in why["fixed.py"]
    package = settings.config_dir / "yt-dlp" / "plugins" / "mine" / "yt_dlp_plugins" / "extractor"
    package.mkdir(parents=True)
    (package / "fine.py").write_text(MODULE)
    (package / "worse.py").write_text("def worse(:\n")
    assert why["loaded.py"] is None
    client.put("/api/tools/filehost/plugins/crate.example.json", json={"text": json.dumps(PLUGIN)})
    (settings.config_dir / "file-host" / "plugins" / "nameless.json").write_text('{"links": "x"}')
    why = {f["path"]: f["why"] for f in listed(client, "filehost")["files"]}
    assert why["crate.example.json"] is None and why["nameless.json"], why
    tools = {tool["id"]: tool for tool in client.get("/api/tools").json()}
    assert [(tools[t]["plugins"], tools[t]["loaded_plugins"]) for t in ("gallerydl", "ytdlp")] == [
        (["broken", "fixed", "loaded"], ["loaded"]),
        (["mine"], []),
    ]
    assert tools["filehost"]["loaded_plugins"] == ["crate.example"]


def test_one_that_isnt_text_to_edit(client, settings, monkeypatch):
    """Files that aren't UTF-8, are over 1 MB or can't be read are listed read-only, with a
    reason. A non-UTF-8 file with a coding declaration still loads; one without doesn't, nor does
    an unreadable one. A UTF-8 byte order mark is stripped on read and not written back; the file
    loads either way."""
    folder = settings.config_dir / "gallery-dl" / "plugins"
    folder.mkdir(parents=True)
    (folder / "latin.py").write_bytes(b"# coding: latin-1\nNAME = '\xe9'\n")
    (folder / "mangled.py").write_bytes(b"NAME = '\xe9'\n")
    (folder / "big.py").write_bytes(b"#" * (1 << 20) + b"\n")
    (folder / "bom.py").write_bytes(b"\xef\xbb\xbfVALUE = 1\n")
    (folder / "secret.py").write_text(MODULE)
    real = os.open

    def refused(path, *args, **kwargs):  # A file dl-ui may not read, even as root
        if str(path).endswith("secret.py"):
            raise PermissionError(13, "Permission denied")
        return real(path, *args, **kwargs)

    monkeypatch.setattr(os, "open", refused)
    files = {f["path"]: f for f in listed(client, "gallerydl")["files"]}
    for name in ("latin.py", "mangled.py", "big.py", "secret.py"):
        assert files[name]["editable"] is False and files[name]["locked"], name
        assert client.get(f"/api/tools/gallerydl/plugins/{name}").status_code in (403, 422), name
    assert files["latin.py"]["why"] is None and files["big.py"]["why"] is None
    assert files["mangled.py"]["why"] and files["secret.py"]["why"]
    bom = files["bom.py"]
    assert (bom["editable"], bom["locked"], bom["why"]) == (True, None, None)
    text = client.get("/api/tools/gallerydl/plugins/bom.py").json()["text"]
    assert text == "VALUE = 1\n"
    put = client.put("/api/tools/gallerydl/plugins/bom.py", json={"text": f"{text}MORE = 2\n"})
    assert put.status_code == 200, put.text
    assert (folder / "bom.py").read_bytes() == b"VALUE = 1\nMORE = 2\n"


@contextlib.contextmanager
def unwritable(folder: Path) -> Iterator[None]:
    """Make ``folder`` unwritable for the duration, as a read-only mount would: by its mode, or for
    root (which ignores the mode) by making it immutable."""
    if os.geteuid() == 0:
        if not shutil.which("chattr"):
            pytest.skip("root, without chattr")
        subprocess.run(["chattr", "+i", folder], check=True)
        try:
            yield
        finally:
            subprocess.run(["chattr", "-i", folder], check=True)
    else:
        folder.chmod(0o555)
        try:
            yield
        finally:
            folder.chmod(0o755)


def test_a_folder_that_cant_be_written_to(client, settings):
    """An unwritable plugin folder (a read-only mount, say) is reported as such, and writes and
    deletes fail with 403."""
    folder = settings.config_dir / "gallery-dl" / "plugins"
    folder.mkdir(parents=True)
    (folder / "attic.py").write_text(MODULE)
    with unwritable(folder):
        assert listed(client, "gallerydl")["writable"] is False
        put = client.put("/api/tools/gallerydl/plugins/attic.py", json={"text": "X = 1\n"})
        assert put.status_code == 403
        assert client.delete("/api/tools/gallerydl/plugins/attic.py").status_code == 403
    assert (folder / "attic.py").read_text() == MODULE
    assert listed(client, "gallerydl")["writable"] is True
