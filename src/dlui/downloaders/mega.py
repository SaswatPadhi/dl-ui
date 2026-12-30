"""MEGA's API, for what megatools doesn't do: each listed file's key and the pictures MEGA keeps
of it (a thumbnail and a bigger preview, of most pictures and videos uploaded from its apps), one
of those pictures, and where a file's parts come from, for its clips.

A file's data, its pictures and the names in a folder come encrypted, with keys from the link
(after its "#", which never leaves dl-ui: MEGA isn't sent it, nor is it in a Referer). A file's
data decrypts from any point (AES-128-CTR), so a part of it is fetched alone, as megatools
fetches its parts. Requests go through the job's profile with curl, in a jail, as the job's
other fetches; MEGA's replies are JSON, but a picture's, whose length is checked before it's
decrypted. Its picture is decoded in a jail of its own, as any (``thumbs``).
"""

from __future__ import annotations

import asyncio
import base64
import json
import os
import re
import secrets
import struct
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from typing import Any

from Cryptodome.Cipher import AES

from dlui.downloaders.base import Media, RunContext, find_binary, header_args, mended, side_args
from dlui.downloaders.megatools_run import link_key
from dlui.errors import OverQuota
from dlui.jail import sandbox
from dlui.proxies import redact, scrubbed_env

API = "https://g.api.mega.co.nz/"  # (MEGATOOLS_API_URL, as megatools has it: a stand-in, say)
# How megatools asks (its User-Agent's built in: Firefox's), and dl-ui's own requests to MEGA too:
# MEGA sees one program for each job, whoever asks. The rest is libcurl's, which both are on.
HEADERS = {
    "Cache-Control": "no-cache",
    "Accept": "*/*",
    "DNT": "1",
    "User-Agent": "Mozilla/5.0 (X11; Linux x86_64; rv:137.0) Gecko/20100101 Firefox/137.0",
    "Pragma": "no-cache",
    "Origin": "https://mega.nz",
    "Accept-Language": "en-US;q=0.8,en;q=0.3",
}
_ASKS = ("--compressed", "--referer", "https://mega.nz/")
PICTURE = "mega:"  # a listed file's ``thumb``: this, then MEGA's picture of it ("1*<handle>")
PREVIEW, THUMBNAIL = 1, 0  # the pictures MEGA keeps of a file, by their types in its "fa"
MAX_PICTURE = 16 << 20  # bytes MEGA may send for a picture (its SDK's own limit)
# A picture in a file's "fa": "924:1*HZM4zhq7z2I" (where it's kept, its type, its handle), "/"
# between them
_PICTURE = re.compile(r"(?:^|/)\d+:(\d+)\*([A-Za-z0-9_-]{11})(?=/|$)")
_GONE = {-9: "removed", -16: "taken down"}  # ENOENT, EBLOCKED: for good
_TIMEOUT = 30  # seconds for a request (a big folder's listing: LISTING_TIMEOUT)
LISTING_TIMEOUT = 300


class Gone(OSError):
    """MEGA no longer has the file (removed, or taken down): no picture or clips, for good."""


# Over the transfer quota (EOVERQUOTA): how long to wait where MEGA doesn't say (as its own apps
# wait), and a while after it says, so as not to be a moment early
EOVERQUOTA = -17
QUOTA_WAIT = 3600
QUOTA_MARGIN = 30
OVER_QUOTA = "MEGA transfer quota exceeded"


def quota_until(wait: int | None) -> str:
    """When MEGA's transfer quota lets files come again: ``wait`` seconds from now, as MEGA said
    (and a little after), else in an hour."""
    seconds = wait + QUOTA_MARGIN if wait is not None and wait >= 0 else QUOTA_WAIT
    return (datetime.now(UTC) + timedelta(seconds=seconds)).isoformat(timespec="seconds")


@dataclass(frozen=True)
class Link:
    """A MEGA link: to a "file", a "folder" or a "collection" (a shared album), its handle, and
    its key (a file's 32 bytes: its AES key xor'd with its nonce and MAC, then those; a folder's
    or a collection's 16, which its files' keys are encrypted with)."""

    kind: str
    handle: str
    key: bytes


@dataclass(frozen=True)
class Node:
    """A file of a link, as MEGA's API has it: its key, and the pictures MEGA keeps of it (its
    "fa": none, "")."""

    key: bytes
    pictures: str


def link(url: str) -> Link | None:
    """``url``'s parts, if it's a MEGA link megatools takes (and its key is one)."""
    if not (parts := link_key(url)):
        return None
    try:
        key = b64decode(parts[2])
    except ValueError:
        return None
    wanted = 32 if parts[0] == "file" else 16
    return Link(parts[0], parts[1], key) if len(key) == wanted else None


def b64decode(text: str) -> bytes:
    """MEGA's base64: URL-safe, without padding (a link's key may have "=" anywhere, ignored)."""
    text = text.replace("=", "")
    return base64.b64decode(text + "=" * (-len(text) % 4), altchars=b"-_", validate=True)


def b64encode(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).decode().rstrip("=")


def file_key(key: bytes) -> tuple[bytes, bytes]:
    """A file's AES key and its data's nonce, from its key (32 bytes)."""
    return bytes(a ^ b for a, b in zip(key[:16], key[16:], strict=True)), key[16:24]


def listing(link: Link) -> dict[str, Any]:
    """The command for a link's files: a folder's, with their keys and pictures; a collection's
    (its "Set": its name, and its files' keys, names, sizes and pictures); a file link's file's
    pictures (its key is the link's)."""
    if link.kind == "folder":
        return {"a": "f", "c": 1, "r": 1}
    if link.kind == "collection":
        return {"a": "aft", "v": 2}  # (2: with its files' own, not only theirs in it)
    return {"a": "g", "p": link.handle}


def download(link: Link, handle: str) -> dict[str, Any]:
    """The command for where a link's file ``handle`` is fetched from (for a while)."""
    which = "p" if link.kind == "file" else "n"
    return {"a": "g", "g": 1, "ssl": 2, which: handle}


def argv(
    ctx: RunContext, link: Link, command: dict[str, Any], seconds: int = _TIMEOUT
) -> list[str]:
    """curl, asking MEGA's API ``command`` (of a folder link's files: with its handle, as MEGA
    asks), through the job's profile. It sends neither the link (its key is after the "#") nor
    the job's cookies, as megatools sends neither."""
    api = os.environ.get("MEGATOOLS_API_URL") or API
    of = {"folder": f"&n={link.handle}", "collection": f"&s={link.handle}"}.get(link.kind, "")
    asks = f"id={secrets.randbelow(1 << 30)}&v=3&lang=en&domain=meganz{of}"
    said = json.dumps([command], separators=(", ", ":"))  # (as megatools writes it, too)
    return [
        *_curl(ctx, "application/json"),
        *("--fail", "--max-time", str(seconds), "--data-binary", said),
        *("--", f"{api.rstrip('/')}/cs?{asks}"),
    ]


def answer(text: str | bytes) -> Any:
    """MEGA's answer to the one command asked. Raises ``Gone`` if MEGA no longer has the file,
    OSError for its other errors (a number below 0: -3, try again later, say)."""
    try:
        reply = json.loads(text)
    except ValueError as exc:
        raise OSError("MEGA's response was not JSON") from exc
    if isinstance(reply, list) and len(reply) == 1:
        reply = reply[0]
    if isinstance(reply, dict) and isinstance(reply.get("err"), int):
        reply = reply["err"]
    if isinstance(reply, int) and reply < 0:
        if reply in _GONE:
            raise Gone(f"not on MEGA: {_GONE[reply]}")
        if reply == EOVERQUOTA:
            raise OverQuota(OVER_QUOTA)
        raise OSError(f"MEGA returned {reply}")
    return reply


def nodes(link: Link, reply: Any) -> dict[str, Node]:
    """The files in MEGA's answer to ``listing(link)``, by their handles: a file link's one
    (keyed as listed: by its link's handle), or a folder's, each with its key (decrypted with the
    link's) and the pictures MEGA keeps of it."""
    if not isinstance(reply, dict):
        return {}
    if link.kind == "file":
        return {link.handle: Node(link.key, _text(reply.get("fa")))}
    found = {}
    for node in reply.get("f") or []:
        if not (isinstance(node, dict) and node.get("t") == 0 and isinstance(node.get("h"), str)):
            continue  # (a folder's, or not one)
        if key := _node_key(node, link.key):
            found[node["h"]] = Node(key, _text(node.get("fa")))
    return found


@dataclass(frozen=True)
class Element:
    """A file of a collection: its handle (its node's), key, name, size, time (seconds since
    1970), and the pictures MEGA keeps of it (its "fa")."""

    handle: str
    key: bytes
    name: str
    size: int | None
    stamp: int | None
    pictures: str


@dataclass(frozen=True)
class Album:
    """A collection, as MEGA's API has it: its name (None if it can't be read), and its files,
    in its order."""

    name: str | None
    files: list[Element]


def album(link: Link, reply: Any) -> Album:
    """A collection, from MEGA's answer to ``listing(link)``: each file's key decrypted with the
    link's (AES-CBC, as MEGA's apps encrypt a Set's), its attributes with that; a file whose key
    reads none (or one there twice) is left out, as MEGA's apps leave it out."""
    if not isinstance(reply, dict):
        return Album(None, [])
    nodes = {n.get("h"): n for n in reply.get("n") or [] if isinstance(n, dict)}
    elements = [e for e in reply.get("e") or [] if isinstance(e, dict)]
    elements.sort(key=lambda e: e["o"] if isinstance(e.get("o"), int) else 0)  # (its order)
    files: dict[str, Element] = {}
    for element in elements:
        handle = element.get("h")
        if not isinstance(handle, str) or handle in files or not (node := nodes.get(handle)):
            continue
        try:
            encrypted = b64decode(_text(element.get("k")))
        except ValueError:
            continue
        if len(encrypted) != 32:
            continue
        key = AES.new(link.key, AES.MODE_CBC, iv=bytes(16)).decrypt(encrypted)
        attributes = _attributes(node.get("at"), file_key(key)[0])
        name = attributes.get("n") if attributes else None
        if not isinstance(name, str) or not name:
            continue
        size, stamp = node.get("s"), node.get("ts")
        files[handle] = Element(
            handle,
            key,
            name,
            size if isinstance(size, int) and size >= 0 else None,
            stamp if isinstance(stamp, int) else None,
            _text(node.get("fa")),
        )
    return Album(_album_name(reply.get("s"), link.key), list(files.values()))


def picture(pictures: str) -> str | None:
    """The biggest picture MEGA keeps of a file, its preview, else its thumbnail (120 pixels
    square, for small grids), as "<type>*<handle>"; None if it keeps neither."""
    kept = {int(kind): handle for kind, handle in _PICTURE.findall(pictures)}
    kind = PREVIEW if PREVIEW in kept else THUMBNAIL
    return f"{kind}*{kept[kind]}" if kind in kept else None


async def fetch_picture(ctx: RunContext, link: Link, key: bytes, picture: str) -> bytes | None:
    """MEGA's ``picture`` ("<type>*<handle>") of a file whose key is ``key``, decrypted (a JPEG,
    as MEGA's apps make them, not decoded here); None if MEGA sends no such picture. Raises
    OSError if it can't be fetched just now. As MEGA's web app asks: where it's kept, then for
    it there (its type after that address)."""
    kind, _, handle = picture.partition("*")
    where = answer(await _run(ctx, argv(ctx, link, {"a": "ufa", "fah": handle, "ssl": 2, "r": 1})))
    url = where.get("p") if isinstance(where, dict) else where
    if not isinstance(url, str) or not url.startswith(("https://", "http://")):
        raise OSError("MEGA did not return the thumbnail's location")
    wanted = b64decode(handle)
    command = [*_curl(ctx, "application/octet-stream"), "--fail"]
    command += ["--max-filesize", str(MAX_PICTURE), "--data-binary", "@-"]
    reply = await _run(ctx, [*command, "--", f"{url}/{int(kind)}"], wanted)
    return picture_in(reply, wanted, file_key(key)[0])


def picture_in(reply: bytes, wanted: bytes, key: bytes) -> bytes | None:
    """The picture ``wanted`` (its handle) in MEGA's reply, decrypted: each picture asked for
    comes as its handle (8 bytes), its length (4, little-endian) and it, AES-CBC'd with its
    file's key; None if it isn't there."""
    at = 0
    while at + 12 <= len(reply):
        handle, size = reply[at : at + 8], struct.unpack_from("<I", reply, at + 8)[0]
        if size > len(reply) - at - 12:
            break  # (cut short)
        data = reply[at + 12 : at + 12 + size]
        at += 12 + size
        if handle == wanted and data and not len(data) % 16:
            return AES.new(key, AES.MODE_CBC, iv=bytes(16)).decrypt(data)
    return None


def media(reply: Any, key: bytes) -> Media | None:
    """Where a file's parts come from, from MEGA's answer to ``download``: its URL (each part
    asked for by its place in it), how big it is, and its key, to decrypt them with; None if
    it's empty."""
    if isinstance(reply, dict) and reply.get("e") == EOVERQUOTA:  # (and how long, "tl", if it says)
        wait = reply.get("tl")
        raise OverQuota(OVER_QUOTA, wait if isinstance(wait, int) and wait >= 0 else None)
    url, size = (reply.get("g"), reply.get("s")) if isinstance(reply, dict) else (None, None)
    if not isinstance(url, str) or not url.startswith(("https://", "http://")):
        raise OSError("MEGA did not return the file's location")
    if not isinstance(size, int) or size < 0:
        raise OSError("MEGA did not return the file's size")
    args = (*_ASKS, "--data-binary", "")  # (each part's a POST of nothing)
    return Media(url, HEADERS, size=size, ctr=file_key(key), args=args) if size else None


def _node_key(node: dict[str, Any], share: bytes) -> bytes | None:
    """A folder's file's key: of those it has ("<handle>:<key>", "/" between), the one the
    folder link's key decrypts to a key that decrypts the file's attributes."""
    ecb = AES.new(share, AES.MODE_ECB)
    for pair in _text(node.get("k")).split("/"):
        try:
            encrypted = b64decode(pair.partition(":")[2])
        except ValueError:
            continue
        if len(encrypted) != 32:
            continue
        key = ecb.decrypt(encrypted)
        if _named(node.get("a"), file_key(key)[0]):
            return key
    return None


def _named(attributes: Any, key: bytes) -> bool:
    """Whether ``key`` decrypts a node's attributes: "MEGA" then JSON, AES-CBC'd."""
    try:
        data = b64decode(_text(attributes))
    except ValueError:
        return False
    if not data or len(data) % 16:
        return False
    return AES.new(key, AES.MODE_CBC, iv=bytes(16)).decrypt(data).startswith(b"MEGA{")


def _attributes(attributes: Any, key: bytes) -> dict[str, Any] | None:
    """A node's attributes ("n": its name), decrypted with ``key``; None if it doesn't."""
    try:
        data = b64decode(_text(attributes))
    except ValueError:
        return None
    if not data or len(data) % 16:
        return None
    plain = AES.new(key, AES.MODE_CBC, iv=bytes(16)).decrypt(data)
    if not plain.startswith(b"MEGA{"):
        return None
    try:
        found = mended(json.loads(plain[4:].rstrip(b"\0").decode("utf-8", "replace")))
    except ValueError:
        return None
    return found if isinstance(found, dict) else None


# A Set's attributes are one of MEGA's TLV containers: its first byte says how it's encrypted
# (AES-CCM or AES-GCM: the nonce after it, 12 or 10 bytes, and the tag at its end, 16 or 8; its
# SDK's "broken" GCM is CCM), then records: a name, NUL, a value's length (2 bytes) and the value.
# A collection's name is its "n".
_CONTAINERS = {
    0x00: (AES.MODE_CCM, 12, 16),
    0x01: (AES.MODE_CCM, 10, 16),
    0x02: (AES.MODE_CCM, 10, 8),
    0x03: (AES.MODE_CCM, 12, 16),
    0x04: (AES.MODE_CCM, 10, 8),
    0x10: (AES.MODE_GCM, 12, 16),
    0x11: (AES.MODE_GCM, 10, 8),
}


def _album_name(info: Any, key: bytes) -> str | None:
    """A collection's name, from its Set's attributes; None if they can't be read."""
    try:
        data = b64decode(_text(info.get("at") if isinstance(info, dict) else None))
    except ValueError:
        return None
    if not data or data[0] not in _CONTAINERS:
        return None
    mode, nonce, tag = _CONTAINERS[data[0]]
    body = data[1 + nonce :]
    if len(data) < 1 + nonce or len(body) < tag:
        return None
    try:
        cipher = AES.new(key, mode, nonce=data[1 : 1 + nonce], mac_len=tag)
        plain = cipher.decrypt_and_verify(body[:-tag], body[-tag:])
    except ValueError:
        return None
    records, at = {}, 0
    while (end := plain.find(b"\0", at)) >= 0 and end + 3 <= len(plain):
        size = int.from_bytes(plain[end + 1 : end + 3], "big")
        records[plain[at:end]] = plain[end + 3 : end + 3 + size]
        at = end + 3 + size
    return records.get(b"n", b"").decode("utf-8", "replace").strip() or None


def _text(value: Any) -> str:
    return value if isinstance(value, str) else ""


def _curl(ctx: RunContext, sends: str) -> list[str]:
    """curl's options to send MEGA something (of the type ``sends``), through the job's profile, as
    megatools does: with neither the link (its key is after the "#") nor the job's cookies."""
    headers = {}
    for name, value in HEADERS.items():
        headers |= {"Content-Type": sends} if name == "Origin" else {}
        headers[name] = value
    argv = [find_binary("curl"), "-q", *_ASKS, *header_args(headers)]
    return [*argv, *side_args(replace(ctx, cookies=None))]


async def _run(ctx: RunContext, command: list[str], data: bytes | None = None) -> bytes:
    """What curl got (sending it ``data``), run in a jail that reaches what the job's tools may
    (its proxy) and writes nothing. Raises OSError if it failed."""
    jail = sandbox.Jail(to=ctx.reach, what="MEGA's API, for a file's picture")
    proc = await sandbox.spawn(
        command,
        jail,
        env=scrubbed_env(dict(os.environ)),
        stdin=asyncio.subprocess.DEVNULL if data is None else asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    try:
        out, err = await proc.communicate(data)
    finally:
        if proc.returncode is None:  # stopped
            proc.kill()
            await proc.wait()
    if proc.returncode:
        error = redact(err.decode(errors="replace")).strip().removeprefix("curl: ")
        raise OSError(error or f"curl failed ({proc.returncode})")
    return out
