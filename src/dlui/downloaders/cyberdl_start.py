"""Starts cyberdrop-dl for dl-ui, in cyberdrop-dl's own Python: with the user's plugins, and with
what dl-ui needs of it that its options don't have.

    python -I cyberdl_start.py [SPEC]

SPEC is a JSON file, gone once it's read (a command line is anyone's to read, and a link may have a
password in it):

- ``args``: cyberdrop-dl's own
- ``plugins``: the user's (a folder): each ``*.py`` there is loaded first, by name
- ``given``: the user's cookies file, if there's one (its settings say so too)
- ``jar``: a file for the other cookies it has by the end, as curl reads them: sites may ask for
  theirs with the links it found
- ``config``: the user's config file for this run, to have what other ones (``over``: a proxy
  profile's) say in place of what it does

Without SPEC, it says which cyberdrop-dl it is, and the sites it knows.

What it changes (``CHANGES``) is cyberdrop-dl's own code as it's loaded, so a newer one may have no
place for it: that's said then, and left out.
"""

from __future__ import annotations

import asyncio
import contextlib
import importlib.util
import io
import json
import sys
import traceback
from collections.abc import Callable
from pathlib import Path
from typing import Any

# What dl-ui puts in a listed file's ``extra_info``: why its link alone won't do
MARK = "dlui"
OWN = "cyberdrop-dl downloads this itself (a stream or encrypted file), not by a link"


def log(text: str) -> None:
    print(text, file=sys.stderr, flush=True)


# --- what dl-ui changes of it --------------------------------------------------------------------


def _replace(owner: Any, name: str, made: Callable[[Any], Any]) -> None:
    """``name`` of a class or module as ``made`` makes it of what it was."""
    setattr(owner, name, made(vars(owner)[name]))


def names(spec: dict[str, Any]) -> None:
    """A file's name is its own: with an extension cyberdrop-dl has never heard of, or none, which
    it takes for a video's (``LICENSE.mp4``). Nor does it leave out programs and scripts: nothing
    runs what's saved."""
    from cyberdrop_dl.crawlers import crawler
    from cyberdrop_dl.filepath import Filename

    def named(was: classmethod) -> classmethod:
        def get_filename_and_ext(cls: type, filename: str, **kwargs: Any) -> Filename:
            found = was.__func__(cls, filename, **kwargs)
            assumed = kwargs.get("assume_ext", ".mp4") or ""
            if not assumed or filename.strip().lower().endswith(assumed):
                return found
            if found.name.endswith(bare := Path(filename).suffix.lower()) and bare:
                return found
            name = found.name.removesuffix(assumed)
            return Filename(name, Path(name).suffix)

        return classmethod(get_filename_and_ext)

    _replace(crawler.Crawler, "get_filename_and_ext", named)
    _replace(crawler, "check_dangerous_filename", lambda was: lambda filename: None)


def links(spec: dict[str, Any]) -> None:
    """Nothing's downloaded (nor is a stream's list of parts). A link that it asks for only as a
    download starts, it asks for as the file's listed; a file that its link alone won't get is
    marked."""
    from cyberdrop_dl.crawlers.crawler import Crawler
    from cyberdrop_dl.downloader.http import Downloader

    def made(was: Callable) -> Callable:
        async def _download(self: Any, media_item: Any, streams: Any, **kwargs: Any) -> None:
            if streams is not None or type(self.downloader) is not Downloader:
                media_item.extra_info[MARK] = OWN
            elif callable(media_item.debrid_url):
                try:
                    await media_item.resolve()
                except Exception as exc:
                    media_item.extra_info[MARK] = f"could not get the file's link: {exc}"
            await was(self, media_item, streams, **kwargs | {"skip": True})

        return _download

    _replace(Crawler, "_download", made)


def cookies(spec: dict[str, Any]) -> None:
    """The cookies that sites set are kept."""
    from cyberdrop_dl.network.http import HTTPClient

    def made(was: Callable) -> Callable:
        async def __aexit__(self: Any, *exc: Any) -> None:
            jar = Path(spec["jar"])
            text = netscape(self.cookies, spec["given"])
            await asyncio.to_thread(jar.write_text, text, "utf-8")
            await was(self, *exc)

        return __aexit__

    _replace(HTTPClient, "__aexit__", made)


def netscape(jar: Any, given: str | None) -> str:
    """aiohttp's cookies as curl reads them, each for as long as the job uses them; but those in
    the file it was ``given``, which curl has too: no more copies of that than need be."""
    theirs = set()
    for line in Path(given).read_text("utf-8", "replace").splitlines() if given else ():
        if len(field := line.removeprefix("#HttpOnly_").split("\t")) == 7:
            theirs.add((field[0].lstrip(".").lower(), field[2], field[5], field[6]))
    # Those that are their host's alone, not its subdomains' (did aiohttp not say: all of them)
    hosts = getattr(jar, "host_only_cookies", None)
    own = {(key[0], key[-1]) for key in hosts or ()}  # (their domain, path and name)
    lines = ["# Netscape HTTP Cookie File"]
    for cookie in jar:
        domain = cookie["domain"].lstrip(".")
        alone = hosts is None or (domain, cookie.key) in own
        fields = [
            domain if alone else f".{domain}",
            "FALSE" if alone else "TRUE",
            cookie["path"] or "/",
            "TRUE" if cookie["secure"] else "FALSE",
            "0",
            cookie.key,
            cookie.value,
        ]
        if (domain, fields[2], cookie.key, cookie.value) in theirs:
            continue
        if domain and not any(set("\t\r\n\0") & set(field) for field in fields):
            lines.append("\t".join(fields))
    return "\n".join(lines) + "\n"


def apart(spec: dict[str, Any]) -> None:
    """A site gets its own cookies alone. cyberdrop-dl gives those it has, of every site, to the
    client that poses as a browser (some sites let nothing else in) without saying whose they are
    too, and that sends such to any site."""
    from cyberdrop_dl.network.http import HTTPClient

    def made(was: Callable) -> Callable:
        def _create_curl_session(self: Any) -> Any:
            session = was(self)
            jar = session.cookies.jar
            for cookie in [cookie for cookie in jar if not cookie.domain]:
                jar.clear(cookie.domain, cookie.path, cookie.name)
            return session

        return _create_curl_session

    _replace(HTTPClient, "_create_curl_session", made)


CHANGES = (names, links, cookies, apart)


# --- the user's plugins --------------------------------------------------------------------------


def load(folder: str) -> None:
    """Each a module of its own; one that fails is said so, and the rest go on."""
    for path in sorted(Path(folder).glob("*.py")):
        spec = importlib.util.spec_from_file_location(f"dlui_plugin_{path.stem}", path)
        assert spec and spec.loader
        sys.modules[spec.name] = module = importlib.util.module_from_spec(spec)
        try:
            spec.loader.exec_module(module)
        except Exception:
            del sys.modules[spec.name]
            log(f"Plugin {path.name} failed:\n{traceback.format_exc()}")


# --- running it -----------------------------------------------------------------------------------


def about() -> dict[str, Any]:
    """Its version; and the sites it knows, each part of a host's name that it knows one by with
    the site's name."""
    from cyberdrop_dl import __version__
    from cyberdrop_dl.__main__ import main as cyberdrop_dl

    sites = {}
    try:
        with contextlib.redirect_stdout(io.StringIO()) as said, contextlib.suppress(SystemExit):
            cyberdrop_dl(["show", "--json"])
        known = said.getvalue()
        for name, site in json.loads(known[known.index("{") :]).items():
            sites |= dict.fromkeys(site["scrape_mapper_keys"], name)
    except Exception:
        log(traceback.format_exc())
    return {"version": __version__, "sites": sites}


def merge(config: Path, over: list[str]) -> None:
    """Config files, each laid over the one before, as one."""
    if not over:
        return

    import yaml

    def laid(under: Any, top: Any) -> Any:
        if not (isinstance(under, dict) and isinstance(top, dict)):
            return top
        return under | {key: laid(under.get(key), value) for key, value in top.items()}

    said: Any = {}
    for path in [str(config), *over]:
        said = laid(said, yaml.safe_load(Path(path).read_text("utf-8")) or {})
    config.write_text(yaml.safe_dump(said), "utf-8")


def main(argv: list[str]) -> None:
    if len(argv) < 2:
        return print(json.dumps(about()), flush=True)
    spec = json.loads(Path(argv[1]).read_text("utf-8"))
    Path(argv[1]).unlink()
    for change in CHANGES:
        try:
            change(spec)
        except (AttributeError, ImportError, KeyError) as exc:
            log(
                "this cyberdrop-dl version is not compatible with dl-ui "
                f"({change.__name__}: {exc!r})"
            )
            if change is apart and spec["given"]:
                sys.exit("no cookies file given: it might send all cookies to any site")
    load(spec["plugins"])
    merge(Path(spec["config"]), spec["over"])

    from cyberdrop_dl.__main__ import main as cyberdrop_dl

    cyberdrop_dl(spec["args"])


if __name__ == "__main__":
    main(sys.argv)
