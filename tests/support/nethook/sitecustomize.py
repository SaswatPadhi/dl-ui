"""Loaded by every Python tool that dl-ui starts in the leak tests (through PYTHONPATH):
notes each host name the tool resolves and each address it connects to, in the file
named by DLUI_NETLOG, as JSON lines."""

import json
import os
import socket

if _PATH := os.environ.get("DLUI_NETLOG"):

    def _note(event: str, host: object, port: object = None) -> None:
        host = host.decode() if isinstance(host, bytes) else str(host)
        with open(_PATH, "a", encoding="utf-8") as log:
            log.write(json.dumps({"pid": os.getpid(), "event": event, "host": host, "port": port}))
            log.write("\n")

    def _noting(name: str) -> None:
        resolve = getattr(socket, name)

        def noted(host, *args, **kwargs):
            _note("resolve", host)
            return resolve(host, *args, **kwargs)

        setattr(socket, name, noted)

    for _name in ("getaddrinfo", "gethostbyname", "gethostbyname_ex"):
        _noting(_name)
    _connect = socket.socket.connect

    def _connect_noted(self, address):
        if isinstance(address, tuple):
            _note("connect", address[0], address[1])
        return _connect(self, address)

    socket.socket.connect = _connect_noted
