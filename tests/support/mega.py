"""A stand-in for MEGA, for the real megatools to download from (``MEGATOOLS_API_URL``).

It answers what megatools asks of MEGA's API for public links (``a:g`` for a file and a
folder's files, ``a:f`` for a folder's tree), with files and names encrypted as MEGA has
them, and serves the files' data, encrypted, part by part, as MEGA's storage servers do. And
what dl-ui asks it: the pictures MEGA keeps of a file (``a:ufa``, then the picture: its
handle, its length and it, encrypted with the file's key), the parts of a file (GET), and a
collection (a shared album: ``a:aft``, its name and its files' keys, names and pictures,
encrypted as MEGA's apps encrypt a Set's), whose files megatools downloads (``a:g`` by their
nodes, with the collection's handle). Its links are MEGA's: ``https://mega.nz/file/<handle>#<key>``,
``https://mega.nz/folder/<handle>#<key>``, ``https://mega.nz/collection/<handle>#<key>``.

Files can be ``gone`` (the API says ENOENT) or ``blocked`` (EBLOCKED); their data can come
slowly (``rate``: bytes a second), break off once (``drop``: after so many bytes), or be
over the transfer quota (``quota``: HTTP 509, as MEGA's servers answer then, saying how long
to wait, ``time_left``, in seconds; or, ``quota_api``, the API's answer for the file says so:
EOVERQUOTA, with how long, "tl").
"""

from __future__ import annotations

import base64
import contextlib
import http.server
import itertools
import json
import os
import socket
import struct
import threading
import time
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import parse_qs, urlsplit

import pytest

AES = pytest.importorskip("Cryptodome.Cipher.AES")

ENOENT, EBLOCKED = -9, -16


def b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).decode().rstrip("=")


def _xor(a: bytes, b: bytes) -> bytes:
    return bytes(x ^ y for x, y in zip(a, b, strict=True))


def _chunk_size(index: int) -> int:
    """MEGA's chunks: 128 KiB, 256 KiB, ... 1 MiB, then 1 MiB each."""
    return min(index + 1, 8) * 128 * 1024


def file_mac(key: bytes, nonce: bytes, data: bytes) -> bytes:
    """The MAC of a file's data, condensed to 8 bytes: a CBC-MAC of each chunk (from the
    nonce, twice), and one of those."""
    ecb = AES.new(key, AES.MODE_ECB)
    meta, start = bytes(16), 0
    for index in itertools.count():
        if start >= len(data):
            break
        chunk = data[start : start + _chunk_size(index)]
        mac = nonce + nonce
        for at in range(0, len(chunk), 16):
            mac = ecb.encrypt(_xor(mac, chunk[at : at + 16].ljust(16, b"\0")))
        meta = ecb.encrypt(_xor(meta, mac))
        start += len(chunk)
    words = struct.unpack(">4I", meta)
    return struct.pack(">2I", words[0] ^ words[1], words[2] ^ words[3])


def attributes(name: str, key: bytes) -> str:
    """A node's attributes as MEGA keeps them: "MEGA" and JSON, AES-CBC'd with its key."""
    plain = b"MEGA" + json.dumps({"n": name}).encode()
    plain += b"\0" * (-len(plain) % 16)
    return b64(AES.new(key, AES.MODE_CBC, iv=bytes(16)).encrypt(plain))


_DIGITS = str.maketrans("0123456789", "hAnDlExYzQ")
_handles = (f"{n:08d}".translate(_DIGITS) for n in itertools.count())  # (as MEGA's: 8 characters)


@dataclass
class Node:
    name: str
    folder: bool
    data: bytes = b""
    parent: Node | None = None
    handle: str = field(default_factory=lambda: next(_handles))
    key: bytes = b""  # 16 bytes (a folder's), or 32 (a file's: its AES key, nonce and MAC)
    stamp: int = 1_700_000_000
    gone: int = 0  # an error the API gives for it (ENOENT, EBLOCKED), if any
    # The pictures MEGA keeps of it (0: its thumbnail, 1: its preview): their handles and data
    pictures: dict[int, tuple[bytes, bytes]] = field(default_factory=dict)

    @property
    def fa(self) -> str:
        """Its pictures, as the API tells of them ("<cluster>:<type>*<handle>", "/" between)."""
        return "/".join(f"924:{kind}*{b64(h)}" for kind, (h, _) in sorted(self.pictures.items()))

    def __post_init__(self) -> None:
        if self.folder:
            self.key = self.key or os.urandom(16)
            return
        aes, nonce = os.urandom(16), os.urandom(8)
        mac = file_mac(aes, nonce, self.data)
        self.key = _xor(aes, nonce + mac) + nonce + mac

    @property
    def aes(self) -> bytes:
        """The key its data and attributes are encrypted with."""
        return self.key if self.folder else _xor(self.key[:16], self.key[16:])

    @property
    def nonce(self) -> bytes:
        return self.key[16:24]

    def encrypted(self) -> bytes:
        cipher = AES.new(self.aes, AES.MODE_CTR, nonce=self.nonce, initial_value=0)
        return cipher.encrypt(self.data)


@dataclass
class Share:
    """A folder link: its public handle, its key, and its folder's nodes (the folder first)."""

    handle: str
    key: bytes
    nodes: list[Node]
    gone: int = 0

    @property
    def link(self) -> str:
        return f"https://mega.nz/folder/{self.handle}#{b64(self.key)}"

    def link_to(self, node: Node) -> str:
        """A link to one file or folder of it."""
        kind = "folder" if node.folder else "file"
        return f"{self.link}/{kind}/{node.handle}"

    def node(self, path: str) -> Node:
        """Its file or folder at ``path`` ("folder/name", from its top), the first one."""
        for node in self.nodes:
            if _path(node) == path:
                return node
        raise KeyError(path)


@dataclass
class Album:
    """A collection link (a shared album: a public Set): its public handle, its key, its name,
    and its files, in its order."""

    handle: str
    key: bytes
    name: str
    files: list[Node]
    gone: int = 0

    @property
    def link(self) -> str:
        return f"https://mega.nz/collection/{self.handle}#{b64(self.key)}"

    def file(self, name: str) -> Node:
        return next(node for node in self.files if node.name == name)

    def answer(self) -> dict[str, Any]:
        """Its Set, as ``a:aft`` answers it: its attributes in a TLV container (AES-GCM, with a
        nonce of 12 bytes and a tag of 16), each file's key AES-CBC'd with the link's, and each
        file's node (its own attributes, as any node's)."""
        records = b"n\0" + len(self.name.encode()).to_bytes(2, "big") + self.name.encode()
        nonce = os.urandom(12)
        sealed, tag = AES.new(self.key, AES.MODE_GCM, nonce=nonce).encrypt_and_digest(records)
        cbc = lambda: AES.new(self.key, AES.MODE_CBC, iv=bytes(16))  # noqa: E731
        return {
            "s": {"id": "sEtIdEnTiTy", "at": b64(b"\x10" + nonce + sealed + tag), "t": 0},
            "e": [
                {
                    "id": f"eLeMeNt{n:04d}",
                    "h": node.handle,
                    "k": b64(cbc().encrypt(node.key)),
                    "o": n,
                }
                for n, node in enumerate(self.files)
            ],
            "n": [
                {
                    "h": node.handle,
                    "u": "uSeRhAnD",
                    "s": len(node.data),
                    "at": attributes(node.name, node.aes),
                    "ts": node.stamp,
                    **({"fa": node.fa} if node.pictures else {}),
                }
                for node in self.files
            ],
        }


def _path(node: Node) -> str:
    parts = []
    while node.parent is not None:
        parts.append(node.name)
        node = node.parent
    return "/".join(reversed(parts))


class _Server(http.server.ThreadingHTTPServer):
    daemon_threads = True
    mega: MegaServer

    def handle_error(self, request: Any, client_address: Any) -> None:
        pass  # (clients that hung up)


class _Handler(http.server.BaseHTTPRequestHandler):
    server: _Server
    protocol_version = "HTTP/1.1"

    def log_message(self, format: str, *args: object) -> None:
        pass

    def do_POST(self) -> None:
        mega = self.server.mega
        parts = urlsplit(self.path)
        body = self.rfile.read(int(self.headers.get("Content-Length") or 0))
        mega.requests.append((parts.path, parse_qs(parts.query), body))
        mega.agents.append((parts.path, self.headers.get("User-Agent", "")))
        if parts.path == "/cs":
            try:
                commands = json.loads(body)
            except ValueError:
                return self._send(json.dumps(-2).encode())
            folder = parse_qs(parts.query).get("n", [None])[0]
            album = parse_qs(parts.query).get("s", [None])[0]
            host = self.headers.get("Host", "")
            answers = [mega.answer(command, folder, host, album) for command in commands]
            return self._send(json.dumps(answers).encode())
        if parts.path.startswith("/dl/"):
            return self._data(parts.path)
        if parts.path.startswith("/fa/"):  # pictures, by their handles (8 bytes each)
            return self._pictures(body)
        self.send_error(404)

    def do_GET(self) -> None:
        parts = urlsplit(self.path)
        self.server.mega.gets.append(parts.path)
        self.server.mega.agents.append((parts.path, self.headers.get("User-Agent", "")))
        if parts.path.startswith("/dl/"):
            return self._data(parts.path)
        self.send_error(404)

    def _pictures(self, handles: bytes) -> None:
        """Each picture asked for that's kept: its handle, its length (4 bytes, little-endian)
        and it, AES-CBC'd with its file's key (padded with zeros, as MEGA's apps pad it)."""
        reply = b""
        for at in range(0, len(handles) - 7, 8):
            if found := self.server.mega.pictures.get(handles[at : at + 8]):
                node, data = found
                data += b"\0" * (-len(data) % 16)
                data = AES.new(node.aes, AES.MODE_CBC, iv=bytes(16)).encrypt(data)
                reply += handles[at : at + 8] + struct.pack("<I", len(data)) + data
        self._send(reply, "application/octet-stream")

    def _data(self, path: str) -> None:
        mega = self.server.mega
        _, _, token, span = path.split("/", 3)
        node = mega.downloads.get(token)
        if node is None:
            return self.send_error(404)
        if node.handle in mega.quota:
            self.send_response(509, "Bandwidth Limit Exceeded")
            if mega.time_left is not None:
                self.send_header("X-MEGA-Time-Left", str(mega.time_left))
            self.send_header("Content-Length", "0")
            self.end_headers()
            return None
        start, _, end = span.partition("-")
        data = node.encrypted()[int(start) : int(end) + 1]
        self.send_response(200)
        self.send_header("Content-Type", "application/octet-stream")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        drop = mega.drop.pop(node.handle, None)
        step = 16 * 1024
        with contextlib.suppress(BrokenPipeError, ConnectionResetError):
            for at in range(0, len(data), step):
                if drop is not None and at >= drop:
                    self.connection.shutdown(socket.SHUT_RDWR)
                    return
                self.wfile.write(data[at : at + step])
                self.wfile.flush()
                if mega.rate:
                    time.sleep(step / mega.rate)

    def _send(self, body: bytes, kind: str = "application/json") -> None:
        self.send_response(200)
        self.send_header("Content-Type", kind)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


class MegaServer:
    """MEGA's API and storage, on 127.0.0.1 (a random port). ``rate``: bytes a second that
    files come at (0: as fast as they can); ``drop``: files whose data breaks off once, after
    so many bytes (by handle); ``quota``: files whose data is over the quota (by handle), and
    ``time_left``: the seconds to wait that its answer says (None: it says none); ``quota_api``:
    files whose download answer says the quota's used up, with the seconds to wait (None:
    none)."""

    def __init__(self) -> None:
        self._server = _Server(("127.0.0.1", 0), _Handler)
        self._server.mega = self
        self.port = self._server.server_address[1]
        self.files: dict[str, Node] = {}  # file links' files, by their public handles
        self.shares: dict[str, Share] = {}  # folder links, by their public handles
        self.albums: dict[str, Album] = {}  # collection links, by their public handles
        self.downloads: dict[str, Node] = {}  # what each download URL is of
        self.requests: list[tuple[str, dict, bytes]] = []
        self.rate = 0
        self.drop: dict[str, int] = {}
        self.quota: set[str] = set()
        self.time_left: int | None = 1234
        self.quota_api: dict[str, int | None] = {}
        self.pictures: dict[bytes, tuple[Node, bytes]] = {}  # each picture's file and data
        self.gets: list[str] = []  # the parts asked for by GET (dl-ui's, for clips): their paths
        self.agents: list[tuple[str, str]] = []  # each request's path and User-Agent

    def __enter__(self) -> MegaServer:
        threading.Thread(target=self._server.serve_forever, daemon=True).start()
        return self

    def __exit__(self, *exc: object) -> None:
        self._server.shutdown()
        self._server.server_close()

    def api_url(self, host: str = "127.0.0.1") -> str:
        """What MEGATOOLS_API_URL is to be, for megatools to come here (as ``host``)."""
        return f"http://{host}:{self.port}/"

    def share_file(self, name: str, data: bytes) -> tuple[str, Node]:
        """A file link to a new file: the link, and the file."""
        node = Node(name, False, data)
        self.files[node.handle] = node
        return f"https://mega.nz/file/{node.handle}#{b64(node.key)}", node

    def share_folder(self, name: str, files: dict[str, bytes] | list[tuple[str, bytes]]) -> Share:
        """A folder link to a new folder of ``files`` (by their paths in it, "a/b.txt"; a
        list of them for files of the same name). Its folders come before its files, as
        a folder's do on MEGA, each as it is first named."""
        top = Node(name, True)
        nodes, folders = [top], {"": top}
        for path, data in files.items() if isinstance(files, dict) else files:
            *above, leaf = path.split("/")
            parent = top
            for depth in range(len(above)):
                here = "/".join(above[: depth + 1])
                if here not in folders:
                    folders[here] = Node(above[depth], True, parent=parent)
                    nodes.append(folders[here])
                parent = folders[here]
            nodes.append(Node(leaf, False, data, parent=parent))
        share = Share(next(_handles), top.key, nodes)
        self.shares[share.handle] = share
        return share

    def share_collection(self, name: str, files: list[tuple[str, bytes]]) -> Album:
        """A collection link to a new album of ``files`` (names may be the same), in order."""
        album = Album(next(_handles), os.urandom(16), name, [Node(n, False, d) for n, d in files])
        self.albums[album.handle] = album
        return album

    def add_picture(self, node: Node, kind: int, data: bytes) -> None:
        """MEGA's picture of ``node`` (``kind`` 0, its thumbnail, or 1, its preview)."""
        handle = os.urandom(8)
        node.pictures[kind] = handle, data
        self.pictures[handle] = node, data

    def answer(
        self, command: dict[str, Any], folder: str | None, host: str, album: str | None = None
    ) -> Any:
        if command.get("a") == "ufa":  # where a picture is kept (any picture: here)
            try:
                known = base64.urlsafe_b64decode(command.get("fah", "") + "=") in self.pictures
            except ValueError:
                known = False
            return {"p": f"http://{host}/fa/{b64(os.urandom(12))}"} if known else ENOENT
        if album is not None:  # (as one of a collection's)
            found = self.albums.get(album)
            if found is None or found.gone:
                return found.gone if found else ENOENT
            if command.get("a") == "aft":
                return found.answer()
            node = next((n for n in found.files if n.handle == command.get("n")), None)
            if command.get("a") != "g" or node is None:
                return ENOENT if node is None else -2
            if node.gone:
                return node.gone
            return {**self._download(node, host), "at": attributes(node.name, node.aes)}
        if command.get("a") == "f" and folder in self.shares:
            share = self.shares[folder]
            return share.gone or {"f": [self._node(n, share) for n in share.nodes], "ok": []}
        if command.get("a") != "g":
            return -2  # EARGS
        if "p" in command:  # a file link's
            node = self.files.get(command["p"])
            if node is None or node.gone:
                return node.gone if node else ENOENT
            pictures = {"fa": node.fa} if node.pictures else {}
            return {**self._download(node, host), "at": attributes(node.name, node.aes), **pictures}
        share = self.shares.get(folder or "")
        nodes = share.nodes if share else []
        node = next((n for n in nodes if n.handle == command.get("n")), None)
        if node is None or node.gone or node.folder:
            return node.gone if node and node.gone else ENOENT
        return self._download(node, host)

    def _download(self, node: Node, host: str) -> dict[str, Any]:
        if node.handle in self.quota_api:  # (as MEGA's apps read it: EOVERQUOTA, "tl")
            tl = self.quota_api[node.handle]
            return {"e": -17, **({"tl": tl} if tl is not None else {})}
        token = b64(os.urandom(12))
        self.downloads[token] = node
        return {"s": len(node.data), "g": f"http://{host}/dl/{token}", "msd": 1, "tl": 0}

    @staticmethod
    def _node(node: Node, share: Share) -> dict[str, Any]:
        """A node as the API sends it: its key encrypted with the folder link's, by the handle
        of the folder's top (the link's own key is that folder's)."""
        top = share.nodes[0]
        key = AES.new(share.key, AES.MODE_ECB).encrypt(node.key)
        return {
            "h": node.handle,
            "p": node.parent.handle if node.parent else "rootOfMe",
            "u": "uSeRhAnD",
            "t": 1 if node.folder else 0,
            "a": attributes(node.name, node.aes),
            "k": f"{top.handle}:{b64(key)}",
            "ts": node.stamp,
            **({} if node.folder else {"s": len(node.data)}),
            **({"fa": node.fa} if node.pictures else {}),
        }
