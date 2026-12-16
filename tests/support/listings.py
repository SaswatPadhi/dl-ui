"""Open directories for the test file server: one folder tree, listed under ``/od/<flavor>/`` as
each server lists folders (nginx, Apache's three styles, lighttpd, Python, Caddy, miniserve, and a
page of a template of its own), and as an S3 bucket under ``/s3/``.

The flavors' markup is the servers' own, as captured (nginx 1.24, Apache 2.4, lighttpd 1.4.74,
Python 3.13: ``tests/support/captured/``) or as their templates have it (Caddy 2, miniserve)."""

from __future__ import annotations

import html
from dataclasses import dataclass
from typing import Any
from urllib.parse import quote, unquote

DATE = "17-Jan-2024 10:00"

# The tree: a file is its size, or what it is ("video", "picture:<color>", "gone": listed but
# not there); a folder (its name ending with "/") a dict, or ".." (a link to its parent: a loop).
TREE: dict[str, Any] = {
    "a b.txt": 6,
    "big.bin": 300_000,
    "ünï.txt": 3,
    "q?.txt": 2,
    "100%.bin": 4,
    "empty.txt": 0,
    "pics/": {"red.png": "picture:red", "blue.png": "picture:blue"},
    "sub/": {
        "v.mp4": "video",
        "gone.bin": "gone",
        "deep/": {"x.bin": 1000, "d3/": {"d4/": {"d5/": {"d6/": {"leaf.bin": 10}}}}},
        "loop/": "..",
    },
    "nothing/": {},
}
FLAVORS = (
    "nginx",
    "apache",
    "apache-pre",
    "apache-list",
    "lighttpd",
    "python",
    "caddy",
    "miniserve",
    "custom",
)
# The bucket: two keys a page (to page through), a folder's marker, a key that can't be a path
BUCKET = (
    ("docs/", 0),
    ("docs/c d.txt", 5),
    ("photos/2024/b.bin", 2000),
    ("photos/a.png", "picture:green"),
    ("top.txt", 7),
    ("x/../evil.txt", 3),
)
_BUCKET_PAGE = 2


@dataclass
class Found:
    kind: str  # "folder", "file", "redirect", "missing"
    path: str  # its path from the flavor's top, as asked for ("" is the top)
    entries: dict[str, Any] | None = None  # a folder's
    what: Any = None  # a file's


def find(path: str) -> Found:
    """What's at ``path`` (escapes undone) in the tree: a folder (one asked for without its slash:
    a redirect to it), a file, or nothing."""
    parts = path.split("/")
    chain: list[dict[str, Any]] = [TREE]  # the folders down to here
    for n, part in enumerate(parts):
        last = n == len(parts) - 1
        node = chain[-1]
        if last and part == "":
            return Found("folder", path, node)
        if f"{part}/" in node:
            child = node[f"{part}/"]
            chain.append(chain[-2] if child == ".." else child)  # (a link to its parent's parent)
            if last:
                return Found("redirect", path)
            continue
        if last and part in node:
            return Found("file", path, what=node[part])
        return Found("missing", path)
    return Found("missing", path)


def page(flavor: str, top: str, path: str, entries: dict[str, Any]) -> bytes:
    """A folder's listing, as ``flavor`` lists one (``top``: the flavor's path, "/od/nginx/")."""
    shown = top + path  # the folder's path, as a server shows it (its escapes undone)
    rows = sorted(entries.items(), key=lambda kv: (not kv[0].endswith("/"), kv[0]))
    render = {
        "nginx": _nginx,
        "apache": _apache_table,
        "apache-pre": _apache_pre,
        "apache-list": _apache_list,
        "lighttpd": _lighttpd,
        "python": _python,
        "caddy": _caddy,
        "miniserve": _miniserve,
        "custom": _custom,
    }[flavor]
    return render(shown, rows).encode()


def content(what: Any) -> bytes | None:
    """A file's bytes, where they aren't generated from its name (a video's, a picture's)."""
    from tests.support.servers import picture, video  # (which serves these)

    if what == "video":
        return video(2)
    if isinstance(what, str) and what.startswith("picture:"):
        return picture(what.split(":", 1)[1], (64, 48))
    return None


def _size(what: Any) -> int:
    if isinstance(what, int):
        return what
    data = content(what)
    return len(data) if data is not None else 1000


def _href(name: str) -> str:
    return quote(name, safe="/")


def _nginx(shown: str, rows: list[tuple[str, Any]]) -> str:
    out = [f"<html>\n<head><title>Index of {html.escape(shown)}</title></head>\n<body>\n"]
    out.append(f'<h1>Index of {html.escape(shown)}</h1><hr><pre><a href="../">../</a>\n')
    for name, what in rows:
        size = "-" if name.endswith("/") else str(_size(what))
        text = html.escape(name)
        out.append(f'<a href="{_href(name)}">{text}</a>{" " * (51 - len(name))}{DATE}{size:>20}\n')
    return "".join(out) + "</pre><hr></body>\n</html>\n"


def _apache_table(shown: str, rows: list[tuple[str, Any]]) -> str:
    title = html.escape(shown.rstrip("/") or "/")
    out = ['<!DOCTYPE HTML PUBLIC "-//W3C//DTD HTML 3.2 Final//EN">\n<html>\n <head>\n']
    out.append(f"  <title>Index of {title}</title>\n </head>\n <body>\n<h1>Index of {title}</h1>\n")
    out.append('  <table>\n   <tr><th valign="top">&nbsp;</th><th><a href="?C=N;O=D">Name</a></th>')
    out.append('<th><a href="?C=M;O=A">Last modified</a></th><th><a href="?C=S;O=A">Size</a></th>')
    out.append('<th><a href="?C=D;O=A">Description</a></th></tr>\n')
    parent = shown.rstrip("/").rsplit("/", 1)[0] + "/"
    out.append(
        f'<tr><td valign="top">&nbsp;</td><td><a href="{_href(parent)}">Parent Directory</a>'
    )
    out.append('</td><td>&nbsp;</td><td align="right">  - </td><td>&nbsp;</td></tr>\n')
    for name, what in rows:
        size = "  - " if name.endswith("/") else _apache_size(_size(what))
        out.append(f'<tr><td valign="top">&nbsp;</td><td><a href="{_href(name)}">')
        out.append(f'{html.escape(name)}</a></td><td align="right">2024-01-17 10:00  </td>')
        out.append(f'<td align="right">{size}</td><td>&nbsp;</td></tr>\n')
    return "".join(out) + "</table>\n</body></html>\n"


def _apache_size(size: int) -> str:
    """As Apache writes sizes: bytes under 1K, then 1.0K, 12K, 1.4M (rounded)."""
    if size < 1000:
        return f"{size:>3} "
    for unit in "KMG":
        size /= 1024  # type: ignore[assignment]
        if size < 9.95:
            return f"{size:.1f}{unit}"
        if size < 1000:
            return f"{round(size):>3}{unit}"
    return f"{round(size)}T"


def _apache_pre(shown: str, rows: list[tuple[str, Any]]) -> str:
    title = html.escape(shown.rstrip("/") or "/")
    out = [f"<html>\n <head>\n  <title>Index of {title}</title>\n </head>\n <body>\n"]
    out.append(f'<h1>Index of {title}</h1>\n<pre>      <a href="?C=N;O=D">Name</a>   ')
    out.append(' <a href="?C=M;O=A">Last modified</a>      <a href="?C=S;O=A">Size</a><hr>')
    parent = shown.rstrip("/").rsplit("/", 1)[0] + "/"
    out.append(f'      <a href="{_href(parent)}">Parent Directory</a>          -   \n')
    for name, what in rows:
        size = "  - " if name.endswith("/") else _apache_size(_size(what))
        out.append(f'      <a href="{_href(name)}">{html.escape(name)}</a>   2024-01-17 10:00')
        out.append(f"  {size}  \n")
    return "".join(out) + "<hr></pre>\n</body></html>\n"


def _apache_list(shown: str, rows: list[tuple[str, Any]]) -> str:
    title = html.escape(shown.rstrip("/") or "/")
    out = [f"<html>\n <head>\n  <title>Index of {title}</title>\n </head>\n <body>\n"]
    parent = shown.rstrip("/").rsplit("/", 1)[0] + "/"
    out.append(
        f'<h1>Index of {title}</h1>\n<ul><li><a href="{_href(parent)}"> Parent Directory</a></li>\n'
    )
    for name, _ in rows:
        out.append(f'<li><a href="{_href(name)}"> {html.escape(name)}</a></li>\n')
    return "".join(out) + "</ul>\n</body></html>\n"


def _lighttpd(shown: str, rows: list[tuple[str, Any]]) -> str:
    """lighttpd 1.4.74's: it links its files with a slash too (``big.bin/``), as its folders."""
    out = ["<!DOCTYPE html>\n<html>\n<head>\n", f"<title>Index of {html.escape(shown)}</title>\n"]
    out.append(f'</head>\n<body>\n<h2>Index of {html.escape(shown)}</h2>\n<div class="list">\n')
    out.append('<table summary="Directory Listing" cellpadding="0" cellspacing="0">\n')
    out.append('<thead><tr><th class="n">Name</th><th class="m">Last Modified</th>')
    out.append('<th class="s">Size</th><th class="t">Type</th></tr></thead>\n<tbody>\n')
    out.append('<tr class="d"><td class="n"><a href="../">..</a>/</td><td class="m">&nbsp;</td>')
    out.append('<td class="s">- &nbsp;</td><td class="t">Directory</td></tr>\n')
    for name, what in rows:
        bare = name.rstrip("/")
        cls, size, kind = (
            (' class="d"', "- &nbsp;", "Directory")
            if name.endswith("/")
            else ("", f"{max(_size(what) / 1024, 0.1):.1f}K", "application/octet-stream")
        )
        out.append(f'<tr{cls}><td class="n"><a href="{_href(bare)}/">{html.escape(bare)}</a>/</td>')
        out.append(f'<td class="m">2024-Jan-17 10:00:00</td><td class="s">{size}</td>')
        out.append(f'<td class="t">{kind}</td></tr>\n')
    return "".join(out) + '</tbody>\n</table>\n</div>\n<div class="foot">lighttpd/1.4.74</div>\n'


def _python(shown: str, rows: list[tuple[str, Any]]) -> str:
    out = ['<!DOCTYPE HTML>\n<html lang="en">\n<head>\n<meta charset="utf-8">\n']
    out.append(f"<title>Directory listing for {html.escape(shown)}</title>\n</head>\n<body>\n")
    out.append(f"<h1>Directory listing for {html.escape(shown)}</h1>\n<hr>\n<ul>\n")
    for name, what in rows:
        text = name[:-1] + "@" if what == ".." else name  # (a link to a folder: "@")
        out.append(f'<li><a href="{_href(name)}">{html.escape(text)}</a></li>\n')
    return "".join(out) + "</ul>\n<hr>\n</body>\n</html>\n"


def _caddy(shown: str, rows: list[tuple[str, Any]]) -> str:
    """Caddy 2's browse template: its title the folder's name, its canonical link its path."""
    name = shown.rstrip("/").rsplit("/", 1)[-1] or "/"
    out = [f"<!DOCTYPE html>\n<html>\n<head>\n<title>{html.escape(name)}</title>\n"]
    out.append(f'<link rel="canonical" href="{_href(shown)}" />\n<meta charset="utf-8">\n')
    out.append("</head>\n<body>\n<header><h1>")
    crumb = "/"
    out.append('<a href="/">/</a>')
    for part in shown.strip("/").split("/"):
        crumb += part + "/"
        out.append(f'<a href="{_href(crumb)}">{html.escape(part)}</a>/')
    out.append('</h1></header>\n<main>\n<div class="meta"><div id="summary">')
    out.append(f'<span class="meta-item"><b>{len(rows)}</b> items</span></div></div>\n')
    out.append('<div class="listing"><table aria-describedby="summary"><thead><tr><th></th>')
    out.append('<th><a href="?sort=name&order=desc">Name</a></th>')
    out.append('<th><a href="?sort=size&order=asc">Size</a></th></tr></thead><tbody>\n')
    out.append('<tr><td></td><td><a href="..">')
    out.append('<span class="go-up">Up</span></a></td><td></td><td class="hideable"></td></tr>\n')
    for entry, what in rows:
        bare = entry.rstrip("/")
        href = "./" + quote(bare) + ("/" if entry.endswith("/") else "")
        out.append(f'<tr class="file"><td></td><td><a href="{href}"><svg width="1.5em"></svg>')
        out.append(f'<span class="name">{html.escape(bare)}</span></a></td>')
        if entry.endswith("/"):
            out.append("<td>&mdash;</td>")
        else:
            out.append(f'<td class="size" data-size="{_size(what)}"><div class="sizebar">')
            out.append(f'<div class="sizebar-text">{_size(what) / 1024:.1f} KiB</div></div></td>')
        out.append('<td class="timestamp hideable"><time datetime="2024-01-17T10:00:00Z">')
        out.append('01/17/2024 10:00:00 AM +00:00</time></td><td class="hideable"></td></tr>\n')
    out.append("</tbody></table></div></main>\n<footer>Served with ")
    out.append('<a rel="noopener noreferrer" href="https://caddyserver.com">')
    return "".join(out) + '<svg class="caddy-logo" viewBox="0 0 603 147"></svg></a></footer>\n'


def _miniserve(shown: str, rows: list[tuple[str, Any]]) -> str:
    """miniserve's: its links from the top of the site, its folders' without a slash."""
    out = ['<!DOCTYPE html>\n<html><head><meta charset="utf-8">']
    out.append(f"<title>127.0.0.1{html.escape(shown.rstrip('/'))}</title></head><body>")
    out.append('<div class="toolbar"><h1 class="title" dir="ltr"><span><bdi>/</bdi></span></h1>')
    out.append('</div><main><table><thead><tr><th class="name"><span><a href="?sort=name&amp;')
    out.append('order=desc" title="Sort by name">Name</a></span></th></tr></thead><tbody>')
    out.append('<tr class="parent"><td colspan="3"><p><span class="root-chevron">◂</span>')
    out.append('<a class="root" href="../">Parent directory</a></p></td></tr>')
    for entry, what in rows:
        bare = entry.rstrip("/")
        kind = "directory" if entry.endswith("/") else "file"
        href = _href(shown + bare)  # (no slash for a folder)
        out.append(f'<tr class="entry-type-{kind}"><td><p><a class="{kind}" href="{href}">')
        out.append(f"{html.escape(bare)}{'/' if kind == 'directory' else ''}</a>")
        if kind == "file":
            out.append(f'<span class="mobile-info size">{_size(what) / 1000:.2f} kB</span>')
        out.append("</p></td>")
        size = f"{_size(what) / 1000:.2f} kB" if kind == "file" else ""
        out.append(f'<td class="size-cell">{size}</td><td class="date-cell">')
        out.append("<span>2024-01-17 10:00:00 +00:00</span></td></tr>")
    return "".join(out) + "</tbody></table></main></body></html>"


def _custom(shown: str, rows: list[tuple[str, Any]]) -> str:
    """A listing of a template of its own: no "Index of", but links that read as their names."""
    out = ["<!doctype html><html><head><title>My files</title></head><body>"]
    out.append('<nav><a href="/">Home</a> <a href="../">Up</a></nav><div class="files">')
    for name, what in rows:
        icon = f'<a href="{_href(name)}"><img src="/icons/f.svg" alt=""></a>'
        out.append(f'<div class="row">{icon}<a href="{_href(name)}">{html.escape(name)}</a>')
        out.append(f" <span>{'' if name.endswith('/') else _size(what)}</span></div>")
    return "".join(out) + "</div></body></html>"


def bucket_page(prefix: str, marker: str) -> bytes:
    """The bucket's listing of the keys after ``marker`` that start with ``prefix``, a few at
    a time, as S3 answers ``GET /?prefix=&marker=``."""
    keys = [(key, what) for key, what in BUCKET if key.startswith(prefix) and key > marker]
    shown, more = keys[:_BUCKET_PAGE], len(keys) > _BUCKET_PAGE
    out = ['<?xml version="1.0" encoding="UTF-8"?>\n']
    out.append('<ListBucketResult xmlns="http://s3.amazonaws.com/doc/2006-03-01/">')
    out.append(f"<Name>bucket</Name><Prefix>{html.escape(prefix)}</Prefix>")
    out.append(f"<Marker>{html.escape(marker)}</Marker><MaxKeys>{_BUCKET_PAGE}</MaxKeys>")
    out.append(f"<IsTruncated>{'true' if more else 'false'}</IsTruncated>")
    for key, what in shown:
        size = 0 if key.endswith("/") else _size(what)
        out.append(f"<Contents><Key>{html.escape(key)}</Key>")
        out.append("<LastModified>2024-01-17T10:00:00.000Z</LastModified>")
        out.append(f"<ETag>&quot;x&quot;</ETag><Size>{size}</Size>")
        out.append("<StorageClass>STANDARD</StorageClass></Contents>")
    return "".join(out).encode() + b"</ListBucketResult>"


def bucket_file(key: str) -> Any:
    """What's at ``key`` (escapes undone), or None."""
    return next((what for k, what in BUCKET if k == key and not k.endswith("/")), None)


def unquoted(path: str) -> str:
    return unquote(path)
