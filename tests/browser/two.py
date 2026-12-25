"""A host that speaks HTTP/2 alone, and has one small file: what it's asked for, frame by frame and
header by header, as it comes. (With ``h2``, which isn't one of dl-ui's dependencies: CI's browser
workflow adds it.)
"""

from __future__ import annotations

import contextlib
import queue
import socket
import ssl
import threading

from h2.config import H2Configuration
from h2.connection import H2Connection
from h2.events import RequestReceived

from tests.browser.hello import http2
from tests.browser.hosts import CERTIFICATE


class Two:
    def __enter__(self) -> Two:
        # How each opened, and asked (``http2``), and with which headers
        self.asked: queue.Queue[tuple[tuple, list[tuple[str, str]]]] = queue.Queue()
        self._tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        self._tls.load_cert_chain(CERTIFICATE)
        self._tls.set_alpn_protocols(["h2"])
        self._listener = socket.create_server(("127.0.0.1", 0))
        self.port = self._listener.getsockname()[1]
        threading.Thread(target=self._listen, daemon=True).start()
        return self

    def __exit__(self, *exc: object) -> None:
        self._listener.close()

    def _listen(self) -> None:
        with contextlib.suppress(OSError):
            while True:
                conn, _ = self._listener.accept()
                threading.Thread(target=self._serve, args=(conn,), daemon=True).start()

    def _serve(self, conn: socket.socket) -> None:
        with contextlib.suppress(OSError), self._tls.wrap_socket(conn, server_side=True) as conn:
            config = H2Configuration(client_side=False, header_encoding="utf-8")
            line = H2Connection(config)
            line.initiate_connection()
            conn.sendall(line.data_to_send())
            said = b""
            while data := conn.recv(65536):
                said += data
                for event in line.receive_data(data):
                    if isinstance(event, RequestReceived):
                        self.asked.put((http2(said), [tuple(header) for header in event.headers]))
                        kind = ("content-type", "application/x-rar")
                        head = [(":status", "200"), kind, ("content-length", "5")]
                        line.send_headers(event.stream_id, head)
                        line.send_data(event.stream_id, b"Rar!\n", end_stream=True)
                conn.sendall(line.data_to_send())
